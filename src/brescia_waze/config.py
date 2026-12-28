"""Central configuration constants for Brescia Albo Pretorio -> Waze CIFS v2."""

from pathlib import Path

ALBO_BASE_URL = "https://albopretorio.comune.brescia.it/lo/web/trasparenza/albo-pretorio"
ALBO_FALLBACK_URLS = [
    "https://albopretorio.comune.brescia.it/web/trasparenza/papca-p",
    "https://albopretorio.comune.brescia.it/",
]
PORTLET_ID = "jcitygovalbopubblicazioni_WAR_jcitygovalbiportlet"

# Brescia municipality approximate bounding box (min_lat, min_lon, max_lat, max_lon)
BRESCIA_BBOX = (45.475, 10.145, 45.605, 10.310)
BRESCIA_CENTER = (45.5416, 10.2118)

TIMEZONE_NAME = "Europe/Rome"

MIN_POLYLINE_METERS = 30.0
MAX_POLYLINE_METERS = 20000.0
DEFAULT_EXPAND_MIN_METERS = 55.0
ENDPOINT_INSET_METERS = 15.0
MAX_POLYLINE_HOP_METERS = 45.0
LOOP_SPLIT_MIN_METERS = 250.0
LOOP_SPLIT_MAX_GAP_METERS = 60.0
ONEWAY_BRIDGE_MAX_METERS = 25.0
MAX_DESCRIPTION_LEN = 40
MAX_TIME_RANGES = 150
MIN_CONFIDENCE = 0.75
DEFAULT_ENDTIME_DAYS = 14
EXPIRED_RETENTION_HOURS = 24

CIFS_XSD_URL = "https://www.gstatic.com/road-incidents/cifsv2.xsd"

USER_AGENT = (
    "Mozilla/5.0 (compatible; BresciaWazeCIFSFeed/1.0; "
    "+https://github.com/1cman/brescia-waze-cifs-feed)"
)
OVERPASS_ENDPOINTS = [
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
NOMINATIM_ENDPOINT = "https://nominatim.openstreetmap.org/search"

DEFAULT_DOCS_DIR = Path("docs")
DEFAULT_STATE_DIR = Path("state")
DEFAULT_SCHEMA_PATH = Path("schemas/cifsv2.xsd")

WAZE_REVERSE_GEOCODING_URL = (
    "https://www.waze.com/row-partnerhub-api/waze-map/streetsInfo"
)
WAZE_REVERSE_GEOCODING_ENV = "WAZE_REVERSE_GEOCODING_TOKEN"
WAZE_SNAP_MAX_METERS = 25.0
WAZE_AMBIGUITY_MARGIN_METERS = 1.0
WAZE_BOUNDARY_BUFFER_METERS = 8.0
WAZE_BINARY_SEARCH_TOL_METERS = 5.0
WAZE_INTERMEDIATE_PROBE_MIN_LENGTH_METERS = 500.0
WAZE_INTERMEDIATE_PROBE_STEP_METERS = 150.0
WAZE_STRICT_MATCH = True

DISJOINT_COMPONENT_MAX_SPAN_METERS = 250.0
MAX_LANDMARK_SNAP_DISTANCE_METERS = 80.0
DUAL_CARRIAGEWAY_MAX_OFFSET_METERS = 55.0
REVIEW_RETENTION_DAYS = 14

NON_PUBLIC_ACCESS_VALUES = frozenset({"no", "private"})

HIGHWAY_RANK: dict[str, int] = {
    "motorway": 10,
    "trunk": 9,
    "motorway_link": 9,
    "primary": 8,
    "trunk_link": 8,
    "secondary": 7,
    "primary_link": 7,
    "tertiary": 6,
    "secondary_link": 6,
    "unclassified": 5,
    "tertiary_link": 5,
    "residential": 4,
    "living_street": 3,
    "service": 2,
}
