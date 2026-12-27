import json
from pathlib import Path
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

from brescia_waze.geo.osm_snapper import (
    haversine_meters,
    polyline_length_meters,
)
from brescia_waze.geo.waze_geocoder import (
    WazeReverseGeocoder,
    names_compatible,
    sanitize_token_in_text,
)


def _coords_from_url(url: str) -> tuple[float, float]:
    qs = parse_qs(urlparse(url).query)
    return float(qs["lat"][0]), float(qs["lon"][0])


class _FakeHttpError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.code = status_code


class TestWazeGeocoder(unittest.TestCase):
    def test_parses_and_sorts_candidates_ascending_by_distance(self) -> None:
        calls: list[str] = []

        def fake_get(url: str, timeout: float) -> dict:
            calls.append(url)
            return {
                "lat": 45.540448,
                "lon": 10.223135,
                "radius": 50,
                "result": [
                    {"streetNames": ["Via Far"], "distance": 38.5},
                    {"streetNames": ["Via Mid"], "distance": 14.2},
                    {"streetNames": ["Galleria Tito Speri", "Galleria Speri"], "distance": 1.8},
                ],
            }

        geo = WazeReverseGeocoder("secret-token-123", pace_seconds=0.0, http_get_fn=fake_get)
        res = geo.reverse_geocode(45.540448, 10.223135)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual([c.distance for c in res.candidates], [1.8, 14.2, 38.5])
        self.assertEqual(res.candidates[0].primary_name, "Galleria Tito Speri")
        self.assertEqual(
            res.candidates[0].norm_names,
            frozenset({"galleria tito speri", "galleria speri"}),
        )
        self.assertEqual(len(calls), 1)
        self.assertIn("row-partnerhub-api/waze-map/streetsInfo", calls[0])

    def test_names_compatible_positive_and_negative_cases(self) -> None:
        self.assertTrue(names_compatible("P.zza Tebaldo Brusato", "Piazza Tebaldo Brusato"))
        self.assertTrue(names_compatible("Via F.lli Ugoni", "Via Fratelli Ugoni"))
        self.assertTrue(names_compatible("Via G. Matteotti", "Via Giacomo Matteotti"))
        self.assertTrue(names_compatible("Piazza T. Brusato", "Piazza Tebaldo Brusato"))
        self.assertTrue(names_compatible("Piazza Arnaldo", "Piazzale Arnaldo"))

        self.assertFalse(names_compatible("Galleria Tito Speri", "Via Tito Speri"))
        self.assertFalse(names_compatible("Via A. Matteotti", "Via Giacomo Matteotti"))
        self.assertFalse(names_compatible("Via Brigida Avogadro", "Via del Castello"))
        self.assertFalse(names_compatible("Via Quinta Villaggio Badia", "Via Quinta Villaggio Sereno"))
        self.assertFalse(names_compatible("Via Prima Villaggio Sereno", "Via Seconda Villaggio Sereno"))
        self.assertFalse(names_compatible("Piazza Tebaldo Brusato", "Via Trieste"))

    def test_token_sanitization_never_leaks_secret(self) -> None:
        secret = "WAZE-TOP-SECRET-TOKEN-98765"
        sanitized = sanitize_token_in_text(
            f"Request to https://www.waze.com/row-partnerhub-api/waze-map/streetsInfo?lat=45.5&lon=10.2&token={secret} failed with {secret}",
            secret,
        )
        self.assertNotIn(secret, sanitized)
        self.assertIn("token=***", sanitized)

        def fail_get(url: str, timeout: float) -> dict:
            raise _FakeHttpError(403, f"403 Forbidden for {url} using {secret}")

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "waze_streets_cache.json"

            def ok_then_fail(url: str, timeout: float) -> dict:
                lat, _ = _coords_from_url(url)
                if lat > 45.54:
                    return {
                        "radius": 50,
                        "result": [{"streetNames": ["Via Solferino"], "distance": 1.2}],
                    }
                raise _FakeHttpError(403, f"Forbidden: {url} ({secret})")

            geo = WazeReverseGeocoder(
                secret, cache_path=cache_file, pace_seconds=0.0, http_get_fn=ok_then_fail
            )
            self.assertIsNotNone(geo.reverse_geocode(45.545, 10.22))
            self.assertIsNone(geo.reverse_geocode(45.535, 10.22))
            self.assertFalse(geo.enabled)  # 403 opened circuit immediately
            self.assertTrue(geo.network_errors)
            self.assertNotIn(secret, "\n".join(geo.network_errors))
            geo.save_cache()
            self.assertNotIn(secret, cache_file.read_text(encoding="utf-8"))

    def test_fast_path_verifies_endpoints_in_two_calls_and_normalizes_name(self) -> None:
        calls: list[tuple[float, float]] = []

        def fake_get(url: str, timeout: float) -> dict:
            pt = _coords_from_url(url)
            calls.append(pt)
            return {
                "radius": 50,
                "result": [
                    {"streetNames": ["Via Giacomo Matteotti"], "distance": 1.5},
                    {"streetNames": ["Via Trasversa"], "distance": 20.0},
                ],
            }

        coords = [
            (45.534120, 10.215430),
            (45.534510, 10.216120),
            (45.535200, 10.217400),
        ]
        geo = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=fake_get)
        aligned = geo.align_polyline("Via G. Matteotti", coords)

        self.assertTrue(aligned.aligned)
        self.assertEqual(aligned.street_name, "Via Giacomo Matteotti")
        self.assertTrue(aligned.renamed)
        self.assertFalse(aligned.trimmed_start)
        self.assertFalse(aligned.trimmed_end)
        self.assertEqual(aligned.coords, coords)
        self.assertEqual(len(calls), 2)
        self.assertEqual(geo.api_calls, 2)
        self.assertEqual(geo.alignments_applied, 1)

    def test_slow_path_trims_galleria_tito_speri_north_end(self) -> None:
        def fake_get(url: str, timeout: float) -> dict:
            lat, _ = _coords_from_url(url)
            if lat > 45.544095:
                return {
                    "radius": 50,
                    "result": [
                        {"streetNames": ["Via Tito Speri"], "distance": 1.5},
                        {"streetNames": ["Galleria Tito Speri"], "distance": 12.0},
                    ],
                }
            return {
                "radius": 50,
                "result": [
                    {"streetNames": ["Galleria Tito Speri"], "distance": 1.2},
                    {"streetNames": ["Via dei Musei"], "distance": 42.0},
                ],
            }

        coords = [
            (45.540448, 10.223135),
            (45.542271, 10.223701),
            (45.544095, 10.224268),
            (45.544933, 10.224504),
        ]
        geo = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=fake_get)
        res = geo.align_polyline("Galleria Tito Speri", coords)

        self.assertTrue(res.aligned)
        self.assertEqual(res.street_name, "Galleria Tito Speri")
        self.assertFalse(res.trimmed_start)
        self.assertTrue(res.trimmed_end)
        self.assertEqual(res.coords[0], coords[0])
        self.assertLess(res.coords[-1][0], 45.544095)
        self.assertGreaterEqual(polyline_length_meters(res.coords), 350.0)
        # Re-probing aligned endpoints must strictly confirm Galleria Tito Speri
        end_probe = geo.reverse_geocode(res.coords[-1][0], res.coords[-1][1])
        assert end_probe is not None
        self.assertEqual(end_probe.candidates[0].primary_name, "Galleria Tito Speri")

    def test_slow_path_trims_via_del_castello_lower_start(self) -> None:
        def fake_get(url: str, timeout: float) -> dict:
            lat, _ = _coords_from_url(url)
            if lat < 45.5406:
                return {
                    "radius": 50,
                    "result": [
                        {"streetNames": ["Via Brigida Avogadro"], "distance": 1.8},
                        {"streetNames": ["Via del Castello"], "distance": 18.0},
                    ],
                }
            return {
                "radius": 50,
                "result": [
                    {"streetNames": ["Via del Castello"], "distance": 1.4},
                ],
            }

        coords = [
            (45.539464, 10.231024),
            (45.540446, 10.230851),
            (45.541714, 10.230627),
            (45.542476, 10.230165),
            (45.542100, 10.228349),
        ]
        geo = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=fake_get)
        res = geo.align_polyline("Via del Castello", coords)

        self.assertTrue(res.aligned)
        self.assertTrue(res.trimmed_start)
        self.assertFalse(res.trimmed_end)
        self.assertGreater(res.coords[0][0], 45.5406)
        self.assertEqual(res.coords[-1], coords[-1])
        self.assertGreaterEqual(polyline_length_meters(res.coords), 250.0)

    def test_slow_path_trims_both_ends_and_preserves_one_direction_order(self) -> None:
        def fake_get(url: str, timeout: float) -> dict:
            lat, _ = _coords_from_url(url)
            if lat >= 45.53825:
                return {
                    "radius": 50,
                    "result": [{"streetNames": ["Vicolo Settentrionale"], "distance": 1.5}],
                }
            if lat <= 45.53710:
                return {
                    "radius": 50,
                    "result": [{"streetNames": ["Via Trieste"], "distance": 1.5}],
                }
            return {
                "radius": 50,
                "result": [{"streetNames": ["Piazza Tebaldo Brusato"], "distance": 1.0}],
            }

        # Southbound one-way west+south leg
        coords = [
            (45.538405, 10.229144),
            (45.537860, 10.229109),
            (45.537360, 10.229081),
            (45.536990, 10.229060),
            (45.536944, 10.229262),
        ]
        geo = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=fake_get)
        res = geo.align_polyline("Piazza Tebaldo Brusato", coords)

        self.assertTrue(res.aligned)
        self.assertTrue(res.trimmed_start)
        self.assertTrue(res.trimmed_end)
        self.assertGreater(res.coords[0][0], res.coords[-1][0])  # still southbound
        self.assertLess(res.coords[0][0], 45.53825)
        self.assertGreater(res.coords[-1][0], 45.53710)
        self.assertGreaterEqual(polyline_length_meters(res.coords), 80.0)

    def test_strict_margin_falls_back_to_zero_margin_on_parallel_street(self) -> None:
        # Parallel street is only 0.5m away (< 1.0m strict margin) along the whole segment
        def fake_get(url: str, timeout: float) -> dict:
            return {
                "radius": 50,
                "result": [
                    {"names": ["Via del Castello"], "distance": 1.0},
                    {"names": ["Sentiero Parco"], "distance": 1.5},
                ],
            }

        coords = [
            (45.541947, 10.228034),
            (45.541593, 10.227340),
            (45.541095, 10.226073),
        ]
        geo = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=fake_get)
        res = geo.align_polyline("Via del Castello", coords)

        self.assertTrue(res.aligned)
        self.assertEqual(res.street_name, "Via del Castello")
        self.assertEqual(res.coords, coords)
        self.assertFalse(res.trimmed_start)
        self.assertFalse(res.trimmed_end)

    def test_fallback_to_osm_when_remaining_length_too_short_or_unrelated(self) -> None:
        # 1. Compatible stretch only 12m long (< 30m MIN_POLYLINE_METERS)
        def short_get(url: str, timeout: float) -> dict:
            lat, _ = _coords_from_url(url)
            if 45.54045 <= lat <= 45.54055:
                return {
                    "radius": 50,
                    "result": [{"streetNames": ["Via del Castello"], "distance": 1.0}],
                }
            return {
                "radius": 50,
                "result": [{"streetNames": ["Via Brigida Avogadro"], "distance": 1.0}],
            }

        coords = [
            (45.540000, 10.230000),
            (45.540500, 10.230000),
            (45.541500, 10.230000),
        ]
        geo_short = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=short_get)
        res_short = geo_short.align_polyline("Via del Castello", coords)
        self.assertFalse(res_short.aligned)
        self.assertEqual(res_short.coords, coords)
        self.assertEqual(res_short.street_name, "Via del Castello")

        # 2. Only an unrelated street everywhere
        def unrel_get(url: str, timeout: float) -> dict:
            return {
                "radius": 50,
                "result": [{"streetNames": ["Via completamente diversa"], "distance": 1.0}],
            }

        geo_unrel = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=unrel_get)
        res_unrel = geo_unrel.align_polyline("Via del Castello", coords)
        self.assertFalse(res_unrel.aligned)
        self.assertEqual(res_unrel.coords, coords)
        self.assertEqual(res_unrel.street_name, "Via del Castello")

    def test_cache_persistence_makes_second_run_zero_api_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "waze_streets_cache.json"

            def fake_get(url: str, timeout: float) -> dict:
                lat, _ = _coords_from_url(url)
                if lat > 45.544095:
                    return {
                        "radius": 50,
                        "result": [{"streetNames": ["Via Tito Speri"], "distance": 1.4}],
                    }
                return {
                    "radius": 50,
                    "result": [{"streetNames": ["Galleria Tito Speri"], "distance": 1.1}],
                }

            coords = [
                (45.540448, 10.223135),
                (45.544095, 10.224268),
                (45.544933, 10.224504),
            ]
            geo1 = WazeReverseGeocoder(
                "tok-cache", cache_path=cache_file, pace_seconds=0.0, http_get_fn=fake_get
            )
            res1 = geo1.align_polyline("Galleria Tito Speri", coords)
            self.assertTrue(res1.aligned)
            self.assertTrue(res1.trimmed_end)
            self.assertGreater(geo1.api_calls, 0)
            geo1.save_cache()
            self.assertTrue(cache_file.exists())
            self.assertNotIn("tok-cache", cache_file.read_text(encoding="utf-8"))

            def explode_if_called(url: str, timeout: float) -> dict:
                raise AssertionError(f"Unexpected network call on cached coords: {url}")

            geo2 = WazeReverseGeocoder(
                "tok-cache",
                cache_path=cache_file,
                pace_seconds=0.0,
                http_get_fn=explode_if_called,
            )
            res2 = geo2.align_polyline("Galleria Tito Speri", res1.coords)
            self.assertTrue(res2.aligned)
            self.assertEqual(geo2.api_calls, 0)
            self.assertEqual(geo2.cache_hits, 2)
            self.assertEqual(res2.coords, res1.coords)
            self.assertFalse(res2.trimmed_start)
            self.assertFalse(res2.trimmed_end)

    def test_disabled_without_token_and_circuit_breaker_on_repeated_errors(self) -> None:
        geo_disabled = WazeReverseGeocoder("")
        self.assertFalse(geo_disabled.enabled)
        coords = [(45.534120, 10.215430), (45.535200, 10.217400)]
        res_dis = geo_disabled.align_polyline("Via Solferino", coords)
        self.assertFalse(res_dis.aligned)
        self.assertEqual(res_dis.coords, coords)
        self.assertIsNone(geo_disabled.reverse_geocode(45.534120, 10.215430))

        err_calls = 0

        def broken_get(url: str, timeout: float) -> dict:
            nonlocal err_calls
            err_calls += 1
            raise RuntimeError("upstream timeout")

        geo_err = WazeReverseGeocoder(
            "tok", pace_seconds=0.0, max_consecutive_errors=3, http_get_fn=broken_get
        )
        for i in range(5):
            geo_err.reverse_geocode(45.53 + i * 0.001, 10.22)
        self.assertEqual(err_calls, 3)
        self.assertFalse(geo_err.enabled)
        self.assertEqual(len(geo_err.network_errors), 3)

    def test_live_names_schema_and_legacy_street_names_cache_compat(self) -> None:
        def live_schema_get(url: str, timeout: float) -> dict:
            lat, _ = _coords_from_url(url)
            if lat < 45.541:
                return {
                    "radius": 50,
                    "result": [
                        {"names": ["Galleria Tito Speri"], "distance": 0.36},
                        {"names": ["Contrada Sant'Urbano"], "distance": 2.73},
                    ],
                }
            return {
                "radius": 50,
                "result": [
                    {"names": ["Galleria Tito Speri"], "distance": 0.86},
                    {"names": ["Via del Castello"], "distance": 35.04},
                ],
            }

        coords = [
            (45.540448, 10.223135),
            (45.543810, 10.224180),
        ]
        geo = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=live_schema_get)
        res = geo.align_polyline("Galleria Tito Speri", coords)
        self.assertTrue(res.aligned)
        self.assertEqual(res.street_name, "Galleria Tito Speri")
        self.assertEqual(res.coords, coords)
        self.assertEqual(geo.api_calls, 2)

        with tempfile.TemporaryDirectory() as tmp:
            legacy_cache = Path(tmp) / "waze_streets_cache.json"
            legacy_cache.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "entries": {
                            "45.540448,10.223135": {
                                "radius": 50.0,
                                "result": [
                                    {"streetNames": ["Galleria Tito Speri"], "distance": 0.5}
                                ],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            geo_cached = WazeReverseGeocoder("tok", cache_path=legacy_cache, pace_seconds=0.0)
            loaded = geo_cached.reverse_geocode(45.540448, 10.223135)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded.candidates[0].primary_name, "Galleria Tito Speri")
            self.assertEqual(geo_cached.cache_hits, 1)

    def test_interior_probing_detects_mid_street_mismatch_on_long_polyline(self) -> None:
        def mid_mismatch_get(url: str, timeout: float) -> dict:
            lat, _ = _coords_from_url(url)
            if 45.5425 <= lat <= 45.5445:
                return {
                    "radius": 50,
                    "result": [{"names": ["Via Altra Strada"], "distance": 1.0}],
                }
            return {
                "radius": 50,
                "result": [{"names": ["Via Lunga Test"], "distance": 1.0}],
            }

        # ~667m north-south polyline (> 500m threshold)
        coords = [(45.5400 + i * 0.001, 10.2200) for i in range(7)]
        geo = WazeReverseGeocoder("tok", pace_seconds=0.0, http_get_fn=mid_mismatch_get)
        res = geo.align_polyline("Via Lunga Test", coords)
        self.assertFalse(res.aligned)
        self.assertTrue(res.mismatch_detected)
        self.assertIn("Via Altra Strada", res.observed_waze_streets)
        self.assertIn("Via Altra Strada", res.note)
        self.assertGreater(geo.api_calls, 2)


if __name__ == "__main__":
    unittest.main()
