from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from brescia_waze.cifs.state_manager import StateManager
from brescia_waze.cifs.validator import parse_polyline_coords, validate_feed_directory
from brescia_waze.cli import load_analyses_map, lookup_osm_street, main as cli_main
from brescia_waze.geo.osm_snapper import BresciaOsmIndex, OsmWay, haversine_meters
from brescia_waze.geo.waze_geocoder import WazeReverseGeocoder
from brescia_waze.models import (
    CifsEvent,
    OrdinanceAnalysis,
    PendingBatch,
    RawOrdinance,
    RoadMeasure,
)
from brescia_waze.pipeline import (
    apply_precomputed_analyses,
    fetch_pending_ordinances,
    refine_scheduled_geometries,
)
from tests.test_osm_snapper import build_sample_brescia_index

ROME = ZoneInfo("Europe/Rome")


def _sample_ordinance(
    source_id: str = "7001001",
    act_number: str = "9500",
    street_text: str = "Via Solferino nel tratto compreso tra Via Romanino e Via XX Settembre",
) -> RawOrdinance:
    return RawOrdinance(
        source_id=source_id,
        act_number=act_number,
        act_year=2026,
        act_date="17/12/2026",
        pub_start="17/12/2026",
        category="ATTI AMMINISTRATIVI / ORDINANZE",
        title=f"ORDINANZA VIABILITA' {act_number}/2026",
        detail_url=f"https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/{source_id}",
        raw_text=(
            f"ORDINA il divieto di transito in {street_text} "
            "dal giorno 18/12/2026 al giorno 22/12/2026 dalle ore 08:30 alle ore 17:30 per lavori stradali."
        ),
    )


def _extended_osm_index():
    idx = build_sample_brescia_index()
    idx.add_ways(
        [
            OsmWay(
                way_id=2001,
                name="Rua Sovera",
                highway="residential",
                node_ids=[101, 102, 103],
                coords=[
                    (45.537100, 10.221100),
                    (45.537550, 10.221600),
                    (45.538000, 10.222100),
                ],
            ),
            OsmWay(
                way_id=2002,
                name="Via Brigida Avogadro",
                highway="residential",
                node_ids=[111, 112, 113],
                coords=[
                    (45.539000, 10.223000),
                    (45.539400, 10.223400),
                    (45.539800, 10.223800),
                ],
            ),
        ]
    )
    return idx


class TestAgentWorkflow(unittest.TestCase):
    def test_fetch_pending_and_dry_run_leaves_disk_untouched_and_reports_suggestions(self) -> None:
        now_dt = datetime(2026, 12, 17, 7, 30, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"
            docs_dir.mkdir(parents=True, exist_ok=True)
            sentinel_file = docs_dir / "sentinel.txt"
            sentinel_file.write_text("unchanged", encoding="utf-8")

            mgr = StateManager(state_dir)
            mgr.save()
            events_before = (state_dir / "events.json").read_text(encoding="utf-8")
            acts_before = (state_dir / "processed_acts.json").read_text(encoding="utf-8")

            ordinances = [
                _sample_ordinance("7001001", "9501"),
                _sample_ordinance("7001002", "9502", "Via Brigida Avogardi"),
            ]
            batch = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=ordinances,
                now=now_dt,
            )
            self.assertEqual(batch.fetched_candidates, 2)
            self.assertEqual(len(batch.pending_items), 2)

            # Roundtrip through JSON as the CLI does
            parsed_batch = PendingBatch.model_validate_json(batch.model_dump_json())

            analyses = {
                "7001001": OrdinanceAnalysis(
                    relevant=True,
                    reason="Chiusura totale per lavori",
                    measures=[
                        RoadMeasure(
                            street_name="Via Solferino",
                            from_landmark="Via Romanino",
                            to_landmark="Via XX Settembre",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-18T08:30:00+01:00",
                            end_datetime="2026-12-22T17:30:00+01:00",
                            short_description="Lavori - Ord. 9501/2026",
                            confidence=0.95,
                        )
                    ],
                ),
                "7001002": OrdinanceAnalysis(
                    relevant=True,
                    reason="Chiusura Via Brigida Avogardi (refuso nell'atto)",
                    measures=[
                        RoadMeasure(
                            street_name="Via Brigida Avogardi",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-18T08:30:00+01:00",
                            end_datetime="2026-12-22T17:30:00+01:00",
                            short_description="Lavori - Ord. 9502/2026",
                            confidence=0.90,
                        )
                    ],
                ),
            }

            dry_res = apply_precomputed_analyses(
                parsed_batch,
                analyses,
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=_extended_osm_index(),
                dry_run=True,
                now=now_dt,
            )

            self.assertTrue(dry_res["dry_run"])
            self.assertEqual(dry_res["stats"]["closures_count"], 1)
            self.assertEqual(dry_res["stats"]["review_needed_count"], 1)
            self.assertEqual(len(dry_res["review_items"]), 1)
            failed_res = [r for r in dry_res["resolutions"] if r["status"] == "review"]
            self.assertEqual(len(failed_res), 1)
            self.assertIn("Via Brigida Avogadro", failed_res[0]["osm_suggestions"])

            # Verify zero files were written or modified during dry_run
            self.assertEqual(
                (state_dir / "events.json").read_text(encoding="utf-8"), events_before
            )
            self.assertEqual(
                (state_dir / "processed_acts.json").read_text(encoding="utf-8"),
                acts_before,
            )
            self.assertEqual(
                sorted(p.name for p in docs_dir.iterdir()), ["sentinel.txt"]
            )
            self.assertEqual(sentinel_file.read_text(encoding="utf-8"), "unchanged")

    def test_refinement_and_apply_generates_valid_feeds_and_agent_preview(self) -> None:
        now_dt = datetime(2026, 12, 17, 7, 30, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"

            ordinances = [
                _sample_ordinance("7001001", "9501"),
                _sample_ordinance("7001002", "9502", "Via Brigida Avogadro"),
            ]
            batch = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=ordinances,
                now=now_dt,
            )

            analyses = {
                "7001001": OrdinanceAnalysis(
                    relevant=True,
                    reason="Chiusura Via Solferino",
                    measures=[
                        RoadMeasure(
                            street_name="Via Solferino",
                            from_landmark="Via Romanino",
                            to_landmark="Via XX Settembre",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-18T08:30:00+01:00",
                            end_datetime="2026-12-22T17:30:00+01:00",
                            short_description="Lavori - Ord. 9501/2026",
                            confidence=0.95,
                        )
                    ],
                ),
                "7001002": OrdinanceAnalysis(
                    relevant=True,
                    reason="Chiusura Via Brigida Avogadro (raffinata con OSM)",
                    measures=[
                        RoadMeasure(
                            street_name="Via Brigida Avogadro",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-18T08:30:00+01:00",
                            end_datetime="2026-12-22T17:30:00+01:00",
                            short_description="Lavori - Ord. 9502/2026",
                            confidence=0.90,
                        )
                    ],
                ),
            }

            stats = apply_precomputed_analyses(
                batch,
                analyses,
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=_extended_osm_index(),
                dry_run=False,
                analyzer_engine="antigravity-agent",
                analyzer_model="Antigravity Agent (Flash)",
                now=now_dt,
            )

            self.assertEqual(stats["analyzer_engine"], "antigravity-agent")
            self.assertEqual(stats["analyzer_model"], "Antigravity Agent (Flash)")
            self.assertEqual(stats["closures_count"], 2)
            self.assertEqual(stats["review_needed_count"], 0)
            self.assertEqual(validate_feed_directory(docs_dir), [])

            status_json = json.loads((docs_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status_json["analyzer_engine"], "antigravity-agent")
            self.assertEqual(status_json["analyzer_model"], "Antigravity Agent (Flash)")

            index_html = (docs_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("Antigravity Agent (Flash): 2 nuovi atti analizzati", index_html)
            self.assertNotIn("GEMINI_API_KEY", index_html)

    def test_missing_source_id_raises_value_error(self) -> None:
        now_dt = datetime(2026, 12, 17, 7, 30, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            batch = fetch_pending_ordinances(
                state_dir=tmp_path / "state",
                ordinances_override=[_sample_ordinance("7001001", "9501")],
                now=now_dt,
            )
            with self.assertRaises(ValueError) as ctx:
                apply_precomputed_analyses(
                    batch,
                    {},
                    docs_dir=tmp_path / "docs",
                    state_dir=tmp_path / "state",
                    xsd_path=None,
                    osm_index_override=_extended_osm_index(),
                    now=now_dt,
                )
            self.assertIn("7001001", str(ctx.exception))

    def test_empty_pending_batch_with_empty_analyses_prunes_expired_events(self) -> None:
        now_dt = datetime(2026, 12, 17, 7, 30, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"
            mgr = StateManager(state_dir)
            mgr.events["BS-2026-100-01"] = CifsEvent(
                id="BS-2026-100-01",
                source_id="100",
                act_number="100",
                source_url="https://albopretorio.comune.brescia.it/",
                creationtime="2026-12-10T08:00:00+01:00",
                updatetime="2026-12-10T08:00:00+01:00",
                description="Lavori - Ord. 100/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                street="Via Solferino",
                polyline="45.534120 10.215430 45.535200 10.217400",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-15T08:00:00+01:00",
                endtime="2026-12-20T18:00:00+01:00",
                status="active",
            )
            expired_end = (now_dt - timedelta(hours=30)).isoformat(timespec="seconds")
            mgr.events["BS-2026-099-01"] = CifsEvent(
                id="BS-2026-099-01",
                source_id="99",
                act_number="99",
                source_url="https://albopretorio.comune.brescia.it/",
                creationtime="2026-12-01T08:00:00+01:00",
                updatetime="2026-12-01T08:00:00+01:00",
                description="Lavori - Ord. 99/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                street="Via Moretto",
                polyline="45.533000 10.218000 45.534000 10.219000",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-01T08:00:00+01:00",
                endtime=expired_end,
                status="expired",
            )
            mgr.save()

            batch = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=[],
                now=now_dt,
            )
            self.assertEqual(batch.pending_items, [])
            self.assertEqual(len(batch.active_events), 1)
            self.assertEqual(batch.active_events[0].id, "BS-2026-100-01")

            stats = apply_precomputed_analyses(
                batch,
                {},
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                dry_run=False,
                analyzer_engine="antigravity-agent",
                analyzer_model="Antigravity Agent (Flash)",
                now=now_dt,
            )
            self.assertEqual(stats["accepted_events"], 1)
            self.assertEqual(validate_feed_directory(docs_dir), [])

            reloaded = StateManager(state_dir)
            self.assertIn("BS-2026-100-01", reloaded.events)
            self.assertNotIn("BS-2026-099-01", reloaded.events)

            index_html = (docs_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("Antigravity Agent (Flash): nessun nuovo atto", index_html)

    def test_load_analyses_map_accepts_flat_and_wrapped_json(self) -> None:
        sample = {
            "relevant": False,
            "reason": "Solo divieto di sosta",
            "measures": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            flat_path = tmp_path / "flat.json"
            flat_path.write_text(json.dumps({"123": sample}), encoding="utf-8")
            flat_map = load_analyses_map(flat_path)
            self.assertIn("123", flat_map)
            self.assertFalse(flat_map["123"].relevant)

            wrapped_path = tmp_path / "wrapped.json"
            wrapped_path.write_text(
                json.dumps({"model": "Flash", "analyses": {"456": sample}}),
                encoding="utf-8",
            )
            wrapped_map = load_analyses_map(wrapped_path)
            self.assertIn("456", wrapped_map)
            self.assertEqual(wrapped_map["456"].reason, "Solo divieto di sosta")

    def test_lookup_osm_street_offline_cache_only_and_cli_apply_analyses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"
            _extended_osm_index().save_cache(state_dir / "osm_cache.json")

            res_typo = lookup_osm_street(
                "Via Brigida Avogardi",
                state_dir=state_dir,
                offline_cache_only=True,
            )
            self.assertEqual(res_typo["exact_matches"], [])
            fuzzy_names = [m["street_name"] for m in res_typo["fuzzy_matches"]]
            self.assertIn("Via Brigida Avogadro", fuzzy_names)

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(
                    [
                        "lookup-osm-street",
                        "--query",
                        "Rua Sovera",
                        "--state-dir",
                        str(state_dir),
                        "--offline-cache-only",
                    ]
                )
            self.assertEqual(rc, 0)
            cli_out = json.loads(buf.getvalue())
            self.assertEqual(cli_out["exact_matches"][0]["street_name"], "Rua Sovera")

            # Also verify CLI apply-analyses works end-to-end using cached OSM streets
            batch = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=[_sample_ordinance("7001001", "9501")],
            )
            pending_path = tmp_path / "pending.json"
            pending_path.write_text(batch.model_dump_json(indent=2), encoding="utf-8")
            analyses_path = tmp_path / "analyses.json"
            from datetime import timedelta

            fut_start = (datetime.now(ROME) + timedelta(days=1)).replace(microsecond=0).isoformat()
            fut_end = (datetime.now(ROME) + timedelta(days=5)).replace(microsecond=0).isoformat()
            analyses_path.write_text(
                json.dumps(
                    {
                        "7001001": {
                            "relevant": True,
                            "reason": "Chiusura totale",
                            "measures": [
                                {
                                    "street_name": "Via Solferino",
                                    "from_landmark": "Via Romanino",
                                    "to_landmark": "Via XX Settembre",
                                    "measure_type": "ROAD_CLOSED",
                                    "subtype": "ROAD_CLOSED_CONSTRUCTION",
                                    "direction_hint": "BOTH_DIRECTIONS",
                                    "start_datetime": fut_start,
                                    "end_datetime": fut_end,
                                    "short_description": "Lavori - Ord. 9501/2026",
                                    "confidence": 0.95,
                                }
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )

            dry_buf = io.StringIO()
            with redirect_stdout(dry_buf):
                rc_dry = cli_main(
                    [
                        "apply-analyses",
                        "--pending",
                        str(pending_path),
                        "--analyses",
                        str(analyses_path),
                        "--docs-dir",
                        str(docs_dir),
                        "--state-dir",
                        str(state_dir),
                        "--xsd",
                        "",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_dry, 0)
            dry_payload = json.loads(dry_buf.getvalue())
            self.assertTrue(dry_payload["dry_run"])
            self.assertEqual(dry_payload["stats"]["closures_count"], 1)
            self.assertFalse(docs_dir.exists())

    def test_non_vehicular_guardrail_filters_measures_and_prunes_existing_events(self) -> None:
        now_dt = datetime(2026, 12, 17, 12, 0, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"

            mgr = StateManager(state_dir)
            mgr.events["BS-2026-9342-01"] = CifsEvent(
                id="BS-2026-9342-01",
                source_id="2864390",
                act_number="9342",
                source_url="https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/2864390",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Chiusura ciclopedonale - Ord. 9342/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                street="Via del Santellone",
                polyline="45.534120 10.215430 45.535200 10.217400",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-21T00:00:00+01:00",
                endtime="2026-12-31T23:59:59+01:00",
                status="scheduled",
            )
            mgr.processed_acts["2864390"] = {
                "act_number": "9342",
                "act_year": 2026,
                "title": "ORDINANZA Ciclopedonale Santellone",
                "status": "accepted",
                "note": "",
                "updated_at": "2026-12-17T10:00:00+01:00",
            }
            mgr.save()

            ord_cycle_only = RawOrdinance(
                source_id="7009342",
                act_number="9942",
                act_year=2026,
                title="ORDINANZA DI DIVIETO D’ACCESSO AL BOSCO E ALLA CICLOPEDONALE TRA VIA DEL SANTELLONE E VIA DEL CARRETTO",
                raw_text="VIETA l'accesso alla pista ciclopedonale tra Via Solferino e Via Romanino dal 21/12/2026 al 31/12/2026.",
            )
            ord_mixed = RawOrdinance(
                source_id="7009371",
                act_number="9971",
                act_year=2026,
                title="ORDINANZA VIA SOLFERINO - PROVVEDIMENTI LIMITATIVI AL TRAFFICO",
                raw_text=(
                    "ORDINA dal 18/12/2026 al 22/12/2026 la soppressione della pista ciclabile "
                    "e la chiusura della carreggiata di Via Solferino tra Via Romanino e Via XX Settembre."
                ),
            )
            batch = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=[ord_cycle_only, ord_mixed],
                now=now_dt,
            )

            analyses = {
                "7009342": OrdinanceAnalysis(
                    relevant=True,
                    reason="Chiusura ciclopedonale",
                    measures=[
                        RoadMeasure(
                            street_name="Via Solferino",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-21T00:00:00+01:00",
                            end_datetime="2026-12-31T23:59:59+01:00",
                            short_description="Chiusura ciclopedonale - Ord. 9942/2026",
                            confidence=0.9,
                        )
                    ],
                ),
                "7009371": OrdinanceAnalysis(
                    relevant=True,
                    reason="Ordinanza mista pista ciclabile + carreggiata",
                    measures=[
                        RoadMeasure(
                            street_name="Via Solferino",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-18T08:00:00+01:00",
                            end_datetime="2026-12-22T18:00:00+01:00",
                            short_description="Chiusura pista ciclabile - Ord. 9971",
                            confidence=0.9,
                        ),
                        RoadMeasure(
                            street_name="Via Solferino",
                            from_landmark="Via Romanino",
                            to_landmark="Via XX Settembre",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-18T08:00:00+01:00",
                            end_datetime="2026-12-22T18:00:00+01:00",
                            short_description="Chiusura carreggiata - Ord. 9971/2026",
                            confidence=0.95,
                        ),
                    ],
                ),
            }

            stats = apply_precomputed_analyses(
                batch,
                analyses,
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=_extended_osm_index(),
                dry_run=False,
                now=now_dt,
            )

            self.assertEqual(stats["accepted_events"], 1)
            self.assertEqual(stats["closures_count"], 1)
            self.assertEqual(stats["review_needed_count"], 0)

            reloaded = StateManager(state_dir)
            self.assertNotIn("BS-2026-9342-01", reloaded.events)
            self.assertEqual(reloaded.processed_acts["2864390"]["status"], "ignored")
            self.assertEqual(reloaded.processed_acts["7009342"]["status"], "ignored")
            self.assertEqual(reloaded.processed_acts["7009371"]["status"], "accepted")
            remaining_events = list(reloaded.events.values())
            self.assertEqual(len(remaining_events), 1)
            self.assertEqual(remaining_events[0].description, "Chiusura carreggiata - Ord. 9971/2026")

    def test_refine_scheduled_geometries_updates_scheduled_preserves_active_and_is_idempotent(self) -> None:
        now_dt = datetime(2026, 12, 17, 22, 0, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"

            idx = BresciaOsmIndex.from_ways(
                [
                    OsmWay(
                        way_id=9001,
                        name="Via della Chiesa",
                        highway="residential",
                        node_ids=[1, 2],
                        coords=[(45.560738, 10.197143), (45.559647, 10.196584)],
                    ),
                    OsmWay(
                        way_id=9002,
                        name="Galleria Tito Speri",
                        highway="unclassified",
                        node_ids=[10, 11, 12],
                        coords=[
                            (45.540316, 10.223094),
                            (45.544095, 10.224268),
                            (45.545058, 10.224567),
                        ],
                    ),
                    OsmWay(
                        way_id=9003,
                        name="Piazza Tebaldo Brusato",
                        highway="residential",
                        node_ids=[20, 21, 22, 23, 24],
                        coords=[
                            (45.537063, 10.229598),
                            (45.538502, 10.229717),
                            (45.538531, 10.229147),
                            (45.536990, 10.229060),
                            (45.536899, 10.229444),
                        ],
                        oneway="yes",
                    ),
                    OsmWay(
                        way_id=9004,
                        name="Piazza Tebaldo Brusato",
                        highway="residential",
                        node_ids=[24, 25],
                        coords=[(45.536899, 10.229444), (45.536856, 10.229571)],
                        oneway="no",
                    ),
                ],
                allow_network_geocode=False,
            )

            mgr = StateManager(state_dir)
            active_poly = "45.560738 10.197143 45.559647 10.196584"
            mgr.events["BS-2026-9354-01"] = CifsEvent(
                id="BS-2026-9354-01",
                source_id="2864537",
                act_number="9354",
                source_url="https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/2864537",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Lavori - Ord. 9354/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                street="Via della Chiesa",
                polyline=active_poly,
                direction="ONE_DIRECTION",
                starttime="2026-12-16T10:00:00+01:00",
                endtime="2026-12-31T23:59:59+01:00",
                status="active",
            )
            mgr.events["BS-2026-9327-06"] = CifsEvent(
                id="BS-2026-9327-06",
                source_id="2863942",
                act_number="9327",
                source_url="https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/2863942",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Chiusura manifestazione - Ord. 9327/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_EVENT",
                street="Galleria Tito Speri",
                polyline="45.540316 10.223094 45.544095 10.224268 45.545058 10.224567",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-20T14:30:00+01:00",
                endtime="2026-12-20T15:30:00+01:00",
                status="scheduled",
            )
            mgr.events["BS-2026-9260-04"] = CifsEvent(
                id="BS-2026-9260-04",
                source_id="2861353",
                act_number="9260",
                source_url="https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/2861353",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Chiusura sfilata - Ord. 9260/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_EVENT",
                street="Piazza Tebaldo Brusato",
                polyline="45.537063 10.229598 45.538502 10.229717 45.538531 10.229147 45.536990 10.229060 45.536899 10.229444 45.536856 10.229571",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-20T15:00:00+01:00",
                endtime="2026-12-20T19:00:00+01:00",
                status="scheduled",
            )
            mgr.save()

            res1 = refine_scheduled_geometries(
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=idx,
                now=now_dt,
            )
            self.assertEqual(res1["updated_events"], 1)
            self.assertEqual(res1["split_events"], 1)
            self.assertEqual(res1["accepted_events"], 4)
            self.assertEqual(validate_feed_directory(docs_dir), [])

            reloaded = StateManager(state_dir)
            # Active event untouched
            self.assertIn("BS-2026-9354-01", reloaded.events)
            self.assertEqual(reloaded.events["BS-2026-9354-01"].starttime, "2026-12-16T10:00:00+01:00")
            self.assertEqual(reloaded.events["BS-2026-9354-01"].polyline, active_poly)

            # Tunnel densified & inset
            speri_coords = parse_polyline_coords(reloaded.events["BS-2026-9327-06"].polyline)
            self.assertGreaterEqual(len(speri_coords), 12)
            self.assertGreater(haversine_meters(speri_coords[0][0], speri_coords[0][1], 45.540316, 10.223094), 10.0)
            self.assertLessEqual(
                max(
                    haversine_meters(speri_coords[i][0], speri_coords[i][1], speri_coords[i + 1][0], speri_coords[i + 1][1])
                    for i in range(len(speri_coords) - 1)
                ),
                45.5,
            )

            # Square split into open ONE_DIRECTION halves
            self.assertNotIn("BS-2026-9260-04", reloaded.events)
            self.assertIn("BS-2026-9260-04-P1", reloaded.events)
            self.assertIn("BS-2026-9260-04-P2", reloaded.events)
            self.assertEqual(reloaded.events["BS-2026-9260-04-P1"].direction, "ONE_DIRECTION")
            self.assertEqual(reloaded.events["BS-2026-9260-04-P2"].direction, "ONE_DIRECTION")

            # Second run must be 100% idempotent
            res2 = refine_scheduled_geometries(
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=idx,
                now=now_dt,
            )
            self.assertEqual(res2["updated_events"], 0)
            self.assertEqual(res2["split_events"], 0)
            self.assertEqual(res2["accepted_events"], 4)

    def test_apply_precomputed_analyses_with_waze_geocoder_dry_run_and_apply(self) -> None:
        now_dt = datetime(2026, 12, 17, 7, 30, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"

            ordinance = _sample_ordinance("7002001", "9510")
            batch = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=[ordinance],
                now=now_dt,
            )
            analyses = {
                "7002001": OrdinanceAnalysis(
                    relevant=True,
                    reason="Chiusura Via Solferino con controllo Waze",
                    measures=[
                        RoadMeasure(
                            street_name="Via Solferino",
                            from_landmark="Via Romanino",
                            to_landmark="Via XX Settembre",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-18T08:30:00+01:00",
                            end_datetime="2026-12-22T17:30:00+01:00",
                            short_description="Lavori - Ord. 9510/2026",
                            confidence=0.95,
                        )
                    ],
                )
            }

            def fake_fetch(geo_self, url: str) -> dict:
                lat = float(parse_qs(urlparse(url).query)["lat"][0])
                if lat >= 45.5350:
                    return {
                        "radius": 50,
                        "result": [{"streetNames": ["Via XX Settembre"], "distance": 1.2}],
                    }
                return {
                    "radius": 50,
                    "result": [{"streetNames": ["Via Solferino"], "distance": 1.1}],
                }

            secret = "SECRET-APPLY-TOKEN-42"
            with (
                patch.dict(os.environ, {"WAZE_REVERSE_GEOCODING_TOKEN": secret}),
                patch.object(WazeReverseGeocoder, "_fetch_json", new=fake_fetch),
            ):
                dry_res = apply_precomputed_analyses(
                    batch,
                    analyses,
                    docs_dir=docs_dir,
                    state_dir=state_dir,
                    xsd_path=None,
                    osm_index_override=_extended_osm_index(),
                    dry_run=True,
                    now=now_dt,
                )
                self.assertTrue(dry_res["stats"]["waze_geocoder_enabled"])
                self.assertGreater(dry_res["stats"]["waze_api_calls"], 0)
                self.assertGreaterEqual(dry_res["stats"]["waze_alignments_applied"], 1)
                self.assertFalse((state_dir / "waze_streets_cache.json").exists())

                stats = apply_precomputed_analyses(
                    batch,
                    analyses,
                    docs_dir=docs_dir,
                    state_dir=state_dir,
                    xsd_path=None,
                    osm_index_override=_extended_osm_index(),
                    dry_run=False,
                    now=now_dt,
                )
                self.assertTrue(stats["waze_geocoder_enabled"])
                self.assertGreater(stats["waze_api_calls"], 0)
                self.assertEqual(stats["waze_errors"], [])
                cache_path = state_dir / "waze_streets_cache.json"
                self.assertTrue(cache_path.exists())
                self.assertNotIn(secret, cache_path.read_text(encoding="utf-8"))

                mgr = StateManager(state_dir)
                ev = mgr.events["BS-2026-9510-01"]
                pts = parse_polyline_coords(ev.polyline)
                self.assertLess(pts[-1][0], 45.5350)

    def test_refine_scheduled_geometries_with_waze_geocoder_and_idempotency(self) -> None:
        now_dt = datetime(2026, 12, 17, 22, 0, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"

            idx = BresciaOsmIndex.from_ways(
                [
                    OsmWay(
                        way_id=9001,
                        name="Via della Chiesa",
                        highway="residential",
                        node_ids=[1, 2],
                        coords=[(45.560738, 10.197143), (45.559647, 10.196584)],
                    ),
                    OsmWay(
                        way_id=9002,
                        name="Galleria Tito Speri",
                        highway="unclassified",
                        node_ids=[10, 11, 12],
                        coords=[
                            (45.540316, 10.223094),
                            (45.544095, 10.224268),
                            (45.545058, 10.224567),
                        ],
                    ),
                    OsmWay(
                        way_id=9005,
                        name="Via del Castello",
                        highway="residential",
                        node_ids=[30, 31, 32],
                        coords=[
                            (45.539330, 10.231048),
                            (45.541714, 10.230627),
                            (45.542100, 10.228349),
                        ],
                    ),
                ],
                allow_network_geocode=False,
            )

            mgr = StateManager(state_dir)
            active_poly = "45.560738 10.197143 45.559647 10.196584"
            mgr.events["BS-2026-9354-01"] = CifsEvent(
                id="BS-2026-9354-01",
                source_id="2864537",
                act_number="9354",
                source_url="https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/2864537",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Lavori - Ord. 9354/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                street="Via della Chiesa",
                polyline=active_poly,
                direction="ONE_DIRECTION",
                starttime="2026-12-16T10:00:00+01:00",
                endtime="2026-12-31T23:59:59+01:00",
                status="active",
            )
            mgr.events["BS-2026-9327-06"] = CifsEvent(
                id="BS-2026-9327-06",
                source_id="2863942",
                act_number="9327",
                source_url="https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/2863942",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Chiusura - Ord. 9327/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_EVENT",
                street="Galleria Tito Speri",
                polyline="45.540448 10.223135 45.544095 10.224268 45.544933 10.224504",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-20T14:30:00+01:00",
                endtime="2026-12-20T15:30:00+01:00",
                status="scheduled",
            )
            mgr.events["BS-2026-9327-01-P1"] = CifsEvent(
                id="BS-2026-9327-01-P1",
                source_id="2863942",
                act_number="9327",
                source_url="https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio/-/papca/display/2863942",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Chiusura - Ord. 9327/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_EVENT",
                street="Via del Castello",
                polyline="45.539464 10.231024 45.541714 10.230627 45.542100 10.228349",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-20T14:30:00+01:00",
                endtime="2026-12-20T15:30:00+01:00",
                status="scheduled",
            )
            mgr.save()

            def fake_fetch(geo_self, url: str) -> dict:
                qs = parse_qs(urlparse(url).query)
                lat = float(qs["lat"][0])
                lon = float(qs["lon"][0])
                if lon < 10.226:
                    # Galleria Tito Speri zone
                    if lat > 45.544095:
                        return {
                            "radius": 50,
                            "result": [{"streetNames": ["Via Tito Speri"], "distance": 1.3}],
                        }
                    return {
                        "radius": 50,
                        "result": [{"streetNames": ["Galleria Tito Speri"], "distance": 1.1}],
                    }
                # Via del Castello zone
                if lat < 45.5406:
                    return {
                        "radius": 50,
                        "result": [{"streetNames": ["Via Brigida Avogadro"], "distance": 1.5}],
                    }
                return {
                    "radius": 50,
                    "result": [{"streetNames": ["Via del Castello"], "distance": 1.2}],
                }

            secret = "WAZE-REFINE-SECRET-99"
            with (
                patch.dict(os.environ, {"WAZE_REVERSE_GEOCODING_TOKEN": secret}),
                patch.object(WazeReverseGeocoder, "_fetch_json", new=fake_fetch),
            ):
                res1 = refine_scheduled_geometries(
                    docs_dir=docs_dir,
                    state_dir=state_dir,
                    xsd_path=None,
                    osm_index_override=idx,
                    now=now_dt,
                )
                self.assertTrue(res1["waze_geocoder_enabled"])
                self.assertEqual(res1["updated_events"], 2)
                self.assertEqual(res1["split_events"], 0)
                self.assertGreater(res1["waze_api_calls"], 0)
                self.assertGreaterEqual(res1["waze_alignments_applied"], 2)

                reloaded = StateManager(state_dir)
                self.assertEqual(reloaded.events["BS-2026-9354-01"].polyline, active_poly)
                speri_pts = parse_polyline_coords(reloaded.events["BS-2026-9327-06"].polyline)
                self.assertLess(speri_pts[-1][0], 45.544095)
                castello_pts = parse_polyline_coords(reloaded.events["BS-2026-9327-01-P1"].polyline)
                self.assertGreater(castello_pts[0][0], 45.5406)

                cache_file = state_dir / "waze_streets_cache.json"
                self.assertTrue(cache_file.exists())
                self.assertNotIn(secret, cache_file.read_text(encoding="utf-8"))

                # Second run must use persisted cache only: zero API calls and zero updates
                res2 = refine_scheduled_geometries(
                    docs_dir=docs_dir,
                    state_dir=state_dir,
                    xsd_path=None,
                    osm_index_override=idx,
                    now=now_dt,
                )
                self.assertEqual(res2["updated_events"], 0)
                self.assertEqual(res2["split_events"], 0)
                self.assertEqual(res2["waze_api_calls"], 0)
                self.assertGreaterEqual(res2["waze_cache_hits"], 4)

    def test_cli_waze_reverse_geocode_and_no_waze_geocode_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "osm_cache.json").write_text(
                json.dumps({"schema_version": 1, "scope": "test", "ways": []}, indent=2),
                encoding="utf-8",
            )

            # 1. Without token -> disabled, exit code 1
            buf_off = io.StringIO()
            with (
                patch.dict(os.environ, {"WAZE_REVERSE_GEOCODING_TOKEN": ""}),
                redirect_stdout(buf_off),
            ):
                rc_off = cli_main(
                    [
                        "waze-reverse-geocode",
                        "--lat",
                        "45.540448",
                        "--lon",
                        "10.223135",
                        "--state-dir",
                        str(state_dir),
                    ]
                )
            self.assertEqual(rc_off, 1)
            payload_off = json.loads(buf_off.getvalue())
            self.assertFalse(payload_off["enabled"])
            self.assertEqual(payload_off["candidates"], [])

            # 2. With mocked network + --save-cache -> exit code 0, persists cache
            def fake_fetch(geo_self, url: str) -> dict:
                return {
                    "radius": 50,
                    "result": [{"streetNames": ["Galleria Tito Speri"], "distance": 1.4}],
                }

            buf_on = io.StringIO()
            with (
                patch.dict(os.environ, {"WAZE_REVERSE_GEOCODING_TOKEN": "CLI-TOK"}),
                patch.object(WazeReverseGeocoder, "_fetch_json", new=fake_fetch),
                redirect_stdout(buf_on),
            ):
                rc_on = cli_main(
                    [
                        "waze-reverse-geocode",
                        "--lat",
                        "45.540448",
                        "--lon",
                        "10.223135",
                        "--state-dir",
                        str(state_dir),
                        "--save-cache",
                    ]
                )
            self.assertEqual(rc_on, 0)
            payload_on = json.loads(buf_on.getvalue())
            self.assertTrue(payload_on["enabled"])
            self.assertEqual(payload_on["candidates"][0]["street_names"], ["Galleria Tito Speri"])
            self.assertTrue((state_dir / "waze_streets_cache.json").exists())

            # 3. refine-geometries --no-waze-geocode skips Waze even when token is set
            mgr = StateManager(state_dir)
            mgr.events["BS-2026-9999-01"] = CifsEvent(
                id="BS-2026-9999-01",
                source_id="999999",
                act_number="9999",
                source_url="https://albopretorio.comune.brescia.it/",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Test - Ord. 9999/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_EVENT",
                street="Via Solferino",
                polyline="45.534120 10.215430 45.535200 10.217400",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-25T10:00:00+01:00",
                endtime="2026-12-25T18:00:00+01:00",
                status="scheduled",
            )
            mgr.save()

            buf_no = io.StringIO()
            with (
                patch.dict(os.environ, {"WAZE_REVERSE_GEOCODING_TOKEN": "CLI-TOK"}),
                redirect_stdout(buf_no),
            ):
                rc_ref = cli_main(
                    [
                        "refine-geometries",
                        "--docs-dir",
                        str(docs_dir),
                        "--state-dir",
                        str(state_dir),
                        "--no-waze-geocode",
                    ]
                )
            self.assertEqual(rc_ref, 0)
            ref_stats = json.loads(buf_no.getvalue())
            self.assertFalse(ref_stats["waze_geocoder_enabled"])
            self.assertEqual(ref_stats["waze_api_calls"], 0)

    def test_refine_scheduled_geometries_split_preserves_existing_sibling_part_and_is_idempotent(
        self,
    ) -> None:
        now_dt = datetime(2026, 12, 18, 10, 0, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"

            idx = BresciaOsmIndex.from_ways(
                [
                    OsmWay(
                        way_id=586583416,
                        name="Piazza Tebaldo Brusato",
                        highway="residential",
                        node_ids=[595839072, 3253432844, 595839068],
                        coords=[
                            (45.537765, 10.229654),
                            (45.537752, 10.229653),
                            (45.537063, 10.229598),
                        ],
                        oneway="yes",
                    ),
                    OsmWay(
                        way_id=127934502,
                        name="Piazza Tebaldo Brusato",
                        highway="residential",
                        node_ids=[595839072, 595838816],
                        coords=[(45.537765, 10.229654), (45.538502, 10.229717)],
                        oneway="yes",
                    ),
                    OsmWay(
                        way_id=1543174694,
                        name="Piazza Tebaldo Brusato",
                        highway="residential",
                        node_ids=[595838816, 595838815],
                        coords=[(45.538502, 10.229717), (45.538531, 10.229147)],
                        oneway="yes",
                    ),
                    OsmWay(
                        way_id=46629058,
                        name="Piazza Tebaldo Brusato",
                        highway="residential",
                        node_ids=[595838815, 587297007, 3253432815, 3253432812],
                        coords=[
                            (45.538531, 10.229147),
                            (45.537860, 10.229109),
                            (45.537130, 10.229068),
                            (45.536990, 10.229060),
                        ],
                        oneway="yes",
                    ),
                ],
                allow_network_geocode=False,
            )

            mgr = StateManager(state_dir)
            p2_poly = (
                "45.538405 10.229144 45.538229 10.229140 45.537860 10.229109 "
                "45.537532 10.229090 45.537164 10.229070 45.537133 10.229068"
            )
            mgr.events["BS-2026-9260-04-P1"] = CifsEvent(
                id="BS-2026-9260-04-P1",
                source_id="2861353",
                act_number="9260",
                source_url="https://albopretorio.comune.brescia.it/",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Sfilata - Ord. 9260/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_EVENT",
                street="Piazza Tebaldo Brusato",
                polyline=(
                    "45.537198 10.229609 45.537475 10.229631 45.537752 10.229653 "
                    "45.537765 10.229654 45.538134 10.229686 45.538502 10.229717 "
                    "45.538528 10.229350"
                ),
                direction="ONE_DIRECTION",
                starttime="2026-12-20T15:00:00+01:00",
                endtime="2026-12-20T19:00:00+01:00",
                status="scheduled",
            )
            mgr.events["BS-2026-9260-04-P2"] = CifsEvent(
                id="BS-2026-9260-04-P2",
                source_id="2861353",
                act_number="9260",
                source_url="https://albopretorio.comune.brescia.it/",
                creationtime="2026-12-17T10:00:00+01:00",
                updatetime="2026-12-17T10:00:00+01:00",
                description="Sfilata - Ord. 9260/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_EVENT",
                street="Piazza Tebaldo Brusato",
                polyline=p2_poly,
                direction="ONE_DIRECTION",
                starttime="2026-12-20T15:00:00+01:00",
                endtime="2026-12-20T19:00:00+01:00",
                status="scheduled",
            )
            mgr.save()

            res1 = refine_scheduled_geometries(
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=idx,
                use_waze_geocoder=False,
                now=now_dt,
            )
            self.assertEqual(res1["split_events"], 1)
            self.assertEqual(res1["accepted_events"], 3)

            reloaded = StateManager(state_dir)
            self.assertEqual(
                sorted(reloaded.events.keys()),
                ["BS-2026-9260-04-P1", "BS-2026-9260-04-P2", "BS-2026-9260-04-P3"],
            )
            self.assertEqual(reloaded.events["BS-2026-9260-04-P2"].polyline, p2_poly)
            p1_pts = parse_polyline_coords(reloaded.events["BS-2026-9260-04-P1"].polyline)
            self.assertGreater(p1_pts[0][0], p1_pts[-1][0])  # southbound

            res2 = refine_scheduled_geometries(
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=idx,
                use_waze_geocoder=False,
                now=now_dt,
            )
            self.assertEqual(res2["updated_events"], 0)
            self.assertEqual(res2["split_events"], 0)
            self.assertEqual(res2["accepted_events"], 3)

    def test_wme_draft_export_and_persistent_review_items(self) -> None:
        now_dt = datetime(2026, 12, 27, 10, 0, tzinfo=ROME)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            docs_dir = tmp_path / "docs"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "manual_overrides.json").write_text(
                json.dumps(
                    {
                        "wme_pedestrian_streets": ["Via Dieci Giornate"],
                        "event_overrides": {
                            "BS-2026-8800-01": {
                                "suppress": True,
                                "reason": "Controstrada errata rimossa in WME",
                            }
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            mgr = StateManager(state_dir)
            mgr.events["BS-2026-8800-01"] = CifsEvent(
                id="BS-2026-8800-01",
                source_id="8800001",
                act_number="8800",
                source_url="https://albopretorio.comune.brescia.it/",
                creationtime="2026-12-26T10:00:00+01:00",
                updatetime="2026-12-26T10:00:00+01:00",
                description="Chiusura controstrada - Ord. 8800/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                street="Via Divisione Acqui",
                polyline="45.534120 10.215430 45.535200 10.217400",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-27T08:00:00+01:00",
                endtime="2026-12-30T18:00:00+01:00",
                status="active",
            )
            mgr.save()

            ord_ok = _sample_ordinance("8801001", "8801")
            ord_rev = RawOrdinance(
                source_id="8802001",
                act_number="8802",
                act_year=2026,
                title="ORDINANZA VIA INESISTENTE - LAVORI",
                raw_text="ORDINA chiusura di Via Fantasma dal 28/12/2026 al 29/12/2026.",
            )
            batch1 = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=[ord_ok, ord_rev],
                now=now_dt,
            )
            analyses1 = {
                "8801001": OrdinanceAnalysis(
                    relevant=True,
                    reason="Chiusura Via Solferino",
                    measures=[
                        RoadMeasure(
                            street_name="Via Solferino",
                            from_landmark="Via Romanino",
                            to_landmark="Via XX Settembre",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-28T08:00:00+01:00",
                            end_datetime="2026-12-30T18:00:00+01:00",
                            short_description="Lavori - Ord. 8801/2026",
                            confidence=0.95,
                        )
                    ],
                ),
                "8802001": OrdinanceAnalysis(
                    relevant=True,
                    reason="Strada non trovata",
                    measures=[
                        RoadMeasure(
                            street_name="Via Fantasma",
                            measure_type="ROAD_CLOSED",
                            subtype="ROAD_CLOSED_CONSTRUCTION",
                            direction_hint="BOTH_DIRECTIONS",
                            start_datetime="2026-12-28T08:00:00+01:00",
                            end_datetime="2026-12-29T18:00:00+01:00",
                            short_description="Lavori - Ord. 8802/2026",
                            confidence=0.90,
                        )
                    ],
                ),
            }

            stats1 = apply_precomputed_analyses(
                batch1,
                analyses1,
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=_extended_osm_index(),
                use_waze_geocoder=False,
                dry_run=False,
                now=now_dt,
            )
            self.assertEqual(stats1["accepted_events"], 1)
            self.assertEqual(stats1["review_needed_count"], 1)

            draft_path = docs_dir / "wme-closures-draft.json"
            self.assertTrue(draft_path.exists())
            draft1 = json.loads(draft_path.read_text(encoding="utf-8"))
            self.assertEqual(draft1["schema_version"], 1)
            self.assertEqual(draft1["wme_pedestrian_streets"], ["Via Dieci Giornate"])
            by_status1: dict[str, list[dict]] = {}
            for item in draft1["items"]:
                by_status1.setdefault(item["status"], []).append(item)
            self.assertEqual(len(by_status1.get("scheduled", [])), 1)
            self.assertEqual(len(by_status1.get("suppressed", [])), 1)
            self.assertEqual(len(by_status1.get("review", [])), 1)
            self.assertIsNotNone(by_status1["scheduled"][0]["center"])
            self.assertFalse(by_status1["suppressed"][0]["in_cifs_feed"])
            self.assertFalse(by_status1["review"][0]["in_cifs_feed"])
            self.assertEqual(by_status1["review"][0]["source_id"], "8802001")

            # Subsequent empty run must persist recent unresolved review items
            batch2 = fetch_pending_ordinances(
                state_dir=state_dir,
                ordinances_override=[],
                now=datetime(2026, 12, 28, 9, 0, tzinfo=ROME),
            )
            self.assertEqual(batch2.pending_items, [])
            stats2 = apply_precomputed_analyses(
                batch2,
                {},
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                osm_index_override=_extended_osm_index(),
                use_waze_geocoder=False,
                dry_run=False,
                now=datetime(2026, 12, 28, 9, 0, tzinfo=ROME),
            )
            self.assertEqual(stats2["review_needed_count"], 1)
            review_data = json.loads(
                (docs_dir / "review_needed.json").read_text(encoding="utf-8")
            )
            self.assertEqual(review_data["count"], 1)
            self.assertEqual(review_data["items"][0]["source_id"], "8802001")

            draft2 = json.loads(draft_path.read_text(encoding="utf-8"))
            self.assertTrue(
                any(it["status"] == "review" and it["source_id"] == "8802001" for it in draft2["items"])
            )


if __name__ == "__main__":
    unittest.main()
