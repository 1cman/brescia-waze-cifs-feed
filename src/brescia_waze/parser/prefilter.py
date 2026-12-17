"""Pre-filter for identifying traffic/roadwork/closure ordinances."""

from __future__ import annotations

import re

STRONG_TRAFFIC_KEYWORDS = (
    "viabilit",
    "provvedimenti viabilistic",
    "provvedimenti limitativi al traffico",
    "limitativi al traffico",
    "circolazion",
    "divieto di transito",
    "divieto di circolazione",
    "senso unico",
    "chiusura al traffico",
    "chiusura strad",
    "chiusura temporanea",
    "chiusura al transito",
    "lavori stradal",
    "cantiere stradal",
    "restringimento",
    "interdizione",
    "disciplina viaria",
    "disciplina del traffico",
    "traffico veicolare",
    "manomissione suolo",
    "manomissione del suolo",
    "asfaltatur",
    "modifica temporanea",
    "modifiche alla viabilit",
    "gestione del traffico",
    "settore mobilit",
    "settore infrastrutture stradali",
    "polizia locale",
)

ROAD_CONTEXT_KEYWORDS = (
    "via ",
    "viale ",
    "corso ",
    "piazza ",
    "piazzale ",
    "largo ",
    "vicolo ",
    "strada ",
    "rotatoria",
    "cavalcavia",
    "sottopasso",
    "tangenziale",
    "transito",
    "corsia",
    "carreggiata",
    "chiusur",
    "lavori",
    "scavo",
    "scavi",
    "ztl",
    "cantiere",
)

EXCLUSION_KEYWORDS = (
    "trattamento sanitario obbligatorio",
    "edilizia privata",
    "abbattimento alber",
    "inquinamento acustico",
    "rimozione rifiuti",
    "abbandono rifiuti",
    "bonifica amianto",
    "derattizzazione",
    "disinfestazione",
    "ordinanza di demolizione",
    "demolizione opere abusive",
    "inagibilit",
    "tutela cani",
    "custodia animali",
    "concessione cimiterial",
    "tassa rifiuti",
    "tari",
    "imu",
)

_TSO_RE = re.compile(r"\btso\b", re.IGNORECASE)
_ORD_RE = re.compile(r"\bordinanz[ae]\b", re.IGNORECASE)
_PARKING_ONLY_TITLE_RE = re.compile(
    r"(?:limitativi\s+alla\s+sosta|divieto\s+di\s+sosta)", re.IGNORECASE
)
_TRANSIT_OVERRIDE_RE = re.compile(
    r"(?:traffico|transito|circolazion|chiusur|senso\s+unico|viabilit|carreggiata|corsia)",
    re.IGNORECASE,
)

_NON_VEHICULAR_INFRA_CORE = (
    r"corsi[ae]\s+ciclab\w*"
    r"|pist[ae]\s+ciclab\w*"
    r"|pist[ae]\s+ciclopedonal\w*"
    r"|strad[ae]\s+ciclopedonal\w*"
    r"|percors[oi]\s+ciclopedonal\w*"
    r"|ciclopedonal[ei]"
    r"|ciclovi[ae]"
    r"|sentier[oi]"
    r"|strad[ae]\s+pedonal\w*"
    r"|are[ae]\s+pedonal\w*"
    r"|zon[ae]\s+pedonal\w*"
)

_NON_VEHICULAR_MEASURE_RE = re.compile(
    rf"(?<!attraversamento\s)\b(?:{_NON_VEHICULAR_INFRA_CORE}|percors[oi]\s+pedonal\w*|marciapied[ei])\b",
    re.IGNORECASE,
)

_NON_VEHICULAR_TITLE_RE = re.compile(
    rf"(?<!attraversamento\s)\b(?:{_NON_VEHICULAR_INFRA_CORE}|fruizione\s+escursionistica)\b",
    re.IGNORECASE,
)

_NON_VEHICULAR_CLOSURE_TARGET_RE = re.compile(
    rf"\b(?:chiusur[ae]|chius[oaie]|divieto\s+d[i'’]\s*(?:accesso|transito|circolazione)|interdizione|sospensione|soppressione|vieta)\b"
    rf"[^.;\n]{{0,140}}(?<!attraversamento\s)\b(?:{_NON_VEHICULAR_INFRA_CORE})\b",
    re.IGNORECASE,
)

_VEHICULAR_ROAD_OVERRIDE_RE = re.compile(
    r"\b(?:"
    r"carreggiat[ae]"
    r"|controstrad[ae]"
    r"|traffico\s+veicolare"
    r"|circolazione\s+veicolare"
    r"|transito\s+veicolare"
    r"|viabilit[àa]\s+ordinaria"
    r"|corsia\s+veicolare"
    r"|senso\s+unico\s+alternato"
    r"|istituzione\s+del\s+senso\s+unico"
    r"|doppio\s+senso\s+di\s+circolazione"
    r"|restringimento\s+(?:di|della)\s+carreggiata"
    r")\b",
    re.IGNORECASE,
)


def is_non_vehicular_measure_text(street_name: str, description: str = "") -> bool:
    """Return True if a measure targets a bike lane, cycleway, trail, or pedestrian path/area."""
    combined = " ".join(f"{street_name or ''} {description or ''}".split())
    if not combined:
        return False
    return bool(_NON_VEHICULAR_MEASURE_RE.search(combined))


def is_non_vehicular_only_ordinance(title: str, raw_text: str = "") -> bool:
    """Return True if an ordinance restricts only cycleways, cycle/pedestrian paths, trails, or pedestrian streets."""
    norm_title = " ".join((title or "").split())
    norm_raw = " ".join((raw_text or "").split())
    combined = f"{norm_title}\n{norm_raw}".strip()
    if not combined:
        return False
    if _VEHICULAR_ROAD_OVERRIDE_RE.search(combined):
        return False
    return bool(
        _NON_VEHICULAR_TITLE_RE.search(norm_title)
        or _NON_VEHICULAR_CLOSURE_TARGET_RE.search(combined)
    )


def is_traffic_candidate(title: str, category: str = "") -> bool:
    """Return True if an ordinance title/category likely concerns road traffic or works."""
    t = " ".join((title or "").lower().split())
    c = " ".join((category or "").lower().split())
    combined = f"{c} {t}".strip()

    if not combined:
        return False

    if _PARKING_ONLY_TITLE_RE.search(t) and not _TRANSIT_OVERRIDE_RE.search(t):
        return False

    if _NON_VEHICULAR_TITLE_RE.search(t) and not _VEHICULAR_ROAD_OVERRIDE_RE.search(t):
        return False

    has_strong_traffic = any(kw in combined for kw in STRONG_TRAFFIC_KEYWORDS)
    if has_strong_traffic:
        return True

    if _TSO_RE.search(combined) or any(ex in combined for ex in EXCLUSION_KEYWORDS):
        return False

    is_ordinance = bool(_ORD_RE.search(combined))
    has_road_context = any(kw in t for kw in ROAD_CONTEXT_KEYWORDS)

    if is_ordinance and has_road_context:
        return True

    if "ordinanz" in c and (
        "dirigente" in t or "responsabile" in t or "settore" in t or "mobilit" in t
    ):
        return True

    return False
