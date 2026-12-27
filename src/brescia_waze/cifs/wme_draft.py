"""Export enriched closure drafts for the WME SDK userscript assistant."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Optional

from brescia_waze.cifs.state_manager import StateManager
from brescia_waze.geo.osm_snapper import BresciaOsmIndex, _component_centroid
from brescia_waze.models import ReviewItem, WmeDraftItem


def _polyline_midpoint(polyline: Optional[str]) -> Optional[list[float]]:
    if not polyline:
        return None
    parts = polyline.strip().split()
    if len(parts) < 4 or len(parts) % 2 != 0:
        return None
    try:
        pts = [(float(parts[i]), float(parts[i + 1])) for i in range(0, len(parts), 2)]
    except ValueError:
        return None
    mid = pts[len(pts) // 2]
    return [round(mid[0], 6), round(mid[1], 6)]


def build_wme_draft_payload(
    state_mgr: StateManager,
    review_items: list[ReviewItem],
    now_dt: datetime,
    *,
    osm_index: Optional[BresciaOsmIndex] = None,
) -> dict:
    """Build docs/wme-closures-draft.json payload containing active, scheduled, suppressed, and review items."""
    items: list[WmeDraftItem] = []
    for ev, suppressed, suppress_reason in state_mgr.non_expired_events_with_override_status(
        now=now_dt
    ):
        status = "suppressed" if suppressed else ("active" if ev.status == "active" else "scheduled")
        items.append(
            WmeDraftItem(
                id=ev.id,
                source_id=ev.source_id,
                act_number=ev.act_number,
                source_url=ev.source_url,
                pdf_url=ev.pdf_url,
                status=status,
                in_cifs_feed=not suppressed,
                type=ev.type,
                subtype=ev.subtype,
                street=ev.street,
                from_landmark=ev.from_landmark,
                to_landmark=ev.to_landmark,
                direction=ev.direction,
                direction_description=ev.direction_description,
                description=ev.description,
                starttime=ev.starttime,
                endtime=ev.endtime,
                schedule=ev.schedule,
                polyline=ev.polyline,
                center=_polyline_midpoint(ev.polyline),
                confidence=ev.confidence,
                reason=suppress_reason if suppressed else "",
                notes=ev.notes,
            )
        )

    for idx, rev in enumerate(review_items, start=1):
        center: Optional[list[float]] = None
        if osm_index is not None and rev.extracted_street:
            _, ways = osm_index.find_street_ways(rev.extracted_street)
            if ways:
                c_lat, c_lon = _component_centroid(ways)
                center = [round(c_lat, 6), round(c_lon, 6)]
        items.append(
            WmeDraftItem(
                id=f"REV-{rev.source_id}-{idx:02d}",
                source_id=rev.source_id,
                act_number=rev.act_number,
                source_url=rev.detail_url,
                pdf_url=rev.pdf_url,
                status="review",
                in_cifs_feed=False,
                street=rev.extracted_street or "(da verificare)",
                description=rev.title[:160],
                center=center,
                confidence=rev.confidence,
                reason=rev.reason,
            )
        )

    return {
        "schema_version": 1,
        "updated_at": now_dt.isoformat(timespec="seconds"),
        "count": len(items),
        "wme_pedestrian_streets": list(state_mgr.wme_pedestrian_streets),
        "items": [it.model_dump() for it in items],
    }


def write_wme_draft_file(
    docs_dir: Path,
    state_mgr: StateManager,
    review_items: list[ReviewItem],
    now_dt: datetime,
    *,
    osm_index: Optional[BresciaOsmIndex] = None,
) -> Path:
    docs_dir.mkdir(parents=True, exist_ok=True)
    payload = build_wme_draft_payload(
        state_mgr, review_items, now_dt, osm_index=osm_index
    )
    out_path = docs_dir / "wme-closures-draft.json"
    out_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return out_path
