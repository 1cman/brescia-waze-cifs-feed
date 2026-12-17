"""End-to-end orchestration pipeline for Brescia Albo Pretorio -> Waze CIFS v2."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import os
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from brescia_waze.cifs.builder import write_feed_files
from brescia_waze.cifs.state_manager import StateManager
from brescia_waze.cifs.validator import validate_feed_directory
from brescia_waze.config import (
    DEFAULT_DOCS_DIR,
    DEFAULT_SCHEMA_PATH,
    DEFAULT_STATE_DIR,
    MIN_CONFIDENCE,
    TIMEZONE_NAME,
)
from brescia_waze.fetchers.albo_brescia import (
    download_attachment_bytes,
    fetch_recent_ordinances,
)
from brescia_waze.geo.osm_snapper import BresciaOsmIndex
from brescia_waze.models import OrdinanceAnalysis, RawOrdinance, ReviewItem
from brescia_waze.parser.ordinance_analyzer import analyze_ordinance
from brescia_waze.parser.pdf_extractor import extract_text_from_pdf_bytes
from brescia_waze.preview.render_map import render_preview_html

logger = logging.getLogger(__name__)
ROME_TZ = ZoneInfo(TIMEZONE_NAME)


def run_sync(
    *,
    docs_dir: Path = DEFAULT_DOCS_DIR,
    state_dir: Path = DEFAULT_STATE_DIR,
    xsd_path: Optional[Path] = DEFAULT_SCHEMA_PATH,
    max_pages: int = 3,
    max_acts: int = 40,
    min_confidence: float = MIN_CONFIDENCE,
    base_pages_url: str = "https://1cman.github.io/brescia-waze-cifs-feed",
    ordinances_override: Optional[list[RawOrdinance]] = None,
    osm_index_override: Optional[BresciaOsmIndex] = None,
    analyze_fn: Optional[Callable[[RawOrdinance], OrdinanceAnalysis]] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Run one complete sync cycle: fetch -> parse -> analyze -> snap -> build -> validate -> render."""
    now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
    state_mgr = StateManager(state_dir)
    review_items: list[ReviewItem] = []

    from brescia_waze.fetchers.albo_brescia import _HttpClient

    http_client = _HttpClient()

    if ordinances_override is not None:
        ordinances = ordinances_override
    else:
        ordinances = fetch_recent_ordinances(
            max_pages=max_pages, max_acts=max_acts, client=http_client
        )

    # Filter acts not yet processed
    new_ordinances = [o for o in ordinances if not state_mgr.is_act_processed(o.source_id)]
    logger.info(
        "Fetched %d traffic candidate ordinances (%d not yet processed)",
        len(ordinances),
        len(new_ordinances),
    )

    gemini_telemetry: dict = {
        "calls_succeeded": 0,
        "calls_failed": 0,
        "last_error": None,
        "model_used": os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
    }
    analyzer = analyze_fn or (
        lambda ord_obj: analyze_ordinance(
            ord_obj, telemetry=gemini_telemetry, pace_seconds=0.35
        )
    )
    gemini_enabled = bool(os.getenv("GEMINI_API_KEY", "").strip())

    stats = {
        "timestamp": now_dt.isoformat(timespec="seconds"),
        "gemini_enabled": gemini_enabled,
        "fetched_candidates": len(ordinances),
        "newly_analyzed": len(new_ordinances),
        "relevant_acts": 0,
        "accepted_events": 0,
        "review_needed_count": 0,
    }

    # Phase 1: Download PDFs and run semantic analysis first so we know exact streets to query
    analyzed_items: list[tuple[RawOrdinance, Optional[str], OrdinanceAnalysis]] = []
    needed_streets: list[str] = []

    for ord_obj in new_ordinances:
        pdf_url = ord_obj.attachments[0].url if ord_obj.attachments else None
        if ord_obj.attachments:
            for att in ord_obj.attachments:
                try:
                    raw_bytes = download_attachment_bytes(att.url, client=http_client)
                    extracted = extract_text_from_pdf_bytes(raw_bytes)
                    if len(extracted.strip()) >= 80:
                        ord_obj.raw_text = f"{ord_obj.raw_text}\n\n{extracted}".strip()
                        pdf_url = att.url
                        break
                except Exception as exc:
                    logger.warning(
                        "Failed downloading/parsing attachment %s: %s", att.url, exc
                    )

        analysis = analyzer(ord_obj)
        analyzed_items.append((ord_obj, pdf_url, analysis))
        if analysis.relevant:
            for m in analysis.measures:
                if m.action_type not in ("REVOCATION", "EXTENSION"):
                    if m.street_name:
                        needed_streets.append(m.street_name)
                    if m.from_landmark:
                        needed_streets.append(m.from_landmark)
                    if m.to_landmark:
                        needed_streets.append(m.to_landmark)

    osm_cache_path = state_dir / "osm_cache.json"
    osm_boundary_path = state_dir / "brescia_boundary.json"
    osm_index: BresciaOsmIndex = osm_index_override or (
        BresciaOsmIndex.load_streets_from_overpass(
            needed_streets, cache_path=osm_cache_path, boundary_path=osm_boundary_path
        )
        if needed_streets
        else BresciaOsmIndex()
    )

    # Phase 2: Snap each measure to OSM road geometry and update persistent state
    for ord_obj, pdf_url, analysis in analyzed_items:
        if not analysis.relevant:
            state_mgr.mark_act_processed(ord_obj, status="ignored", note=analysis.reason)
            continue

        stats["relevant_acts"] += 1
        if not analysis.measures:
            review_items.append(
                ReviewItem(
                    source_id=ord_obj.source_id,
                    act_number=f"{ord_obj.act_number}/{ord_obj.act_year}",
                    title=ord_obj.title,
                    detail_url=ord_obj.detail_url,
                    pdf_url=pdf_url,
                    reason=analysis.reason or "Ordinanza rilevante ma nessuna misura stradale estratta",
                    confidence=0.0,
                    created_at=now_dt.isoformat(timespec="seconds"),
                )
            )
            state_mgr.mark_act_processed(ord_obj, status="review", note="no_measures")
            continue

        any_accepted = False
        any_review = False
        review_reasons_for_act: list[str] = []
        for m_idx, measure in enumerate(analysis.measures, start=1):
            if measure.action_type in ("REVOCATION", "EXTENSION"):
                res_evs = state_mgr.upsert_measure(
                    ord_obj, measure, [], m_idx, measure.confidence, now=now_dt
                )
                if res_evs or measure.action_type == "REVOCATION":
                    any_accepted = True
                    continue

            assert osm_index is not None
            segments, combined_conf, snap_note = osm_index.resolve_measure(measure)
            if not segments or combined_conf < min_confidence:
                any_review = True
                reason_msg = snap_note or (
                    f"Confidenza insufficiente ({combined_conf:.2f} < {min_confidence:.2f})"
                )
                review_reasons_for_act.append(reason_msg)
                review_items.append(
                    ReviewItem(
                        source_id=ord_obj.source_id,
                        act_number=f"{ord_obj.act_number}/{ord_obj.act_year}",
                        title=ord_obj.title,
                        detail_url=ord_obj.detail_url,
                        pdf_url=pdf_url,
                        reason=reason_msg,
                        extracted_street=measure.street_name,
                        confidence=combined_conf,
                        created_at=now_dt.isoformat(timespec="seconds"),
                    )
                )
                continue

            created = state_mgr.upsert_measure(
                ord_obj, measure, segments, m_idx, combined_conf, now=now_dt
            )
            if created:
                any_accepted = True

        if any_accepted and not any_review:
            status_label = "accepted"
        elif any_accepted:
            status_label = "partial_review"
        elif (
            review_reasons_for_act
            and osm_index.had_network_errors
            and all(r.startswith("Strada non trovata") for r in review_reasons_for_act)
        ):
            status_label = "retry_osm"
        else:
            status_label = "review"
        state_mgr.mark_act_processed(ord_obj, status=status_label)

    state_mgr.refresh_and_prune(now=now_dt)
    active_events = state_mgr.active_feed_events(now=now_dt)

    # Write feed files first into docs_dir, validate strictly BEFORE saving state or keeping invalid feeds
    docs_dir.mkdir(parents=True, exist_ok=True)
    write_feed_files(active_events, docs_dir)

    validation_errors = validate_feed_directory(
        docs_dir, xsd_path=xsd_path if (xsd_path and xsd_path.exists()) else None
    )
    if validation_errors:
        raise RuntimeError(
            "Feed validation failed:\n" + "\n".join(validation_errors)
        )

    state_mgr.save()
    if osm_index_override is None and osm_index.total_ways > 0:
        osm_index.save_cache(osm_cache_path)

    review_path = docs_dir / "review_needed.json"
    review_payload = {
        "updated_at": now_dt.isoformat(timespec="seconds"),
        "count": len(review_items),
        "items": [item.model_dump() for item in review_items],
    }
    review_path.write_text(
        json.dumps(review_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    stats["accepted_events"] = len(active_events)
    stats["closures_count"] = sum(1 for e in active_events if e.type == "ROAD_CLOSED")
    stats["incidents_count"] = sum(1 for e in active_events if e.type != "ROAD_CLOSED")
    stats["review_needed_count"] = len(review_items)
    stats["gemini_model"] = gemini_telemetry["model_used"]
    stats["gemini_calls_succeeded"] = gemini_telemetry["calls_succeeded"]
    stats["gemini_calls_failed"] = gemini_telemetry["calls_failed"]
    stats["gemini_last_error"] = gemini_telemetry["last_error"]
    stats["osm_ways_loaded"] = osm_index.total_ways
    stats["osm_streets_indexed"] = len(osm_index.ways_by_norm_name)
    stats["osm_boundary_loaded"] = osm_index.boundary is not None
    stats["osm_cache_hits"] = osm_index.cache_hits
    stats["osm_overpass_ways"] = osm_index.overpass_ways_loaded
    stats["osm_nominatim_ways"] = osm_index.nominatim_ways_loaded
    stats["osm_errors"] = osm_index.network_errors[:5]
    stats["albo_probe_summary"] = [
        {
            "source_id": o.source_id,
            "act": f"{o.act_number}/{o.act_year}",
            "category": o.category,
            "title": o.title[:120],
            "attachments_count": len(o.attachments),
            "pdf_chars": len(o.raw_text),
        }
        for o in ordinances[:5]
    ]

    status_path = docs_dir / "status.json"
    status_path.write_text(
        json.dumps(stats, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    preview_html = render_preview_html(
        events=active_events,
        review_items=review_items,
        status=stats,
        base_pages_url=base_pages_url,
    )
    (docs_dir / "index.html").write_text(preview_html, encoding="utf-8")

    return stats
