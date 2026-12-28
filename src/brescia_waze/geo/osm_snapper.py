"""OpenStreetMap road geometry snapping for Brescia streets (Overpass + Nominatim)."""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
import difflib
import json
import logging
import math
from pathlib import Path
import re
import socket
import time
from typing import Any, Callable, Optional
import unicodedata
from urllib.parse import urlencode
import urllib.request

from brescia_waze.config import (
    BRESCIA_BBOX,
    DEFAULT_EXPAND_MIN_METERS,
    DISJOINT_COMPONENT_MAX_SPAN_METERS,
    DUAL_CARRIAGEWAY_MAX_OFFSET_METERS,
    ENDPOINT_INSET_METERS,
    HIGHWAY_RANK,
    LOOP_SPLIT_MAX_GAP_METERS,
    LOOP_SPLIT_MIN_METERS,
    MAX_LANDMARK_SNAP_DISTANCE_METERS,
    MAX_POLYLINE_HOP_METERS,
    MAX_POLYLINE_METERS,
    MIN_POLYLINE_METERS,
    NOMINATIM_ENDPOINT,
    NON_PUBLIC_ACCESS_VALUES,
    ONEWAY_BRIDGE_MAX_METERS,
    OVERPASS_ENDPOINTS,
    USER_AGENT,
    WAZE_STRICT_MATCH,
)
from brescia_waze.models import DirectionType, RoadMeasure

try:
    import requests
except ImportError:  # pragma: no cover - optional in offline minimal VM
    requests = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)

NON_VEHICULAR_HIGHWAYS = frozenset(
    {
        "pedestrian",
        "footway",
        "steps",
        "path",
        "cycleway",
        "track",
        "bridleway",
        "corridor",
        "proposed",
        "construction",
    }
)

ALLOWED_HIGHWAYS = frozenset(
    {
        "motorway",
        "trunk",
        "primary",
        "secondary",
        "tertiary",
        "unclassified",
        "residential",
        "living_street",
        "service",
        "motorway_link",
        "trunk_link",
        "primary_link",
        "secondary_link",
        "tertiary_link",
    }
)

_PREFIX_EXPANSIONS = {
    "v.le": "viale",
    "vle": "viale",
    "p.zza": "piazza",
    "p.za": "piazza",
    "pza": "piazza",
    "p.le": "piazzale",
    "ple": "piazzale",
    "c.so": "corso",
    "cso": "corso",
    "l.go": "largo",
    "lgo": "largo",
    "vic.": "vicolo",
    "str.": "strada",
    "s.": "san",
    "s.ta": "santa",
    "ss.": "santi",
    "f.lli": "fratelli",
    "flli": "fratelli",
    "vill.": "villaggio",
    "vill": "villaggio",
    "q.re": "quartiere",
    "qre": "quartiere",
    "quart.": "quartiere",
    "fraz.": "frazione",
    "fraz": "frazione",
}

_CIVIC_RE = re.compile(
    r"(?:civico|civ\.?|n\.?|nr\.?|num\.?)\s*(\d+(?:\s*/?\s*[a-zA-Z])?)",
    re.IGNORECASE,
)
_TRAILING_CIVIC_RE = re.compile(r"\b(\d+(?:/[a-zA-Z])?)\b")

_PIAZZA_LOGGIA_PT = (45.5416, 10.2118)
_FLERO_TEST_PT = (45.48304, 10.17698)


def _point_in_ring(lat: float, lon: float, ring: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon check on (lat, lon) ring."""
    if len(ring) < 3:
        return False
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        yi, xi = ring[i]
        yj, xj = ring[j]
        if ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-18) + xi
        ):
            inside = not inside
        j = i
    return inside


def _is_in_comune_di_brescia(address: dict[str, Any]) -> bool:
    """Strictly verify Nominatim address belongs to municipality Brescia (ignoring county)."""
    if not isinstance(address, dict):
        return False
    muni = (
        address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("municipality")
        or ""
    ).strip().lower()
    return muni == "brescia"


@dataclass
class BresciaBoundary:
    """Administrative boundary polygon(s) for Comune di Brescia in (lat, lon) coords."""

    polygons: list[list[list[tuple[float, float]]]]
    _bbox: Optional[tuple[float, float, float, float]] = field(
        default=None, init=False, repr=False
    )

    def __post_init__(self) -> None:
        all_pts = [pt for poly in self.polygons for ring in poly for pt in ring]
        if all_pts:
            lats = [p[0] for p in all_pts]
            lons = [p[1] for p in all_pts]
            self._bbox = (min(lats), min(lons), max(lats), max(lons))

    def contains_point(self, lat: float, lon: float) -> bool:
        if self._bbox is None:
            return False
        min_lat, min_lon, max_lat, max_lon = self._bbox
        if not (min_lat <= lat <= max_lat and min_lon <= lon <= max_lon):
            return False
        for poly in self.polygons:
            if not poly:
                continue
            if _point_in_ring(lat, lon, poly[0]):
                if not any(_point_in_ring(lat, lon, hole) for hole in poly[1:]):
                    return True
        return False

    def contains_way(self, coords: list[tuple[float, float]]) -> bool:
        if not coords:
            return False
        return all(self.contains_point(lat, lon) for lat, lon in coords)

    def _passes_sanity_check(self) -> bool:
        return self.contains_point(*_PIAZZA_LOGGIA_PT) and not self.contains_point(
            *_FLERO_TEST_PT
        )

    @classmethod
    def from_geojson(cls, geojson: dict[str, Any]) -> "BresciaBoundary":
        gtype = (geojson or {}).get("type")
        raw_coords = (geojson or {}).get("coordinates") or []
        if gtype == "Polygon":
            poly_list = [raw_coords]
        elif gtype == "MultiPolygon":
            poly_list = list(raw_coords)
        else:
            return cls(polygons=[])

        polygons: list[list[list[tuple[float, float]]]] = []
        for poly in poly_list:
            rings: list[list[tuple[float, float]]] = []
            for ring in poly:
                # CRITICAL: GeoJSON coordinates are [lon, lat]; convert to (lat, lon)
                pts = [
                    (float(pt[1]), float(pt[0]))
                    for pt in ring
                    if isinstance(pt, (list, tuple)) and len(pt) >= 2
                ]
                if len(pts) >= 3:
                    rings.append(pts)
            if rings:
                polygons.append(rings)
        return cls(polygons=polygons)

    @classmethod
    def load_cache(cls, path: Optional[Path]) -> Optional["BresciaBoundary"]:
        if not path or not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("schema_version") != 1:
                return None
            polygons: list[list[list[tuple[float, float]]]] = []
            for poly in raw.get("polygons", []):
                rings = [[(float(pt[0]), float(pt[1])) for pt in ring] for ring in poly]
                if rings:
                    polygons.append(rings)
            boundary = cls(polygons=polygons)
            if boundary.polygons and boundary._passes_sanity_check():
                return boundary
        except Exception as exc:
            logger.warning("Failed reading boundary cache %s: %s", path, exc)
        return None

    def save_cache(self, path: Optional[Path]) -> None:
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "name": "Comune di Brescia",
            "polygons": [
                [[[round(la, 6), round(lo, 6)] for la, lo in ring] for ring in poly]
                for poly in self.polygons
            ],
        }
        path.write_text(
            json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    @classmethod
    def _fetch_from_nominatim(cls) -> Optional["BresciaBoundary"]:
        params = {
            "city": "Brescia",
            "county": "Brescia",
            "country": "Italy",
            "format": "jsonv2",
            "polygon_geojson": "1",
            "addressdetails": "1",
            "limit": "5",
        }
        url = f"{NOMINATIM_ENDPOINT}?{urlencode(params)}"
        if requests is not None:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
            resp.raise_for_status()
            results = resp.json()
        else:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as r:  # nosec B310
                results = json.loads(r.read().decode("utf-8"))

        if not isinstance(results, list):
            return None
        for item in results:
            if not isinstance(item, dict) or item.get("osm_type") != "relation":
                continue
            cls_name = (item.get("category") or item.get("class") or "").lower()
            if cls_name != "boundary" or (item.get("type") or "").lower() != "administrative":
                continue
            geojson = item.get("geojson") or {}
            if geojson.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            boundary = cls.from_geojson(geojson)
            if boundary.polygons and boundary._passes_sanity_check():
                return boundary
        return None

    @classmethod
    def load_or_fetch(
        cls, cache_path: Optional[Path] = None, allow_network: bool = True
    ) -> Optional["BresciaBoundary"]:
        cached = cls.load_cache(cache_path)
        if cached is not None:
            return cached
        if not allow_network:
            return None
        try:
            fetched = cls._fetch_from_nominatim()
            if fetched is not None:
                if cache_path is not None:
                    fetched.save_cache(cache_path)
                logger.info(
                    "Loaded Comune di Brescia administrative boundary (%d polygon(s))",
                    len(fetched.polygons),
                )
                return fetched
        except Exception as exc:  # pragma: no cover - network path
            logger.warning("Failed fetching Comune di Brescia boundary: %s", exc)
        return None



@dataclass
class OsmWay:
    way_id: int
    name: str
    highway: str
    node_ids: list[int]
    coords: list[tuple[float, float]]
    oneway: Optional[str] = None
    junction: Optional[str] = None
    access: Optional[str] = None
    vehicle: Optional[str] = None
    motor_vehicle: Optional[str] = None
    motorcar: Optional[str] = None

    @property
    def is_drivable(self) -> bool:
        hw = (self.highway or "").lower()
        if hw in NON_VEHICULAR_HIGHWAYS:
            return False
        if (self.junction or "").lower() == "roundabout":
            return False
        for tag_val in (self.access, self.vehicle, self.motor_vehicle, self.motorcar):
            if (tag_val or "").strip().lower() in NON_PUBLIC_ACCESS_VALUES:
                return False
        return hw in ALLOWED_HIGHWAYS or not hw

    @property
    def is_oneway(self) -> bool:
        return (self.oneway or "").lower() in ("yes", "true", "1", "-1")


@dataclass
class ResolvedSegment:
    street_name: str
    polyline: str
    coords: list[tuple[float, float]]
    direction: DirectionType
    length_meters: float


def normalize_street_name(name: str) -> str:
    """Normalize Italian street names for fuzzy matching against OSM tags."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", name)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.lower().replace("’", "'").replace("'", " ")
    tokens = []
    for raw_tok in s.split():
        cleaned = raw_tok.strip(",;:()")
        if not cleaned:
            continue
        expanded = _PREFIX_EXPANSIONS.get(cleaned, cleaned.rstrip("."))
        tokens.append(expanded)
    return " ".join(tokens)


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in meters between two WGS84 points."""
    r = 6371000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(dlambda / 2.0) ** 2)
    )
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def polyline_length_meters(coords: list[tuple[float, float]]) -> float:
    """Total path length in meters of a sequence of (lat, lon) coordinates."""
    if len(coords) < 2:
        return 0.0
    return sum(
        haversine_meters(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
        for i in range(len(coords) - 1)
    )


def format_polyline(coords: list[tuple[float, float]]) -> str:
    """Format coordinates as space-separated lat lon pairs with 6 decimal digits."""
    return " ".join(f"{lat:.6f} {lon:.6f}" for lat, lon in coords)


def _cumulative_distances(coords: list[tuple[float, float]]) -> list[float]:
    dists = [0.0]
    for i in range(len(coords) - 1):
        dists.append(
            dists[-1]
            + haversine_meters(
                coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1]
            )
        )
    return dists


def project_point_onto_polyline(
    point: tuple[float, float], coords: list[tuple[float, float]]
) -> tuple[float, tuple[float, float]]:
    """Project (lat, lon) onto polyline, returning (distance_along_m, projected_point)."""
    if not coords:
        return 0.0, point
    if len(coords) == 1:
        return 0.0, coords[0]

    plat, plon = point
    ref_lat_rad = math.radians(plat)
    cos_lat = math.cos(ref_lat_rad) or 1.0
    cum = _cumulative_distances(coords)

    best_err = float("inf")
    best_along = 0.0
    best_pt = coords[0]

    for i in range(len(coords) - 1):
        ax, ay = coords[i][1] * cos_lat, coords[i][0]
        bx, by = coords[i + 1][1] * cos_lat, coords[i + 1][0]
        px, py = plon * cos_lat, plat
        dx, dy = bx - ax, by - ay
        denom = dx * dx + dy * dy
        if denom == 0:
            t = 0.0
        else:
            t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
        proj_lat = coords[i][0] + t * (coords[i + 1][0] - coords[i][0])
        proj_lon = coords[i][1] + t * (coords[i + 1][1] - coords[i][1])
        err = haversine_meters(plat, plon, proj_lat, proj_lon)
        if err < best_err:
            best_err = err
            seg_len = cum[i + 1] - cum[i]
            best_along = cum[i] + t * seg_len
            best_pt = (proj_lat, proj_lon)

    return best_along, best_pt


def _interpolate_at_distance(
    coords: list[tuple[float, float]], cum: list[float], dist_m: float
) -> tuple[float, float]:
    if dist_m <= 0.0:
        return coords[0]
    if dist_m >= cum[-1]:
        return coords[-1]
    for i in range(len(coords) - 1):
        if cum[i] <= dist_m <= cum[i + 1]:
            span = cum[i + 1] - cum[i]
            t = 0.0 if span == 0 else (dist_m - cum[i]) / span
            return (
                coords[i][0] + t * (coords[i + 1][0] - coords[i][0]),
                coords[i][1] + t * (coords[i + 1][1] - coords[i][1]),
            )
    return coords[-1]


def slice_polyline_by_distance(
    coords: list[tuple[float, float]], start_m: float, end_m: float
) -> list[tuple[float, float]]:
    """Extract sub-polyline between start_m and end_m preserving intermediate vertices."""
    if len(coords) < 2:
        return list(coords)
    cum = _cumulative_distances(coords)
    total = cum[-1]
    reverse = start_m > end_m
    lo = max(0.0, min(start_m, end_m))
    hi = min(total, max(start_m, end_m))
    if hi - lo < 1e-3:
        pt = _interpolate_at_distance(coords, cum, lo)
        return [pt]

    result: list[tuple[float, float]] = [_interpolate_at_distance(coords, cum, lo)]
    for i, d in enumerate(cum):
        if lo < d < hi:
            if haversine_meters(result[-1][0], result[-1][1], coords[i][0], coords[i][1]) > 0.5:
                result.append(coords[i])
    end_pt = _interpolate_at_distance(coords, cum, hi)
    if haversine_meters(result[-1][0], result[-1][1], end_pt[0], end_pt[1]) > 0.5:
        result.append(end_pt)
    if len(result) == 1:
        result.append(end_pt)
    return list(reversed(result)) if reverse else result


def ensure_min_length(
    coords: list[tuple[float, float]],
    center_m: float,
    min_len: float = DEFAULT_EXPAND_MIN_METERS,
) -> list[tuple[float, float]]:
    """Expand a point/short stretch along the same street to at least min_len meters."""
    total = polyline_length_meters(coords)
    if total <= min_len:
        return list(coords)
    half = min_len / 2.0
    lo = max(0.0, center_m - half)
    hi = min(total, lo + min_len)
    if hi - lo < min_len:
        lo = max(0.0, hi - min_len)
    return slice_polyline_by_distance(coords, lo, hi)


def split_polyline_max_length(
    coords: list[tuple[float, float]], max_len: float = 19000.0
) -> list[list[tuple[float, float]]]:
    """Split a polyline exceeding max_len meters into compliant chunks."""
    total = polyline_length_meters(coords)
    if total <= max_len:
        return [list(coords)]
    chunks: list[list[tuple[float, float]]] = []
    pos = 0.0
    while pos < total:
        nxt = min(total, pos + max_len)
        sub = slice_polyline_by_distance(coords, pos, nxt)
        if polyline_length_meters(sub) >= MIN_POLYLINE_METERS:
            chunks.append(sub)
        pos = nxt
    return chunks or [list(coords)]


def inset_polyline_endpoints(
    coords: list[tuple[float, float]],
    inset_meters: float = ENDPOINT_INSET_METERS,
    min_remaining_meters: float = MIN_POLYLINE_METERS,
    *,
    inset_start: bool = True,
    inset_end: bool = True,
) -> list[tuple[float, float]]:
    """Trim polyline endpoints inward from intersection/name-change nodes while keeping >= min_remaining_meters."""
    total = polyline_length_meters(coords)
    sides = (1 if inset_start else 0) + (1 if inset_end else 0)
    if len(coords) < 2 or total <= min_remaining_meters or sides == 0:
        return list(coords)
    eff = min(inset_meters, total * 0.15, (total - min_remaining_meters) / sides)
    if eff < 1.0:
        return list(coords)
    lo = eff if inset_start else 0.0
    hi = (total - eff) if inset_end else total
    return slice_polyline_by_distance(coords, lo, hi)


def densify_polyline(
    coords: list[tuple[float, float]],
    max_hop_meters: float = MAX_POLYLINE_HOP_METERS,
) -> list[tuple[float, float]]:
    """Insert linearly interpolated vertices on hops longer than max_hop_meters."""
    if len(coords) < 2 or max_hop_meters <= 0:
        return list(coords)
    out: list[tuple[float, float]] = [coords[0]]
    for i in range(len(coords) - 1):
        a, b = coords[i], coords[i + 1]
        d = haversine_meters(a[0], a[1], b[0], b[1])
        if d > max_hop_meters:
            steps = math.ceil(d / max_hop_meters)
            for k in range(1, steps):
                t = k / steps
                out.append((a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])))
        out.append(b)
    return out


def _split_closed_loop_polyline(
    coords: list[tuple[float, float]],
    min_loop_len: float = LOOP_SPLIT_MIN_METERS,
    max_endpoint_gap: float = LOOP_SPLIT_MAX_GAP_METERS,
) -> list[list[tuple[float, float]]]:
    """Split near-closed loop polylines into two open halves to avoid Waze start/end snapping confusion."""
    if len(coords) < 2:
        return [list(coords)]
    total = polyline_length_meters(coords)
    se = haversine_meters(coords[0][0], coords[0][1], coords[-1][0], coords[-1][1])
    if total >= min_loop_len and se <= max_endpoint_gap:
        mid = total / 2.0
        return [
            slice_polyline_by_distance(coords, 0.0, mid),
            slice_polyline_by_distance(coords, mid, total),
        ]
    return [list(coords)]


def _boundary_endpoint_coords(ways: list[OsmWay]) -> list[tuple[float, float]]:
    """Return coordinates of external road endpoints, oneway/two-way transitions, or opposing oneway junctions."""
    deg: Counter[int] = Counter()
    ow_in: Counter[int] = Counter()
    ow_out: Counter[int] = Counter()
    ow_by_node: dict[int, set[bool]] = {}
    coord_by_node: dict[int, tuple[float, float]] = {}
    for w in ways:
        nw = _normalize_way_direction(w)
        if not nw.node_ids or not nw.coords:
            continue
        u, v = nw.node_ids[0], nw.node_ids[-1]
        deg[u] += 1
        deg[v] += 1
        coord_by_node[u] = nw.coords[0]
        coord_by_node[v] = nw.coords[-1]
        ow_by_node.setdefault(u, set()).add(nw.is_oneway)
        ow_by_node.setdefault(v, set()).add(nw.is_oneway)
        if nw.is_oneway:
            ow_out[u] += 1
            ow_in[v] += 1
    return [
        coord_by_node[nid]
        for nid, cnt in deg.items()
        if cnt == 1
        or len(ow_by_node[nid]) > 1
        or (ow_in[nid] == 0 and ow_out[nid] >= 2)
        or (ow_out[nid] == 0 and ow_in[nid] >= 2)
    ]


def _near_any_point(
    pt: tuple[float, float], refs: list[tuple[float, float]], tol_m: float = 5.0
) -> bool:
    return any(haversine_meters(pt[0], pt[1], r[0], r[1]) <= tol_m for r in refs)


def _split_chain_by_oneway(
    chain: list[OsmWay], default_direction: DirectionType
) -> list[tuple[list[tuple[float, float]], DirectionType]]:
    """Split a stitched way chain into homogeneous oneway/two-way runs, bridging short two-way stubs."""
    if not chain:
        return []
    runs: list[list[Any]] = []
    for w in chain:
        if runs and runs[-1][0] == w.is_oneway:
            runs[-1][1].append(w)
        else:
            runs.append([w.is_oneway, [w]])

    merged: list[list[Any]] = []
    for i, (is_ow, ws) in enumerate(runs):
        rlen = polyline_length_meters(_chain_coords(ws))
        if (
            not is_ow
            and rlen < ONEWAY_BRIDGE_MAX_METERS
            and merged
            and merged[-1][0] is True
            and i + 1 < len(runs)
            and runs[i + 1][0] is True
        ):
            merged[-1][1].extend(ws)
            continue
        if merged and merged[-1][0] == is_ow:
            merged[-1][1].extend(ws)
        else:
            merged.append([is_ow, list(ws)])

    out: list[tuple[list[tuple[float, float]], DirectionType]] = []
    for is_ow, ws in merged:
        c = _chain_coords(ws)
        if polyline_length_meters(c) >= MIN_POLYLINE_METERS:
            out.append((c, "ONE_DIRECTION" if is_ow else default_direction))
    if out:
        return out
    fallback_dir: DirectionType = (
        "ONE_DIRECTION" if all(w.is_oneway for w in chain) else default_direction
    )
    return [(_chain_coords(chain), fallback_dir)]


def _bearing_deg(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Initial compass bearing in degrees [0, 360) from (lat, lon) a to b."""
    lat1, lon1 = math.radians(a[0]), math.radians(a[1])
    lat2, lon2 = math.radians(b[0]), math.radians(b[1])
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _angle_diff_deg(a: float, b: float) -> float:
    """Smallest angular difference in degrees [0, 180]."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _min_distance_to_ways(pt: tuple[float, float], ways: list[OsmWay]) -> float:
    """Minimum perpendicular/projected distance in meters from pt to any way in ways."""
    best = float("inf")
    for w in ways:
        if not w.coords:
            continue
        _, proj = project_point_onto_polyline(pt, w.coords)
        d = haversine_meters(pt[0], pt[1], proj[0], proj[1])
        if d < best:
            best = d
    return best


_CONTROSTRADA_RE = re.compile(r"\b(?:controstrad[ae]|controvial[ei])\b", re.IGNORECASE)
_CARDINAL_BEARINGS = (
    ("nord-est", 45.0),
    ("nordest", 45.0),
    ("sud-est", 135.0),
    ("sudest", 135.0),
    ("sud-ovest", 225.0),
    ("sudovest", 225.0),
    ("nord-ovest", 315.0),
    ("nordovest", 315.0),
    ("est-ovest", 270.0),
    ("ovest-est", 90.0),
    ("nord-sud", 180.0),
    ("sud-nord", 0.0),
    ("nord", 0.0),
    ("est", 90.0),
    ("sud", 180.0),
    ("ovest", 270.0),
)
_DIR_FROM_TO_RE = re.compile(
    r"\bda\s+([^,.;]+?)\s+(?:verso|a|fino\s+a)\s+([^,.;]+)",
    re.IGNORECASE,
)
_DIR_TOWARD_RE = re.compile(
    r"\b(?:in\s+direzione|direzione|verso)\s+([^,.;]+)",
    re.IGNORECASE,
)


def _is_controstrada_request(measure: RoadMeasure) -> bool:
    haystack = " ".join(
        p
        for p in (
            measure.street_name,
            measure.short_description,
            measure.direction_description or "",
            measure.notes or "",
        )
        if p
    )
    return bool(_CONTROSTRADA_RE.search(haystack))


def _filter_controstrada_ways(ways: list[OsmWay]) -> tuple[list[OsmWay], str]:
    """Select secondary/service carriageway ways when an ordinance explicitly targets a controstrada."""
    if not ways:
        return [], "Controstrada non trovata su OSM"
    ranks = {HIGHWAY_RANK.get((w.highway or "").lower(), 4) for w in ways}
    if len(ranks) < 2:
        return (
            [],
            "Controstrada non distinguibile dalla carreggiata principale su OSM (verificare su WME)",
        )
    service_ways = [w for w in ways if (w.highway or "").lower() == "service"]
    if sum(polyline_length_meters(w.coords) for w in service_ways) >= MIN_POLYLINE_METERS:
        return service_ways, ""
    max_rank = max(ranks)
    lower = [w for w in ways if HIGHWAY_RANK.get((w.highway or "").lower(), 4) < max_rank]
    if lower:
        return lower, ""
    return (
        [],
        "Controstrada non distinguibile dalla carreggiata principale su OSM (verificare su WME)",
    )


def _way_coords_min_distance(c1: list[tuple[float, float]], c2: list[tuple[float, float]]) -> float:
    best = float("inf")
    for pt in c1:
        _, proj = project_point_onto_polyline(pt, c2)
        d = haversine_meters(pt[0], pt[1], proj[0], proj[1])
        if d < best:
            best = d
    for pt in c2:
        _, proj = project_point_onto_polyline(pt, c1)
        d = haversine_meters(pt[0], pt[1], proj[0], proj[1])
        if d < best:
            best = d
    return best


def _build_directed_oneway_chains(ways: list[OsmWay]) -> list[list[OsmWay]]:
    """Build direction-coherent chains of oneway ways without making U-turns at split/merge nodes."""
    ow = [_normalize_way_direction(w) for w in ways if w.is_oneway and len(w.node_ids) >= 2]
    if not ow:
        return []
    out_by_node: dict[int, list[int]] = {}
    in_by_node: dict[int, list[int]] = {}
    for idx, w in enumerate(ow):
        out_by_node.setdefault(w.node_ids[0], []).append(idx)
        in_by_node.setdefault(w.node_ids[-1], []).append(idx)

    # Prefer starting from source nodes (no compatible incoming oneway)
    def _has_smooth_pred(idx: int) -> bool:
        w = ow[idx]
        b_cur = _bearing_deg(w.coords[0], w.coords[-1])
        for p_idx in in_by_node.get(w.node_ids[0], []):
            if p_idx == idx:
                continue
            pw = ow[p_idx]
            if _angle_diff_deg(_bearing_deg(pw.coords[0], pw.coords[-1]), b_cur) <= 100.0:
                return True
        return False

    order = [i for i in range(len(ow)) if not _has_smooth_pred(i)]
    order.extend(i for i in range(len(ow)) if i not in order)

    used: set[int] = set()
    chains: list[list[OsmWay]] = []
    for start_idx in order:
        if start_idx in used:
            continue
        chain: list[OsmWay] = [ow[start_idx]]
        used.add(start_idx)
        while True:
            tail = chain[-1]
            tail_b = _bearing_deg(tail.coords[0], tail.coords[-1])
            tail_nid = tail.node_ids[-1]
            best_nxt: Optional[int] = None
            best_diff = 100.01
            for n_idx in out_by_node.get(tail_nid, []):
                if n_idx in used:
                    continue
                nw = ow[n_idx]
                diff = _angle_diff_deg(tail_b, _bearing_deg(nw.coords[0], nw.coords[-1]))
                if diff < best_diff:
                    best_diff = diff
                    best_nxt = n_idx
            if best_nxt is None:
                break
            chain.append(ow[best_nxt])
            used.add(best_nxt)
        chains.append(chain)
    return chains


def _detect_parallel_opposite_oneway_groups(
    ways: list[OsmWay],
) -> Optional[tuple[list[OsmWay], list[OsmWay]]]:
    """Detect a dual carriageway made of parallel opposite oneway chains within DUAL_CARRIAGEWAY_MAX_OFFSET_METERS."""
    chains = _build_directed_oneway_chains(ways)
    scored_chains: list[tuple[float, float, list[OsmWay], list[tuple[float, float]]]] = []
    for ch in chains:
        c = _chain_coords(ch)
        clen = polyline_length_meters(c)
        if clen >= MIN_POLYLINE_METERS and len(c) >= 2:
            scored_chains.append((clen, _bearing_deg(c[0], c[-1]), ch, c))
    if len(scored_chains) < 2:
        return None
    scored_chains.sort(key=lambda item: item[0], reverse=True)
    for i in range(len(scored_chains)):
        _, bi, chi, ci = scored_chains[i]
        for j in range(i + 1, len(scored_chains)):
            _, bj, chj, cj = scored_chains[j]
            if _angle_diff_deg(bi, bj) < 140.0:
                continue
            if _way_coords_min_distance(ci, cj) <= DUAL_CARRIAGEWAY_MAX_OFFSET_METERS:
                return chi, chj
    return None


def _parse_direction_target_bearing(
    index: "BresciaOsmIndex",
    direction_description: Optional[str],
    street_centroid: tuple[float, float],
) -> Optional[float]:
    """Infer target compass bearing from Italian direction_description text."""
    text = " ".join((direction_description or "").strip().split())
    if not text:
        return None

    m_ft = _DIR_FROM_TO_RE.search(text)
    if m_ft:
        from_txt = m_ft.group(1).strip()
        to_txt = m_ft.group(2).strip()
        _, w_from = index.find_street_ways(from_txt)
        _, w_to = index.find_street_ways(to_txt)
        if w_from and w_to:
            p_from = _component_centroid(w_from)
            p_to = _component_centroid(w_to)
            if haversine_meters(p_from[0], p_from[1], p_to[0], p_to[1]) >= 10.0:
                return _bearing_deg(p_from, p_to)

    low = text.lower()
    for token, deg in _CARDINAL_BEARINGS:
        if re.search(rf"(?<![a-z]){re.escape(token)}(?![a-z])", low):
            return deg

    m_tw = _DIR_TOWARD_RE.search(text)
    if m_tw:
        target_txt = m_tw.group(1).strip()
        _, w_target = index.find_street_ways(target_txt)
        if w_target:
            p_target = _component_centroid(w_target)
            if (
                haversine_meters(
                    street_centroid[0], street_centroid[1], p_target[0], p_target[1]
                )
                >= 10.0
            ):
                return _bearing_deg(street_centroid, p_target)

    return None


def _split_coords_by_oneway(
    coords: list[tuple[float, float]],
    ways: list[OsmWay],
    default_direction: DirectionType,
    *,
    target_bearing: Optional[float] = None,
) -> list[tuple[list[tuple[float, float]], DirectionType]]:
    """Split an arbitrary street coordinate sequence into homogeneous directional oneway/two-way runs."""
    if len(coords) < 2 or not ways:
        return [(list(coords), default_direction)]
    nways = [_normalize_way_direction(w) for w in ways]
    hop_info: list[tuple[bool, float]] = []
    for i in range(len(coords) - 1):
        a, b = coords[i], coords[i + 1]
        mid = ((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0)
        best_w: Optional[OsmWay] = None
        best_score = float("inf")
        best_aligned = 0.0
        for w in nways:
            _, proj = project_point_onto_polyline(mid, w.coords)
            err = haversine_meters(mid[0], mid[1], proj[0], proj[1])
            if err >= 25.0:
                continue
            aligned_cand = 0.0
            penalty = 0.0
            if w.is_oneway:
                da, _ = project_point_onto_polyline(a, w.coords)
                db, _ = project_point_onto_polyline(b, w.coords)
                aligned_cand = db - da
                if aligned_cand < -0.5:
                    penalty = 40.0
            score = err + penalty
            if score < best_score:
                best_score = score
                best_w = w
                best_aligned = aligned_cand
        is_ow = (
            bool(best_w.is_oneway)
            if best_w is not None
            else (default_direction == "ONE_DIRECTION")
        )
        aligned = best_aligned if (best_w is not None and best_w.is_oneway) else 0.0
        hop_info.append((is_ow, aligned))

    hop_keys: list[tuple[bool, int]] = []
    for is_ow, aligned in hop_info:
        if not is_ow:
            hop_keys.append((False, 0))
        elif abs(aligned) >= 0.5:
            hop_keys.append((True, 1 if aligned > 0 else -1))
        elif hop_keys and hop_keys[-1][0]:
            hop_keys.append((True, hop_keys[-1][1]))
        else:
            hop_keys.append((True, 0))
    for i in range(len(hop_keys) - 1, -1, -1):
        if hop_keys[i] == (True, 0):
            if i + 1 < len(hop_keys) and hop_keys[i + 1][0] and hop_keys[i + 1][1] != 0:
                hop_keys[i] = hop_keys[i + 1]
            else:
                hop_keys[i] = (True, 1)

    runs: list[list[Any]] = []
    for i, ((_, aligned), run_key) in enumerate(zip(hop_info, hop_keys)):
        if runs and runs[-1][0] == run_key:
            runs[-1][1].append(coords[i + 1])
            runs[-1][2] += aligned
        else:
            runs.append([run_key, [coords[i], coords[i + 1]], aligned])

    merged: list[list[Any]] = []
    for i, (run_key, pts, align_sum) in enumerate(runs):
        rlen = polyline_length_meters(pts)
        is_ow = run_key[0]
        if (
            not is_ow
            and rlen < ONEWAY_BRIDGE_MAX_METERS
            and merged
            and merged[-1][0][0] is True
            and i + 1 < len(runs)
            and runs[i + 1][0] == merged[-1][0]
        ):
            merged[-1][1].extend(pts[1:])
            merged[-1][2] += align_sum
            continue
        if merged and merged[-1][0] == run_key:
            merged[-1][1].extend(pts[1:])
            merged[-1][2] += align_sum
        else:
            merged.append([run_key, list(pts), align_sum])

    out: list[tuple[list[tuple[float, float]], DirectionType]] = []
    for (is_ow, sign), pts, align_sum in merged:
        if polyline_length_meters(pts) >= MIN_POLYLINE_METERS:
            if is_ow and (sign < 0 or align_sum < 0):
                pts = list(reversed(pts))
            elif (
                not is_ow
                and default_direction == "ONE_DIRECTION"
                and target_bearing is not None
                and len(pts) >= 2
                and _angle_diff_deg(_bearing_deg(pts[0], pts[-1]), target_bearing) > 90.0
            ):
                pts = list(reversed(pts))
            out.append((pts, "ONE_DIRECTION" if is_ow else default_direction))
    return out or [(list(coords), default_direction)]


def _normalize_way_direction(way: OsmWay) -> OsmWay:
    """If OSM way has oneway=-1, reverse nodes and coords so forward order matches traffic."""
    if (way.oneway or "").strip() == "-1":
        return OsmWay(
            way_id=way.way_id,
            name=way.name,
            highway=way.highway,
            node_ids=list(reversed(way.node_ids)),
            coords=list(reversed(way.coords)),
            oneway="yes",
            junction=way.junction,
            access=way.access,
            vehicle=way.vehicle,
            motor_vehicle=way.motor_vehicle,
            motorcar=way.motorcar,
        )
    return way


def _stitch_single_chain(
    norm_ways: list[OsmWay], start_idx: int, node_to_ways: dict[int, list[int]]
) -> tuple[list[OsmWay], set[int]]:
    used = {start_idx}
    chain: list[OsmWay] = [norm_ways[start_idx]]
    extended = True
    while extended and len(used) < len(norm_ways):
        extended = False
        head_node = chain[0].node_ids[0]
        tail_node = chain[-1].node_ids[-1]

        for idx in node_to_ways.get(tail_node, []):
            if idx in used:
                continue
            cand = norm_ways[idx]
            if cand.node_ids[0] == tail_node:
                chain.append(cand)
                used.add(idx)
                extended = True
                break
            if cand.node_ids[-1] == tail_node and not cand.is_oneway:
                chain.append(
                    OsmWay(
                        way_id=cand.way_id,
                        name=cand.name,
                        highway=cand.highway,
                        node_ids=list(reversed(cand.node_ids)),
                        coords=list(reversed(cand.coords)),
                        oneway=cand.oneway,
                        junction=cand.junction,
                        access=cand.access,
                        vehicle=cand.vehicle,
                        motor_vehicle=cand.motor_vehicle,
                        motorcar=cand.motorcar,
                    )
                )
                used.add(idx)
                extended = True
                break

        if extended:
            continue

        for idx in node_to_ways.get(head_node, []):
            if idx in used:
                continue
            cand = norm_ways[idx]
            if cand.node_ids[-1] == head_node:
                chain.insert(0, cand)
                used.add(idx)
                extended = True
                break
            if cand.node_ids[0] == head_node and not cand.is_oneway:
                chain.insert(
                    0,
                    OsmWay(
                        way_id=cand.way_id,
                        name=cand.name,
                        highway=cand.highway,
                        node_ids=list(reversed(cand.node_ids)),
                        coords=list(reversed(cand.coords)),
                        oneway=cand.oneway,
                        junction=cand.junction,
                        access=cand.access,
                        vehicle=cand.vehicle,
                        motor_vehicle=cand.motor_vehicle,
                        motorcar=cand.motorcar,
                    ),
                )
                used.add(idx)
                extended = True
                break

    return chain, used


def _stitch_ways_longest_chain(ways: list[OsmWay]) -> list[OsmWay]:
    """Order connected ways along a single street into the longest continuous path."""
    if not ways:
        return []
    norm_ways = [_normalize_way_direction(w) for w in ways]
    if len(norm_ways) == 1:
        return norm_ways

    node_to_ways: dict[int, list[int]] = {}
    for idx, w in enumerate(norm_ways):
        for nid in w.node_ids:
            node_to_ways.setdefault(nid, []).append(idx)

    endpoint_starts = [
        idx
        for idx, w in enumerate(norm_ways)
        if len(node_to_ways.get(w.node_ids[0], [])) == 1
        or len(node_to_ways.get(w.node_ids[-1], [])) == 1
    ]
    candidate_starts = endpoint_starts if endpoint_starts else list(range(len(norm_ways)))
    if len(norm_ways) <= 40:
        for idx in range(len(norm_ways)):
            if idx not in candidate_starts:
                candidate_starts.append(idx)

    best_chain: list[OsmWay] = [norm_ways[0]]
    best_len = -1.0
    covered_anywhere: set[int] = set()

    for start_idx in candidate_starts:
        chain, used = _stitch_single_chain(norm_ways, start_idx, node_to_ways)
        covered_anywhere |= used
        clen = polyline_length_meters(_chain_coords(chain))
        if clen > best_len:
            best_len = clen
            best_chain = chain

    # Ensure isolated components are also checked if candidate_starts only had endpoints of one component
    for idx in range(len(norm_ways)):
        if idx not in covered_anywhere:
            chain, used = _stitch_single_chain(norm_ways, idx, node_to_ways)
            covered_anywhere |= used
            clen = polyline_length_meters(_chain_coords(chain))
            if clen > best_len:
                best_len = clen
                best_chain = chain

    return best_chain


def _chain_coords(chain: list[OsmWay]) -> list[tuple[float, float]]:
    coords: list[tuple[float, float]] = []
    for w in chain:
        for pt in w.coords:
            if not coords or haversine_meters(coords[-1][0], coords[-1][1], pt[0], pt[1]) > 0.2:
                coords.append(pt)
    return coords


def _find_path_between_nodes(
    ways: list[OsmWay], start_nid: int, end_nid: int
) -> Optional[list[tuple[float, float]]]:
    """Find shortest path along a street's node graph between two intersection nodes."""
    adj: dict[int, list[tuple[int, tuple[float, float], bool]]] = {}
    node_coord: dict[int, tuple[float, float]] = {}
    for w in ways:
        nw = _normalize_way_direction(w)
        for nid, pt in zip(nw.node_ids, nw.coords):
            node_coord[nid] = pt
        for i in range(len(nw.node_ids) - 1):
            u, v = nw.node_ids[i], nw.node_ids[i + 1]
            adj.setdefault(u, []).append((v, nw.coords[i + 1], nw.is_oneway))
            if not nw.is_oneway:
                adj.setdefault(v, []).append((u, nw.coords[i], False))

    if start_nid not in node_coord or end_nid not in node_coord:
        return None
    if start_nid == end_nid:
        return [node_coord[start_nid]]

    # Try directed first, then undirected if landmarks were given opposite to oneway
    for respect_oneway in (True, False):
        q: deque[int] = deque([start_nid])
        parent: dict[int, Optional[int]] = {start_nid: None}
        while q:
            cur = q.popleft()
            if cur == end_nid:
                path_nodes: list[int] = []
                p: Optional[int] = cur
                while p is not None:
                    path_nodes.append(p)
                    p = parent[p]
                path_nodes.reverse()
                pts = [node_coord[n] for n in path_nodes]
                if not respect_oneway and any(_normalize_way_direction(w).is_oneway for w in ways):
                    pts.reverse()
                return pts
            for nxt, _, is_ow in adj.get(cur, []):
                if nxt not in parent:
                    parent[nxt] = cur
                    q.append(nxt)
            if not respect_oneway:
                for u, edges in adj.items():
                    for v, _, _ in edges:
                        if v == cur and u not in parent:
                            parent[u] = cur
                            q.append(u)
    return None


_STREET_PREFIXES_FOR_SEARCH = (
    "piazzale ",
    "piazza ",
    "p.zza ",
    "p.za ",
    "p.le ",
    "viale ",
    "v.le ",
    "via ",
    "corso ",
    "c.so ",
    "largo ",
    "l.go ",
    "vicolo ",
    "strada ",
    "tangenziale ",
    "galleria ",
)

_WAY_PREFIXES = frozenset(
    {
        "via",
        "viale",
        "corso",
        "piazza",
        "piazzale",
        "largo",
        "vicolo",
        "strada",
        "tangenziale",
        "galleria",
    }
)

_ITALIAN_STOPWORDS = frozenset(
    {
        "di",
        "del",
        "della",
        "dello",
        "dei",
        "degli",
        "delle",
        "dell",
        "da",
        "dal",
        "dalla",
        "dallo",
        "dai",
        "dagli",
        "dalle",
        "dall",
        "al",
        "alla",
        "allo",
        "ai",
        "agli",
        "alle",
        "all",
        "in",
        "nel",
        "nella",
        "nello",
        "nei",
        "negli",
        "nelle",
        "nell",
        "su",
        "sul",
        "sulla",
        "sullo",
        "sui",
        "sugli",
        "sulle",
        "sull",
        "per",
        "con",
        "a",
        "e",
        "ed",
        "o",
        "d",
        "l",
        "il",
        "lo",
        "la",
        "i",
        "gli",
        "le",
        "san",
        "santa",
        "santo",
        "santi",
        "sant",
        "ss",
        "fratelli",
        "f",
        "lli",
        "nuova",
        "vecchia",
        "nord",
        "sud",
        "est",
        "ovest",
    }
)

_DISTRICT_GENERIC_WORDS = frozenset(
    {
        "villaggio",
        "vill",
        "quartiere",
        "qre",
        "quart",
        "re",
        "frazione",
        "fraz",
        "localita",
        "località",
        "loc",
    }
)

_ITALIAN_ORDINALS = frozenset(
    {
        "prima",
        "seconda",
        "terza",
        "quarta",
        "quinta",
        "sesta",
        "settima",
        "ottava",
        "nona",
        "decima",
        "undicesima",
        "dodicesima",
        "tredicesima",
        "quattordicesima",
        "quindicesima",
        "sedicesima",
        "diciassettesima",
        "diciottesima",
        "diciannovesima",
        "ventesima",
    }
)

_DISTRICT_NO_TYPO = frozenset(
    {
        "villaggio",
        "quartiere",
        "frazione",
        "badia",
        "sereno",
        "prealpino",
        "buffalora",
        "abba",
        "violino",
        "famiglia",
        *_ITALIAN_ORDINALS,
    }
)

_QUERY_TOKEN_EXPANSIONS = {
    **_PREFIX_EXPANSIONS,
    "vill.": "Villaggio",
    "vill": "Villaggio",
    "fraz.": "Frazione",
    "fraz": "Frazione",
    "loc.": "Località",
    "q.re": "Quartiere",
    "qre": "Quartiere",
    "quart.": "Quartiere",
}


def _extract_overpass_keyword(name: str) -> Optional[str]:
    """Extract a single Overpass-safe regex keyword (no backslashes or spaces)."""
    s = " ".join((name or "").strip().split())
    if not s or _CIVIC_RE.search(s) or _TRAILING_CIVIC_RE.fullmatch(s):
        return None
    if "/" in s:
        s = s.split("/", 1)[0].strip()
    low = s.lower()
    for pref in _STREET_PREFIXES_FOR_SEARCH:
        if low.startswith(pref):
            s = s[len(pref) :].strip()
            break
    # Drop leading initials like "G. " or "S. " so "Via G. Matteotti" -> "Matteotti"
    s = re.sub(r"^(?:[A-Za-z]\.\s+)+", "", s).strip()
    raw_tokens = re.findall(r"[A-Za-zÀ-Úà-ú0-9]+", s)
    candidates = [
        tok
        for tok in raw_tokens
        if len(tok) >= 2
        and tok.lower() not in _ITALIAN_STOPWORDS
        and tok.lower() not in _DISTRICT_GENERIC_WORDS
    ]
    if not candidates:
        candidates = [
            tok
            for tok in raw_tokens
            if len(tok) >= 2 and tok.lower() not in _DISTRICT_GENERIC_WORDS
        ]
    chosen: Optional[str] = None
    ordinal_tokens = [tok for tok in candidates if tok.lower() in _ITALIAN_ORDINALS]
    if ordinal_tokens:
        chosen = ordinal_tokens[0]
    else:
        long_tokens = [tok for tok in candidates if len(tok) >= 4]
        if long_tokens:
            chosen = max(long_tokens, key=len)
        else:
            med_tokens = [tok for tok in candidates if len(tok) >= 3]
            if med_tokens:
                chosen = max(med_tokens, key=len)
    if not chosen:
        return None
    safe = "".join(ch if (ch.isascii() and ch.isalnum()) else "." for ch in chosen)
    return safe if len(safe) >= 3 else None


# Preserve legacy symbol name used in unit tests
_extract_core_street_term = _extract_overpass_keyword


def _coord_to_node_id(lat: float, lon: float) -> int:
    """Create a deterministic synthetic OSM node ID from rounded coordinates for GeoJSON stitching."""
    return int(round(lat * 1_000_000)) * 1_000_000_000 + int(round(lon * 1_000_000))


def _expand_abbreviations_for_query(street: str) -> str:
    tokens = []
    for raw_tok in (street or "").split():
        low = raw_tok.lower().strip(",;:")
        repl = _QUERY_TOKEN_EXPANSIONS.get(low)
        if repl:
            tokens.append(repl.capitalize() if repl.islower() else repl)
        else:
            tokens.append(raw_tok)
    return " ".join(tokens).strip()


def _parse_street_parts(norm_str: str) -> tuple[str, set[str], set[str]]:
    tokens = norm_str.split()
    if not tokens:
        return "", set(), set()
    if tokens[0] in _WAY_PREFIXES:
        prefix = tokens[0]
        rest = tokens[1:]
    else:
        prefix = ""
        rest = tokens
    initials = {t for t in rest if len(t) == 1 and t.isalpha()}
    core_tokens = {t for t in rest if len(t) > 1 and t not in _ITALIAN_STOPWORDS}
    if not core_tokens:
        core_tokens = {t for t in rest if len(t) > 1}
    return prefix, core_tokens, initials


def _prefixes_compatible(p1: str, p2: str) -> bool:
    if not p1 or not p2 or p1 == p2:
        return True
    if {p1, p2} <= {"piazza", "piazzale"}:
        return True
    return False


def _starts_with_street_prefix(text: str) -> bool:
    norm = normalize_street_name(text)
    if not norm:
        return False
    first = norm.split()[0]
    return first in _WAY_PREFIXES


def _connected_way_components(ways: list[OsmWay]) -> list[list[OsmWay]]:
    if len(ways) <= 1:
        return [list(ways)] if ways else []
    node_to_ways: dict[int, list[int]] = {}
    for idx, w in enumerate(ways):
        for nid in w.node_ids:
            node_to_ways.setdefault(nid, []).append(idx)
    seen: set[int] = set()
    components: list[list[OsmWay]] = []
    for idx in range(len(ways)):
        if idx in seen:
            continue
        q: deque[int] = deque([idx])
        seen.add(idx)
        comp: list[OsmWay] = []
        while q:
            cur = q.popleft()
            comp.append(ways[cur])
            for nid in ways[cur].node_ids:
                for nb in node_to_ways.get(nid, []):
                    if nb not in seen:
                        seen.add(nb)
                        q.append(nb)
        components.append(comp)
    return components


def _component_centroid(comp: list[OsmWay]) -> tuple[float, float]:
    pts = [pt for w in comp for pt in w.coords]
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


@dataclass
class BresciaOsmIndex:
    """In-memory index of named OSM drivable ways strictly inside Comune di Brescia."""

    ways_by_norm_name: dict[str, list[OsmWay]] = field(default_factory=dict)
    _nominatim_cache: dict[str, Optional[tuple[float, float]]] = field(default_factory=dict)
    _last_nominatim_ts: float = 0.0
    allow_network_geocode: bool = True
    boundary: Optional[BresciaBoundary] = None
    cache_hits: int = 0
    overpass_ways_loaded: int = 0
    nominatim_ways_loaded: int = 0
    network_errors: list[str] = field(default_factory=list)
    _nominatim_street_attempted: set[str] = field(default_factory=set)

    @property
    def had_network_errors(self) -> bool:
        return bool(self.network_errors)

    @property
    def total_ways(self) -> int:
        return sum(len(v) for v in self.ways_by_norm_name.values())

    def _record_network_error(self, message: str) -> None:
        if len(self.network_errors) < 5:
            self.network_errors.append(message[:180])

    @classmethod
    def from_ways(
        cls,
        ways: list[OsmWay],
        allow_network_geocode: bool = True,
        boundary: Optional[BresciaBoundary] = None,
    ) -> "BresciaOsmIndex":
        idx = cls(allow_network_geocode=allow_network_geocode, boundary=boundary)
        idx.add_ways(ways)
        return idx

    def add_ways(self, ways: list[OsmWay]) -> None:
        seen_ids = {
            w.way_id for lst in self.ways_by_norm_name.values() for w in lst
        }
        for w in ways:
            if not w.name or not w.is_drivable or w.way_id in seen_ids:
                continue
            if self.boundary is not None and not self.boundary.contains_way(w.coords):
                continue
            norm = normalize_street_name(w.name)
            if norm:
                self.ways_by_norm_name.setdefault(norm, []).append(_normalize_way_direction(w))
                seen_ids.add(w.way_id)

    def load_cache(self, path: Optional[Path]) -> int:
        if not path or not path.exists():
            return 0
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed reading OSM cache %s: %s", path, exc)
            return 0
        if raw.get("schema_version") != 2 or raw.get("scope") != "comune_di_brescia_admin8":
            logger.info("Ignoring unscoped/outdated OSM cache %s", path)
            return 0
        loaded: list[OsmWay] = []
        for item in raw.get("ways", []):
            try:
                loaded.append(
                    OsmWay(
                        way_id=int(item["way_id"]),
                        name=str(item["name"]),
                        highway=str(item.get("highway", "")),
                        node_ids=[int(n) for n in item["node_ids"]],
                        coords=[(float(pt[0]), float(pt[1])) for pt in item["coords"]],
                        oneway=item.get("oneway"),
                        junction=item.get("junction"),
                        access=item.get("access"),
                        vehicle=item.get("vehicle"),
                        motor_vehicle=item.get("motor_vehicle"),
                        motorcar=item.get("motorcar"),
                    )
                )
            except Exception:
                continue
        before = self.total_ways
        self.add_ways(loaded)
        added = self.total_ways - before
        self.cache_hits += added
        return added

    def save_cache(self, path: Optional[Path]) -> None:
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        all_ways: list[dict[str, Any]] = []
        seen: set[int] = set()
        for key in sorted(self.ways_by_norm_name.keys()):
            for w in self.ways_by_norm_name[key]:
                if w.way_id in seen:
                    continue
                seen.add(w.way_id)
                entry: dict[str, Any] = {
                    "way_id": w.way_id,
                    "name": w.name,
                    "highway": w.highway,
                    "oneway": w.oneway,
                    "junction": w.junction,
                    "node_ids": w.node_ids,
                    "coords": [[round(lat, 6), round(lon, 6)] for lat, lon in w.coords],
                }
                for field_name in ("access", "vehicle", "motor_vehicle", "motorcar"):
                    val = getattr(w, field_name)
                    if val is not None:
                        entry[field_name] = val
                all_ways.append(entry)
        payload = {
            "schema_version": 2,
            "scope": "comune_di_brescia_admin8",
            "ways": all_ways,
        }
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def refresh_street_from_osm_api(
        self,
        street_name: str,
        *,
        http_get_json: Optional[Callable[[str, float], dict[str, Any]]] = None,
    ) -> int:
        """Refresh a cached street's ways directly from live OSM API v0.6."""
        _, existing_ways = self.find_street_ways(street_name)
        if not existing_ways:
            return 0
        target_ids = sorted({w.way_id for w in existing_ways})
        target_id_set = set(target_ids)
        fetcher = http_get_json or _get_json_ipv4_safe

        try:
            ways_url = (
                "https://api.openstreetmap.org/api/0.6/ways.json?ways="
                + ",".join(str(wid) for wid in target_ids)
            )
            ways_data = fetcher(ways_url, 20.0)
        except Exception as exc:
            logger.warning("OSM API ways refresh failed for %s: %s", street_name, exc)
            self._record_network_error(f"OSM API ways error for {street_name}: {exc}")
            return 0

        way_elements = [
            el
            for el in (ways_data.get("elements") or [])
            if isinstance(el, dict) and el.get("type") == "way" and el.get("nodes")
        ]
        if not way_elements:
            return 0

        needed_nids = sorted(
            {int(n) for el in way_elements for n in (el.get("nodes") or [])}
        )
        node_coords: dict[int, tuple[float, float]] = {}
        try:
            for i in range(0, len(needed_nids), 400):
                batch = needed_nids[i : i + 400]
                nodes_url = (
                    "https://api.openstreetmap.org/api/0.6/nodes.json?nodes="
                    + ",".join(str(n) for n in batch)
                )
                nodes_data = fetcher(nodes_url, 20.0)
                for el in nodes_data.get("elements") or []:
                    if (
                        isinstance(el, dict)
                        and el.get("type") == "node"
                        and "lat" in el
                        and "lon" in el
                    ):
                        node_coords[int(el["id"])] = (float(el["lat"]), float(el["lon"]))
        except Exception as exc:
            logger.warning("OSM API nodes refresh failed for %s: %s", street_name, exc)
            self._record_network_error(f"OSM API nodes error for {street_name}: {exc}")
            return 0

        fresh_ways: list[OsmWay] = []
        for el in way_elements:
            nids = [int(n) for n in (el.get("nodes") or [])]
            if len(nids) < 2 or not all(n in node_coords for n in nids):
                continue
            coords = [node_coords[n] for n in nids]
            tags = el.get("tags") or {}
            way = OsmWay(
                way_id=int(el["id"]),
                name=str(tags.get("name", "") or "").strip(),
                highway=str(tags.get("highway", "") or "").strip(),
                node_ids=nids,
                coords=coords,
                oneway=tags.get("oneway"),
                junction=tags.get("junction"),
                access=tags.get("access"),
                vehicle=tags.get("vehicle"),
                motor_vehicle=tags.get("motor_vehicle"),
                motorcar=tags.get("motorcar"),
            )
            if not way.name or not way.is_drivable:
                continue
            if self.boundary is not None and not self.boundary.contains_way(way.coords):
                continue
            fresh_ways.append(way)

        if not fresh_ways:
            logger.warning("No valid refreshed OSM ways decoded for %s", street_name)
            return 0

        for key in list(self.ways_by_norm_name.keys()):
            remaining = [
                w for w in self.ways_by_norm_name[key] if w.way_id not in target_id_set
            ]
            if remaining:
                self.ways_by_norm_name[key] = remaining
            else:
                del self.ways_by_norm_name[key]

        self.add_ways(fresh_ways)
        logger.info("Refreshed %d live OSM ways for %s", len(fresh_ways), street_name)
        return len(fresh_ways)

    @classmethod
    def load_streets_from_overpass(
        cls,
        street_names: list[str],
        cache_path: Optional[Path] = None,
        boundary_path: Optional[Path] = None,
    ) -> "BresciaOsmIndex":
        """Query Overpass strictly inside Comune di Brescia (admin_level=8)."""
        boundary = BresciaBoundary.load_or_fetch(boundary_path, allow_network=True)
        idx = cls(allow_network_geocode=True, boundary=boundary)
        if cache_path is not None:
            idx.load_cache(cache_path)

        terms: list[str] = []
        seen_terms: set[str] = set()
        for raw in street_names:
            canon, existing_ways = idx.find_street_ways(raw)
            if canon and existing_ways:
                continue
            term = _extract_overpass_keyword(raw)
            if term:
                t_low = term.lower()
                if t_low not in seen_terms:
                    seen_terms.add(t_low)
                    terms.append(term)

        if not terms:
            return idx

        for start in range(0, len(terms), 10):
            batch = terms[start : start + 10]
            regex_alt = "|".join(batch)
            query = (
                f'[out:json][timeout:25];'
                f'area["boundary"="administrative"]["admin_level"="8"]["name"="Brescia"]->.brescia;'
                f'way(area.brescia)["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street|service|motorway_link|trunk_link|primary_link|secondary_link|tertiary_link)$"]["name"~"{regex_alt}",i];'
                f'out body geom;'
            )
            data = _query_overpass_with_mirrors(query)
            if data:
                ways = _parse_overpass_elements(data)
                idx.add_ways(ways)
                idx.overpass_ways_loaded += len(ways)
                logger.info(
                    "Loaded %d Comune di Brescia OSM ways for batch of %d street terms",
                    len(ways),
                    len(batch),
                )
            else:
                idx._record_network_error(
                    f"Overpass unavailable for batch ({', '.join(batch[:3])})"
                )
        return idx

    @classmethod
    def load_from_overpass(cls) -> "BresciaOsmIndex":
        boundary = BresciaBoundary.load_or_fetch(None, allow_network=True)
        query = (
            f'[out:json][timeout:45];'
            f'area["boundary"="administrative"]["admin_level"="8"]["name"="Brescia"]->.brescia;'
            f'way(area.brescia)["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street|service|motorway_link|trunk_link|primary_link|secondary_link|tertiary_link)$"]["name"];'
            f'out body geom;'
        )
        data = _query_overpass_with_mirrors(query)
        if not data:
            raise RuntimeError("Overpass API failed on all endpoints")
        return cls.from_ways(
            _parse_overpass_elements(data), allow_network_geocode=True, boundary=boundary
        )

    def _find_single_street_ways_checked(
        self, street_name: str
    ) -> tuple[Optional[str], list[OsmWay], str]:
        norm = normalize_street_name(street_name)
        if not norm:
            return None, [], ""
        if norm in self.ways_by_norm_name:
            ways = self.ways_by_norm_name[norm]
            return ways[0].name, ways, ""

        q_prefix, q_core, q_initials = _parse_street_parts(norm)
        if not q_core:
            return None, [], ""

        scored: list[tuple[float, str, list[OsmWay]]] = []

        for key, ways in self.ways_by_norm_name.items():
            k_prefix, k_core, _ = _parse_street_parts(key)
            if not k_core:
                continue

            score = 0.0
            if q_core == k_core:
                score = 0.98 if _prefixes_compatible(q_prefix, k_prefix) else 0.90
            elif q_core < k_core and _prefixes_compatible(q_prefix, k_prefix):
                extra_tokens = k_core - q_core
                # NEVER match bare "Via Quinta" to "Via Quinta Villaggio ..." or "Via ... Quartiere ..."
                if extra_tokens & {"villaggio", "quartiere"}:
                    continue
                score = 0.85 - 0.02 * len(extra_tokens)
                if q_initials and any(ext[0] in q_initials for ext in extra_tokens if ext):
                    score += 0.08
            elif len(q_core) == len(k_core) and _prefixes_compatible(q_prefix, k_prefix):
                q_rem = sorted(q_core - k_core)
                k_rem = sorted(k_core - q_core)
                if len(q_rem) == 1 and len(k_rem) == 1:
                    qt, kt = q_rem[0], k_rem[0]
                    if (
                        qt not in _DISTRICT_NO_TYPO
                        and kt not in _DISTRICT_NO_TYPO
                        and len(qt) >= 6
                        and len(kt) >= 6
                    ):
                        ratio = difflib.SequenceMatcher(None, qt, kt).ratio()
                        if ratio >= 0.87:
                            score = 0.82 * ratio
                elif len(q_rem) == 2 and len(k_rem) == 2:
                    if not ((set(q_rem) | set(k_rem)) & _DISTRICT_NO_TYPO) and all(
                        len(x) >= 6 for x in q_rem + k_rem
                    ):
                        r_direct = min(
                            difflib.SequenceMatcher(None, q_rem[0], k_rem[0]).ratio(),
                            difflib.SequenceMatcher(None, q_rem[1], k_rem[1]).ratio(),
                        )
                        r_swap = min(
                            difflib.SequenceMatcher(None, q_rem[0], k_rem[1]).ratio(),
                            difflib.SequenceMatcher(None, q_rem[1], k_rem[0]).ratio(),
                        )
                        best_r = max(r_direct, r_swap)
                        if best_r >= 0.87:
                            score = 0.82 * best_r

            if score >= 0.70:
                scored.append((score, key, ways))

        if not scored:
            return None, [], ""

        scored.sort(key=lambda item: item[0], reverse=True)
        if len(scored) >= 2 and (scored[0][0] - scored[1][0]) < 0.06:
            names = [item[2][0].name for item in scored[:4]]
            return (
                None,
                [],
                f"Strada ambigua su OpenStreetMap Brescia: '{street_name}' corrisponde a più vie ({', '.join(names)})",
            )

        best_ways = scored[0][2]
        return best_ways[0].name, best_ways, ""

    def find_street_ways_checked(
        self, street_name: str
    ) -> tuple[Optional[str], list[OsmWay], str]:
        canon, ways, err = self._find_single_street_ways_checked(street_name)
        if err or (canon and ways):
            return canon, ways, err
        if "/" in (street_name or ""):
            primary = street_name.split("/", 1)[0].strip()
            if len(primary) >= 4:
                return self._find_single_street_ways_checked(primary)
        return None, [], ""

    def find_street_ways(self, street_name: str) -> tuple[Optional[str], list[OsmWay]]:
        canon, ways, _ = self.find_street_ways_checked(street_name)
        return canon, ways

    def _nominatim_get_json(self, params: dict[str, str]) -> Any:
        elapsed = time.time() - self._last_nominatim_ts
        if elapsed < 1.1:
            time.sleep(1.1 - elapsed)
        self._last_nominatim_ts = time.time()

        url = f"{NOMINATIM_ENDPOINT}?{urlencode(params)}"
        if requests is not None:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
            resp.raise_for_status()
            return resp.json()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as r:  # nosec B310
            return json.loads(r.read().decode("utf-8"))

    def fetch_street_from_nominatim(self, street_name: str) -> list[OsmWay]:
        """Fallback lookup via Nominatim GeoJSON way geometry strictly inside Comune di Brescia."""
        if not self.allow_network_geocode:
            return []
        clean_orig = " ".join((street_name or "").strip().split())
        if not clean_orig:
            return []
        if "/" in clean_orig:
            clean_orig = clean_orig.split("/", 1)[0].strip()
        attempt_key = normalize_street_name(clean_orig) or clean_orig.lower()
        if attempt_key in self._nominatim_street_attempted:
            return []
        self._nominatim_street_attempted.add(attempt_key)

        q1 = _expand_abbreviations_for_query(clean_orig)
        q2 = re.sub(r"\b[A-Za-z]\.\s+", "", q1).strip()
        candidates: list[str] = []
        seen_q: set[str] = set()
        for q_cand in (q1, q2, clean_orig):
            if q_cand and q_cand.lower() not in seen_q:
                seen_q.add(q_cand.lower())
                candidates.append(q_cand)

        min_lat, min_lon, max_lat, max_lon = BRESCIA_BBOX
        for q_text in candidates[:3]:
            params = {
                "q": f"{q_text}, Brescia, Italia",
                "format": "jsonv2",
                "polygon_geojson": "1",
                "addressdetails": "1",
                "extratags": "1",
                "dedupe": "0",
                "limit": "25",
                "viewbox": f"{min_lon},{max_lat},{max_lon},{min_lat}",
                "bounded": "1",
            }
            try:
                results = self._nominatim_get_json(params)
            except Exception as exc:  # pragma: no cover - network path
                logger.warning("Nominatim way lookup failed for %s: %s", q_text, exc)
                self._record_network_error(f"Nominatim error for {q_text}: {exc}")
                continue

            if not isinstance(results, list):
                continue

            found: list[OsmWay] = []
            for item in results:
                if not isinstance(item, dict) or item.get("osm_type") != "way":
                    continue
                cls_name = (item.get("category") or item.get("class") or "").lower()
                if cls_name != "highway":
                    continue
                address = item.get("address") or {}
                if not _is_in_comune_di_brescia(address):
                    continue
                highway = (item.get("type") or "").lower()
                extratags = item.get("extratags") or {}
                oneway = extratags.get("oneway")
                junction = extratags.get("junction")
                name = (item.get("name") or address.get("road") or "").strip()
                if not name:
                    continue

                geojson = item.get("geojson") or {}
                gtype = geojson.get("type")
                gcoords = geojson.get("coordinates") or []
                if gtype == "LineString":
                    line_groups = [gcoords]
                elif gtype == "MultiLineString":
                    line_groups = list(gcoords)
                else:
                    continue

                base_id = int(item.get("osm_id") or item.get("place_id") or 0)
                for part_idx, line in enumerate(line_groups):
                    coords: list[tuple[float, float]] = []
                    for pt in line:
                        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                            continue
                        # CRITICAL: GeoJSON coordinates are [lon, lat]; Waze/OsmWay use (lat, lon)
                        lat_v, lon_v = float(pt[1]), float(pt[0])
                        if not coords or (
                            abs(coords[-1][0] - lat_v) > 1e-7
                            or abs(coords[-1][1] - lon_v) > 1e-7
                        ):
                            coords.append((lat_v, lon_v))
                    if len(coords) < 2:
                        continue
                    lat0, lon0 = coords[0]
                    if not (min_lat <= lat0 <= max_lat and min_lon <= lon0 <= max_lon):
                        continue
                    if self.boundary is not None and not self.boundary.contains_way(coords):
                        continue
                    way_id = (
                        base_id if part_idx == 0 else (base_id * 100 + part_idx)
                    )
                    if way_id == 0:
                        way_id = abs(hash((name, tuple(coords))))
                    way = OsmWay(
                        way_id=way_id,
                        name=name,
                        highway=highway,
                        node_ids=[_coord_to_node_id(la, lo) for la, lo in coords],
                        coords=coords,
                        oneway=oneway,
                        junction=junction,
                        access=extratags.get("access"),
                        vehicle=extratags.get("vehicle"),
                        motor_vehicle=extratags.get("motor_vehicle"),
                        motorcar=extratags.get("motorcar"),
                    )
                    if way.is_drivable:
                        found.append(way)

            if found:
                before = self.total_ways
                self.add_ways(found)
                added = self.total_ways - before
                self.nominatim_ways_loaded += added or len(found)
                logger.info(
                    "Loaded %d Comune di Brescia OSM ways from Nominatim fallback for %s",
                    len(found),
                    q_text,
                )
                return found

        return []

    def _geocode_nominatim(self, query_text: str) -> Optional[tuple[float, float]]:
        if query_text in self._nominatim_cache:
            return self._nominatim_cache[query_text]
        if not self.allow_network_geocode:
            return None

        min_lat, min_lon, max_lat, max_lon = BRESCIA_BBOX
        params = {
            "q": f"{query_text}, Brescia, Italia",
            "format": "jsonv2",
            "addressdetails": "1",
            "limit": "5",
            "viewbox": f"{min_lon},{max_lat},{max_lon},{min_lat}",
            "bounded": "1",
        }
        try:
            results = self._nominatim_get_json(params)
            if isinstance(results, list):
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    if not _is_in_comune_di_brescia(item.get("address") or {}):
                        continue
                    lat_v, lon_v = float(item["lat"]), float(item["lon"])
                    if self.boundary is not None and not self.boundary.contains_point(
                        lat_v, lon_v
                    ):
                        continue
                    pt = (lat_v, lon_v)
                    self._nominatim_cache[query_text] = pt
                    return pt
        except Exception as exc:  # pragma: no cover - network path
            logger.debug("Nominatim lookup failed for %s: %s", query_text, exc)
        self._nominatim_cache[query_text] = None
        return None

    def _resolve_landmark_node_or_point(
        self, street_name: str, street_ways: list[OsmWay], landmark: str
    ) -> tuple[Optional[int], Optional[tuple[float, float]]]:
        """Resolve a landmark (cross street or civic number) against street_ways."""
        if not landmark:
            return None, None

        lm_clean = landmark.strip()
        # 1. Check if landmark mentions a civic number
        m_civ = _CIVIC_RE.search(lm_clean) or _TRAILING_CIVIC_RE.fullmatch(lm_clean)
        if m_civ:
            civic = re.sub(r"\s+", "", m_civ.group(1))
            pt = self._geocode_nominatim(f"{street_name} {civic}")
            if pt is not None:
                if _min_distance_to_ways(pt, street_ways) <= MAX_LANDMARK_SNAP_DISTANCE_METERS:
                    return None, pt
                logger.info(
                    "Discarding Nominatim civic point for '%s %s': > %.0fm from %s",
                    street_name,
                    civic,
                    MAX_LANDMARK_SNAP_DISTANCE_METERS,
                    street_name,
                )

        # 2. Check intersection with another street in OSM index
        _, lm_ways = self.find_street_ways(lm_clean)
        if not lm_ways and self.allow_network_geocode and _starts_with_street_prefix(lm_clean):
            self.fetch_street_from_nominatim(lm_clean)
            _, lm_ways = self.find_street_ways(lm_clean)

        if lm_ways:
            street_nodes: dict[int, tuple[float, float]] = {}
            for w in street_ways:
                for nid, pt in zip(w.node_ids, w.coords):
                    street_nodes[nid] = pt
            lm_node_ids = {nid for w in lm_ways for nid in w.node_ids}
            shared = set(street_nodes.keys()) & lm_node_ids
            if shared:
                nid = next(iter(shared))
                return nid, street_nodes[nid]

            # Near-intersection fallback within 45 m
            lm_pts = [pt for w in lm_ways for pt in w.coords]
            best_nid = None
            best_pt = None
            best_d = 45.0
            for nid, s_pt in street_nodes.items():
                for l_pt in lm_pts:
                    d = haversine_meters(s_pt[0], s_pt[1], l_pt[0], l_pt[1])
                    if d < best_d:
                        best_d = d
                        best_nid = nid
                        best_pt = s_pt
            if best_nid is not None:
                return best_nid, best_pt

        # 3. Last resort: Nominatim lookup of landmark strictly inside Brescia and close to street
        pt = self._geocode_nominatim(lm_clean)
        if pt is not None:
            if _min_distance_to_ways(pt, street_ways) <= MAX_LANDMARK_SNAP_DISTANCE_METERS:
                return None, pt
            logger.info(
                "Discarding Nominatim landmark point for '%s': > %.0fm from %s",
                lm_clean,
                MAX_LANDMARK_SNAP_DISTANCE_METERS,
                street_name,
            )
        return None, None

    def _finalize_runs_to_segments(
        self,
        canonical_name: str,
        raw_runs: list[tuple[list[tuple[float, float]], DirectionType]],
        waze_geocoder: Optional[Any],
        strict_waze: bool,
    ) -> tuple[list[ResolvedSegment], str]:
        resolved: list[ResolvedSegment] = []
        waze_mismatch_note = ""
        for run_coords, run_dir in raw_runs:
            for lpart in _split_closed_loop_polyline(run_coords):
                chunks = split_polyline_max_length(
                    lpart, max_len=MAX_POLYLINE_METERS - 1000.0
                )
                for chunk in chunks:
                    chunk = inset_polyline_endpoints(chunk)
                    chunk = densify_polyline(chunk)
                    seg_street = canonical_name
                    if waze_geocoder is not None and waze_geocoder.enabled:
                        aligned = waze_geocoder.align_polyline(canonical_name, chunk)
                        if (
                            aligned.aligned
                            and polyline_length_meters(aligned.coords) >= MIN_POLYLINE_METERS
                        ):
                            chunk = aligned.coords
                            seg_street = aligned.street_name
                        elif strict_waze and getattr(aligned, "mismatch_detected", False):
                            waze_mismatch_note = aligned.note
                            continue
                    clen = polyline_length_meters(chunk)
                    if clen < MIN_POLYLINE_METERS:
                        continue
                    if self.boundary is not None and not self.boundary.contains_way(chunk):
                        logger.warning("Dropping out-of-boundary segment for %s", seg_street)
                        continue
                    resolved.append(
                        ResolvedSegment(
                            street_name=seg_street,
                            polyline=format_polyline(chunk),
                            coords=chunk,
                            direction=run_dir,
                            length_meters=clen,
                        )
                    )
        return resolved, waze_mismatch_note

    def resolve_measure(
        self,
        measure: RoadMeasure,
        *,
        waze_geocoder: Optional[Any] = None,
        wme_pedestrian_streets: Optional[set[str]] = None,
        strict_waze: bool = WAZE_STRICT_MATCH,
    ) -> tuple[list[ResolvedSegment], float, str]:
        """Snap a RoadMeasure to Brescia OSM street geometry with topology and direction guards."""
        req_norm = normalize_street_name(measure.street_name)
        if (
            wme_pedestrian_streets
            and measure.measure_type == "ROAD_CLOSED"
            and req_norm in wme_pedestrian_streets
        ):
            return (
                [],
                0.0,
                f"Strada editata come pedonale su WME (chiusura feed non applicabile): {measure.street_name}",
            )

        canonical_name, ways, ambig_err = self.find_street_ways_checked(measure.street_name)
        if ambig_err:
            return [], 0.0, ambig_err
        if (not ways or not canonical_name) and self.allow_network_geocode:
            self.fetch_street_from_nominatim(measure.street_name)
            canonical_name, ways, ambig_err = self.find_street_ways_checked(measure.street_name)
            if ambig_err:
                return [], 0.0, ambig_err

        if not ways or not canonical_name:
            return [], 0.0, f"Strada non trovata su OpenStreetMap Brescia: {measure.street_name}"

        canon_norm = normalize_street_name(canonical_name)
        if (
            wme_pedestrian_streets
            and measure.measure_type == "ROAD_CLOSED"
            and canon_norm in wme_pedestrian_streets
        ):
            return (
                [],
                0.0,
                f"Strada editata come pedonale su WME (chiusura feed non applicabile): {canonical_name}",
            )

        if _is_controstrada_request(measure):
            filtered_ways, cs_err = _filter_controstrada_ways(ways)
            if cs_err or not filtered_ways:
                return [], 0.45, cs_err or f"Controstrada non trovata su OSM per {canonical_name}"
            ways = filtered_ways

        has_landmarks = bool(measure.from_landmark or measure.to_landmark)
        components = _connected_way_components(ways)
        significant_components = [
            c
            for c in components
            if sum(polyline_length_meters(w.coords) for w in c) >= MIN_POLYLINE_METERS
        ]
        if len(significant_components) == 1:
            components = significant_components
            ways = significant_components[0]
        elif len(significant_components) >= 2:
            components = significant_components
        if not has_landmarks and len(components) >= 2:
            centroids = [_component_centroid(c) for c in components]
            max_span = max(
                haversine_meters(centroids[i][0], centroids[i][1], centroids[j][0], centroids[j][1])
                for i in range(len(centroids))
                for j in range(i + 1, len(centroids))
            )
            if max_span > DISJOINT_COMPONENT_MAX_SPAN_METERS:
                return (
                    [],
                    0.45,
                    f"Strada con più tratti disgiunti a Brescia senza estremi chiari: {canonical_name}",
                )

        n1: Optional[int] = None
        p1: Optional[tuple[float, float]] = None
        n2: Optional[int] = None
        p2: Optional[tuple[float, float]] = None
        p_single: Optional[tuple[float, float]] = None

        if measure.from_landmark and measure.to_landmark:
            n1, p1 = self._resolve_landmark_node_or_point(
                canonical_name, ways, measure.from_landmark
            )
            n2, p2 = self._resolve_landmark_node_or_point(
                canonical_name, ways, measure.to_landmark
            )
        elif measure.from_landmark or measure.to_landmark:
            single_lm = measure.from_landmark or measure.to_landmark or ""
            _, p_single = self._resolve_landmark_node_or_point(canonical_name, ways, single_lm)

        active_ways = ways
        if len(components) >= 2:
            if measure.from_landmark and measure.to_landmark and p1 is not None and p2 is not None:
                best_comp = None
                best_sum = float("inf")
                for comp in components:
                    d1 = _min_distance_to_ways(p1, comp)
                    d2 = _min_distance_to_ways(p2, comp)
                    if (
                        d1 <= MAX_LANDMARK_SNAP_DISTANCE_METERS
                        and d2 <= MAX_LANDMARK_SNAP_DISTANCE_METERS
                        and (d1 + d2) < best_sum
                    ):
                        best_sum = d1 + d2
                        best_comp = comp
                if best_comp is None:
                    return (
                        [],
                        0.45,
                        f"Gli estremi '{measure.from_landmark}' e '{measure.to_landmark}' ricadono su tratti disgiunti di {canonical_name}",
                    )
                active_ways = best_comp
            else:
                ref_pts = [pt for pt in (p1, p2, p_single) if pt is not None]
                if ref_pts:
                    ref_pt = ref_pts[0]
                    best_comp = None
                    best_dist = MAX_LANDMARK_SNAP_DISTANCE_METERS
                    for comp in components:
                        d_min = _min_distance_to_ways(ref_pt, comp)
                        if d_min <= best_dist:
                            best_dist = d_min
                            best_comp = comp
                    if best_comp is None:
                        return (
                            [],
                            0.45,
                            f"Nessun tratto di {canonical_name} entro {MAX_LANDMARK_SNAP_DISTANCE_METERS:.0f} m dal riferimento specificato",
                        )
                    active_ways = best_comp

        street_centroid = _component_centroid(active_ways)
        target_bearing = _parse_direction_target_bearing(
            self, measure.direction_description, street_centroid
        )
        if (
            target_bearing is None
            and measure.direction_hint == "ONE_DIRECTION"
            and p1 is not None
            and p2 is not None
            and haversine_meters(p1[0], p1[1], p2[0], p2[1]) >= 10.0
        ):
            target_bearing = _bearing_deg(p1, p2)

        dual = _detect_parallel_opposite_oneway_groups(active_ways)
        if dual is not None:
            group_a, group_b = dual
            ca, cb = _chain_coords(group_a), _chain_coords(group_b)
            ba, bb = _bearing_deg(ca[0], ca[-1]), _bearing_deg(cb[0], cb[-1])

            if measure.direction_hint == "ONE_DIRECTION":
                if target_bearing is None:
                    return (
                        [],
                        0.50,
                        f"Strada a doppia carreggiata ({canonical_name}) con chiusura a senso unico senza direzione chiara",
                    )
                da = _angle_diff_deg(ba, target_bearing)
                db = _angle_diff_deg(bb, target_bearing)
                if min(da, db) >= 90.0:
                    return (
                        [],
                        0.50,
                        f"Direzione richiesta non coerente con le carreggiate di {canonical_name}",
                    )
                _, opp_group = (group_a, group_b) if da <= db else (group_b, group_a)
                opp_ids = {w.way_id for w in opp_group}
                active_ways = [w for w in active_ways if w.way_id not in opp_ids]
                # Re-resolve landmarks strictly on the kept carriageway + connected two-way stretches
                if measure.from_landmark and measure.to_landmark:
                    n1, p1 = self._resolve_landmark_node_or_point(
                        canonical_name, active_ways, measure.from_landmark
                    )
                    n2, p2 = self._resolve_landmark_node_or_point(
                        canonical_name, active_ways, measure.to_landmark
                    )
                    if (
                        p1 is not None
                        and p2 is not None
                        and haversine_meters(p1[0], p1[1], p2[0], p2[1]) >= 10.0
                        and _angle_diff_deg(_bearing_deg(p1, p2), target_bearing) > 90.0
                    ):
                        n1, n2 = n2, n1
                        p1, p2 = p2, p1
                elif measure.from_landmark or measure.to_landmark:
                    single_lm = measure.from_landmark or measure.to_landmark or ""
                    _, p_single = self._resolve_landmark_node_or_point(
                        canonical_name, active_ways, single_lm
                    )
            else:
                # BOTH_DIRECTIONS on a dual carriageway: emit one ONE_DIRECTION run per carriageway
                # plus any connected two-way stretch as BOTH_DIRECTIONS.
                dual_ids = {w.way_id for w in group_a} | {w.way_id for w in group_b}
                other_twoway = [
                    w for w in active_ways if w.way_id not in dual_ids and not w.is_oneway
                ]
                sub_targets: list[tuple[list[tuple[float, float]], DirectionType]] = [
                    (ca, "ONE_DIRECTION"),
                    (cb, "ONE_DIRECTION"),
                ]
                if other_twoway:
                    ot_chain = _stitch_ways_longest_chain(other_twoway)
                    ot_coords = _chain_coords(ot_chain)
                    if len(ot_coords) >= 2 and polyline_length_meters(ot_coords) >= MIN_POLYLINE_METERS:
                        sub_targets.append((ot_coords, "BOTH_DIRECTIONS"))

                sliced_runs: list[tuple[list[tuple[float, float]], DirectionType]] = []
                geo_conf = 0.78 if not has_landmarks else 0.90
                for sub_coords, sub_dir in sub_targets:
                    if len(sub_coords) < 2:
                        continue
                    chosen_coords: Optional[list[tuple[float, float]]] = None
                    if p1 is not None and p2 is not None:
                        d1, _ = project_point_onto_polyline(p1, sub_coords)
                        d2, _ = project_point_onto_polyline(p2, sub_coords)
                        if sub_dir == "ONE_DIRECTION" and d1 > d2:
                            d1, d2 = d2, d1
                        sl = slice_polyline_by_distance(sub_coords, d1, d2)
                        if len(sl) >= 2 and polyline_length_meters(sl) >= MIN_POLYLINE_METERS:
                            chosen_coords = sl
                    elif p_single is not None:
                        cd, cp = project_point_onto_polyline(p_single, sub_coords)
                        if (
                            haversine_meters(p_single[0], p_single[1], cp[0], cp[1])
                            <= MAX_LANDMARK_SNAP_DISTANCE_METERS
                        ):
                            chosen_coords = ensure_min_length(sub_coords, cd, min_len=60.0)
                    elif not has_landmarks and polyline_length_meters(sub_coords) <= 1200.0:
                        chosen_coords = sub_coords
                    if chosen_coords and polyline_length_meters(chosen_coords) >= MIN_POLYLINE_METERS:
                        sliced_runs.append((chosen_coords, sub_dir))

                if sliced_runs:
                    resolved, waze_note = self._finalize_runs_to_segments(
                        canonical_name, sliced_runs, waze_geocoder, strict_waze
                    )
                    if not resolved:
                        if waze_note:
                            return (
                                [],
                                0.45,
                                f"Verifica Waze fallita per {canonical_name}: {waze_note}",
                            )
                        return [], 0.40, f"Nessun segmento valido prodotto per {canonical_name}"
                    note = (
                        "Chiusura applicata su entrambe le carreggiate separate"
                        if has_landmarks
                        else "Chiusura applicata sull'intera via a doppia carreggiata (lunghezza <= 1.2 km)"
                    )
                    return resolved, round(min(measure.confidence, geo_conf), 3), note

        chain = _stitch_ways_longest_chain(active_ways)
        full_coords = _chain_coords(chain)
        if len(full_coords) < 2:
            return [], 0.0, f"Geometria OSM insufficiente per {canonical_name}"

        has_oneway = all(w.is_oneway for w in active_ways)
        any_oneway = any(w.is_oneway for w in active_ways)
        full_len = polyline_length_meters(full_coords)
        coords_to_use: Optional[list[tuple[float, float]]] = None
        geo_confidence = 0.0
        note = ""
        used_whole_street = False

        if measure.direction_hint == "ONE_DIRECTION" and not any_oneway and target_bearing is None:
            return (
                [],
                0.55,
                f"Chiusura a senso unico su strada a doppio senso ({canonical_name}) senza direzione specificata",
            )

        if measure.from_landmark and measure.to_landmark:
            if n1 is not None and n2 is not None and n1 != n2:
                graph_pts = _find_path_between_nodes(active_ways, n1, n2)
                if graph_pts and len(graph_pts) >= 2:
                    coords_to_use = graph_pts
                    geo_confidence = 0.95
            if coords_to_use is None and p1 is not None and p2 is not None:
                d1, _ = project_point_onto_polyline(p1, full_coords)
                d2, _ = project_point_onto_polyline(p2, full_coords)
                if has_oneway and d1 > d2:
                    if (
                        measure.direction_hint == "ONE_DIRECTION"
                        and haversine_meters(p1[0], p1[1], p2[0], p2[1]) >= 10.0
                    ):
                        return (
                            [],
                            0.55,
                            f"Conflitto tra direzione ordinanza e senso unico OSM su {canonical_name} (verificare su WME)",
                        )
                    d1, d2 = d2, d1
                sliced = slice_polyline_by_distance(full_coords, d1, d2)
                if len(sliced) >= 2 and polyline_length_meters(sliced) >= MIN_POLYLINE_METERS:
                    coords_to_use = sliced
                    geo_confidence = 0.90
                elif len(sliced) >= 1:
                    center = (d1 + d2) / 2.0
                    coords_to_use = ensure_min_length(full_coords, center)
                    geo_confidence = 0.85

        elif measure.from_landmark or measure.to_landmark:
            if p_single is not None:
                center_d, _ = project_point_onto_polyline(p_single, full_coords)
                coords_to_use = ensure_min_length(full_coords, center_d, min_len=60.0)
                geo_confidence = 0.82

        if coords_to_use is None:
            if not has_landmarks and MIN_POLYLINE_METERS <= full_len <= 1200.0:
                coords_to_use = full_coords
                geo_confidence = 0.78
                note = "Chiusura applicata sull'intera via (lunghezza <= 1.2 km)"
                used_whole_street = True
            elif not has_landmarks and full_len > 1200.0:
                return (
                    [],
                    0.50,
                    f"{canonical_name} lunga ({full_len:.0f} m) senza estremi/civici chiari",
                )
            else:
                return (
                    [],
                    0.45,
                    f"Impossibile individuare il tratto '{measure.from_landmark}' -> '{measure.to_landmark}' su {canonical_name}",
                )

        if (
            has_oneway
            and measure.direction_hint == "ONE_DIRECTION"
            and target_bearing is not None
            and len(coords_to_use) >= 2
            and _angle_diff_deg(_bearing_deg(coords_to_use[0], coords_to_use[-1]), target_bearing)
            > 135.0
        ):
            return (
                [],
                0.55,
                f"Conflitto tra direzione ordinanza e senso unico OSM su {canonical_name} (verificare su WME)",
            )

        # Ensure minimum 30 m recommendation (expand symmetrically if short)
        seg_len = polyline_length_meters(coords_to_use)
        if seg_len < MIN_POLYLINE_METERS:
            if full_len >= MIN_POLYLINE_METERS:
                d_start, _ = project_point_onto_polyline(coords_to_use[0], full_coords)
                d_end, _ = project_point_onto_polyline(coords_to_use[-1], full_coords)
                coords_to_use = ensure_min_length(full_coords, (d_start + d_end) / 2.0)
                seg_len = polyline_length_meters(coords_to_use)
            if seg_len < MIN_POLYLINE_METERS:
                return [], 0.40, f"Polilinea troppo corta ({seg_len:.1f} m < 30 m) per {canonical_name}"

        if used_whole_street:
            raw_runs = _split_chain_by_oneway(chain, measure.direction_hint)
            if measure.direction_hint == "ONE_DIRECTION" and target_bearing is not None:
                oriented_runs: list[tuple[list[tuple[float, float]], DirectionType]] = []
                for rc, rd in raw_runs:
                    if (
                        len(rc) >= 2
                        and not has_oneway
                        and _angle_diff_deg(_bearing_deg(rc[0], rc[-1]), target_bearing) > 90.0
                    ):
                        rc = list(reversed(rc))
                    oriented_runs.append((rc, rd))
                raw_runs = oriented_runs
        else:
            raw_runs = _split_coords_by_oneway(
                coords_to_use,
                active_ways,
                measure.direction_hint,
                target_bearing=target_bearing,
            )

        resolved, waze_mismatch_note = self._finalize_runs_to_segments(
            canonical_name, raw_runs, waze_geocoder, strict_waze
        )
        if not resolved:
            if waze_mismatch_note:
                return (
                    [],
                    0.45,
                    f"Verifica Waze fallita per {canonical_name}: {waze_mismatch_note}",
                )
            return [], 0.40, f"Nessun segmento valido prodotto per {canonical_name}"

        final_conf = round(min(measure.confidence, geo_confidence), 3)
        return resolved, final_conf, note

    def refine_event_polyline(
        self,
        street_name: str,
        coords: list[tuple[float, float]],
        default_direction: DirectionType,
        *,
        waze_geocoder: Optional[Any] = None,
    ) -> list[ResolvedSegment]:
        """Refine an existing event polyline (split oneway/loops, inset boundary endpoints, densify, align to Waze)."""
        _, ways = self.find_street_ways(street_name)
        candidates: list[tuple[list[tuple[float, float]], DirectionType]] = []
        if not ways or len(coords) < 2:
            candidates = [(densify_polyline(coords), default_direction)]
        else:
            brefs = _boundary_endpoint_coords(ways)
            runs = _split_coords_by_oneway(coords, ways, default_direction)
            for rc, rd in runs:
                subparts = _split_closed_loop_polyline(rc)
                for sp in subparts:
                    in_s = (
                        _near_any_point(sp[0], brefs)
                        or len(subparts) > 1
                        or len(runs) > 1
                    )
                    in_e = (
                        _near_any_point(sp[-1], brefs)
                        or len(subparts) > 1
                        or len(runs) > 1
                    )
                    sp = inset_polyline_endpoints(sp, inset_start=in_s, inset_end=in_e)
                    sp = densify_polyline(sp)
                    if polyline_length_meters(sp) < MIN_POLYLINE_METERS:
                        continue
                    if self.boundary is not None and not self.boundary.contains_way(sp):
                        continue
                    candidates.append((sp, rd))
            if not candidates:
                candidates = [(densify_polyline(coords), default_direction)]

        refined: list[ResolvedSegment] = []
        for sp, rd in candidates:
            seg_street = street_name
            if waze_geocoder is not None and waze_geocoder.enabled and len(sp) >= 2:
                aligned = waze_geocoder.align_polyline(street_name, sp)
                if (
                    aligned.aligned
                    and polyline_length_meters(aligned.coords) >= MIN_POLYLINE_METERS
                    and (
                        self.boundary is None
                        or self.boundary.contains_way(aligned.coords)
                    )
                ):
                    sp = aligned.coords
                    seg_street = aligned.street_name
            refined.append(
                ResolvedSegment(
                    street_name=seg_street,
                    polyline=format_polyline(sp),
                    coords=sp,
                    direction=rd,
                    length_meters=polyline_length_meters(sp),
                )
            )

        return refined


def _parse_overpass_elements(data: dict[str, Any]) -> list[OsmWay]:
    ways: list[OsmWay] = []
    for el in data.get("elements", []):
        if el.get("type") != "way":
            continue
        tags = el.get("tags", {})
        geom = el.get("geometry", [])
        node_ids = el.get("nodes", [])
        if len(geom) < 2 or len(geom) != len(node_ids):
            continue
        coords = [(float(g["lat"]), float(g["lon"])) for g in geom]
        ways.append(
            OsmWay(
                way_id=int(el["id"]),
                name=tags.get("name", ""),
                highway=tags.get("highway", ""),
                node_ids=[int(n) for n in node_ids],
                coords=coords,
                oneway=tags.get("oneway"),
                junction=tags.get("junction"),
                access=tags.get("access"),
                vehicle=tags.get("vehicle"),
                motor_vehicle=tags.get("motor_vehicle"),
                motorcar=tags.get("motorcar"),
            )
        )
    return ways


def _query_overpass_with_mirrors(query: str) -> Optional[dict[str, Any]]:
    for attempt in range(2):
        if attempt > 0:
            time.sleep(1.0)
        for endpoint in OVERPASS_ENDPOINTS:
            try:
                data = _post_form_json(endpoint, {"data": query}, timeout=30.0)
                if isinstance(data, dict) and "elements" in data:
                    return data
            except Exception as exc:
                logger.warning(
                    "Overpass query failed on %s (attempt %d): %s",
                    endpoint,
                    attempt + 1,
                    exc,
                )
    return None


def _get_json_ipv4_safe(url: str, timeout: float = 20.0) -> dict[str, Any]:
    """Fetch JSON via GET, retrying over AF_INET if IPv6 returns Network is unreachable."""
    if requests is not None:
        for prefer_ipv4 in (False, True):
            prev_gai = None
            patched = False
            if prefer_ipv4:
                try:
                    import urllib3.util.connection as urllib3_cn

                    prev_gai = urllib3_cn.allowed_gai_family
                    urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
                    patched = True
                except Exception:  # pragma: no cover - optional urllib3 internals
                    patched = False
            try:
                resp = requests.get(
                    url,
                    headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                    timeout=timeout,
                )
                resp.raise_for_status()
                return resp.json()
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                OSError,
            ) as exc:
                err = str(exc).lower()
                if not prefer_ipv4 and (
                    "network is unreachable" in err or "errno 101" in err
                ):
                    continue
                raise
            finally:
                if patched and prev_gai is not None:
                    import urllib3.util.connection as urllib3_cn

                    urllib3_cn.allowed_gai_family = prev_gai

    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310
        return json.loads(r.read().decode("utf-8"))


def _post_form_json(url: str, data: dict[str, str], timeout: float = 30.0) -> dict[str, Any]:
    import json

    if requests is not None:
        for prefer_ipv4 in (False, True):
            prev_gai = None
            patched = False
            if prefer_ipv4:
                try:
                    import urllib3.util.connection as urllib3_cn

                    prev_gai = urllib3_cn.allowed_gai_family
                    urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
                    patched = True
                except Exception:  # pragma: no cover - optional urllib3 internals
                    patched = False
            try:
                resp = requests.post(
                    url,
                    data=data,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "application/json",
                    },
                    timeout=timeout,
                )
                resp.raise_for_status()
                body = (resp.text or "").strip()
                if not body.startswith("{"):
                    raise ValueError(
                        f"Non-JSON response (HTTP {resp.status_code}, {len(body)} bytes): {body[:120]!r}"
                    )
                return json.loads(body)
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                OSError,
            ) as exc:
                err = str(exc).lower()
                if not prefer_ipv4 and (
                    "network is unreachable" in err or "errno 101" in err
                ):
                    continue
                raise
            finally:
                if patched and prev_gai is not None:
                    import urllib3.util.connection as urllib3_cn

                    urllib3_cn.allowed_gai_family = prev_gai

    encoded = urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:  # nosec B310
        body = r.read().decode("utf-8", errors="replace").strip()
        if not body.startswith("{"):
            raise ValueError(f"Non-JSON response ({len(body)} bytes): {body[:120]!r}")
        return json.loads(body)
