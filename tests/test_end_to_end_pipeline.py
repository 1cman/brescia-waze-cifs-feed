from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from brescia_waze.cifs.validator import validate_feed_directory
from brescia_waze.fetchers.albo_brescia import parse_list_html
from brescia_waze.parser.prefilter import is_traffic_candidate
from brescia_waze.pipeline import run_sync
from tests.test_osm_snapper import build_sample_brescia_index

FIXTURES = Path(__file__).parent / "fixtures"
ROME = ZoneInfo("Europe/Rome")


class TestEndToEndPipeline(unittest.TestCase):
    def test_full_offline_pipeline_generates_valid_feeds_and_preview(self) -> None:
        html = (FIXTURES / "albo_list.html").read_text(encoding="utf-8")
        base_url = "https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio"
        rows = [
            o
            for o in parse_list_html(html, base_url)
            if is_traffic_candidate(o.title, o.category)
        ]
        # Attach realistic ordinance texts to both traffic candidates
        rows[0].raw_text = (
            "ORDINA il divieto di transito in Via Solferino nel tratto compreso tra "
            "Via Romanino e Via XX Settembre dal giorno 18/12/2026 al giorno 22/12/2026 "
            "dalle ore 08:30 alle ore 17:30 per lavori stradali."
        )
        rows[1].raw_text = (
            "ORDINA l'istituzione del senso unico alternato in Via XX Settembre "
            "nel tratto compreso tra Via Solferino e Via Cavour "
            "dal giorno 18/12/2026 al giorno 20/12/2026 dalle ore 09:00 alle ore 16:00 "
            "per cantiere."
        )

        # Third candidate: ambiguous street not in Brescia OSM -> goes to review_needed.json
        ambiguous_ord = rows[0].model_copy(
            update={
                "source_id": "6262999",
                "act_number": "4299",
                "title": "ORDINANZA VIABILITA' VIA INESISTENTE",
                "raw_text": (
                    "ORDINA il divieto di transito in Via Inesistente dal giorno 18/12/2026 "
                    "al giorno 20/12/2026 per lavori stradali."
                ),
            }
        )
        rows.append(ambiguous_ord)

        osm_idx = build_sample_brescia_index()

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            docs_dir = tmp_path / "docs"
            state_dir = tmp_path / "state"

            stats = run_sync(
                docs_dir=docs_dir,
                state_dir=state_dir,
                xsd_path=None,
                ordinances_override=rows,
                osm_index_override=osm_idx,
                now=datetime(2026, 12, 17, 14, 0, tzinfo=ROME),
            )

            self.assertEqual(stats["fetched_candidates"], 3)
            self.assertEqual(stats["closures_count"], 1)
            self.assertEqual(stats["incidents_count"], 1)
            self.assertEqual(stats["review_needed_count"], 1)
            self.assertEqual(validate_feed_directory(docs_dir), [])

            closures_xml = (docs_dir / "waze-cifs-closures.xml").read_text(encoding="utf-8")
            incidents_xml = (docs_dir / "waze-cifs-incidents.xml").read_text(encoding="utf-8")
            index_html = (docs_dir / "index.html").read_text(encoding="utf-8")
            status_json = json.loads((docs_dir / "status.json").read_text(encoding="utf-8"))
            review_json = json.loads((docs_dir / "review_needed.json").read_text(encoding="utf-8"))

            self.assertIn("Via Solferino", closures_xml)
            self.assertIn("ROAD_CLOSED_CONSTRUCTION", closures_xml)
            self.assertIn("Via XX Settembre", incidents_xml)
            self.assertIn("HAZARD_ON_ROAD_LANE_CLOSED", incidents_xml)
            self.assertIn("L.map", index_html)
            self.assertIn("Via Solferino", index_html)
            self.assertEqual(status_json["accepted_events"], 2)
            self.assertEqual(review_json["count"], 1)


if __name__ == "__main__":
    unittest.main()
