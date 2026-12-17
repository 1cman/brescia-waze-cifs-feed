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


def is_traffic_candidate(title: str, category: str = "") -> bool:
    """Return True if an ordinance title/category likely concerns road traffic or works."""
    t = " ".join((title or "").lower().split())
    c = " ".join((category or "").lower().split())
    combined = f"{c} {t}".strip()

    if not combined:
        return False

    if _PARKING_ONLY_TITLE_RE.search(t) and not _TRANSIT_OVERRIDE_RE.search(t):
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
