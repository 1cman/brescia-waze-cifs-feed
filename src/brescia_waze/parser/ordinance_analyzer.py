"""Ordinance text semantic extraction via Gemini API with deterministic fallback."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
import json
import logging
import os
import re
import time
from typing import Any, Optional
from zoneinfo import ZoneInfo

from brescia_waze.config import MAX_DESCRIPTION_LEN, TIMEZONE_NAME
from brescia_waze.models import (
    DailySchedule,
    OrdinanceAnalysis,
    RawOrdinance,
    RoadMeasure,
)
from brescia_waze.parser.prefilter import (
    is_non_vehicular_measure_text,
    is_non_vehicular_only_ordinance,
)

try:
    from google import genai
    from google.genai import types
except ImportError:  # pragma: no cover - optional in offline minimal VM
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)
ROME_TZ = ZoneInfo(TIMEZONE_NAME)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-2.5-flash-lite",
)

_ITALIAN_MONTHS = {
    "gennaio": 1,
    "febbraio": 2,
    "marzo": 3,
    "aprile": 4,
    "maggio": 5,
    "giugno": 6,
    "luglio": 7,
    "agosto": 8,
    "settembre": 9,
    "ottobre": 10,
    "novembre": 11,
    "dicembre": 12,
}

_OFFICE_STREET_HINTS = ("donegani", "loggia")
_OFFICE_MARCONI_RE = re.compile(r"\bmarconi\b\s*,?\s*(?:n\.?\s*)?12\b", re.IGNORECASE)
_TRAILING_STOPWORDS = frozenset(
    {"e", "ed", "o", "da", "dal", "di", "del", "della", "a", "al", "in", "il", "lo", "la", "l", "per", "con"}
)

_STREET_PATTERN = re.compile(
    r"\b((?:Via|Viale|V\.le|Corso|C\.so|Piazza|P\.zza|P\.za|Piazzale|P\.le|Largo|L\.go|Vicolo|Strada|Tangenziale|Galleria)\s+[A-ZÀ-Úa-zà-ú0-9'’\.\-]+(?:\s+(?:(?:di|del|della|dei|degli|da|san|santa|santi)\b|d'|ss\.|[A-ZÀ-Ú0-9][A-Za-zÀ-ú0-9'’\.\-]+)){0,5})",
    re.MULTILINE,
)
_RANGE_RE = re.compile(
    r"nel\s+tratto\s+(?:compreso\s+)?tra\s+(?:il\s+civico\s+\d+(?:/[a-zA-Z])?|l'intersezione\s+con\s+)?([^\n,;]+?)\s+(?:e|ed)\s+(?:l'intersezione\s+con\s+)?([^\n,;\.]+?)(?=\s+(?:dal(?:l[ea])?\s|il\s+giorno\b|in\s+data\b|fino\s+al\b|per\s+(?:lavori|cantiere|esecuzione|consentire|manomissione|scav)|nel\s+periodo\b|limitatamente\b)|[,;\.]|$)",
    re.IGNORECASE,
)


def _clean_landmark(raw: str) -> str:
    cleaned = " ".join(raw.strip(" .,:;").split())
    cleaned = re.split(
        r"\s+(?:dal(?:l[ea])?\s|il\s+giorno\b|in\s+data\b|fino\s+al\b|per\s+(?:lavori|cantiere|esecuzione|consentire|manomissione|scav))",
        cleaned,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    cleaned = cleaned.strip(" .,:;")
    return cleaned if _is_valid_street_or_landmark(cleaned) else ""


def _is_valid_street_or_landmark(candidate: str) -> bool:
    s = " ".join((candidate or "").strip().split())
    if not s:
        return False
    low = s.lower()
    if any(hint in low for hint in _OFFICE_STREET_HINTS):
        return False
    if _OFFICE_MARCONI_RE.search(low):
        return False
    if re.search(r"\bcivico\b", low):
        return True
    tokens = re.findall(r"[A-Za-zÀ-Úà-ú0-9]+", low)
    if len(tokens) < 2:
        return False
    if tokens[-1] in _TRAILING_STOPWORDS:
        return False
    if len(tokens[-1]) < 2 and not re.search(r"\d", tokens[-1]):
        return False
    return True


_CIVIC_RANGE_RE = re.compile(
    r"dal\s+civico\s+(\d+(?:/[a-zA-Z])?)\s+al\s+civico\s+(\d+(?:/[a-zA-Z])?)",
    re.IGNORECASE,
)
_DATE_RANGE_RE = re.compile(
    r"dal(?:l[ea]\s+ore\s+\d{1,2}[:.,]\d{2}\s+del)?\s*(?:giorno\s+)?(\d{1,2}[./]\d{1,2}[./\s]20\d{2})\s+al(?:\s+giorno)?\s*(\d{1,2}[./]\d{1,2}[./\s]20\d{2})",
    re.IGNORECASE,
)
_SINGLE_DATE_RE = re.compile(
    r"(?:il\s+giorno|in\s+data|dal\s+giorno|del)\s+(\d{1,2}[./]\d{1,2}[./\s]20\d{2})",
    re.IGNORECASE,
)
_MONTHS_PATTERN = "|".join(_ITALIAN_MONTHS.keys())
_IT_SAME_MONTH_RANGE_RE = re.compile(
    rf"dal(?:l[ea]\s+ore\s+\d{{1,2}}[:.,]\d{{2}}\s+del)?\s*(\d{{1,2}})\s+al\s+(\d{{1,2}})\s+({_MONTHS_PATTERN})\s+(20\d{{2}})",
    re.IGNORECASE,
)
_IT_TWO_DATE_RANGE_RE = re.compile(
    rf"dal(?:l[ea]\s+ore\s+\d{{1,2}}[:.,]\d{{2}}\s+del)?\s*(\d{{1,2}})\s+({_MONTHS_PATTERN})(?:\s+(20\d{{2}}))?\s+al(?:\s+giorno)?\s*(\d{{1,2}})\s+({_MONTHS_PATTERN})(?:\s+(20\d{{2}}))?",
    re.IGNORECASE,
)
_IT_SINGLE_DATE_RE = re.compile(
    rf"(?:del|il\s+giorno|il|dal)\s+(\d{{1,2}})\s+({_MONTHS_PATTERN})\s+(20\d{{2}})",
    re.IGNORECASE,
)
_TIME_RANGE_RE = re.compile(
    r"dalle\s+(?:ore\s+)?(\d{1,2})[:.,](\d{2})\s+alle\s+(?:ore\s+)?(\d{1,2})[:.,](\d{2})",
    re.IGNORECASE,
)

GEMINI_SYSTEM_PROMPT = """Sei un analizzatore esperto di ordinanze stradali italiane del Comune di Brescia per la generazione di feed Waze CIFS v2.

Regole rigide da seguire:
1. Valuta se l'ordinanza comporta modifiche reali alla circolazione veicolare (chiusure totali, divieti di transito, sensi unici temporanei, sensi unici alternati, restringimenti di carreggiata, lavori in sede stradale).
2. NON applicare MAI alcuna chiusura se l'ordinanza (o la singola misura) riguarda corsie o piste ciclabili, ciclovie, strade/piste/percorsi ciclopedonali, sentieri/boschi, marciapiedi o strade/aree pedonali, oppure SOLO divieti di sosta con rimozione forzata (senza chiusura o restringimento della carreggiata automobilistica). Se l'ordinanza riguarda solo tali percorsi non veicolari (anche se cita "transito carraio, pedonale e ciclabile" su una pista sterrata/bosco individuata "tra Via A e Via B"), imposta relevant=false e measures=[] senza trasformare mai Via A e Via B in chiusure per le auto; nelle ordinanze miste estrai solo le misure sulla carreggiata automobilistica.
3. REGOLA UNA STRADA = UN ELEMENTO: se l'ordinanza chiude o interessa più vie distinte, crea un oggetto RoadMeasure separato per CIASCUNA singola via/strada. Non unire due vie diverse in un unico RoadMeasure.
4. Tipo e sottotipo:
   - ROAD_CLOSED + ROAD_CLOSED_CONSTRUCTION: chiusura totale al transito di tutte le corsie per lavori/scavi/cantieri (anche se con eccezione "eccetto residenti" o "mezzi di soccorso").
   - ROAD_CLOSED + ROAD_CLOSED_EVENT: chiusura totale al transito per manifestazioni, mercati, gare o eventi pubblici.
   - HAZARD + HAZARD_ON_ROAD_LANE_CLOSED: senso unico alternato, chiusura parziale di corsia o carreggiata ridotta.
   - HAZARD + HAZARD_ON_ROAD_CONSTRUCTION: lavori stradali o cantiere con circolazione consentita / restringimento senza chiusura totale.
5. Direzione:
   - BOTH_DIRECTIONS se chiusura/impatto su entrambi i sensi di marcia.
   - ONE_DIRECTION se chiusura di un solo senso di marcia o strada a senso unico (indica in direction_description da quale via verso quale via).
6. Date e orari:
   - Formatta start_datetime ed end_datetime in ISO-8601 completo con fuso Europe/Rome (+01:00 in ora solare, +02:00 in ora legale).
   - Se il cantiere è attivo solo in una fascia oraria quotidiana ripetuta su più giorni (es. 08:30-17:30), popola schedules con i giorni interessati e l'intervallo HH:MM.
7. short_description DEVE avere lunghezza massima 40 caratteri e includere il numero ordinanza (es. "Lavori - Ord. 4188/2026" o "Chiusura - Ord. 4188/2026").
8. Estrai sempre from_landmark e to_landmark quando specificati nel testo (es. incrocio con altra via o numero civico).
9. Assegna confidence (0.0-1.0): >= 0.85 se strada, tratto e date sono espliciti; < 0.70 se il tratto stradale o le date sono ambigui o mancanti.
10. Se trattasi di proroga o revoca di precedente ordinanza, imposta action_type ("EXTENSION" o "REVOCATION") e referenced_act_number.
11. TOPONOMASTICA E DATE ITALIANE:
   - In street_name e nei landmark MANTIENI SEMPRE il nome del quartiere, frazione o villaggio ed espandi le abbreviazioni ("Vill. Badia"->"Villaggio Badia", "Q.re Abba"->"Quartiere Giuseppe Cesare Abba", "Vill. Sereno"->"Villaggio Sereno", "Vill. Prealpino"->"Villaggio Prealpino", "Vill. Violino"->"Villaggio Violino", "Vill. la Famiglia"->"Villaggio la Famiglia", "V.le"->"Viale", "P.zza"->"Piazza", "C.so"->"Corso", "F.lli"->"Fratelli"). NON accorciare mai "Via Quinta Vill. Badia" in "Via Quinta": a Brescia esistono più vie con lo stesso numero ordinale in villaggi diversi.
   - Escludi gli indirizzi degli uffici comunali nell'intestazione o nel piè di pagina (Via Marconi 12, Via Donegani, Piazza Loggia) SOLO quando compaiono come recapiti d'ufficio, NON quando la strada è oggetto dell'ordinanza (es. chiusura di Via Marconi).
   - Formatta eventuali numeri civici in from_landmark/to_landmark come "civico 28a" o "civico 102" (senza parole come "altezza" o "fronte").
   - Riconosci date scritte per esteso in italiano (es. "21 dicembre 2026", "dal 15 al 18 dicembre 2026") e orari con la virgola ("dalle ore 8,00 alle ore 18,00").
"""


def _format_rome_iso(date_str: str, hhmm: str = "00:00") -> str:
    d_clean = re.sub(r"\s+", "/", date_str.strip().replace(".", "/"))
    day, month, year = map(int, d_clean.split("/"))
    hh, mm = map(int, hhmm.split(":"))
    dt = datetime(year, month, day, hh, mm, 0, tzinfo=ROME_TZ)
    return dt.isoformat(timespec="seconds")


def _build_rome_iso(year: int, month: int, day: int, hhmm: str = "00:00") -> str:
    hh, mm = map(int, hhmm.split(":"))
    dt = datetime(year, month, day, hh, mm, 0, tzinfo=ROME_TZ)
    return dt.isoformat(timespec="seconds")


def _truncate_desc(prefix: str, act_number: str, act_year: int) -> str:
    suffix = f"Ord. {act_number}/{act_year}"
    candidate = f"{prefix} - {suffix}"
    if len(candidate) <= MAX_DESCRIPTION_LEN:
        return candidate
    max_prefix = MAX_DESCRIPTION_LEN - len(suffix) - 3
    if max_prefix >= 4:
        return f"{prefix[:max_prefix].rstrip()} - {suffix}"
    return suffix[:MAX_DESCRIPTION_LEN]


def analyze_ordinance_heuristic(ordinance: RawOrdinance) -> OrdinanceAnalysis:
    """Deterministic Italian regex parser used as fallback when Gemini API key is absent."""
    text = f"{ordinance.title}\n{ordinance.raw_text}".strip()
    lower = text.lower()

    if not text:
        return OrdinanceAnalysis(relevant=False, reason="Testo ordinanza vuoto")

    if is_non_vehicular_only_ordinance(ordinance.title, ordinance.raw_text):
        return OrdinanceAnalysis(
            relevant=False,
            reason=(
                "Provvedimento relativo esclusivamente a corsie/piste ciclabili, "
                "strade ciclopedonali, sentieri o strade/aree pedonali "
                "(nessuna chiusura alla viabilità automobilistica)"
            ),
        )

    has_transit_ban = any(
        kw in lower
        for kw in (
            "divieto di transito",
            "divieto di circolazione",
            "chiusura al traffico",
            "chiusura al transito",
            "chiusura totale",
            "chiusura della controstrada",
            "chiusura della carreggiata",
            "chiusura alla viabilità ordinaria",
            "chiusura alla viabilita ordinaria",
            "sospensione della circolazione",
            "interdizione al transito",
            "chiusa al traffico",
        )
    )
    has_partial_impact = any(
        kw in lower
        for kw in (
            "senso unico alternato",
            "restringimento di carreggiata",
            "restringimento della carreggiata",
            "chiusura parziale",
            "chiusura della corsia",
            "istituzione del senso unico",
        )
    )
    has_parking_only = "divieto di sosta" in lower and not (has_transit_ban or has_partial_impact)

    if has_parking_only or (not has_transit_ban and not has_partial_impact):
        return OrdinanceAnalysis(
            relevant=False,
            reason="Nessuna chiusura o restrizione di corsia/transito rilevata (solo sosta o non pertinente)",
        )

    is_event = any(
        kw in lower for kw in ("manifestazione", "evento", "processione", "corsa", "gara", "fiera", "mercato")
    )
    if has_transit_ban:
        measure_type = "ROAD_CLOSED"
        subtype = "ROAD_CLOSED_EVENT" if is_event else "ROAD_CLOSED_CONSTRUCTION"
        prefix = "Evento" if is_event else "Lavori stradali"
    else:
        measure_type = "HAZARD"
        subtype = (
            "HAZARD_ON_ROAD_LANE_CLOSED"
            if ("senso unico" in lower or "corsia" in lower)
            else "HAZARD_ON_ROAD_CONSTRUCTION"
        )
        prefix = "Cantiere" if not is_event else "Viabilita"

    # Extract street candidates (excluding Comune office addresses and malformed tokens)
    streets: list[str] = []
    for m in _STREET_PATTERN.finditer(text):
        st = " ".join(m.group(1).split()).rstrip(".,;:")
        if not _is_valid_street_or_landmark(st):
            continue
        if st not in streets:
            streets.append(st)

    if not streets:
        return OrdinanceAnalysis(
            relevant=True,
            reason="Ordinanza di traffico rilevata ma nessuna via identificata dal fallback",
            measures=[],
        )

    primary_street = streets[0]
    from_landmark: Optional[str] = None
    to_landmark: Optional[str] = None

    m_range = _RANGE_RE.search(text)
    if m_range:
        cand_from = _clean_landmark(m_range.group(1))
        cand_to = _clean_landmark(m_range.group(2))
        from_landmark = cand_from or None
        to_landmark = cand_to or None
    else:
        m_civ = _CIVIC_RANGE_RE.search(text)
        if m_civ:
            from_landmark = f"civico {m_civ.group(1)}"
            to_landmark = f"civico {m_civ.group(2)}"
        elif len(streets) >= 3:
            from_landmark = streets[1]
            to_landmark = streets[2]

    # Dates & times
    start_hhmm = "00:00"
    end_hhmm = "23:59"
    schedules: list[DailySchedule] = []
    m_time = _TIME_RANGE_RE.search(text)
    if m_time:
        start_hhmm = f"{int(m_time.group(1)):02d}:{m_time.group(2)}"
        end_hhmm = f"{int(m_time.group(3)):02d}:{m_time.group(4)}"

    start_iso: Optional[str] = None
    end_iso: Optional[str] = None
    multi_day = False
    has_explicit_dates = False

    m_dates = _DATE_RANGE_RE.search(text)
    m_it_same = _IT_SAME_MONTH_RANGE_RE.search(text) if not m_dates else None
    m_it_two = _IT_TWO_DATE_RANGE_RE.search(text) if not (m_dates or m_it_same) else None
    m_single = _SINGLE_DATE_RE.search(text) if not (m_dates or m_it_same or m_it_two) else None
    m_it_single = (
        _IT_SINGLE_DATE_RE.search(text)
        if not (m_dates or m_it_same or m_it_two or m_single)
        else None
    )

    if m_dates:
        start_date_str, end_date_str = m_dates.group(1), m_dates.group(2)
        start_iso = _format_rome_iso(start_date_str, start_hhmm)
        end_iso = _format_rome_iso(end_date_str, end_hhmm)
        multi_day = start_date_str != end_date_str
        has_explicit_dates = True
    elif m_it_same:
        d1, d2, month_name, year_str = m_it_same.groups()
        mon = _ITALIAN_MONTHS[month_name.lower()]
        yr = int(year_str)
        start_iso = _build_rome_iso(yr, mon, int(d1), start_hhmm)
        end_iso = _build_rome_iso(yr, mon, int(d2), end_hhmm)
        multi_day = int(d1) != int(d2)
        has_explicit_dates = True
    elif m_it_two:
        d1, mon1_name, yr1_str, d2, mon2_name, yr2_str = m_it_two.groups()
        yr1 = int(yr1_str or yr2_str or ordinance.act_year)
        yr2 = int(yr2_str or yr1)
        mon1 = _ITALIAN_MONTHS[mon1_name.lower()]
        mon2 = _ITALIAN_MONTHS[mon2_name.lower()]
        start_iso = _build_rome_iso(yr1, mon1, int(d1), start_hhmm)
        end_iso = _build_rome_iso(yr2, mon2, int(d2), end_hhmm)
        multi_day = (yr1, mon1, int(d1)) != (yr2, mon2, int(d2))
        has_explicit_dates = True
    elif m_single:
        d_str = m_single.group(1)
        start_iso = _format_rome_iso(d_str, start_hhmm)
        end_iso = _format_rome_iso(d_str, end_hhmm)
        has_explicit_dates = True
    elif m_it_single:
        d1, mon_name, yr_str = m_it_single.groups()
        mon = _ITALIAN_MONTHS[mon_name.lower()]
        yr = int(yr_str)
        start_iso = _build_rome_iso(yr, mon, int(d1), start_hhmm)
        end_iso = _build_rome_iso(yr, mon, int(d1), end_hhmm)
        has_explicit_dates = True
    else:
        base_dt = datetime.now(ROME_TZ).replace(hour=8, minute=0, second=0, microsecond=0)
        start_iso = base_dt.isoformat(timespec="seconds")
        end_iso = (base_dt + timedelta(days=7)).isoformat(timespec="seconds")

    if has_explicit_dates:
        if m_time and multi_day:
            schedules.append(
                DailySchedule(
                    days=[
                        "monday",
                        "tuesday",
                        "wednesday",
                        "thursday",
                        "friday",
                        "saturday",
                        "sunday",
                    ],
                    start_hhmm=start_hhmm,
                    end_hhmm=end_hhmm,
                )
            )
            confidence = 0.85 if (from_landmark and to_landmark) else 0.72
        elif multi_day:
            confidence = 0.85 if (from_landmark and to_landmark) else 0.72
        else:
            confidence = 0.82 if (from_landmark and to_landmark) else 0.70
    else:
        confidence = 0.55

    direction_hint = "ONE_DIRECTION" if "senso unico" in lower and not has_transit_ban else "BOTH_DIRECTIONS"

    action_type = "NEW"
    ref_act = None
    if "revoca" in lower:
        action_type = "REVOCATION"
    elif "proroga" in lower:
        action_type = "EXTENSION"

    measure = RoadMeasure(
        street_name=primary_street,
        from_landmark=from_landmark,
        to_landmark=to_landmark,
        measure_type=measure_type,  # type: ignore[arg-type]
        subtype=subtype,  # type: ignore[arg-type]
        direction_hint=direction_hint,  # type: ignore[arg-type]
        start_datetime=start_iso,
        end_datetime=end_iso,
        schedules=schedules,
        short_description=_truncate_desc(prefix, ordinance.act_number, ordinance.act_year),
        confidence=confidence,
        action_type=action_type,  # type: ignore[arg-type]
        referenced_act_number=ref_act,
        notes="Analisi effettuata con parser deterministico (fallback senza Gemini API)",
    )
    return OrdinanceAnalysis(
        relevant=True,
        reason="Provvedimento stradale estratto via fallback deterministico",
        measures=[measure],
    )


def _resolve_schema_node(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, list):
        return [_resolve_schema_node(item, defs) for item in node]
    if not isinstance(node, dict):
        return node

    if "$ref" in node:
        ref = str(node["$ref"])
        ref_name = ref.rsplit("/", 1)[-1]
        base = copy.deepcopy(defs.get(ref_name, {}))
        merged = {**base, **{k: v for k, v in node.items() if k != "$ref"}}
        return _resolve_schema_node(merged, defs)

    out: dict[str, Any] = {}
    if "anyOf" in node and isinstance(node["anyOf"], list):
        subs = [_resolve_schema_node(s, defs) for s in node["anyOf"]]
        types_list = [s.get("type") for s in subs if isinstance(s, dict) and s.get("type")]
        non_null = [s for s in subs if not (isinstance(s, dict) and s.get("type") == "null")]
        if len(non_null) == 1 and "null" in types_list and isinstance(non_null[0], dict):
            prim_type = non_null[0].get("type")
            if isinstance(prim_type, str):
                out = {k: v for k, v in non_null[0].items() if k != "type"}
                out["type"] = [prim_type, "null"]
            else:
                out["anyOf"] = subs
        else:
            out["anyOf"] = subs

    for key, val in node.items():
        if key in ("$defs", "$ref", "$schema", "default", "title", "additionalProperties", "anyOf"):
            continue
        out[key] = _resolve_schema_node(val, defs)
    return out


def _build_gemini_json_schema() -> dict[str, Any]:
    """Build a flattened JSON Schema compatible with Gemini response_json_schema."""
    raw = OrdinanceAnalysis.model_json_schema()
    defs = raw.get("$defs", {})
    return _resolve_schema_node(raw, defs)


def _sanitize_error(exc: Exception) -> str:
    msg = re.sub(r"AIza[A-Za-z0-9_\-]+", "AIza***", str(exc))
    return " ".join(msg.split())[:220]


def _extract_json_text(raw: str) -> str:
    s = (raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s*```$", "", s)
    return s.strip()


def analyze_ordinance(
    ordinance: RawOrdinance,
    api_key: Optional[str] = None,
    model_name: Optional[str] = None,
    telemetry: Optional[dict[str, Any]] = None,
    pace_seconds: float = 0.0,
) -> OrdinanceAnalysis:
    """Analyze an ordinance via Gemini Structured Outputs, with deterministic fallback."""
    resolved_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "").strip()
    requested_model = (
        model_name or os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    ).strip() or DEFAULT_GEMINI_MODEL

    text_body = (ordinance.raw_text or "").strip()
    if not text_body and not ordinance.title:
        return OrdinanceAnalysis(relevant=False, reason="Nessun testo disponibile")

    if is_non_vehicular_only_ordinance(ordinance.title, text_body):
        return OrdinanceAnalysis(
            relevant=False,
            reason=(
                "Provvedimento relativo esclusivamente a corsie/piste ciclabili, "
                "strade ciclopedonali, sentieri o strade/aree pedonali "
                "(nessuna chiusura alla viabilità automobilistica)"
            ),
        )

    if resolved_key and genai is not None and types is not None:
        schema_dict = _build_gemini_json_schema()
        model_candidates = [requested_model]
        for fb_model in GEMINI_FALLBACK_MODELS:
            if fb_model not in model_candidates:
                model_candidates.append(fb_model)

        last_exc: Optional[Exception] = None
        client = None
        try:
            client = genai.Client(api_key=resolved_key)
        except Exception as exc:
            last_exc = exc

        if client is not None:
            prompt = (
                f"Numero atto: {ordinance.act_number}/{ordinance.act_year}\n"
                f"Data atto/pubblicazione: {ordinance.act_date or ordinance.pub_start or 'N/D'}\n"
                f"Titolo Albo: {ordinance.title}\n\n"
                f"Testo integrale ordinanza:\n{text_body[:24000]}"
            )
            plain_json_instruction = (
                f"{GEMINI_SYSTEM_PROMPT}\n\n"
                f"Restituisci esclusivamente JSON valido conforme a questo schema:\n"
                f"{json.dumps(schema_dict, ensure_ascii=False)}"
            )

            use_plain_json_mode = False
            for active_model in model_candidates:
                model_not_found = False
                for attempt in range(3):
                    try:
                        if not use_plain_json_mode:
                            try:
                                cfg = types.GenerateContentConfig(
                                    system_instruction=GEMINI_SYSTEM_PROMPT,
                                    response_mime_type="application/json",
                                    response_json_schema=schema_dict,
                                )
                            except (TypeError, ValueError):
                                use_plain_json_mode = True
                                cfg = types.GenerateContentConfig(
                                    system_instruction=plain_json_instruction,
                                    response_mime_type="application/json",
                                )
                        else:
                            cfg = types.GenerateContentConfig(
                                system_instruction=plain_json_instruction,
                                response_mime_type="application/json",
                            )

                        try:
                            response = client.models.generate_content(
                                model=active_model,
                                contents=prompt,
                                config=cfg,
                            )
                        except Exception as schema_exc:
                            err_up = str(schema_exc).upper()
                            if (
                                not use_plain_json_mode
                                and (
                                    "INVALID_ARGUMENT" in err_up
                                    or "400" in err_up
                                    or "SCHEMA" in err_up
                                )
                            ):
                                use_plain_json_mode = True
                                fallback_cfg = types.GenerateContentConfig(
                                    system_instruction=plain_json_instruction,
                                    response_mime_type="application/json",
                                )
                                response = client.models.generate_content(
                                    model=active_model,
                                    contents=prompt,
                                    config=fallback_cfg,
                                )
                            else:
                                raise

                        parsed_val = getattr(response, "parsed", None)
                        if parsed_val is not None and isinstance(parsed_val, OrdinanceAnalysis):
                            analysis = parsed_val
                        elif getattr(response, "text", None):
                            analysis = OrdinanceAnalysis.model_validate_json(
                                _extract_json_text(response.text)
                            )
                        else:
                            raise ValueError("Gemini ha restituito una risposta vuota")

                        for m in analysis.measures:
                            if len(m.short_description) > MAX_DESCRIPTION_LEN:
                                m.short_description = m.short_description[:MAX_DESCRIPTION_LEN].rstrip()

                        if analysis.relevant and analysis.measures:
                            orig_count = len(analysis.measures)
                            analysis.measures = [
                                m
                                for m in analysis.measures
                                if not (
                                    m.action_type == "NEW"
                                    and is_non_vehicular_measure_text(m.street_name, m.short_description)
                                )
                            ]
                            if orig_count > 0 and not analysis.measures:
                                analysis.relevant = False
                                analysis.reason = (
                                    "Escluso automaticamente: misure relative esclusivamente a "
                                    "corsie/piste ciclabili, strade ciclopedonali, sentieri o strade/aree pedonali"
                                )

                        if telemetry is not None:
                            telemetry["calls_succeeded"] = telemetry.get("calls_succeeded", 0) + 1
                            telemetry["model_used"] = active_model
                        if pace_seconds > 0:
                            time.sleep(pace_seconds)
                        return analysis

                    except Exception as exc:
                        last_exc = exc
                        err_up = str(exc).upper()
                        if "404" in err_up or "NOT_FOUND" in err_up:
                            model_not_found = True
                            break
                        if (
                            (
                                "429" in err_up
                                or "RESOURCE_EXHAUSTED" in err_up
                                or "503" in err_up
                                or "UNAVAILABLE" in err_up
                            )
                            and attempt < 2
                        ):
                            time.sleep((3.0, 8.0)[attempt])
                            continue
                        break

                if not model_not_found:
                    break

        if last_exc is not None:
            sanitized = _sanitize_error(last_exc)
            if telemetry is not None:
                telemetry["calls_failed"] = telemetry.get("calls_failed", 0) + 1
                telemetry["last_error"] = sanitized
            logger.warning(
                "Gemini analysis failed for act %s/%s (%s), falling back to heuristic",
                ordinance.act_number,
                ordinance.act_year,
                sanitized,
            )

    return analyze_ordinance_heuristic(ordinance)
