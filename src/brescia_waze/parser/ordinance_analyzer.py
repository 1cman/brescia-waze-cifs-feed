"""Ordinance text semantic extraction via Gemini API with deterministic fallback."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import os
import re
from typing import Optional
from zoneinfo import ZoneInfo

from brescia_waze.config import MAX_DESCRIPTION_LEN, TIMEZONE_NAME
from brescia_waze.models import (
    DailySchedule,
    OrdinanceAnalysis,
    RawOrdinance,
    RoadMeasure,
)

try:
    from google import genai
    from google.genai import types
except ImportError:  # pragma: no cover - optional in offline minimal VM
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)
ROME_TZ = ZoneInfo(TIMEZONE_NAME)

_STREET_PATTERN = re.compile(
    r"\b((?:Via|Viale|V\.le|Corso|C\.so|Piazza|P\.zza|P\.za|Piazzale|P\.le|Largo|L\.go|Vicolo|Strada|Tangenziale|Galleria)\s+[A-ZÀ-Úa-zà-ú0-9'’\.\-]+(?:\s+(?:di|del|della|dei|degli|da|d'|san|santa|santi|ss\.|[A-ZÀ-Ú0-9][A-Za-zÀ-ú0-9'’\.\-]+)){0,5})",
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
    return cleaned.strip(" .,:;")
_CIVIC_RANGE_RE = re.compile(
    r"dal\s+civico\s+(\d+(?:/[a-zA-Z])?)\s+al\s+civico\s+(\d+(?:/[a-zA-Z])?)",
    re.IGNORECASE,
)
_DATE_RANGE_RE = re.compile(
    r"dal(?:l[ea]\s+ore\s+\d{1,2}[:.]\d{2}\s+del)?\s*(?:giorno\s+)?(\d{2}[./]\d{2}[./]20\d{2})\s+al(?:\s+giorno)?\s*(\d{2}[./]\d{2}[./]20\d{2})",
    re.IGNORECASE,
)
_SINGLE_DATE_RE = re.compile(
    r"(?:il\s+giorno|in\s+data|dal\s+giorno)\s+(\d{2}[./]\d{2}[./]20\d{2})",
    re.IGNORECASE,
)
_TIME_RANGE_RE = re.compile(
    r"dalle\s+(?:ore\s+)?(\d{1,2})[:.,](\d{2})\s+alle\s+(?:ore\s+)?(\d{1,2})[:.,](\d{2})",
    re.IGNORECASE,
)

GEMINI_SYSTEM_PROMPT = """Sei un analizzatore esperto di ordinanze stradali italiane del Comune di Brescia per la generazione di feed Waze CIFS v2.

Regole rigide da seguire:
1. Valuta se l'ordinanza comporta modifiche reali alla circolazione veicolare (chiusure totali, divieti di transito, sensi unici temporanei, sensi unici alternati, restringimenti di carreggiata, lavori in sede stradale).
2. Se l'ordinanza riguarda SOLO divieti di sosta con rimozione forzata (senza chiusura o restringimento di corsie/transito) oppure aree esclusivamente pedonali, imposta relevant=false.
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
"""


def _format_rome_iso(date_str: str, hhmm: str = "00:00") -> str:
    d_clean = date_str.replace(".", "/")
    day, month, year = map(int, d_clean.split("/"))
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

    has_transit_ban = any(
        kw in lower
        for kw in (
            "divieto di transito",
            "divieto di circolazione",
            "chiusura al traffico",
            "chiusura al transito",
            "chiusura totale",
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

    # Extract street candidates (excluding Comune address footer like Via Donegani)
    streets: list[str] = []
    for m in _STREET_PATTERN.finditer(text):
        st = " ".join(m.group(1).split()).rstrip(".,;:")
        st_l = st.lower()
        if "donegani" in st_l or "loggia" in st_l:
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
        from_landmark = _clean_landmark(m_range.group(1))
        to_landmark = _clean_landmark(m_range.group(2))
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

    m_dates = _DATE_RANGE_RE.search(text)
    if m_dates:
        start_date_str, end_date_str = m_dates.group(1), m_dates.group(2)
        start_iso = _format_rome_iso(start_date_str, start_hhmm)
        end_iso = _format_rome_iso(end_date_str, end_hhmm)
        if m_time and start_date_str != end_date_str:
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
    else:
        m_single = _SINGLE_DATE_RE.search(text)
        if m_single:
            d_str = m_single.group(1)
            start_iso = _format_rome_iso(d_str, start_hhmm)
            end_iso = _format_rome_iso(d_str, end_hhmm)
            confidence = 0.82 if (from_landmark and to_landmark) else 0.70
        else:
            # Fallback to act_date or today
            base_dt = datetime.now(ROME_TZ).replace(hour=8, minute=0, second=0, microsecond=0)
            start_iso = base_dt.isoformat(timespec="seconds")
            end_iso = (base_dt + timedelta(days=7)).isoformat(timespec="seconds")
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


def analyze_ordinance(
    ordinance: RawOrdinance,
    api_key: Optional[str] = None,
    model_name: Optional[str] = None,
) -> OrdinanceAnalysis:
    """Analyze an ordinance via Gemini Structured Outputs, with deterministic fallback."""
    resolved_key = api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "").strip()
    resolved_model = model_name or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

    text_body = (ordinance.raw_text or "").strip()
    if not text_body and not ordinance.title:
        return OrdinanceAnalysis(relevant=False, reason="Nessun testo disponibile")

    if resolved_key and genai is not None and types is not None:
        try:
            client = genai.Client(api_key=resolved_key)
            prompt = (
                f"Numero atto: {ordinance.act_number}/{ordinance.act_year}\n"
                f"Data atto/pubblicazione: {ordinance.act_date or ordinance.pub_start or 'N/D'}\n"
                f"Titolo Albo: {ordinance.title}\n\n"
                f"Testo integrale ordinanza:\n{text_body[:24000]}"
            )
            response = client.models.generate_content(
                model=resolved_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    system_instruction=GEMINI_SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    response_schema=OrdinanceAnalysis,
                    temperature=0.1,
                ),
            )
            if response.parsed is not None and isinstance(response.parsed, OrdinanceAnalysis):
                analysis = response.parsed
            elif response.text:
                analysis = OrdinanceAnalysis.model_validate_json(response.text)
            else:
                raise ValueError("Gemini ha restituito una risposta vuota")

            for m in analysis.measures:
                if len(m.short_description) > MAX_DESCRIPTION_LEN:
                    m.short_description = m.short_description[:MAX_DESCRIPTION_LEN].rstrip()
            return analysis
        except Exception as exc:
            logger.warning(
                "Gemini analysis failed for act %s/%s (%s), falling back to heuristic",
                ordinance.act_number,
                ordinance.act_year,
                exc,
            )

    return analyze_ordinance_heuristic(ordinance)
