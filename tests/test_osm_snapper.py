import unittest

from brescia_waze.geo.osm_snapper import (
    BresciaOsmIndex,
    OsmWay,
    normalize_street_name,
    polyline_length_meters,
    split_polyline_max_length,
)
from brescia_waze.models import RoadMeasure


def build_sample_brescia_index() -> BresciaOsmIndex:
    ways = [
        # Via Solferino (two-way, ~350m with intermediate vertices)
        OsmWay(
            way_id=1001,
            name="Via Solferino",
            highway="residential",
            node_ids=[1, 2, 3, 4],
            coords=[
                (45.534120, 10.215430),
                (45.534510, 10.216120),
                (45.534890, 10.216840),
                (45.535200, 10.217400),
            ],
            oneway=None,
        ),
        # Cross street Via Romanino sharing node 1
        OsmWay(
            way_id=1002,
            name="Via Romanino",
            highway="residential",
            node_ids=[10, 1, 11],
            coords=[
                (45.533600, 10.215800),
                (45.534120, 10.215430),
                (45.534650, 10.215050),
            ],
        ),
        # Cross street Via XX Settembre sharing node 4
        OsmWay(
            way_id=1003,
            name="Via XX Settembre",
            highway="secondary",
            node_ids=[20, 4, 21],
            coords=[
                (45.535000, 10.216900),
                (45.535200, 10.217400),
                (45.535450, 10.218100),
            ],
            oneway="yes",
        ),
        # Cross street Via Cavour sharing node 21 with Via XX Settembre
        OsmWay(
            way_id=1007,
            name="Via Cavour",
            highway="residential",
            node_ids=[60, 21, 61],
            coords=[
                (45.535100, 10.218200),
                (45.535450, 10.218100),
                (45.535800, 10.217950),
            ],
        ),
        # Pedestrian street (must be excluded from drivable index!)
        OsmWay(
            way_id=1004,
            name="Corso Zanardelli",
            highway="pedestrian",
            node_ids=[30, 31],
            coords=[
                (45.538000, 10.220000),
                (45.538500, 10.221500),
            ],
        ),
        # Roundabout (must be excluded!)
        OsmWay(
            way_id=1005,
            name="Piazzale Arnaldo",
            highway="secondary",
            junction="roundabout",
            node_ids=[40, 41, 42, 40],
            coords=[
                (45.5360, 10.2280),
                (45.5362, 10.2283),
                (45.5359, 10.2285),
                (45.5360, 10.2280),
            ],
        ),
        # One-way reversed (-1) street
        OsmWay(
            way_id=1006,
            name="Via Moretto",
            highway="residential",
            node_ids=[50, 51, 52],
            coords=[
                (45.533000, 10.218000),
                (45.533500, 10.218500),
                (45.534000, 10.219000),
            ],
            oneway="-1",
        ),
    ]
    return BresciaOsmIndex.from_ways(ways, allow_network_geocode=False)


class TestOsmSnapper(unittest.TestCase):
    def test_normalize_street_name_abbreviations(self) -> None:
        self.assertEqual(normalize_street_name("V.le Venezia"), "viale venezia")
        self.assertEqual(normalize_street_name("P.zza della Loggia"), "piazza della loggia")
        self.assertEqual(normalize_street_name("C.so Cavour"), "corso cavour")

    def test_intersection_to_intersection_preserves_intermediate_vertices(self) -> None:
        idx = build_sample_brescia_index()
        measure = RoadMeasure(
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
        )
        segments, conf, _ = idx.resolve_measure(measure)
        self.assertEqual(len(segments), 1)
        self.assertGreaterEqual(conf, 0.90)
        self.assertEqual(len(segments[0].coords), 4)
        self.assertGreater(segments[0].length_meters, 150.0)
        self.assertEqual(segments[0].direction, "BOTH_DIRECTIONS")

    def test_pedestrian_and_roundabout_excluded(self) -> None:
        idx = build_sample_brescia_index()
        ped_measure = RoadMeasure(
            street_name="Corso Zanardelli",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_EVENT",
            start_datetime="2026-12-18T08:00:00+01:00",
            short_description="Evento - Ord. 1/2026",
            confidence=0.90,
        )
        segs, conf, reason = idx.resolve_measure(ped_measure)
        self.assertEqual(segs, [])
        self.assertEqual(conf, 0.0)
        self.assertIn("non trovata", reason)

        rb_measure = RoadMeasure(
            street_name="Piazzale Arnaldo",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_EVENT",
            start_datetime="2026-12-18T08:00:00+01:00",
            short_description="Evento - Ord. 2/2026",
            confidence=0.90,
        )
        segs2, _, _ = idx.resolve_measure(rb_measure)
        self.assertEqual(segs2, [])

    def test_oneway_minus_one_reverses_coordinates_and_sets_one_direction(self) -> None:
        idx = build_sample_brescia_index()
        m = RoadMeasure(
            street_name="Via Moretto",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-18T08:00:00+01:00",
            short_description="Lavori - Ord. 3/2026",
            confidence=0.90,
        )
        segs, conf, _ = idx.resolve_measure(m)
        self.assertEqual(len(segs), 1)
        self.assertGreaterEqual(conf, 0.75)
        self.assertEqual(segs[0].direction, "ONE_DIRECTION")
        # Reversed from node 52 -> 50
        self.assertAlmostEqual(segs[0].coords[0][0], 45.534000, places=5)
        self.assertAlmostEqual(segs[0].coords[-1][0], 45.533000, places=5)

    def test_split_long_polyline_over_20km(self) -> None:
        # ~25 km straight line north-south
        long_coords = [(45.40 + i * 0.01, 10.20) for i in range(24)]
        total = polyline_length_meters(long_coords)
        self.assertGreater(total, 20000.0)
        chunks = split_polyline_max_length(long_coords, max_len=19000.0)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(polyline_length_meters(ch), 19050.0)

    def test_targeted_overpass_street_loading(self) -> None:
        from unittest.mock import patch
        from brescia_waze.geo.osm_snapper import _extract_core_street_term

        self.assertEqual(_extract_core_street_term("Via G. Matteotti"), "Matteotti")
        self.assertEqual(_extract_core_street_term("Viale Piave"), "Piave")
        self.assertIsNone(_extract_core_street_term("civico 14"))

        fake_overpass = {
            "elements": [
                {
                    "type": "way",
                    "id": 777,
                    "nodes": [101, 102],
                    "geometry": [
                        {"lat": 45.534, "lon": 10.215},
                        {"lat": 45.535, "lon": 10.216},
                    ],
                    "tags": {"name": "Via Giacomo Matteotti", "highway": "residential"},
                }
            ]
        }
        with patch(
            "brescia_waze.geo.osm_snapper._query_overpass_with_mirrors",
            return_value=fake_overpass,
        ):
            idx = BresciaOsmIndex.load_streets_from_overpass(["Via G. Matteotti", "civico 14"])
        canon, ways = idx.find_street_ways("Via G. Matteotti")
        self.assertEqual(canon, "Via Giacomo Matteotti")
        self.assertEqual(len(ways), 1)


if __name__ == "__main__":
    unittest.main()
