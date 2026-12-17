import json
import unittest
from unittest.mock import MagicMock, patch

from brescia_waze.models import OrdinanceAnalysis, RawOrdinance, RoadMeasure
from brescia_waze.parser.ordinance_analyzer import analyze_ordinance, analyze_ordinance_heuristic
from brescia_waze.parser.prefilter import is_traffic_candidate


class TestPrefilterAndAnalyzer(unittest.TestCase):
    def test_prefilter_classification(self) -> None:
        self.assertTrue(
            is_traffic_candidate(
                "ORDINANZA TEMPORANEA DI VIABILITA' - CHIUSURA VIA SOLFERINO",
                "ORDINANZE",
            )
        )
        self.assertTrue(
            is_traffic_candidate(
                "Ordinanza emanata dal dirigente del Settore Mobilità",
                "ORDINANZE",
            )
        )
        self.assertFalse(
            is_traffic_candidate(
                "APPROVAZIONE CONTRIBUTO CULTURALE STAGIONE TEATRALE",
                "DELIBERAZIONI",
            )
        )
        self.assertFalse(
            is_traffic_candidate(
                "ORDINANZA SINDACALE DI TRATTAMENTO SANITARIO OBBLIGATORIO (TSO)",
                "ORDINANZE",
            )
        )

    def test_heuristic_full_closure_with_range_and_hours(self) -> None:
        ord_obj = RawOrdinance(
            source_id="6262162",
            act_number="4188",
            act_year=2026,
            title="ORDINANZA DI VIABILITA' VIA SOLFERINO",
            raw_text=(
                "IL DIRIGENTE DEL SETTORE MOBILITA'\n"
                "ORDINA\n"
                "l'istituzione del divieto di transito in Via Solferino nel tratto compreso "
                "tra Via Romanino e Via XX Settembre dal giorno 18/12/2026 al giorno 22/12/2026 "
                "dalle ore 08:30 alle ore 17:30 per lavori stradali di allaccio idrico."
            ),
        )
        res = analyze_ordinance_heuristic(ord_obj)
        self.assertTrue(res.relevant)
        self.assertEqual(len(res.measures), 1)
        m = res.measures[0]
        self.assertEqual(m.measure_type, "ROAD_CLOSED")
        self.assertEqual(m.subtype, "ROAD_CLOSED_CONSTRUCTION")
        self.assertEqual(m.street_name, "Via Solferino")
        self.assertIn("Via Romanino", m.from_landmark or "")
        self.assertIn("Via XX Settembre", m.to_landmark or "")
        self.assertEqual(m.start_datetime, "2026-12-18T08:30:00+01:00")
        self.assertEqual(m.end_datetime, "2026-12-22T17:30:00+01:00")
        self.assertLessEqual(len(m.short_description), 40)
        self.assertEqual(len(m.schedules), 1)

    def test_heuristic_alternating_oneway_maps_to_hazard(self) -> None:
        ord_obj = RawOrdinance(
            source_id="6262164",
            act_number="4195",
            act_year=2026,
            title="ORDINANZA CANTIERE VIA XX SETTEMBRE",
            raw_text=(
                "ORDINA l'istituzione del senso unico alternato in Via XX Settembre "
                "dal civico 12 al civico 48 il giorno 20/12/2026 dalle ore 09:00 alle ore 16:00."
            ),
        )
        res = analyze_ordinance_heuristic(ord_obj)
        self.assertTrue(res.relevant)
        self.assertEqual(res.measures[0].measure_type, "HAZARD")
        self.assertEqual(res.measures[0].subtype, "HAZARD_ON_ROAD_LANE_CLOSED")
        self.assertEqual(res.measures[0].from_landmark, "civico 12")
        self.assertEqual(res.measures[0].to_landmark, "civico 48")

    def test_heuristic_parking_only_excluded(self) -> None:
        ord_obj = RawOrdinance(
            source_id="6262199",
            act_number="4200",
            act_year=2026,
            title="ORDINANZA DIVIETO DI SOSTA VIA TRIESTE",
            raw_text=(
                "ORDINA il divieto di sosta con rimozione forzata in Via Trieste "
                "dal civico 5 al civico 9 il giorno 21/12/2026."
            ),
        )
        res = analyze_ordinance_heuristic(ord_obj)
        self.assertFalse(res.relevant)

    def test_gemini_structured_output_mock(self) -> None:
        expected = OrdinanceAnalysis(
            relevant=True,
            reason="Chiusura multi-via suddivisa",
            measures=[
                RoadMeasure(
                    street_name="Via Solferino",
                    from_landmark="Via Romanino",
                    to_landmark="Via XX Settembre",
                    measure_type="ROAD_CLOSED",
                    subtype="ROAD_CLOSED_CONSTRUCTION",
                    direction_hint="BOTH_DIRECTIONS",
                    start_datetime="2026-12-18T08:00:00+01:00",
                    end_datetime="2026-12-20T18:00:00+01:00",
                    short_description="Lavori - Ord. 4188/2026",
                    confidence=0.95,
                ),
                RoadMeasure(
                    street_name="Via Romanino",
                    from_landmark="Via Solferino",
                    to_landmark="Via Moretto",
                    measure_type="HAZARD",
                    subtype="HAZARD_ON_ROAD_LANE_CLOSED",
                    direction_hint="ONE_DIRECTION",
                    start_datetime="2026-12-18T08:00:00+01:00",
                    end_datetime="2026-12-20T18:00:00+01:00",
                    short_description="Cantiere - Ord. 4188/2026",
                    confidence=0.92,
                ),
            ],
        )
        mock_response = MagicMock()
        mock_response.parsed = expected
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response

        ord_obj = RawOrdinance(
            source_id="6262162",
            act_number="4188",
            act_year=2026,
            title="Chiusura Via Solferino e restringimento Via Romanino",
            raw_text="Testo ordinanza multi-strada...",
        )

        with patch("brescia_waze.parser.ordinance_analyzer.genai") as mock_genai, patch(
            "brescia_waze.parser.ordinance_analyzer.types"
        ) as mock_types:
            mock_genai.Client.return_value = mock_client
            mock_types.GenerateContentConfig.return_value = MagicMock()
            out = analyze_ordinance(ord_obj, api_key="fake-test-key")

        self.assertTrue(out.relevant)
        self.assertEqual(len(out.measures), 2)
        self.assertEqual(out.measures[0].street_name, "Via Solferino")
        self.assertEqual(out.measures[1].street_name, "Via Romanino")

    def test_gemini_json_schema_has_no_unsupported_keywords(self) -> None:
        from brescia_waze.parser.ordinance_analyzer import _build_gemini_json_schema

        schema = _build_gemini_json_schema()

        def _walk(node: object) -> None:
            if isinstance(node, dict):
                for bad in ("default", "$defs", "$ref", "title", "additionalProperties"):
                    self.assertNotIn(bad, node, f"Unexpected key {bad!r} in schema")
                for v in node.values():
                    _walk(v)
            elif isinstance(node, list):
                for item in node:
                    _walk(item)

        _walk(schema)

    def test_gemini_fallback_from_schema_error_and_telemetry(self) -> None:
        payload = {
            "relevant": True,
            "reason": "Chiusura via Panoramica",
            "measures": [
                {
                    "street_name": "Via Panoramica",
                    "from_landmark": None,
                    "to_landmark": None,
                    "measure_type": "ROAD_CLOSED",
                    "subtype": "ROAD_CLOSED_CONSTRUCTION",
                    "direction_hint": "BOTH_DIRECTIONS",
                    "direction_description": None,
                    "start_datetime": "2026-12-21T08:00:00+01:00",
                    "end_datetime": "2026-12-21T18:00:00+01:00",
                    "schedules": [],
                    "short_description": "Lavori - Ord. 9383/2026",
                    "confidence": 0.9,
                    "action_type": "NEW",
                    "referenced_act_number": None,
                    "notes": "",
                }
            ],
        }
        mock_ok = MagicMock()
        mock_ok.parsed = None
        mock_ok.text = f"```json\n{json.dumps(payload)}\n```"

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            ValueError("400 INVALID_ARGUMENT: unknown field response_json_schema"),
            mock_ok,
        ]
        ord_obj = RawOrdinance(
            source_id="2866069",
            act_number="9383",
            act_year=2026,
            title="Via Panoramica",
            raw_text="Divieto di transito in Via Panoramica il 21 dicembre 2026.",
        )
        telemetry: dict = {"calls_succeeded": 0, "calls_failed": 0}
        with patch("brescia_waze.parser.ordinance_analyzer.genai") as mock_genai, patch(
            "brescia_waze.parser.ordinance_analyzer.types"
        ) as mock_types:
            mock_genai.Client.return_value = mock_client
            mock_types.GenerateContentConfig.side_effect = lambda **kw: kw
            out = analyze_ordinance(ord_obj, api_key="AIzaDummyKey", telemetry=telemetry)

        self.assertTrue(out.relevant)
        self.assertEqual(out.measures[0].street_name, "Via Panoramica")
        self.assertEqual(telemetry["calls_succeeded"], 1)
        self.assertEqual(telemetry["model_used"], "gemini-3.5-flash-lite")
        first_call_kwargs = mock_client.models.generate_content.call_args_list[0].kwargs
        self.assertEqual(first_call_kwargs["model"], "gemini-3.5-flash-lite")
        self.assertNotIn("temperature", first_call_kwargs["config"])

    def test_heuristic_parses_italian_month_names(self) -> None:
        ord_obj = RawOrdinance(
            source_id="2861825",
            act_number="9290",
            act_year=2026,
            title="ORDINANZA VIA DELLA MUSIA",
            raw_text=(
                "ORDINA il divieto di transito in Via della Musia dal 15 al 18 dicembre 2026 "
                "dalle ore 8,00 alle ore 17,30."
            ),
        )
        res = analyze_ordinance_heuristic(ord_obj)
        self.assertTrue(res.relevant)
        self.assertEqual(res.measures[0].start_datetime, "2026-12-15T08:00:00+01:00")
        self.assertEqual(res.measures[0].end_datetime, "2026-12-18T17:30:00+01:00")
        self.assertEqual(len(res.measures[0].schedules), 1)


    def test_marconi_ordinance_allowed_while_marconi_12_office_rejected(self) -> None:
        from brescia_waze.parser.ordinance_analyzer import _is_valid_street_or_landmark

        self.assertTrue(_is_valid_street_or_landmark("Via Marconi"))
        self.assertTrue(_is_valid_street_or_landmark("Via Guglielmo Marconi"))
        self.assertFalse(_is_valid_street_or_landmark("Via Marconi 12"))
        self.assertFalse(_is_valid_street_or_landmark("Via Marconi, 12"))
        self.assertFalse(_is_valid_street_or_landmark("Via Donegani"))
        self.assertFalse(_is_valid_street_or_landmark("Piazza Loggia"))


if __name__ == "__main__":
    unittest.main()
