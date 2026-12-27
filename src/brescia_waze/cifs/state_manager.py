"""Persistent CIFS event lifecycle manager preserving IDs and active starttimes."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import re
from typing import Optional
from zoneinfo import ZoneInfo

from brescia_waze.config import (
    DEFAULT_ENDTIME_DAYS,
    EXPIRED_RETENTION_HOURS,
    MAX_DESCRIPTION_LEN,
    MAX_TIME_RANGES,
    TIMEZONE_NAME,
)
from brescia_waze.geo.osm_snapper import (
    ResolvedSegment,
    format_polyline,
    normalize_street_name,
)
from brescia_waze.models import CifsEvent, DailySchedule, RawOrdinance, RoadMeasure
from brescia_waze.parser.prefilter import is_non_vehicular_measure_text

ROME_TZ = ZoneInfo(TIMEZONE_NAME)
_DAY_NAMES = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def parse_iso_rome(dt_str: str) -> datetime:
    dt = datetime.fromisoformat(dt_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ROME_TZ)
    return dt.astimezone(ROME_TZ)


def make_event_id(
    act_year: int,
    act_number: str,
    measure_idx: int,
    part_idx: Optional[int] = None,
) -> str:
    clean_num = re.sub(r"[^A-Za-z0-9]+", "", act_number or "0") or "0"
    base = f"BS-{act_year}-{clean_num}-{measure_idx:02d}"
    if part_idx is not None:
        return f"{base}-P{part_idx}"
    return base


def _schedules_to_dict(schedules: list[DailySchedule]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for s in schedules:
        rng = f"{s.start_hhmm}-{s.end_hhmm}"
        for day in s.days:
            lst = out.setdefault(day, [])
            if rng not in lst:
                lst.append(rng)
    return out


def count_schedule_time_ranges(
    start_dt: datetime, end_dt: datetime, schedule: dict[str, list[str]]
) -> int:
    """Count total Waze time range intervals spanned across [start_dt, end_dt]."""
    if not schedule:
        return 1
    total = 0
    cur_date = start_dt.date()
    end_date = end_dt.date()
    while cur_date <= end_date:
        day_key = _DAY_NAMES[cur_date.weekday()]
        total += len(schedule.get(day_key, []))
        cur_date += timedelta(days=1)
    return max(1, total)


def split_window_for_time_ranges(
    start_dt: datetime,
    end_dt: datetime,
    schedule: dict[str, list[str]],
    max_ranges: int = MAX_TIME_RANGES,
) -> list[tuple[datetime, datetime]]:
    """Split an event window if its daily schedule occurrences exceed Waze's 150 limit."""
    if count_schedule_time_ranges(start_dt, end_dt, schedule) <= max_ranges:
        return [(start_dt, end_dt)]

    windows: list[tuple[datetime, datetime]] = []
    chunk_start = start_dt
    cur_date = start_dt.date()
    end_date = end_dt.date()
    acc = 0

    while cur_date <= end_date:
        day_key = _DAY_NAMES[cur_date.weekday()]
        day_count = len(schedule.get(day_key, []))
        if acc + day_count > max_ranges and cur_date > chunk_start.date():
            prev_day_end = datetime.combine(
                cur_date - timedelta(days=1),
                end_dt.timetz(),
            ).astimezone(ROME_TZ)
            windows.append((chunk_start, prev_day_end))
            chunk_start = datetime.combine(
                cur_date, start_dt.timetz()
            ).astimezone(ROME_TZ)
            acc = 0
        acc += day_count
        cur_date += timedelta(days=1)

    windows.append((chunk_start, end_dt))
    return windows


class StateManager:
    """Loads, updates, freezes active starttimes, prunes expired events, and persists state."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.events_path = state_dir / "events.json"
        self.acts_path = state_dir / "processed_acts.json"
        self.overrides_path = state_dir / "manual_overrides.json"
        self.events: dict[str, CifsEvent] = {}
        self.processed_acts: dict[str, dict] = {}
        self.wme_pedestrian_streets: list[str] = []
        self.event_overrides: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        if self.events_path.exists():
            raw = json.loads(self.events_path.read_text(encoding="utf-8"))
            for eid, payload in raw.get("events", {}).items():
                self.events[eid] = CifsEvent.model_validate(payload)
        if self.acts_path.exists():
            raw_acts = json.loads(self.acts_path.read_text(encoding="utf-8"))
            self.processed_acts = raw_acts.get("acts", {})
        if self.overrides_path.exists():
            raw_ov = json.loads(self.overrides_path.read_text(encoding="utf-8"))
            ped = raw_ov.get("wme_pedestrian_streets") or []
            self.wme_pedestrian_streets = [str(s).strip() for s in ped if str(s).strip()]
            ev_ov = raw_ov.get("event_overrides") or {}
            if isinstance(ev_ov, dict):
                self.event_overrides = {
                    str(k): v for k, v in ev_ov.items() if isinstance(v, dict)
                }

    def wme_pedestrian_street_norms(self) -> set[str]:
        return {n for s in self.wme_pedestrian_streets if (n := normalize_street_name(s))}

    def get_event_override(self, event_id: str) -> dict:
        return self.event_overrides.get(event_id, {})

    def is_event_suppressed(self, ev: CifsEvent) -> tuple[bool, str]:
        ov = self.get_event_override(ev.id)
        if ov.get("suppress") is True:
            return True, str(ov.get("reason") or "Soppresso da manual_overrides.json")
        if ov.get("suppress") is False:
            return False, ""
        effective_street = str(ov.get("street") or ev.street)
        if (
            ev.type == "ROAD_CLOSED"
            and normalize_street_name(effective_street) in self.wme_pedestrian_street_norms()
        ):
            return (
                True,
                f"Strada editata come pedonale su WME (manual_overrides.json): {effective_street}",
            )
        return False, ""

    def apply_event_override(self, ev: CifsEvent) -> CifsEvent:
        ov = self.get_event_override(ev.id)
        if not ov:
            return ev
        updates: dict = {}
        if ov.get("street"):
            updates["street"] = str(ov["street"]).strip()
        if ov.get("direction") in ("ONE_DIRECTION", "BOTH_DIRECTIONS"):
            updates["direction"] = ov["direction"]
        if ov.get("polyline"):
            updates["polyline"] = str(ov["polyline"]).strip()
        elif ov.get("reverse_polyline") is True:
            tokens = ev.polyline.strip().split()
            if len(tokens) >= 4 and len(tokens) % 2 == 0:
                pairs = [
                    (float(tokens[i]), float(tokens[i + 1]))
                    for i in range(0, len(tokens), 2)
                ]
                updates["polyline"] = format_polyline(list(reversed(pairs)))
        if ov.get("reason"):
            existing_notes = ev.notes.strip()
            ov_note = f"[override] {ov['reason']}".strip()
            updates["notes"] = f"{existing_notes}; {ov_note}" if existing_notes else ov_note
        return ev.model_copy(update=updates) if updates else ev

    def save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        events_payload = {
            "schema_version": 1,
            "events": {eid: ev.model_dump() for eid, ev in sorted(self.events.items())},
        }
        self.events_path.write_text(
            json.dumps(events_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        acts_payload = {
            "schema_version": 1,
            "acts": self.processed_acts,
        }
        self.acts_path.write_text(
            json.dumps(acts_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    def mark_act_processed(self, ordinance: RawOrdinance, status: str, note: str = "") -> None:
        self.processed_acts[ordinance.source_id] = {
            "act_number": ordinance.act_number,
            "act_year": ordinance.act_year,
            "title": ordinance.title[:200],
            "status": status,
            "note": note,
            "updated_at": datetime.now(ROME_TZ).isoformat(timespec="seconds"),
        }

    def is_act_processed(self, source_id: str) -> bool:
        entry = self.processed_acts.get(source_id)
        if not entry:
            return False
        return entry.get("status") != "retry_osm"

    def upsert_measure(
        self,
        ordinance: RawOrdinance,
        measure: RoadMeasure,
        segments: list[ResolvedSegment],
        measure_idx: int,
        confidence: float,
        now: Optional[datetime] = None,
    ) -> list[CifsEvent]:
        """Insert or update CIFS events while preserving active starttime & IDs."""
        now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
        now_iso = now_dt.isoformat(timespec="seconds")

        # Handle revocations or extensions referencing an existing act number
        if measure.action_type == "REVOCATION" and measure.referenced_act_number:
            for ev in self.events.values():
                if ev.act_number == measure.referenced_act_number:
                    ev.status = "revoked"
                    ev.endtime = now_iso
                    ev.updatetime = now_iso
            return []

        if measure.action_type == "EXTENSION" and measure.referenced_act_number:
            extended: list[CifsEvent] = []
            if measure.end_datetime:
                new_end = parse_iso_rome(measure.end_datetime).isoformat(timespec="seconds")
                for ev in self.events.values():
                    if ev.act_number == measure.referenced_act_number and ev.status != "revoked":
                        ev.endtime = new_end
                        ev.updatetime = now_iso
                        extended.append(ev)
                if extended:
                    return extended

        start_dt = parse_iso_rome(measure.start_datetime)
        if measure.end_datetime:
            end_dt = parse_iso_rome(measure.end_datetime)
        else:
            end_dt = start_dt + timedelta(days=DEFAULT_ENDTIME_DAYS)

        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(hours=1)

        sched_dict = _schedules_to_dict(measure.schedules)
        windows = split_window_for_time_ranges(start_dt, end_dt, sched_dict)
        pdf_url = ordinance.attachments[0].url if ordinance.attachments else None
        desc = measure.short_description[:MAX_DESCRIPTION_LEN].strip()

        upserted: list[CifsEvent] = []
        sub_idx = 0
        for seg in segments:
            for win_idx, (w_start, w_end) in enumerate(windows):
                sub_idx += 1
                part = sub_idx if (len(segments) > 1 or len(windows) > 1) else None
                eid = make_event_id(
                    ordinance.act_year,
                    ordinance.act_number,
                    measure_idx,
                    part_idx=part,
                )
                w_start_iso = w_start.isoformat(timespec="seconds")
                w_end_iso = w_end.isoformat(timespec="seconds")

                existing = self.events.get(eid)
                if existing is not None:
                    existing_start = parse_iso_rome(existing.starttime)
                    is_active = existing_start <= now_dt
                    final_creation = existing.creationtime
                    # CRITICAL Waze rule: NEVER alter starttime once a closure is active
                    final_start = existing.starttime if is_active else w_start_iso
                    changed = (
                        existing.endtime != w_end_iso
                        or existing.polyline != seg.polyline
                        or existing.street != seg.street_name
                        or existing.direction != seg.direction
                        or existing.description != desc
                        or existing.schedule != sched_dict
                        or existing.starttime != final_start
                    )
                    final_update = now_iso if changed else existing.updatetime
                else:
                    final_creation = now_iso
                    final_start = w_start_iso
                    final_update = now_iso

                start_check = parse_iso_rome(final_start)
                end_check = parse_iso_rome(w_end_iso)
                if end_check < now_dt:
                    status = "expired"
                elif start_check <= now_dt:
                    status = "active"
                else:
                    status = "scheduled"

                ev = CifsEvent(
                    id=eid,
                    source_id=ordinance.source_id,
                    act_number=ordinance.act_number,
                    source_url=ordinance.detail_url,
                    pdf_url=pdf_url,
                    creationtime=final_creation,
                    updatetime=final_update,
                    description=desc,
                    type=measure.measure_type,
                    subtype=measure.subtype,
                    street=seg.street_name,
                    polyline=seg.polyline,
                    direction=seg.direction,
                    starttime=final_start,
                    endtime=w_end_iso,
                    schedule=sched_dict,
                    confidence=confidence,
                    status=status,
                    from_landmark=measure.from_landmark,
                    to_landmark=measure.to_landmark,
                    direction_description=measure.direction_description,
                    notes=measure.notes,
                )
                self.events[eid] = ev
                upserted.append(ev)

        return upserted

    def refresh_and_prune(self, now: Optional[datetime] = None) -> None:
        """Update statuses (scheduled/active/expired) and prune expired, revoked, or non-vehicular events."""
        now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
        cutoff = now_dt - timedelta(hours=EXPIRED_RETENTION_HOURS)
        to_delete: list[str] = []
        pruned_non_vehicular_sources: set[str] = set()

        for eid, ev in self.events.items():
            end_dt = parse_iso_rome(ev.endtime)
            start_dt = parse_iso_rome(ev.starttime)
            if is_non_vehicular_measure_text(ev.street, ev.description):
                to_delete.append(eid)
                pruned_non_vehicular_sources.add(ev.source_id)
            elif ev.status == "revoked" or end_dt < cutoff:
                to_delete.append(eid)
            elif end_dt < now_dt:
                ev.status = "expired"
            elif start_dt <= now_dt:
                ev.status = "active"
            else:
                ev.status = "scheduled"

        for eid in to_delete:
            del self.events[eid]

        if pruned_non_vehicular_sources:
            remaining_sources = {ev.source_id for ev in self.events.values()}
            for sid in pruned_non_vehicular_sources:
                if sid not in remaining_sources and sid in self.processed_acts:
                    self.processed_acts[sid]["status"] = "ignored"
                    self.processed_acts[sid]["note"] = (
                        "Escluso: chiusura relativa a corsia/pista ciclabile, "
                        "strada ciclopedonale, sentiero o strada/area pedonale "
                        "(non viabilità automobilistica)"
                    )
                    self.processed_acts[sid]["updated_at"] = now_dt.isoformat(timespec="seconds")

    def non_expired_events_with_override_status(
        self, now: Optional[datetime] = None
    ) -> list[tuple[CifsEvent, bool, str]]:
        """Return non-expired, non-revoked events with effective overrides and suppression status."""
        now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
        result: list[tuple[CifsEvent, bool, str]] = []
        for ev in sorted(self.events.values(), key=lambda e: e.id):
            if ev.status == "revoked":
                continue
            if parse_iso_rome(ev.endtime) >= now_dt:
                suppressed, reason = self.is_event_suppressed(ev)
                eff = self.apply_event_override(ev)
                result.append((eff, suppressed, reason))
        return result

    def active_feed_events(self, now: Optional[datetime] = None) -> list[CifsEvent]:
        """Return non-suppressed events eligible to appear in the Waze CIFS feed."""
        return [
            ev
            for ev, suppressed, _ in self.non_expired_events_with_override_status(now=now)
            if not suppressed
        ]
