"""Waze Partner Hub Reverse Geocoding client and polyline boundary aligner."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import difflib
import json
import logging
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Callable, Optional
from urllib.parse import urlencode
import urllib.error
import urllib.request

from brescia_waze.config import (
    MIN_POLYLINE_METERS,
    USER_AGENT,
    WAZE_AMBIGUITY_MARGIN_METERS,
    WAZE_BINARY_SEARCH_TOL_METERS,
    WAZE_BOUNDARY_BUFFER_METERS,
    WAZE_INTERMEDIATE_PROBE_MIN_LENGTH_METERS,
    WAZE_INTERMEDIATE_PROBE_STEP_METERS,
    WAZE_REVERSE_GEOCODING_ENV,
    WAZE_REVERSE_GEOCODING_URL,
    WAZE_SNAP_MAX_METERS,
)
from brescia_waze.geo.osm_snapper import (
    _DISTRICT_NO_TYPO,
    _ITALIAN_ORDINALS,
    _cumulative_distances,
    _interpolate_at_distance,
    _parse_street_parts,
    _prefixes_compatible,
    densify_polyline,
    normalize_street_name,
    polyline_length_meters,
    slice_polyline_by_distance,
)

try:
    import requests
except ImportError:  # pragma: no cover - optional in minimal environment
    requests = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_TOKEN_QUERY_RE = re.compile(r"(token=)[^&\s\"']+", re.IGNORECASE)


@dataclass(frozen=True)
class WazeStreetCandidate:
    """Single road candidate returned by Waze Partner Hub streetsInfo API."""

    street_names: list[str]
    distance: float

    @property
    def norm_names(self) -> frozenset[str]:
        return frozenset(
            n for s in self.street_names if (n := normalize_street_name(s))
        )

    @property
    def primary_name(self) -> str:
        for s in self.street_names:
            cleaned = s.strip()
            if cleaned:
                return cleaned
        return ""


@dataclass
class WazeReverseResult:
    """Parsed Waze Reverse Geocoding response with candidates sorted nearest-first."""

    lat: float
    lon: float
    candidates: list[WazeStreetCandidate]
    radius: float = 50.0

    def __post_init__(self) -> None:
        self.candidates = sorted(self.candidates, key=lambda c: c.distance)


@dataclass
class WazeAlignmentResult:
    """Outcome of aligning a polyline against Waze's map database."""

    coords: list[tuple[float, float]]
    street_name: str
    aligned: bool
    trimmed_start: bool = False
    trimmed_end: bool = False
    renamed: bool = False
    note: str = ""
    mismatch_detected: bool = False
    observed_waze_streets: tuple[str, ...] = ()


def sanitize_token_in_text(text: str, token: str = "") -> str:
    """Mask any Waze Reverse Geocoding token in error messages or logs."""
    masked = _TOKEN_QUERY_RE.sub(r"\1***", text or "")
    tok = (token or "").strip()
    if tok:
        masked = masked.replace(tok, "***")
    return masked


def names_compatible(osm_name: str, waze_name: str) -> bool:
    """Return True if an OSM street name and a Waze street name denote the same road."""
    na = normalize_street_name(osm_name)
    nb = normalize_street_name(waze_name)
    if not na or not nb:
        return False
    if na == nb:
        return True

    pa, ca, ia = _parse_street_parts(na)
    pb, cb, ib = _parse_street_parts(nb)
    if not ca or not cb:
        return False
    if not _prefixes_compatible(pa, pb):
        return False

    oa = ca & _ITALIAN_ORDINALS
    ob = cb & _ITALIAN_ORDINALS
    if (oa or ob) and oa != ob:
        return False

    if (ca ^ cb) & _DISTRICT_NO_TYPO:
        return False

    if ca == cb:
        return True

    if ca < cb or cb < ca:
        if ca < cb:
            smaller, small_inits, larger = ca, ia, cb
        else:
            smaller, small_inits, larger = cb, ib, ca
        if (
            len(larger) - len(smaller) == 1
            and any(len(tok) >= 4 for tok in smaller)
            and smaller != {"brescia"}
        ):
            extra_word = next(iter(larger - smaller))
            if not small_inits or any(
                extra_word.startswith(ini) for ini in small_inits
            ):
                return True

    if len(ca) == 1 and len(cb) == 1:
        t1 = next(iter(ca))
        t2 = next(iter(cb))
        if len(t1) >= 5 and len(t2) >= 5:
            if difflib.SequenceMatcher(None, t1, t2).ratio() >= 0.85:
                return True

    return False


def matches_waze_point(
    res: Optional[WazeReverseResult],
    target_norm: str,
    *,
    max_snap_meters: float = WAZE_SNAP_MAX_METERS,
    min_margin_meters: float = WAZE_AMBIGUITY_MARGIN_METERS,
) -> bool:
    """Return True if Waze places target_norm closest to this point within thresholds."""
    if res is None or not res.candidates or not target_norm:
        return False

    nearest = res.candidates[0]
    if nearest.distance > max_snap_meters:
        return False
    if target_norm not in nearest.norm_names:
        return False

    if min_margin_meters > 0:
        for cand in res.candidates[1:]:
            if target_norm not in cand.norm_names:
                if (cand.distance - nearest.distance) < min_margin_meters:
                    return False
                break

    return True


def _cache_key(lat: float, lon: float) -> str:
    return f"{lat:.6f},{lon:.6f}"


def _extract_raw_names(item: dict[str, Any]) -> list[str]:
    """Extract stripped street names supporting live Waze 'names' and legacy 'streetNames' keys."""
    raw = item.get("names")
    if not isinstance(raw, list):
        raw = item.get("streetNames")
    if not isinstance(raw, list):
        return []
    return [str(s).strip() for s in raw if str(s).strip()]


def _parse_cached_payload(
    lat: float, lon: float, payload: dict[str, Any]
) -> WazeReverseResult:
    candidates: list[WazeStreetCandidate] = []
    for item in payload.get("result", []):
        if not isinstance(item, dict):
            continue
        names = _extract_raw_names(item)
        if not names or "distance" not in item:
            continue
        try:
            dist = float(item["distance"])
        except (TypeError, ValueError):
            continue
        candidates.append(WazeStreetCandidate(street_names=names, distance=dist))
    radius = float(payload.get("radius", 50.0))
    return WazeReverseResult(lat=lat, lon=lon, candidates=candidates, radius=radius)


def _extract_http_status(exc: Exception) -> Optional[int]:
    resp = getattr(exc, "response", None)
    if resp is not None:
        code = getattr(resp, "status_code", None)
        if isinstance(code, int):
            return code
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code
    return None


class WazeReverseGeocoder:
    """Cached client for Waze Partner Hub streetsInfo reverse geocoding API."""

    def __init__(
        self,
        token: str = "",
        *,
        cache_path: Optional[Path] = None,
        endpoint: str = WAZE_REVERSE_GEOCODING_URL,
        timeout: float = 10.0,
        pace_seconds: float = 0.15,
        max_consecutive_errors: int = 3,
        http_get_fn: Optional[Callable[[str, float], dict[str, Any]]] = None,
    ) -> None:
        self._token = (token or "").strip()
        self.cache_path = cache_path
        self.endpoint = (endpoint or WAZE_REVERSE_GEOCODING_URL).strip()
        self.timeout = timeout
        self.pace_seconds = pace_seconds
        self.max_consecutive_errors = max_consecutive_errors
        self._http_get_fn = http_get_fn

        self._cache: dict[str, dict[str, Any]] = {}
        self.api_calls = 0
        self.cache_hits = 0
        self.alignments_applied = 0
        self.network_errors: list[str] = []
        self._dirty = False
        self._circuit_open = False
        self._consecutive_errors = 0
        self._last_request_ts = 0.0
        self._session: Optional[Any] = None
        self._prefer_ipv4 = False

        if cache_path is not None and cache_path.exists():
            self.load_cache(cache_path)

    @classmethod
    def from_env(
        cls,
        *,
        cache_path: Optional[Path] = None,
        endpoint: Optional[str] = None,
    ) -> "WazeReverseGeocoder":
        token = os.getenv(WAZE_REVERSE_GEOCODING_ENV, "").strip()
        resolved_endpoint = (
            (endpoint or "").strip()
            or os.getenv("WAZE_REVERSE_GEOCODING_URL", "").strip()
            or WAZE_REVERSE_GEOCODING_URL
        )
        return cls(token=token, cache_path=cache_path, endpoint=resolved_endpoint)

    @property
    def enabled(self) -> bool:
        return (bool(self._token) or self._http_get_fn is not None) and not self._circuit_open

    def load_cache(self, path: Path) -> None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed reading Waze reverse geocode cache %s: %s", path, exc)
            return
        if not isinstance(raw, dict):
            return
        entries = raw.get("entries")
        if not isinstance(entries, dict):
            return
        for key, val in entries.items():
            if not isinstance(key, str) or not isinstance(val, dict):
                continue
            if not isinstance(val.get("result"), list):
                continue
            cleaned_items: list[dict[str, Any]] = []
            for item in val["result"]:
                if not isinstance(item, dict) or "distance" not in item:
                    continue
                names = _extract_raw_names(item)
                if not names:
                    continue
                try:
                    dist = float(item["distance"])
                except (TypeError, ValueError):
                    continue
                cleaned_items.append({"names": names, "distance": dist})
            cleaned_items.sort(key=lambda c: c["distance"])
            try:
                radius = float(val.get("radius", 50.0))
            except (TypeError, ValueError):
                radius = 50.0
            self._cache[key] = {"radius": radius, "result": cleaned_items}

    def save_cache(self, path: Optional[Path] = None) -> None:
        out_path = path or self.cache_path
        if out_path is None:
            return
        if not self._dirty and (out_path.exists() or not self._cache):
            return
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "entries": dict(sorted(self._cache.items())),
        }
        out_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self._dirty = False

    def _fetch_json(self, url: str) -> dict[str, Any]:
        if self._http_get_fn is not None:
            return self._http_get_fn(url, self.timeout)
        if requests is not None:
            if self._session is None:
                self._session = requests.Session()
            for attempt in range(2):
                prev_gai = None
                patched_ipv4 = False
                if self._prefer_ipv4:
                    try:
                        import urllib3.util.connection as urllib3_cn

                        prev_gai = urllib3_cn.allowed_gai_family
                        urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
                        patched_ipv4 = True
                    except Exception:  # pragma: no cover - optional urllib3 internals
                        patched_ipv4 = False
                try:
                    resp = self._session.get(
                        url,
                        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                        timeout=self.timeout,
                    )
                    resp.raise_for_status()
                    return resp.json()
                except (
                    requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout,
                    OSError,
                ) as exc:
                    err_text = str(exc).lower()
                    if "network is unreachable" in err_text or "errno 101" in err_text:
                        self._prefer_ipv4 = True
                    try:
                        self._session.close()
                    except Exception:
                        pass
                    self._session = requests.Session()
                    if attempt == 0:
                        continue
                    raise
                finally:
                    if patched_ipv4 and prev_gai is not None:
                        import urllib3.util.connection as urllib3_cn

                        urllib3_cn.allowed_gai_family = prev_gai
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:  # nosec B310
            return json.loads(r.read().decode("utf-8"))

    def _record_error(self, message: str) -> None:
        safe = sanitize_token_in_text(message, self._token)
        if len(self.network_errors) < 50:
            self.network_errors.append(safe)
        logger.warning("%s", safe)

    def reverse_geocode(self, lat: float, lon: float) -> Optional[WazeReverseResult]:
        lat6 = round(float(lat), 6)
        lon6 = round(float(lon), 6)
        key = _cache_key(lat6, lon6)

        if key in self._cache:
            self.cache_hits += 1
            return _parse_cached_payload(lat6, lon6, self._cache[key])

        if not self.enabled:
            return None

        if self._http_get_fn is None and self.pace_seconds > 0:
            elapsed = time.time() - self._last_request_ts
            if elapsed < self.pace_seconds:
                time.sleep(self.pace_seconds - elapsed)
            self._last_request_ts = time.time()

        url = f"{self.endpoint}?{urlencode({'lat': f'{lat6:.6f}', 'lon': f'{lon6:.6f}', 'token': self._token})}"
        try:
            data = self._fetch_json(url)
            if not isinstance(data, dict) or not isinstance(data.get("result"), list):
                raise ValueError("Invalid Waze streetsInfo response schema")
        except Exception as exc:
            status = _extract_http_status(exc)
            self._record_error(f"Waze streetsInfo failed at {key}: {exc}")
            if status in (401, 403):
                self._circuit_open = True
                return None
            self._consecutive_errors += 1
            if self._consecutive_errors >= self.max_consecutive_errors:
                self._circuit_open = True
            return None

        cleaned_items: list[dict[str, Any]] = []
        for item in data["result"]:
            if not isinstance(item, dict) or "distance" not in item:
                continue
            names = _extract_raw_names(item)
            if not names:
                continue
            try:
                dist = float(item["distance"])
            except (TypeError, ValueError):
                continue
            cleaned_items.append({"names": names, "distance": dist})

        cleaned_items.sort(key=lambda c: c["distance"])
        try:
            radius = float(data.get("radius", 50.0))
        except (TypeError, ValueError):
            radius = 50.0

        payload = {"radius": radius, "result": cleaned_items}
        self._cache[key] = payload
        self._dirty = True
        self.api_calls += 1
        self._consecutive_errors = 0
        return _parse_cached_payload(lat6, lon6, payload)

    def _find_fast_shared_target(
        self,
        street_name: str,
        res_start: Optional[WazeReverseResult],
        res_end: Optional[WazeReverseResult],
    ) -> Optional[tuple[str, str]]:
        if (
            res_start is None
            or res_end is None
            or not res_start.candidates
            or not res_end.candidates
        ):
            return None

        shared_norms = (
            res_start.candidates[0].norm_names & res_end.candidates[0].norm_names
        )
        if not shared_norms:
            return None

        osm_norm = normalize_street_name(street_name)
        tier1: list[tuple[str, str]] = []
        tier2: list[tuple[str, str]] = []

        for norm in sorted(shared_norms):
            if not (
                matches_waze_point(
                    res_start, norm, min_margin_meters=WAZE_AMBIGUITY_MARGIN_METERS
                )
                and matches_waze_point(
                    res_end, norm, min_margin_meters=WAZE_AMBIGUITY_MARGIN_METERS
                )
            ):
                continue

            displays = [
                s
                for s in (
                    res_start.candidates[0].street_names
                    + res_end.candidates[0].street_names
                )
                if normalize_street_name(s) == norm and s.strip()
            ]
            if not displays:
                continue
            exact_case = next((d for d in displays if d == street_name), None)
            chosen_disp = exact_case or displays[0]
            if norm == osm_norm:
                tier1.append((norm, chosen_disp))
            elif names_compatible(street_name, chosen_disp):
                tier2.append((norm, chosen_disp))

        if tier1:
            return tier1[0]
        if tier2:
            return tier2[0]
        return None

    def _select_target_from_probed(
        self,
        street_name: str,
        probed: dict[float, Optional[WazeReverseResult]],
        *,
        min_margin_meters: float,
    ) -> Optional[tuple[str, str]]:
        osm_norm = normalize_street_name(street_name)
        tier_counts: dict[int, Counter[tuple[str, str]]] = {1: Counter(), 2: Counter()}

        for res in probed.values():
            if res is None or not res.candidates:
                continue
            nearest = res.candidates[0]
            seen_for_pt: set[str] = set()
            for raw_disp in nearest.street_names:
                disp = raw_disp.strip()
                norm = normalize_street_name(disp)
                if not norm or norm in seen_for_pt:
                    continue
                if not matches_waze_point(
                    res, norm, min_margin_meters=min_margin_meters
                ):
                    continue
                if norm == osm_norm:
                    tier = 1
                elif names_compatible(street_name, disp):
                    tier = 2
                else:
                    continue
                seen_for_pt.add(norm)
                tier_counts[tier][(norm, disp)] += 1

        for tier in (1, 2):
            if tier_counts[tier]:
                # Pick highest frequency, breaking ties deterministically
                best_pair = max(
                    tier_counts[tier].items(),
                    key=lambda kv: (kv[1], kv[0][1] == street_name, kv[0][0]),
                )[0]
                return best_pair
        return None

    def align_polyline(
        self,
        street_name: str,
        coords: list[tuple[float, float]],
        *,
        verify_interior: Optional[bool] = None,
    ) -> WazeAlignmentResult:
        """Align polyline endpoints to Waze's street-name boundaries via binary search."""
        if (
            not self.enabled
            or len(coords) < 2
            or polyline_length_meters(coords) < MIN_POLYLINE_METERS
        ):
            return WazeAlignmentResult(
                coords=list(coords),
                street_name=street_name,
                aligned=False,
                note="Waze geocoder disabled or polyline too short",
            )

        cum = _cumulative_distances(coords)
        total = cum[-1]
        probed: dict[float, Optional[WazeReverseResult]] = {}

        def probe(dist_m: float) -> Optional[WazeReverseResult]:
            d = round(max(0.0, min(total, dist_m)), 2)
            if d in probed:
                return probed[d]
            pt = _interpolate_at_distance(coords, cum, d)
            lat6, lon6 = round(pt[0], 6), round(pt[1], 6)
            res = self.reverse_geocode(lat6, lon6)
            probed[d] = res
            return res

        res_start = probe(0.0)
        res_end = probe(total)
        if res_start is None and res_end is None:
            return WazeAlignmentResult(
                coords=list(coords),
                street_name=street_name,
                aligned=False,
                note="Waze endpoints unavailable",
            )

        osm_norm = normalize_street_name(street_name)

        def _is_street_compatible(res: Optional[WazeReverseResult]) -> bool:
            if res is None or not res.candidates:
                return False
            nearest = res.candidates[0]
            if nearest.distance > WAZE_SNAP_MAX_METERS:
                return False
            return any(
                normalize_street_name(s) == osm_norm or names_compatible(street_name, s)
                for s in nearest.street_names
            )

        # Fast path: both endpoints cleanly share Waze street name within strict margin
        interior_mismatch = False
        fast_match = self._find_fast_shared_target(street_name, res_start, res_end)
        if fast_match is not None:
            fast_norm, display = fast_match
            should_probe_interior = (
                verify_interior
                if verify_interior is not None
                else (total > WAZE_INTERMEDIATE_PROBE_MIN_LENGTH_METERS)
            )
            if should_probe_interior:
                step = max(WAZE_INTERMEDIATE_PROBE_STEP_METERS, total / 9.0)
                d = step
                probes_done = 0
                while d < total - 15.0 and probes_done < 8:
                    r_mid = probe(d)
                    probes_done += 1
                    if r_mid is not None and not (
                        matches_waze_point(
                            r_mid, fast_norm, min_margin_meters=0.0
                        )
                        or _is_street_compatible(r_mid)
                    ):
                        interior_mismatch = True
                    d += step
            if not interior_mismatch:
                renamed = display != street_name
                if renamed:
                    self.alignments_applied += 1
                return WazeAlignmentResult(
                    coords=list(coords),
                    street_name=display,
                    aligned=True,
                    trimmed_start=False,
                    trimmed_end=False,
                    renamed=renamed,
                    note="Waze endpoints verified",
                )

        # Slow path: probe interior points to locate matching street extent
        for frac in (0.5, 0.25, 0.75):
            probe(total * frac)
        if not any(_is_street_compatible(r) for r in probed.values()):
            for frac in (0.15, 0.35, 0.65, 0.85):
                probe(total * frac)

        for margin in (WAZE_AMBIGUITY_MARGIN_METERS, 0.0):
            target = self._select_target_from_probed(
                street_name, probed, min_margin_meters=margin
            )
            if target is None:
                continue
            target_norm, target_display = target
            good_dists = sorted(
                d
                for d, r in probed.items()
                if matches_waze_point(r, target_norm, min_margin_meters=margin)
            )
            if not good_dists:
                continue

            if matches_waze_point(res_start, target_norm, min_margin_meters=margin):
                lo = 0.0
                trimmed_start = False
            else:
                good = good_dists[0]
                bad = max(
                    (
                        d
                        for d in probed
                        if d < good
                        and not matches_waze_point(
                            probed[d], target_norm, min_margin_meters=margin
                        )
                    ),
                    default=0.0,
                )
                while (good - bad) > WAZE_BINARY_SEARCH_TOL_METERS:
                    mid = (bad + good) / 2.0
                    if round(mid, 2) in (round(bad, 2), round(good, 2)):
                        break
                    if matches_waze_point(
                        probe(mid), target_norm, min_margin_meters=margin
                    ):
                        good = mid
                    else:
                        bad = mid
                lo = good
                trimmed_start = True

            if matches_waze_point(res_end, target_norm, min_margin_meters=margin):
                hi = total
                trimmed_end = False
            else:
                good = good_dists[-1]
                bad = min(
                    (
                        d
                        for d in probed
                        if d > good
                        and not matches_waze_point(
                            probed[d], target_norm, min_margin_meters=margin
                        )
                    ),
                    default=total,
                )
                while (bad - good) > WAZE_BINARY_SEARCH_TOL_METERS:
                    mid = (good + bad) / 2.0
                    if round(mid, 2) in (round(bad, 2), round(good, 2)):
                        break
                    if matches_waze_point(
                        probe(mid), target_norm, min_margin_meters=margin
                    ):
                        good = mid
                    else:
                        bad = mid
                hi = good
                trimmed_end = True

            sides = int(trimmed_start) + int(trimmed_end)
            if sides > 0 and (hi - lo) > MIN_POLYLINE_METERS:
                buf = min(
                    WAZE_BOUNDARY_BUFFER_METERS,
                    (hi - lo - MIN_POLYLINE_METERS) / sides,
                )
                if (
                    trimmed_start
                    and buf >= 1.0
                    and matches_waze_point(
                        probe(lo + buf), target_norm, min_margin_meters=margin
                    )
                ):
                    lo += buf
                if (
                    trimmed_end
                    and buf >= 1.0
                    and matches_waze_point(
                        probe(hi - buf), target_norm, min_margin_meters=margin
                    )
                ):
                    hi -= buf

            if (hi - lo) < MIN_POLYLINE_METERS:
                continue
            if interior_mismatch and not (trimmed_start or trimmed_end):
                continue

            if trimmed_start or trimmed_end:
                new_coords = densify_polyline(slice_polyline_by_distance(coords, lo, hi))
            else:
                new_coords = list(coords)

            if len(new_coords) < 2 or polyline_length_meters(new_coords) < MIN_POLYLINE_METERS:
                continue

            # Ensure rounded 6-decimal endpoints are queried/cached and verify match
            r_s = self.reverse_geocode(round(new_coords[0][0], 6), round(new_coords[0][1], 6))
            r_e = self.reverse_geocode(round(new_coords[-1][0], 6), round(new_coords[-1][1], 6))
            if r_s is not None and not matches_waze_point(
                r_s, target_norm, min_margin_meters=margin
            ):
                continue
            if r_e is not None and not matches_waze_point(
                r_e, target_norm, min_margin_meters=margin
            ):
                continue

            renamed = target_display != street_name
            if trimmed_start or trimmed_end or renamed:
                self.alignments_applied += 1

            return WazeAlignmentResult(
                coords=new_coords,
                street_name=target_display,
                aligned=True,
                trimmed_start=trimmed_start,
                trimmed_end=trimmed_end,
                renamed=renamed,
                note=(
                    f"Waze aligned (trim_start={trimmed_start}, trim_end={trimmed_end}, "
                    f"margin={margin:.1f}m)"
                ),
            )

        non_none_responses = [r for r in probed.values() if r is not None]
        if non_none_responses:
            observed_non_compat: list[str] = []
            observed_any: list[str] = []
            for r in non_none_responses:
                if not r.candidates:
                    continue
                pname = r.candidates[0].primary_name
                if not pname:
                    continue
                if pname not in observed_any:
                    observed_any.append(pname)
                pnorm = normalize_street_name(pname)
                if (
                    pnorm != osm_norm
                    and not names_compatible(street_name, pname)
                    and pname not in observed_non_compat
                ):
                    observed_non_compat.append(pname)
            observed = (observed_non_compat or observed_any)[:3]
            obs_label = ", ".join(observed) if observed else "nessuna via compatibile"
            note = f"Waze vede {obs_label} invece di {street_name}"
            logger.warning("Waze mismatch for '%s': %s", street_name, note)
            return WazeAlignmentResult(
                coords=list(coords),
                street_name=street_name,
                aligned=False,
                note=note,
                mismatch_detected=True,
                observed_waze_streets=tuple(observed),
            )

        logger.warning(
            "Waze reverse geocode fallback to OSM for '%s': no valid aligned segment >= %.0fm",
            street_name,
            MIN_POLYLINE_METERS,
        )
        return WazeAlignmentResult(
            coords=list(coords),
            street_name=street_name,
            aligned=False,
            note="Waze alignment fallback to OSM",
            mismatch_detected=False,
        )
