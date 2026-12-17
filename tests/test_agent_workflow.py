from contextlib import redirect_stdout
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from brescia_waze.cifs.state_manager import StateManager
from brescia_waze.cifs.validator import validate_feed_directory
from brescia_waze.cli import load_analyses_map, lookup_osm_street, main as cli_main
from brescia_waze.geo.osm_snapper import OsmWay
from brescia_waze.models import (
    CifsEvent,
    OrdinanceAnalysis,
    PendingBatch,
    RawOrdinance,
    RoadMeasure,
)
from brescia_waze.pipeline import apply_precomputed_analyses, fetch_pending_ordinances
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
                                    "start_datetime": "2026-12-18T08:30:00+01:00",
                                    "end_datetime": "2026-12-22T17:30:00+01:00",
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


if __name__ == "__main__":
    unittest.main()
