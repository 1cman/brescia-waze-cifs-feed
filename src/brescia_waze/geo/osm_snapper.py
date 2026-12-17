"""OpenStreetMap road geometry snapping for Brescia streets (Overpass + Nominatim)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import logging
import math
import re
import time
from typing import Any, Optional
import unicodedata
from urllib.parse import urlencode
import urllib.request

from brescia_waze.config import (
    BRESCIA_BBOX,
    DEFAULT_EXPAND_MIN_METERS,
    MAX_POLYLINE_METERS,
    MIN_POLYLINE_METERS,
    NOMINATIM_ENDPOINT,
    OVERPASS_ENDPOINTS,
    USER_AGENT,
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
    "ss.": "santi",
    "f.lli": "fratelli",
}

_CIVIC_RE = re.compile(r"(?:civico|n\.?|nr\.?|num\.?)\s*(\d+(?:\s*/\s*[a-zA-Z])?)", re.IGNORECASE)
_TRAILING_CIVIC_RE = re.compile(r"\b(\d+(?:/[a-zA-Z])?)\b")


@dataclass
class OsmWay:
    way_id: int
    name: str
    highway: str
    node_ids: list[int]
    coords: list[tuple[float, float]]
    oneway: Optional[str] = None
    junction: Optional[str] = None

    @property
    def is_drivable(self) -> bool:
        hw = (self.highway or "").lower()
        if hw in NON_VEHICULAR_HIGHWAYS:
            return False
        if (self.junction or "").lower() == "roundabout":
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
        )
    return way


def _stitch_ways_longest_chain(ways: list[OsmWay]) -> list[OsmWay]:
    """Order connected ways along a single street into a continuous path."""
    if not ways:
        return []
    norm_ways = [_normalize_way_direction(w) for w in ways]
    if len(norm_ways) == 1:
        return norm_ways

    # Build node -> ways adjacency
    node_to_ways: dict[int, list[int]] = {}
    for idx, w in enumerate(norm_ways):
        for nid in w.node_ids:
            node_to_ways.setdefault(nid, []).append(idx)

    # Greedy stitch from endpoint with degree 1 (or longest way)
    start_idx = 0
    for idx, w in enumerate(norm_ways):
        if len(node_to_ways.get(w.node_ids[0], [])) == 1:
            start_idx = idx
            break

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
                    ),
                )
                used.add(idx)
                extended = True
                break

    return chain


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
    "via ",
    "viale ",
    "v.le ",
    "corso ",
    "c.so ",
    "piazza ",
    "p.zza ",
    "p.za ",
    "piazzale ",
    "p.le ",
    "largo ",
    "l.go ",
    "vicolo ",
    "strada ",
    "tangenziale ",
    "galleria ",
)


def _extract_core_street_term(name: str) -> Optional[str]:
    """Extract the distinctive core street name (dropping Via/Viale and initials) for Overpass regex."""
    s = " ".join((name or "").strip().split())
    if not s or _CIVIC_RE.search(s) or _TRAILING_CIVIC_RE.fullmatch(s):
        return None
    low = s.lower()
    for pref in _STREET_PREFIXES_FOR_SEARCH:
        if low.startswith(pref):
            s = s[len(pref) :].strip()
            break
    # Drop leading initials like "G. " or "S. " so "Via G. Matteotti" matches "Via Giacomo Matteotti"
    s = re.sub(r"^(?:[A-Za-z]\.\s+)+", "", s).strip()
    # Keep longest meaningful word or phrase >= 3 chars
    if len(s) < 3:
        return None
    return s


@dataclass
class BresciaOsmIndex:
    """In-memory index of named OSM drivable ways for Comune di Brescia."""

    ways_by_norm_name: dict[str, list[OsmWay]] = field(default_factory=dict)
    _nominatim_cache: dict[str, Optional[tuple[float, float]]] = field(default_factory=dict)
    _last_nominatim_ts: float = 0.0
    allow_network_geocode: bool = True

    @classmethod
    def from_ways(
        cls, ways: list[OsmWay], allow_network_geocode: bool = True
    ) -> "BresciaOsmIndex":
        idx = cls(allow_network_geocode=allow_network_geocode)
        idx.add_ways(ways)
        return idx

    def add_ways(self, ways: list[OsmWay]) -> None:
        seen_ids = {
            w.way_id for lst in self.ways_by_norm_name.values() for w in lst
        }
        for w in ways:
            if not w.name or not w.is_drivable or w.way_id in seen_ids:
                continue
            norm = normalize_street_name(w.name)
            if norm:
                self.ways_by_norm_name.setdefault(norm, []).append(_normalize_way_direction(w))
                seen_ids.add(w.way_id)

    @classmethod
    def load_streets_from_overpass(cls, street_names: list[str]) -> "BresciaOsmIndex":
        """Query Overpass efficiently only for the specific street names referenced by ordinances."""
        idx = cls(allow_network_geocode=True)
        terms: list[str] = []
        seen_terms: set[str] = set()
        for raw in street_names:
            term = _extract_core_street_term(raw)
            if term:
                t_low = term.lower()
                if t_low not in seen_terms:
                    seen_terms.add(t_low)
                    terms.append(re.escape(term))

        if not terms:
            return idx

        min_lat, min_lon, max_lat, max_lon = BRESCIA_BBOX
        for start in range(0, len(terms), 12):
            batch = terms[start : start + 12]
            regex_alt = "|".join(batch)
            query = (
                f'[out:json][timeout:25];'
                f'way["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street|service|motorway_link|trunk_link|primary_link|secondary_link|tertiary_link)$"]["name"~"{regex_alt}",i]'
                f'({min_lat},{min_lon},{max_lat},{max_lon});'
                f'out body geom;'
            )
            data = _query_overpass_with_mirrors(query)
            if data:
                ways = _parse_overpass_elements(data)
                idx.add_ways(ways)
                logger.info(
                    "Loaded %d OSM ways for batch of %d street terms",
                    len(ways),
                    len(batch),
                )
        return idx

    @classmethod
    def load_from_overpass(cls) -> "BresciaOsmIndex":
        min_lat, min_lon, max_lat, max_lon = BRESCIA_BBOX
        query = (
            f'[out:json][timeout:45];'
            f'way["highway"~"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street|motorway_link|trunk_link|primary_link|secondary_link|tertiary_link)$"]["name"]'
            f'({min_lat},{min_lon},{max_lat},{max_lon});'
            f'out body geom;'
        )
        data = _query_overpass_with_mirrors(query)
        if not data:
            raise RuntimeError("Overpass API failed on all endpoints")
        return cls.from_ways(_parse_overpass_elements(data), allow_network_geocode=True)

    def find_street_ways(self, street_name: str) -> tuple[Optional[str], list[OsmWay]]:
        norm = normalize_street_name(street_name)
        if not norm:
            return None, []
        if norm in self.ways_by_norm_name:
            ways = self.ways_by_norm_name[norm]
            return ways[0].name, ways

        # Fuzzy fallback: suffix or token match (e.g. "Via G. Matteotti" vs "Via Giacomo Matteotti")
        norm_tokens = {t for t in norm.split() if len(t) > 1}
        best_key = ""
        best_score = 0.0
        for key, ways in self.ways_by_norm_name.items():
            key_tokens = {t for t in key.split() if len(t) > 1}
            if not key_tokens or not norm_tokens:
                continue
            overlap = len(norm_tokens & key_tokens) / max(len(norm_tokens), len(key_tokens))
            if overlap > best_score and overlap >= 0.60:
                best_score = overlap
                best_key = key
        if best_key:
            ways = self.ways_by_norm_name[best_key]
            return ways[0].name, ways
        return None, []

    def _geocode_nominatim(self, query_text: str) -> Optional[tuple[float, float]]:
        if query_text in self._nominatim_cache:
            return self._nominatim_cache[query_text]
        if not self.allow_network_geocode:
            return None

        elapsed = time.time() - self._last_nominatim_ts
        if elapsed < 1.1:
            time.sleep(1.1 - elapsed)
        self._last_nominatim_ts = time.time()

        min_lat, min_lon, max_lat, max_lon = BRESCIA_BBOX
        params = {
            "q": f"{query_text}, Brescia, Italia",
            "format": "jsonv2",
            "limit": "1",
            "viewbox": f"{min_lon},{max_lat},{max_lon},{min_lat}",
            "bounded": "1",
        }
        try:
            url = f"{NOMINATIM_ENDPOINT}?{urlencode(params)}"
            if requests is not None:
                resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
                resp.raise_for_status()
                results = resp.json()
            else:
                import json

                req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=15) as r:  # nosec B310
                    results = json.loads(r.read().decode("utf-8"))
            if results:
                pt = (float(results[0]["lat"]), float(results[0]["lon"]))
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
            civic = m_civ.group(1).replace(" ", "")
            pt = self._geocode_nominatim(f"{street_name} {civic}")
            if pt is not None:
                return None, pt

        # 2. Check intersection with another street in OSM index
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

        # 3. Last resort: Nominatim lookup of landmark in Brescia
        pt = self._geocode_nominatim(lm_clean)
        return None, pt

    def resolve_measure(
        self, measure: RoadMeasure
    ) -> tuple[list[ResolvedSegment], float, str]:
        """Snap a RoadMeasure to Brescia OSM street geometry."""
        canonical_name, ways = self.find_street_ways(measure.street_name)
        if not ways or not canonical_name:
            return [], 0.0, f"Strada non trovata su OpenStreetMap Brescia: {measure.street_name}"

        has_oneway = all(w.is_oneway for w in ways)
        direction: DirectionType = "ONE_DIRECTION" if has_oneway else measure.direction_hint

        chain = _stitch_ways_longest_chain(ways)
        full_coords = _chain_coords(chain)
        if len(full_coords) < 2:
            return [], 0.0, f"Geometria OSM insufficiente per {canonical_name}"

        full_len = polyline_length_meters(full_coords)
        coords_to_use: Optional[list[tuple[float, float]]] = None
        geo_confidence = 0.0
        note = ""

        has_landmarks = bool(measure.from_landmark or measure.to_landmark)
        if measure.from_landmark and measure.to_landmark:
            n1, p1 = self._resolve_landmark_node_or_point(
                canonical_name, ways, measure.from_landmark
            )
            n2, p2 = self._resolve_landmark_node_or_point(
                canonical_name, ways, measure.to_landmark
            )
            if n1 is not None and n2 is not None and n1 != n2:
                graph_pts = _find_path_between_nodes(ways, n1, n2)
                if graph_pts and len(graph_pts) >= 2:
                    coords_to_use = graph_pts
                    geo_confidence = 0.95
            if coords_to_use is None and p1 is not None and p2 is not None:
                d1, _ = project_point_onto_polyline(p1, full_coords)
                d2, _ = project_point_onto_polyline(p2, full_coords)
                if has_oneway and d1 > d2:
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
            single_lm = measure.from_landmark or measure.to_landmark or ""
            _, p_single = self._resolve_landmark_node_or_point(canonical_name, ways, single_lm)
            if p_single is not None:
                center_d, _ = project_point_onto_polyline(p_single, full_coords)
                coords_to_use = ensure_min_length(full_coords, center_d, min_len=60.0)
                geo_confidence = 0.82

        if coords_to_use is None:
            if not has_landmarks and MIN_POLYLINE_METERS <= full_len <= 1200.0:
                coords_to_use = full_coords
                geo_confidence = 0.78
                note = "Chiusura applicata sull'intera via (lunghezza <= 1.2 km)"
            elif not has_landmarks and full_len > 1200.0:
                return (
                    [],
                    0.50,
                    f"Via {canonical_name} lunga ({full_len:.0f} m) senza estremi/civici chiari",
                )
            else:
                return (
                    [],
                    0.45,
                    f"Impossibile individuare il tratto '{measure.from_landmark}' -> '{measure.to_landmark}' su {canonical_name}",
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

        # Split if > 20 km
        chunks = split_polyline_max_length(coords_to_use, max_len=MAX_POLYLINE_METERS - 1000.0)
        resolved: list[ResolvedSegment] = []
        for chunk in chunks:
            clen = polyline_length_meters(chunk)
            if clen < MIN_POLYLINE_METERS:
                continue
            resolved.append(
                ResolvedSegment(
                    street_name=canonical_name,
                    polyline=format_polyline(chunk),
                    coords=chunk,
                    direction=direction,
                    length_meters=clen,
                )
            )

        if not resolved:
            return [], 0.40, f"Nessun segmento valido prodotto per {canonical_name}"

        final_conf = round(min(measure.confidence, geo_confidence), 3)
        return resolved, final_conf, note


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
            )
        )
    return ways


def _query_overpass_with_mirrors(query: str) -> Optional[dict[str, Any]]:
    for endpoint in OVERPASS_ENDPOINTS:
        for attempt in range(2):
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
                time.sleep(1.0 * (attempt + 1))
    return None


def _post_form_json(url: str, data: dict[str, str], timeout: float = 30.0) -> dict[str, Any]:
    import json

    if requests is not None:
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
