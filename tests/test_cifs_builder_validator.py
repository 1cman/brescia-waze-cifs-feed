from pathlib import Path
import tempfile
import unittest

from brescia_waze.cifs.builder import (
    events_to_cifs_json,
    events_to_cifs_xml,
    write_feed_files,
)
from brescia_waze.cifs.validator import (
    validate_cifs_json_semantic,
    validate_cifs_xml_semantic,
    validate_feed_directory,
)
from brescia_waze.models import CifsEvent


class TestCifsBuilderAndValidator(unittest.TestCase):
    def _sample_events(self) -> list[CifsEvent]:
        return [
            CifsEvent(
                id="BS-2026-4188-01",
                source_id="6262162",
                act_number="4188",
                source_url="https://albopretorio.comune.brescia.it/act/6262162",
                pdf_url="https://albopretorio.comune.brescia.it/pdf/6262162",
                creationtime="2026-12-17T07:05:00+01:00",
                updatetime="2026-12-17T07:05:00+01:00",
                description="Lavori stradali - Ord. 4188/2026",
                type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                street="Via Solferino",
                polyline="45.534120 10.215430 45.534510 10.216120 45.534890 10.216840",
                direction="BOTH_DIRECTIONS",
                starttime="2026-12-18T08:30:00+01:00",
                endtime="2026-12-22T17:30:00+01:00",
                schedule={"monday": ["08:30-17:30"], "tuesday": ["08:30-17:30"]},
            ),
            CifsEvent(
                id="BS-2026-4195-01",
                source_id="6262164",
                act_number="4195",
                source_url="https://albopretorio.comune.brescia.it/act/6262164",
                creationtime="2026-12-17T07:05:00+01:00",
                updatetime="2026-12-17T07:05:00+01:00",
                description="Cantiere - Ord. 4195/2026",
                type="HAZARD",
                subtype="HAZARD_ON_ROAD_LANE_CLOSED",
                street="Via XX Settembre",
                polyline="45.535000 10.216900 45.535200 10.217400 45.535450 10.218100",
                direction="ONE_DIRECTION",
                starttime="2026-12-18T09:00:00+01:00",
                endtime="2026-12-20T18:00:00+01:00",
            ),
        ]

    def test_valid_xml_and_json_roundtrip(self) -> None:
        events = self._sample_events()
        xml_out = events_to_cifs_xml(events)
        json_out = events_to_cifs_json(events)
        self.assertEqual(validate_cifs_xml_semantic(xml_out), [])
        self.assertEqual(validate_cifs_json_semantic(json_out), [])

    def test_populated_xml_validates_against_official_cifsv2_xsd(self) -> None:
        from brescia_waze.cifs.validator import validate_xml_against_xsd

        xsd_path = Path(__file__).resolve().parent.parent / "schemas" / "cifsv2.xsd"
        if not xsd_path.exists():
            self.skipTest("schemas/cifsv2.xsd not present")
        events = self._sample_events()
        events[0].schedule = {"monday": ["08:30-12:30", "14:00-17:30"], "tuesday": ["08:30-17:30"]}
        xml_out = events_to_cifs_xml(events)
        with tempfile.TemporaryDirectory() as tmp:
            xml_path = Path(tmp) / "sample-cifs.xml"
            xml_path.write_text(xml_out, encoding="utf-8")
            errs = validate_xml_against_xsd(xml_path, xsd_path)
            self.assertEqual(errs, [], f"XSD validation errors: {errs}")

    def test_empty_feed_is_valid(self) -> None:
        xml_out = events_to_cifs_xml([])
        json_out = events_to_cifs_json([])
        self.assertEqual(validate_cifs_xml_semantic(xml_out), [])
        self.assertEqual(validate_cifs_json_semantic(json_out), [])

    def test_validator_catches_invalid_rules(self) -> None:
        bad_ev = CifsEvent(
            id="DUP-1",
            source_id="1",
            act_number="1",
            source_url="",
            creationtime="2026-12-17T07:05:00+01:00",
            updatetime="2026-12-17T07:05:00+01:00",
            description="Descrizione eccessivamente lunga che supera ampiamente il limite dei quaranta caratteri",
            type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            street="Via Test",
            polyline="45.534120 10.215430 45.534130 10.215440",  # < 30m
            direction="BOTH_DIRECTIONS",
            starttime="2026-12-18T08:30:00",  # missing TZ offset
            endtime="2026-12-17T08:30:00+01:00",  # earlier than starttime
        )
        xml_out = events_to_cifs_xml([bad_ev, bad_ev])
        errs = validate_cifs_xml_semantic(xml_out)
        self.assertGreaterEqual(len(errs), 5)

    def test_write_feed_files_splits_closures_and_incidents(self) -> None:
        events = self._sample_events()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            write_feed_files(events, tmp_dir)
            self.assertEqual(validate_feed_directory(tmp_dir), [])
            closures_xml = (tmp_dir / "waze-cifs-closures.xml").read_text(encoding="utf-8")
            incidents_xml = (tmp_dir / "waze-cifs-incidents.xml").read_text(encoding="utf-8")
            self.assertIn("BS-2026-4188-01", closures_xml)
            self.assertNotIn("BS-2026-4195-01", closures_xml)
            self.assertIn("BS-2026-4195-01", incidents_xml)
            self.assertNotIn("BS-2026-4188-01", incidents_xml)


if __name__ == "__main__":
    unittest.main()
