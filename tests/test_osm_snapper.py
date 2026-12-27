import unittest

from brescia_waze.geo.osm_snapper import (
    BresciaOsmIndex,
    OsmWay,
    haversine_meters,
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
        self.assertGreaterEqual(len(segments[0].coords), 4)
        self.assertGreater(segments[0].coords[0][0], 45.534120)
        self.assertLess(segments[0].coords[-1][0], 45.535200)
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
        # Reversed from node 52 -> 50 and inset from exact endpoints
        self.assertGreater(segs[0].coords[0][0], segs[0].coords[-1][0])
        self.assertLess(segs[0].coords[0][0], 45.534000)
        self.assertGreater(segs[0].coords[-1][0], 45.533000)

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
        with (
            patch(
                "brescia_waze.geo.osm_snapper.BresciaBoundary.load_or_fetch",
                return_value=None,
            ),
            patch(
                "brescia_waze.geo.osm_snapper._query_overpass_with_mirrors",
                return_value=fake_overpass,
            ),
        ):
            idx = BresciaOsmIndex.load_streets_from_overpass(["Via G. Matteotti", "civico 14"])
        canon, ways = idx.find_street_ways("Via G. Matteotti")
        self.assertEqual(canon, "Via Giacomo Matteotti")
        self.assertEqual(len(ways), 1)

    def test_overpass_keyword_safe_for_real_brescia_streets(self) -> None:
        from brescia_waze.geo.osm_snapper import _extract_overpass_keyword

        real_streets = [
            "Via Panoramica",
            "Via Divisione Acqui",
            "Via Quinta Vill. Badia",
            "Via del Castello",
            "Via G. Rovetta",
            "Via Nullo",
            "Via G. Zola",
            "Via degli Stampatori",
            "Via della Musia",
            "Via Nikolajewka",
            "Via Codignole",
        ]
        for st in real_streets:
            kw = _extract_overpass_keyword(st)
            self.assertIsNotNone(kw, f"Expected keyword for {st}")
            assert kw is not None
            self.assertNotIn("\\", kw)
            self.assertNotIn(" ", kw)
        self.assertEqual(_extract_overpass_keyword("Via Quinta Vill. Badia"), "Quinta")
        self.assertEqual(_extract_overpass_keyword("Via Divisione Acqui"), "Divisione")

    def test_fuzzy_brescia_abbreviations_district_and_typo(self) -> None:
        ways = [
            OsmWay(
                way_id=2001,
                name="Via Quinta Villaggio Badia",
                highway="residential",
                node_ids=[1, 2],
                coords=[(45.5496, 10.1572), (45.5507, 10.1656)],
            ),
            OsmWay(
                way_id=2002,
                name="Via Francesco Nullo",
                highway="residential",
                node_ids=[3, 4],
                coords=[(45.5520, 10.2200), (45.5530, 10.2210)],
            ),
            OsmWay(
                way_id=2003,
                name="Via Gerolamo Rovetta",
                highway="residential",
                node_ids=[5, 6],
                coords=[(45.5410, 10.2220), (45.5418, 10.2230)],
            ),
            OsmWay(
                way_id=2004,
                name="Via Giuseppe Zola",
                highway="residential",
                node_ids=[7, 8],
                coords=[(45.5420, 10.2240), (45.5428, 10.2250)],
            ),
            OsmWay(
                way_id=2005,
                name="Via Brigida Avogadro",
                highway="residential",
                node_ids=[9, 10],
                coords=[(45.5430, 10.2260), (45.5438, 10.2270)],
            ),
        ]
        idx = BresciaOsmIndex.from_ways(ways, allow_network_geocode=False)
        self.assertEqual(idx.find_street_ways("Via Quinta Vill. Badia")[0], "Via Quinta Villaggio Badia")
        self.assertEqual(idx.find_street_ways("Via Nullo")[0], "Via Francesco Nullo")
        self.assertEqual(idx.find_street_ways("Via G. Rovetta")[0], "Via Gerolamo Rovetta")
        self.assertEqual(idx.find_street_ways("Via G. Zola")[0], "Via Giuseppe Zola")
        self.assertEqual(idx.find_street_ways("Via Brigida Avogardo")[0], "Via Brigida Avogadro")

    def test_nominatim_geojson_fallback_resolves_when_overpass_empty(self) -> None:
        from unittest.mock import patch

        fake_nominatim = [
            {
                "osm_type": "way",
                "osm_id": 91001,
                "category": "highway",
                "type": "residential",
                "name": "Via Panoramica",
                "address": {"city": "Brescia", "county": "Brescia"},
                "extratags": {"oneway": "yes"},
                "geojson": {
                    "type": "LineString",
                    "coordinates": [[10.221000, 45.545000], [10.222000, 45.546000]],
                },
            },
            {
                "osm_type": "way",
                "osm_id": 91002,
                "category": "highway",
                "type": "residential",
                "name": "Via Panoramica",
                "address": {"city": "Brescia", "county": "Brescia"},
                "extratags": {"oneway": "yes"},
                "geojson": {
                    "type": "MultiLineString",
                    "coordinates": [
                        [[10.222000, 45.546000], [10.223000, 45.547000]],
                    ],
                },
            },
            {
                "osm_type": "way",
                "osm_id": 91003,
                "category": "highway",
                "type": "pedestrian",
                "name": "Via Panoramica",
                "address": {"city": "Brescia", "county": "Brescia"},
                "extratags": {},
                "geojson": {
                    "type": "LineString",
                    "coordinates": [[10.224000, 45.548000], [10.225000, 45.549000]],
                },
            },
        ]
        idx = BresciaOsmIndex(allow_network_geocode=True)
        measure = RoadMeasure(
            street_name="Via Panoramica",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-21T08:00:00+01:00",
            end_datetime="2026-12-21T18:00:00+01:00",
            short_description="Lavori - Ord. 9383/2026",
            confidence=0.90,
        )
        with patch.object(idx, "_nominatim_get_json", return_value=fake_nominatim):
            segs, conf, _ = idx.resolve_measure(measure)

        self.assertEqual(len(segs), 1)
        self.assertGreaterEqual(conf, 0.75)
        self.assertEqual(segs[0].direction, "ONE_DIRECTION")
        # Pedestrian excluded, adjacent ways stitched, endpoints inset, and hops densified
        self.assertGreaterEqual(len(segs[0].coords), 3)
        self.assertGreater(segs[0].coords[0][0], 45.545000)
        self.assertLess(segs[0].coords[0][0], segs[0].coords[-1][0])
        self.assertLess(segs[0].coords[-1][0], 45.547000)
        max_hop = max(
            haversine_meters(segs[0].coords[i][0], segs[0].coords[i][1], segs[0].coords[i + 1][0], segs[0].coords[i + 1][1])
            for i in range(len(segs[0].coords) - 1)
        )
        self.assertLessEqual(max_hop, 45.5)
        self.assertGreater(idx.nominatim_ways_loaded, 0)

    def test_osm_cache_roundtrip_avoids_overpass(self) -> None:
        from pathlib import Path
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "osm_cache.json"
            idx1 = build_sample_brescia_index()
            idx1.save_cache(cache_file)

            with (
                patch(
                    "brescia_waze.geo.osm_snapper.BresciaBoundary.load_or_fetch",
                    return_value=None,
                ),
                patch(
                    "brescia_waze.geo.osm_snapper._query_overpass_with_mirrors"
                ) as mock_overpass,
            ):
                idx2 = BresciaOsmIndex.load_streets_from_overpass(
                    ["Via Solferino"], cache_path=cache_file
                )
            mock_overpass.assert_not_called()
            canon, ways = idx2.find_street_ways("Via Solferino")
            self.assertEqual(canon, "Via Solferino")
            self.assertEqual(len(ways), 1)
            self.assertGreater(idx2.cache_hits, 0)

    def test_brescia_boundary_excludes_flero_via_mazzini(self) -> None:
        from brescia_waze.geo.osm_snapper import BresciaBoundary

        boundary = BresciaBoundary.from_geojson(
            {
                "type": "Polygon",
                "coordinates": [
                    [
                        [10.140, 45.505],
                        [10.290, 45.505],
                        [10.290, 45.595],
                        [10.140, 45.595],
                        [10.140, 45.505],
                    ]
                ],
            }
        )
        self.assertTrue(boundary._passes_sanity_check())
        flero_way = OsmWay(
            way_id=5001,
            name="Via Giuseppe Mazzini",
            highway="residential",
            node_ids=[10, 11],
            coords=[(45.48304, 10.17698), (45.48390, 10.17750)],
        )
        brescia_way = OsmWay(
            way_id=5002,
            name="Via Giuseppe Mazzini",
            highway="residential",
            node_ids=[20, 21],
            coords=[(45.53643, 10.22201), (45.53879, 10.22263)],
        )
        idx = BresciaOsmIndex.from_ways(
            [flero_way, brescia_way], allow_network_geocode=False, boundary=boundary
        )
        canon, matched = idx.find_street_ways("Via Giuseppe Mazzini")
        self.assertEqual(canon, "Via Giuseppe Mazzini")
        self.assertEqual([w.way_id for w in matched], [5002])

        measure = RoadMeasure(
            street_name="Via Mazzini",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-21T08:00:00+01:00",
            end_datetime="2026-12-21T18:00:00+01:00",
            short_description="Chiusura - Ord. 9350/2026",
            confidence=0.90,
        )
        segs, _, reason = idx.resolve_measure(measure)
        self.assertIn("intera via", reason)
        self.assertEqual(len(segs), 1)
        self.assertGreater(segs[0].coords[0][0], 45.53)

    def test_nominatim_municipality_filter_rejects_flero(self) -> None:
        from unittest.mock import patch
        from brescia_waze.geo.osm_snapper import _is_in_comune_di_brescia

        self.assertFalse(_is_in_comune_di_brescia({"village": "Flero", "county": "Brescia"}))
        self.assertFalse(_is_in_comune_di_brescia({"town": "Rezzato", "county": "Brescia"}))
        self.assertTrue(_is_in_comune_di_brescia({"city": "Brescia", "county": "Brescia"}))

        fake_nominatim = [
            {
                "osm_type": "way",
                "osm_id": 92001,
                "category": "highway",
                "type": "residential",
                "name": "Via Giuseppe Mazzini",
                "address": {"village": "Flero", "county": "Brescia"},
                "extratags": {},
                "geojson": {
                    "type": "LineString",
                    "coordinates": [[10.17698, 45.48304], [10.17750, 45.48390]],
                },
            },
            {
                "osm_type": "way",
                "osm_id": 92002,
                "category": "highway",
                "type": "residential",
                "name": "Via Giuseppe Mazzini",
                "address": {"city": "Brescia", "county": "Brescia"},
                "extratags": {},
                "geojson": {
                    "type": "LineString",
                    "coordinates": [[10.22201, 45.53643], [10.22263, 45.53879]],
                },
            },
        ]
        idx = BresciaOsmIndex(allow_network_geocode=True)
        measure = RoadMeasure(
            street_name="Via Giuseppe Mazzini",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-21T08:00:00+01:00",
            end_datetime="2026-12-21T18:00:00+01:00",
            short_description="Chiusura - Ord. 9350/2026",
            confidence=0.90,
        )
        with patch.object(idx, "_nominatim_get_json", return_value=fake_nominatim):
            segs, _, reason = idx.resolve_measure(measure)
        self.assertIn("intera via", reason)
        self.assertEqual(len(segs), 1)
        self.assertGreater(segs[0].coords[0][0], 45.53)

    def test_villaggio_disambiguation_via_quinta(self) -> None:
        badia_way = OsmWay(
            way_id=6001,
            name="Via Quinta Villaggio Badia",
            highway="residential",
            node_ids=[1, 2],
            coords=[(45.5496, 10.1572), (45.5507, 10.1656)],
        )
        famiglia_way = OsmWay(
            way_id=6002,
            name="Via Quinta Villaggio la Famiglia",
            highway="residential",
            node_ids=[3, 4],
            coords=[(45.54334, 10.17365), (45.54400, 10.17450)],
        )
        idx_both = BresciaOsmIndex.from_ways(
            [badia_way, famiglia_way], allow_network_geocode=False
        )
        canon_badia, ways_badia, _ = idx_both.find_street_ways_checked("Via Quinta Vill. Badia")
        self.assertEqual(canon_badia, "Via Quinta Villaggio Badia")
        self.assertEqual([w.way_id for w in ways_badia], [6001])

        canon_bare, ways_bare, _ = idx_both.find_street_ways_checked("Via Quinta")
        self.assertIsNone(canon_bare)
        self.assertEqual(ways_bare, [])

        idx_wrong_only = BresciaOsmIndex.from_ways(
            [famiglia_way], allow_network_geocode=False
        )
        canon_wrong, _, _ = idx_wrong_only.find_street_ways_checked("Via Quinta Vill. Badia")
        self.assertIsNone(canon_wrong)

    def test_rejects_unrelated_street_via_della_chiesa_vs_musia(self) -> None:
        musia_way = OsmWay(
            way_id=7001,
            name="Via della Musia",
            highway="residential",
            node_ids=[1, 2],
            coords=[(45.5150, 10.2200), (45.5160, 10.2210)],
        )
        idx = BresciaOsmIndex.from_ways([musia_way], allow_network_geocode=False)
        self.assertEqual(idx.find_street_ways("Via della Chiesa"), (None, []))
        self.assertIsNone(idx.find_street_ways_checked("Via della Chiesa")[0])

    def test_civic_regex_recognizes_civ_abbreviation(self) -> None:
        from brescia_waze.geo.osm_snapper import _CIVIC_RE

        m1 = _CIVIC_RE.search("altezza civ. 28a")
        self.assertIsNotNone(m1)
        assert m1 is not None
        self.assertEqual(m1.group(1).lower(), "28a")

        m2 = _CIVIC_RE.search("civ. 102")
        self.assertIsNotNone(m2)
        assert m2 is not None
        self.assertEqual(m2.group(1), "102")

    def test_brescia_boundary_excludes_border_crossing_stub(self) -> None:
        from brescia_waze.geo.osm_snapper import BresciaBoundary

        boundary = BresciaBoundary.from_geojson(
            {
                "type": "Polygon",
                "coordinates": [
                    [
                        [10.140, 45.505],
                        [10.290, 45.505],
                        [10.290, 45.595],
                        [10.140, 45.595],
                        [10.140, 45.505],
                    ]
                ],
            }
        )
        # Stub crossing the eastern border (two vertices inside <= 10.290, one outside > 10.290)
        border_stub = OsmWay(
            way_id=5009,
            name="Via Giuseppe Mazzini",
            highway="secondary",
            node_ids=[30, 31, 32],
            coords=[
                (45.515437, 10.28950),
                (45.515456, 10.28990),
                (45.515462, 10.297258),
            ],
        )
        self.assertFalse(boundary.contains_way(border_stub.coords))

        brescia_centro_way = OsmWay(
            way_id=5010,
            name="Via Giuseppe Mazzini",
            highway="unclassified",
            node_ids=[40, 41],
            coords=[(45.536435, 10.222008), (45.538790, 10.222626)],
        )
        idx = BresciaOsmIndex.from_ways(
            [border_stub, brescia_centro_way], allow_network_geocode=False, boundary=boundary
        )
        _, matched = idx.find_street_ways("Via Giuseppe Mazzini")
        self.assertEqual([w.way_id for w in matched], [5010])

        measure = RoadMeasure(
            street_name="Via Mazzini",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_EVENT",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-20T14:00:00+01:00",
            end_datetime="2026-12-20T19:00:00+01:00",
            short_description="Chiusura evento - Ord. 9327/2026",
            confidence=0.90,
        )
        segs, _, reason = idx.resolve_measure(measure)
        self.assertIn("intera via", reason)
        self.assertEqual(len(segs), 1)
        self.assertGreater(segs[0].coords[0][0], 45.53)
        self.assertLess(segs[0].coords[0][1], 10.23)

    def test_endpoint_inset_and_densification_on_long_tunnel_hop(self) -> None:
        tunnel = OsmWay(
            way_id=8001,
            name="Galleria Tito Speri",
            highway="unclassified",
            node_ids=[1, 2, 3],
            coords=[
                (45.540316, 10.223094),
                (45.544095, 10.224268),  # ~430 m hop
                (45.545058, 10.224567),  # ~109 m hop
            ],
        )
        idx = BresciaOsmIndex.from_ways([tunnel], allow_network_geocode=False)
        measure = RoadMeasure(
            street_name="Galleria Tito Speri",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_EVENT",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-20T14:30:00+01:00",
            end_datetime="2026-12-20T15:30:00+01:00",
            short_description="Chiusura - Ord. 9327/2026",
            confidence=0.90,
        )
        segs, _, _ = idx.resolve_measure(measure)
        self.assertEqual(len(segs), 1)
        coords = segs[0].coords
        self.assertGreaterEqual(len(coords), 12)
        self.assertGreater(haversine_meters(coords[0][0], coords[0][1], 45.540316, 10.223094), 10.0)
        self.assertGreater(haversine_meters(coords[-1][0], coords[-1][1], 45.545058, 10.224567), 10.0)
        max_hop = max(
            haversine_meters(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
            for i in range(len(coords) - 1)
        )
        self.assertLessEqual(max_hop, 45.5)

    def test_mixed_oneway_chain_splits_into_homogeneous_segments_and_bridges_short_stub(self) -> None:
        # Two-way (~160m) -> oneway (~120m) -> 5m two-way intersection stub -> oneway (~120m)
        ways = [
            OsmWay(
                way_id=8101,
                name="Via Pusterla",
                highway="secondary",
                node_ids=[1, 2],
                coords=[(45.543365, 10.230975), (45.544000, 10.229100)],
                oneway="no",
            ),
            OsmWay(
                way_id=8102,
                name="Via Pusterla",
                highway="secondary",
                node_ids=[2, 3],
                coords=[(45.544000, 10.229100), (45.544700, 10.227700)],
                oneway="yes",
            ),
            OsmWay(
                way_id=8103,
                name="Via Pusterla",
                highway="secondary",
                node_ids=[3, 4],
                coords=[(45.544700, 10.227700), (45.544720, 10.227642)],  # ~5m stub
                oneway="no",
            ),
            OsmWay(
                way_id=8104,
                name="Via Pusterla",
                highway="secondary",
                node_ids=[4, 5],
                coords=[(45.544720, 10.227642), (45.545353, 10.226000)],
                oneway="yes",
            ),
        ]
        idx = BresciaOsmIndex.from_ways(ways, allow_network_geocode=False)
        measure = RoadMeasure(
            street_name="Via Pusterla",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_EVENT",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-20T14:30:00+01:00",
            end_datetime="2026-12-20T15:30:00+01:00",
            short_description="Chiusura - Ord. 9327/2026",
            confidence=0.90,
        )
        segs, _, _ = idx.resolve_measure(measure)
        self.assertEqual(len(segs), 2)
        self.assertEqual([s.direction for s in segs], ["BOTH_DIRECTIONS", "ONE_DIRECTION"])
        for seg in segs:
            max_hop = max(
                haversine_meters(seg.coords[i][0], seg.coords[i][1], seg.coords[i + 1][0], seg.coords[i + 1][1])
                for i in range(len(seg.coords) - 1)
            )
            self.assertLessEqual(max_hop, 45.5)

    def test_closed_loop_square_splits_into_open_one_direction_halves(self) -> None:
        # ~408 m closed oneway loop + 11 m two-way tail
        ways = [
            OsmWay(
                way_id=8201,
                name="Piazza Tebaldo Brusato",
                highway="residential",
                node_ids=[1, 2, 3, 4, 5],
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
                way_id=8202,
                name="Piazza Tebaldo Brusato",
                highway="residential",
                node_ids=[5, 6],
                coords=[(45.536899, 10.229444), (45.536856, 10.229571)],  # ~11m tail
                oneway="no",
            ),
        ]
        idx = BresciaOsmIndex.from_ways(ways, allow_network_geocode=False)
        measure = RoadMeasure(
            street_name="Piazza Tebaldo Brusato",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_EVENT",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-20T15:00:00+01:00",
            end_datetime="2026-12-20T19:00:00+01:00",
            short_description="Chiusura - Ord. 9260/2026",
            confidence=0.90,
        )
        segs, _, _ = idx.resolve_measure(measure)
        self.assertEqual(len(segs), 2)
        for seg in segs:
            self.assertEqual(seg.direction, "ONE_DIRECTION")
            self.assertGreater(seg.length_meters, 150.0)
            max_hop = max(
                haversine_meters(seg.coords[i][0], seg.coords[i][1], seg.coords[i + 1][0], seg.coords[i + 1][1])
                for i in range(len(seg.coords) - 1)
            )
            self.assertLessEqual(max_hop, 45.5)
            self.assertGreater(
                haversine_meters(seg.coords[0][0], seg.coords[0][1], seg.coords[-1][0], seg.coords[-1][1]),
                80.0,
            )

    def test_opposing_oneway_junction_splits_and_reverses_diverging_leg(self) -> None:
        # Shared node 595839072 diverges south (way 586583416) and north+west (way 127934502 + 1543174694)
        ways = [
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
                coords=[
                    (45.537765, 10.229654),
                    (45.538502, 10.229717),
                ],
                oneway="yes",
            ),
            OsmWay(
                way_id=1543174694,
                name="Piazza Tebaldo Brusato",
                highway="residential",
                node_ids=[595838816, 595838818, 595838815],
                coords=[
                    (45.538502, 10.229717),
                    (45.538515, 10.229432),
                    (45.538531, 10.229147),
                ],
                oneway="yes",
            ),
        ]
        idx = BresciaOsmIndex.from_ways(ways, allow_network_geocode=False)
        old_p1 = [
            (45.537198, 10.229609),
            (45.537475, 10.229631),
            (45.537752, 10.229653),
            (45.537765, 10.229654),
            (45.538134, 10.229686),
            (45.538502, 10.229717),
            (45.538528, 10.229350),
        ]
        segs = idx.refine_event_polyline("Piazza Tebaldo Brusato", old_p1, "ONE_DIRECTION")
        self.assertEqual(len(segs), 2)
        for seg in segs:
            self.assertEqual(seg.direction, "ONE_DIRECTION")
            self.assertGreaterEqual(seg.length_meters, 30.0)

        south_seg, north_seg = segs[0], segs[1]
        self.assertGreater(south_seg.coords[0][0], south_seg.coords[-1][0])
        self.assertLess(north_seg.coords[0][0], north_seg.coords[1][0])

    def test_refresh_street_from_osm_api_updates_reversed_way_in_place(self) -> None:
        old_way = OsmWay(
            way_id=586583416,
            name="Piazza Tebaldo Brusato",
            highway="residential",
            node_ids=[595839068, 595839072],
            coords=[(45.537063, 10.229598), (45.537765, 10.229654)],
            oneway="yes",
        )
        idx = BresciaOsmIndex.from_ways([old_way], allow_network_geocode=False)

        def fake_http(url: str, timeout: float) -> dict:
            if "ways.json" in url:
                return {
                    "elements": [
                        {
                            "type": "way",
                            "id": 586583416,
                            "nodes": [595839072, 3253432844, 595839068],
                            "tags": {
                                "name": "Piazza Tebaldo Brusato",
                                "highway": "residential",
                                "oneway": "yes",
                            },
                        }
                    ]
                }
            return {
                "elements": [
                    {"type": "node", "id": 595839072, "lat": 45.537765, "lon": 10.229654},
                    {"type": "node", "id": 3253432844, "lat": 45.537752, "lon": 10.229653},
                    {"type": "node", "id": 595839068, "lat": 45.537063, "lon": 10.229598},
                ]
            }

        refreshed = idx.refresh_street_from_osm_api(
            "Piazza Tebaldo Brusato", http_get_json=fake_http
        )
        self.assertEqual(refreshed, 1)
        _, ways = idx.find_street_ways("Piazza Tebaldo Brusato")
        self.assertEqual(len(ways), 1)
        self.assertEqual(ways[0].node_ids, [595839072, 3253432844, 595839068])
        self.assertGreater(ways[0].coords[0][0], ways[0].coords[-1][0])

    def test_private_access_tags_excluded_from_is_drivable(self) -> None:
        w_dieci = OsmWay(
            way_id=342487194,
            name="Via Dieci Giornate",
            highway="residential",
            node_ids=[1, 2],
            coords=[(45.53935, 10.220479), (45.538063, 10.220212)],
            oneway="yes",
            motorcar="private",
        )
        w_posta = OsmWay(
            way_id=168430460,
            name="Via della Posta",
            highway="residential",
            node_ids=[3, 4],
            coords=[(45.539409, 10.21978), (45.538857, 10.219692)],
            motor_vehicle="private",
        )
        w_ok = OsmWay(
            way_id=999,
            name="Via Solferino",
            highway="residential",
            node_ids=[5, 6],
            coords=[(45.534, 10.215), (45.535, 10.216)],
        )
        self.assertFalse(w_dieci.is_drivable)
        self.assertFalse(w_posta.is_drivable)
        self.assertTrue(w_ok.is_drivable)
        idx = BresciaOsmIndex.from_ways([w_dieci, w_posta, w_ok], allow_network_geocode=False)
        self.assertEqual(idx.find_street_ways("Via Dieci Giornate")[1], [])
        self.assertEqual(idx.find_street_ways("Via della Posta")[1], [])

    def test_controstrada_selects_lower_rank_or_reviews_when_indistinguishable(self) -> None:
        main_way = OsmWay(
            way_id=25910970,
            name="Via Divisione Acqui",
            highway="unclassified",
            node_ids=[1, 2],
            coords=[(45.536958, 10.195825), (45.537727, 10.192332)],
            oneway="no",
        )
        side_way = OsmWay(
            way_id=279238650,
            name="Via Divisione Acqui",
            highway="residential",
            node_ids=[3, 4],
            coords=[(45.537748, 10.192502), (45.537335, 10.19668)],
            oneway="no",
        )
        measure = RoadMeasure(
            street_name="Via Divisione Acqui",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            direction_hint="BOTH_DIRECTIONS",
            start_datetime="2026-12-21T08:00:00+01:00",
            end_datetime="2027-07-28T23:59:59+02:00",
            short_description="Chiusura controstrada - Ord. 9371/2026",
            confidence=0.90,
        )
        idx = BresciaOsmIndex.from_ways([main_way, side_way], allow_network_geocode=False)
        segs, conf, _ = idx.resolve_measure(measure)
        self.assertEqual(len(segs), 1)
        self.assertGreaterEqual(conf, 0.75)
        # Must stay close to side_way (lat ~45.53754) rather than main_way (lat ~45.53712 at east end)
        east_pt = max(segs[0].coords, key=lambda p: p[1])
        self.assertGreater(east_pt[0], 45.53725)

        # Same highway rank -> indistinguishable -> review
        same_rank = OsmWay(
            way_id=2,
            name="Via Divisione Acqui",
            highway="unclassified",
            node_ids=[3, 4],
            coords=[(45.537748, 10.192502), (45.537335, 10.19668)],
        )
        idx_same = BresciaOsmIndex.from_ways([main_way, same_rank], allow_network_geocode=False)
        segs_s, conf_s, note_s = idx_same.resolve_measure(measure)
        self.assertEqual(segs_s, [])
        self.assertLess(conf_s, 0.70)
        self.assertIn("Controstrada non distinguibile", note_s)

    def test_dual_carriageway_gramsci_northbound_and_both_directions(self) -> None:
        ways = [
            OsmWay(
                way_id=46628227,
                name="Via Antonio Gramsci",
                highway="unclassified",
                node_ids=[595821740, 644616131],
                coords=[(45.533552, 10.218084), (45.533672, 10.2181)],
                oneway="yes",
            ),
            OsmWay(
                way_id=119584587,
                name="Via Antonio Gramsci",
                highway="unclassified",
                node_ids=[644616131, 595821738],
                coords=[(45.533672, 10.2181), (45.534137, 10.218121)],
                oneway="yes",
            ),
            OsmWay(
                way_id=154054684,
                name="Via Antonio Gramsci",
                highway="unclassified",
                node_ids=[595821738, 349891113],
                coords=[(45.534137, 10.218121), (45.535612, 10.218642)],
                oneway="yes",
            ),
            OsmWay(
                way_id=46628228,
                name="Via Antonio Gramsci",
                highway="unclassified",
                node_ids=[349891113, 257464615],
                coords=[(45.535612, 10.218642), (45.534165, 10.217959)],
                oneway="yes",
            ),
            OsmWay(
                way_id=136164972,
                name="Via Antonio Gramsci",
                highway="unclassified",
                node_ids=[257464615, 724678809],
                coords=[(45.534165, 10.217959), (45.533903, 10.217893)],
                oneway="yes",
            ),
            OsmWay(
                way_id=150593167,
                name="Via Antonio Gramsci",
                highway="unclassified",
                node_ids=[724678809, 644616130],
                coords=[(45.533903, 10.217893), (45.533711, 10.217903)],
                oneway="yes",
            ),
            OsmWay(
                way_id=962668466,
                name="Via Antonio Gramsci",
                highway="unclassified",
                node_ids=[349273532, 349891113],
                coords=[(45.537112, 10.218877), (45.535612, 10.218642)],
            ),
            # 17m disjoint stub must be ignored
            OsmWay(
                way_id=266388105,
                name="Via Antonio Gramsci",
                highway="service",
                node_ids=[733086590, 729144557],
                coords=[(45.537947, 10.219004), (45.537792, 10.218974)],
                oneway="no",
            ),
        ]
        idx = BresciaOsmIndex.from_ways(ways, allow_network_geocode=False)

        m_north = RoadMeasure(
            street_name="Via Antonio Gramsci",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_EVENT",
            direction_hint="ONE_DIRECTION",
            direction_description="direzione nord",
            start_datetime="2026-12-31T14:00:00+01:00",
            end_datetime="2027-01-01T02:00:00+01:00",
            short_description="Capodanno - Ord. 9565/2026",
            confidence=0.88,
        )
        segs_n, conf_n, _ = idx.resolve_measure(m_north)
        self.assertEqual(len(segs_n), 2)
        self.assertGreaterEqual(conf_n, 0.75)
        for seg in segs_n:
            self.assertEqual(seg.direction, "ONE_DIRECTION")
            self.assertGreater(seg.coords[-1][0], seg.coords[0][0])  # strictly northbound

        m_both = m_north.model_copy(
            update={"direction_hint": "BOTH_DIRECTIONS", "direction_description": None}
        )
        segs_b, _, _ = idx.resolve_measure(m_both)
        self.assertEqual(len(segs_b), 3)
        self.assertEqual(sum(1 for s in segs_b if s.direction == "ONE_DIRECTION"), 2)
        self.assertEqual(sum(1 for s in segs_b if s.direction == "BOTH_DIRECTIONS"), 1)

    def test_disjoint_components_over_250m_and_distant_landmark_rejected(self) -> None:
        w1 = OsmWay(
            way_id=10,
            name="Via Spezzata",
            highway="residential",
            node_ids=[1, 2],
            coords=[(45.5400, 10.2200), (45.5410, 10.2200)],
        )
        w2 = OsmWay(
            way_id=11,
            name="Via Spezzata",
            highway="residential",
            node_ids=[3, 4],
            coords=[(45.5440, 10.2200), (45.5450, 10.2200)],
        )
        idx = BresciaOsmIndex.from_ways([w1, w2], allow_network_geocode=False)
        # Span is ~445m (> 250m, < 2500m) -> must go to review without landmarks
        m_no_lm = RoadMeasure(
            street_name="Via Spezzata",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            start_datetime="2026-12-20T08:00:00+01:00",
            short_description="Lavori - Ord. 1/2026",
            confidence=0.90,
        )
        segs, conf, note = idx.resolve_measure(m_no_lm)
        self.assertEqual(segs, [])
        self.assertLess(conf, 0.70)
        self.assertIn("disgiunti", note)

        # Distant Nominatim landmark (> 80m from street) must be discarded
        idx_single = BresciaOsmIndex.from_ways([w1], allow_network_geocode=True)
        idx_single._geocode_nominatim = lambda _q: (45.5500, 10.2500)  # type: ignore[method-assign]
        self.assertEqual(
            idx_single._resolve_landmark_node_or_point("Via Spezzata", [w1], "civico 99"),
            (None, None),
        )

    def test_oneway_conflict_wme_pedestrian_and_strict_waze_mismatch(self) -> None:
        w_ow = OsmWay(
            way_id=20,
            name="Via Senso Unico",
            highway="residential",
            node_ids=[1, 2],
            coords=[(45.5350, 10.2200), (45.5370, 10.2200)],  # northbound
            oneway="yes",
        )
        idx = BresciaOsmIndex.from_ways([w_ow], allow_network_geocode=False)

        # 1. Explicit southbound ordinance conflicts with northbound OSM oneway -> review
        m_conflict = RoadMeasure(
            street_name="Via Senso Unico",
            measure_type="ROAD_CLOSED",
            subtype="ROAD_CLOSED_CONSTRUCTION",
            direction_hint="ONE_DIRECTION",
            direction_description="direzione sud",
            start_datetime="2026-12-20T08:00:00+01:00",
            short_description="Lavori - Ord. 2/2026",
            confidence=0.90,
        )
        segs_c, conf_c, note_c = idx.resolve_measure(m_conflict)
        self.assertEqual(segs_c, [])
        self.assertLess(conf_c, 0.70)
        self.assertIn("Conflitto", note_c)

        # 2. WME pedestrian street blocks ROAD_CLOSED
        m_ok = m_conflict.model_copy(update={"direction_description": "direzione nord"})
        segs_p, conf_p, note_p = idx.resolve_measure(
            m_ok, wme_pedestrian_streets={"via senso unico"}
        )
        self.assertEqual(segs_p, [])
        self.assertEqual(conf_p, 0.0)
        self.assertIn("pedonale su WME", note_p)

        # 3. Strict Waze mismatch sends segment to review
        class _MismatchGeo:
            enabled = True

            def align_polyline(self, street_name: str, coords: list[tuple[float, float]]):
                from brescia_waze.geo.waze_geocoder import WazeAlignmentResult

                return WazeAlignmentResult(
                    coords=list(coords),
                    street_name=street_name,
                    aligned=False,
                    note=f"Waze vede Via Diversa invece di {street_name}",
                    mismatch_detected=True,
                    observed_waze_streets=("Via Diversa",),
                )

        segs_w, conf_w, note_w = idx.resolve_measure(
            m_ok, waze_geocoder=_MismatchGeo(), strict_waze=True
        )
        self.assertEqual(segs_w, [])
        self.assertLess(conf_w, 0.70)
        self.assertIn("Verifica Waze fallita", note_w)


if __name__ == "__main__":
    unittest.main()
