"""End-to-end orchestration pipeline for Brescia Albo Pretorio -> Waze CIFS v2."""

from __future__ import annotations

from datetime import datetime, timedelta
import difflib
import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from brescia_waze.cifs.builder import write_feed_files
from brescia_waze.cifs.state_manager import StateManager, parse_iso_rome
from brescia_waze.cifs.validator import parse_polyline_coords, validate_feed_directory
from brescia_waze.cifs.wme_draft import write_wme_draft_file
from brescia_waze.config import (
    DEFAULT_DOCS_DIR,
    DEFAULT_SCHEMA_PATH,
    DEFAULT_STATE_DIR,
    MAX_DESCRIPTION_LEN,
    MIN_CONFIDENCE,
    REVIEW_RETENTION_DAYS,
    TIMEZONE_NAME,
)
from brescia_waze.fetchers.albo_brescia import (
    download_attachment_bytes,
    fetch_recent_ordinances,
)
from brescia_waze.geo.osm_snapper import (
    BresciaBoundary,
    BresciaOsmIndex,
    normalize_street_name,
)
from brescia_waze.geo.waze_geocoder import WazeReverseGeocoder
from brescia_waze.models import (
    ActiveEventSummary,
    OrdinanceAnalysis,
    PendingBatch,
    PendingOrdinanceItem,
    RawOrdinance,
    ReviewItem,
)
from brescia_waze.parser.ordinance_analyzer import analyze_ordinance
from brescia_waze.parser.pdf_extractor import extract_text_from_pdf_bytes
from brescia_waze.parser.prefilter import (
    is_non_vehicular_measure_text,
    is_non_vehicular_only_ordinance,
)
from brescia_waze.preview.render_map import render_preview_html

logger = logging.getLogger(__name__)
ROME_TZ = ZoneInfo(TIMEZONE_NAME)


def _download_and_extract_ordinance(
    ord_obj: RawOrdinance, http_client: Any
) -> Optional[str]:
    """Download first readable PDF/.pdf.p7m attachment and append extracted text."""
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
    return pdf_url


def _suggest_osm_streets(
    osm_index: BresciaOsmIndex, street_name: str, limit: int = 5
) -> list[str]:
    """Return canonical OSM street names inside Brescia matching a query loosely."""
    norm_q = normalize_street_name(street_name)
    if not norm_q or not osm_index.ways_by_norm_name:
        return []
    keys = list(osm_index.ways_by_norm_name.keys())
    matched_keys = difflib.get_close_matches(norm_q, keys, n=limit, cutoff=0.55)
    q_tokens = {t for t in norm_q.split() if len(t) >= 4}
    if len(matched_keys) < limit and q_tokens:
        for k in keys:
            if k in matched_keys:
                continue
            k_tokens = set(k.split())
            if q_tokens & k_tokens:
                matched_keys.append(k)
                if len(matched_keys) >= limit:
                    break
    suggestions: list[str] = []
    for k in matched_keys:
        ways = osm_index.ways_by_norm_name.get(k) or []
        if ways:
            canon = ways[0].name
            if canon not in suggestions:
                suggestions.append(canon)
    return suggestions[:limit]


def fetch_pending_ordinances(
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    max_pages: int = 3,
    max_acts: int = 40,
    ordinances_override: Optional[list[RawOrdinance]] = None,
    portal_retry_delays: Optional[tuple[float, ...]] = None,
    now: Optional[datetime] = None,
) -> PendingBatch:
    """Fetch candidate ordinances, filter out processed acts, extract PDF text, and summarize active events."""
    now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
    state_mgr = StateManager(state_dir)

    from brescia_waze.fetchers.albo_brescia import _HttpClient

    http_client = _HttpClient()

    if ordinances_override is not None:
        ordinances = [o.model_copy(deep=True) for o in ordinances_override]
    else:
        ordinances = fetch_recent_ordinances(
            max_pages=max_pages,
            max_acts=max_acts,
            client=http_client,
            portal_retry_delays=portal_retry_delays,
        )

    new_ordinances = [
        o for o in ordinances if not state_mgr.is_act_processed(o.source_id)
    ]
    logger.info(
        "Fetched %d traffic candidate ordinances (%d not yet processed)",
        len(ordinances),
        len(new_ordinances),
    )

    pending_items: list[PendingOrdinanceItem] = []
    for ord_obj in new_ordinances:
        pdf_url = _download_and_extract_ordinance(ord_obj, http_client)
        pending_items.append(PendingOrdinanceItem(ordinance=ord_obj, pdf_url=pdf_url))

    # Refresh in-memory status against now_dt without writing to state_dir
    state_mgr.refresh_and_prune(now=now_dt)
    active_events = [
        ActiveEventSummary(
            id=ev.id,
            source_id=ev.source_id,
            act_number=ev.act_number,
            street=ev.street,
            type=ev.type,
            starttime=ev.starttime,
            endtime=ev.endtime,
            status=ev.status,
            description=ev.description,
        )
        for ev in state_mgr.active_feed_events(now=now_dt)
    ]

    albo_probe_summary = [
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

    return PendingBatch(
        fetched_at=now_dt.isoformat(timespec="seconds"),
        fetched_candidates=len(ordinances),
        albo_probe_summary=albo_probe_summary,
        pending_items=pending_items,
        active_events=active_events,
    )


def _merge_persistent_review_items(
    review_path: Path,
    new_items: list[ReviewItem],
    pending_source_ids: set[str],
    state_mgr: StateManager,
    now_dt: datetime,
) -> list[ReviewItem]:
    """Keep recent unresolved review items from previous runs when their act is not re-analyzed."""
    merged: list[ReviewItem] = list(new_items)
    seen = {
        (it.source_id, it.extracted_street or "", it.reason)
        for it in merged
    }
    if not review_path.exists():
        return merged
    try:
        raw = json.loads(review_path.read_text(encoding="utf-8"))
        prev_items = [ReviewItem.model_validate(x) for x in raw.get("items", [])]
    except Exception as exc:
        logger.warning("Failed reading existing %s: %s", review_path, exc)
        return merged

    cutoff = now_dt - timedelta(days=REVIEW_RETENTION_DAYS)
    for item in prev_items:
        if item.source_id in pending_source_ids:
            continue
        act_entry = state_mgr.processed_acts.get(item.source_id)
        if act_entry is not None and act_entry.get("status") not in (
            "review",
            "partial_review",
        ):
            continue
        if item.created_at:
            try:
                if parse_iso_rome(item.created_at) < cutoff:
                    continue
            except Exception:
                pass
        key = (item.source_id, item.extracted_street or "", item.reason)
        if key not in seen:
            seen.add(key)
            merged.append(item)
    return merged


def apply_precomputed_analyses(
    pending_batch: PendingBatch,
    analyses_by_source_id: dict[str, OrdinanceAnalysis],
    *,
    docs_dir: Path = DEFAULT_DOCS_DIR,
    state_dir: Path = DEFAULT_STATE_DIR,
    xsd_path: Optional[Path] = DEFAULT_SCHEMA_PATH,
    min_confidence: float = MIN_CONFIDENCE,
    base_pages_url: str = "https://1cman.github.io/brescia-waze-cifs-feed",
    osm_index_override: Optional[BresciaOsmIndex] = None,
    waze_geocoder_override: Optional[WazeReverseGeocoder] = None,
    use_waze_geocoder: bool = True,
    dry_run: bool = False,
    analyzer_engine: str = "antigravity-agent",
    analyzer_model: str = "Antigravity Agent (Flash)",
    gemini_telemetry: Optional[dict] = None,
    gemini_enabled: bool = False,
    now: Optional[datetime] = None,
) -> dict:
    """Snap precomputed semantic analyses to OSM geometry, update state, validate, and render feeds."""
    missing_ids = [
        item.ordinance.source_id
        for item in pending_batch.pending_items
        if item.ordinance.source_id not in analyses_by_source_id
    ]
    if missing_ids:
        raise ValueError(
            f"Missing analyses for pending source_id(s): {', '.join(missing_ids)}"
        )

    now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
    state_mgr = StateManager(state_dir)
    review_items: list[ReviewItem] = []
    resolutions: list[dict] = []

    analyzed_items: list[tuple[RawOrdinance, Optional[str], OrdinanceAnalysis]] = []
    needed_streets: list[str] = []

    for item in pending_batch.pending_items:
        ord_obj = item.ordinance
        analysis = analyses_by_source_id[ord_obj.source_id].model_copy(deep=True)
        for m in analysis.measures:
            if len(m.short_description) > MAX_DESCRIPTION_LEN:
                m.short_description = m.short_description[:MAX_DESCRIPTION_LEN].rstrip()
        if analysis.relevant:
            if is_non_vehicular_only_ordinance(ord_obj.title, ord_obj.raw_text):
                analysis = OrdinanceAnalysis(
                    relevant=False,
                    reason=(
                        "Escluso automaticamente: ordinanza relativa esclusivamente a "
                        "corsie/piste ciclabili, strade ciclopedonali, sentieri o strade/aree pedonali "
                        "(nessuna chiusura per auto)."
                    ),
                    measures=[],
                )
            elif analysis.measures:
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
                    analysis.measures = []
                    analysis.reason = (
                        "Escluso automaticamente: tutte le misure riguardano "
                        "corsie/piste ciclabili, strade ciclopedonali, sentieri o strade/aree pedonali."
                    )
        analyzed_items.append((ord_obj, item.pdf_url, analysis))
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
    # Never write boundary cache to disk during dry-run
    boundary_arg = (
        osm_boundary_path if (not dry_run or osm_boundary_path.exists()) else None
    )
    osm_index: BresciaOsmIndex = osm_index_override or (
        BresciaOsmIndex.load_streets_from_overpass(
            needed_streets, cache_path=osm_cache_path, boundary_path=boundary_arg
        )
        if needed_streets
        else BresciaOsmIndex()
    )
    waze_geocoder: Optional[WazeReverseGeocoder]
    if waze_geocoder_override is not None:
        waze_geocoder = waze_geocoder_override
    elif use_waze_geocoder:
        waze_geocoder = WazeReverseGeocoder.from_env(
            cache_path=state_dir / "waze_streets_cache.json"
        )
    else:
        waze_geocoder = None

    relevant_acts = 0
    for ord_obj, pdf_url, analysis in analyzed_items:
        if not analysis.relevant:
            state_mgr.mark_act_processed(ord_obj, status="ignored", note=analysis.reason)
            resolutions.append(
                {
                    "source_id": ord_obj.source_id,
                    "act_number": f"{ord_obj.act_number}/{ord_obj.act_year}",
                    "status": "ignored",
                    "reason": analysis.reason,
                }
            )
            continue

        relevant_acts += 1
        if not analysis.measures:
            reason_msg = (
                analysis.reason
                or "Ordinanza rilevante ma nessuna misura stradale estratta"
            )
            review_items.append(
                ReviewItem(
                    source_id=ord_obj.source_id,
                    act_number=f"{ord_obj.act_number}/{ord_obj.act_year}",
                    title=ord_obj.title,
                    detail_url=ord_obj.detail_url,
                    pdf_url=pdf_url,
                    reason=reason_msg,
                    confidence=0.0,
                    created_at=now_dt.isoformat(timespec="seconds"),
                )
            )
            state_mgr.mark_act_processed(ord_obj, status="review", note="no_measures")
            resolutions.append(
                {
                    "source_id": ord_obj.source_id,
                    "act_number": f"{ord_obj.act_number}/{ord_obj.act_year}",
                    "status": "review",
                    "confidence": 0.0,
                    "reason": reason_msg,
                    "matched_streets": [],
                    "osm_suggestions": [],
                }
            )
            continue

        any_accepted = False
        any_review = False
        any_ped_ignored = False
        review_reasons_for_act: list[str] = []
        wme_ped_norms = state_mgr.wme_pedestrian_street_norms()
        for m_idx, measure in enumerate(analysis.measures, start=1):
            if measure.action_type in ("REVOCATION", "EXTENSION"):
                res_evs = state_mgr.upsert_measure(
                    ord_obj, measure, [], m_idx, measure.confidence, now=now_dt
                )
                if res_evs or measure.action_type == "REVOCATION":
                    any_accepted = True
                    resolutions.append(
                        {
                            "source_id": ord_obj.source_id,
                            "act_number": f"{ord_obj.act_number}/{ord_obj.act_year}",
                            "measure_index": m_idx,
                            "action_type": measure.action_type,
                            "street_name": measure.street_name,
                            "from_landmark": measure.from_landmark,
                            "to_landmark": measure.to_landmark,
                            "status": "accepted",
                            "confidence": measure.confidence,
                            "reason": f"{measure.action_type} su {measure.referenced_act_number or 'N/D'}",
                            "matched_streets": sorted({e.street for e in res_evs}),
                        }
                    )
                    continue

            assert osm_index is not None
            segments, combined_conf, snap_note = osm_index.resolve_measure(
                measure,
                waze_geocoder=waze_geocoder,
                wme_pedestrian_streets=wme_ped_norms,
            )
            if not segments and snap_note.startswith("Strada editata come pedonale su WME"):
                any_ped_ignored = True
                resolutions.append(
                    {
                        "source_id": ord_obj.source_id,
                        "act_number": f"{ord_obj.act_number}/{ord_obj.act_year}",
                        "measure_index": m_idx,
                        "action_type": measure.action_type,
                        "street_name": measure.street_name,
                        "from_landmark": measure.from_landmark,
                        "to_landmark": measure.to_landmark,
                        "status": "ignored_wme_pedestrian",
                        "confidence": combined_conf,
                        "reason": snap_note,
                        "matched_streets": [],
                    }
                )
                continue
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
                resolutions.append(
                    {
                        "source_id": ord_obj.source_id,
                        "act_number": f"{ord_obj.act_number}/{ord_obj.act_year}",
                        "measure_index": m_idx,
                        "action_type": measure.action_type,
                        "street_name": measure.street_name,
                        "from_landmark": measure.from_landmark,
                        "to_landmark": measure.to_landmark,
                        "status": "review",
                        "confidence": combined_conf,
                        "reason": reason_msg,
                        "matched_streets": [],
                        "osm_suggestions": _suggest_osm_streets(
                            osm_index, measure.street_name
                        ),
                    }
                )
                continue

            created = state_mgr.upsert_measure(
                ord_obj, measure, segments, m_idx, combined_conf, now=now_dt
            )
            if created:
                any_accepted = True
            resolutions.append(
                {
                    "source_id": ord_obj.source_id,
                    "act_number": f"{ord_obj.act_number}/{ord_obj.act_year}",
                    "measure_index": m_idx,
                    "action_type": measure.action_type,
                    "street_name": measure.street_name,
                    "from_landmark": measure.from_landmark,
                    "to_landmark": measure.to_landmark,
                    "status": "accepted" if created else "skipped",
                    "confidence": combined_conf,
                    "reason": snap_note or "OK",
                    "matched_streets": sorted({seg.street_name for seg in segments}),
                }
            )

        if any_accepted and not any_review:
            status_label = "accepted"
        elif any_accepted:
            status_label = "partial_review"
        elif any_ped_ignored and not any_review:
            status_label = "ignored"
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
    pending_sids = {item.ordinance.source_id for item in pending_batch.pending_items}
    review_path = docs_dir / "review_needed.json"
    merged_review_items = _merge_persistent_review_items(
        review_path, review_items, pending_sids, state_mgr, now_dt
    )

    telemetry = gemini_telemetry or {
        "calls_succeeded": 0,
        "calls_failed": 0,
        "last_error": None,
        "model_used": analyzer_model,
    }
    waze_stats = {
        "waze_geocoder_enabled": bool(waze_geocoder and waze_geocoder.enabled),
        "waze_api_calls": waze_geocoder.api_calls if waze_geocoder else 0,
        "waze_cache_hits": waze_geocoder.cache_hits if waze_geocoder else 0,
        "waze_alignments_applied": waze_geocoder.alignments_applied if waze_geocoder else 0,
        "waze_errors": waze_geocoder.network_errors[:5] if waze_geocoder else [],
    }
    stats = {
        "timestamp": now_dt.isoformat(timespec="seconds"),
        "analyzer_engine": analyzer_engine,
        "analyzer_model": analyzer_model,
        "dry_run": dry_run,
        "gemini_enabled": gemini_enabled,
        "fetched_candidates": pending_batch.fetched_candidates,
        "newly_analyzed": len(pending_batch.pending_items),
        "relevant_acts": relevant_acts,
        "accepted_events": len(active_events),
        "review_needed_count": len(merged_review_items),
        "closures_count": sum(1 for e in active_events if e.type == "ROAD_CLOSED"),
        "incidents_count": sum(1 for e in active_events if e.type != "ROAD_CLOSED"),
        "gemini_model": telemetry.get("model_used", analyzer_model),
        "gemini_calls_succeeded": telemetry.get("calls_succeeded", 0),
        "gemini_calls_failed": telemetry.get("calls_failed", 0),
        "gemini_last_error": telemetry.get("last_error"),
        "osm_ways_loaded": osm_index.total_ways,
        "osm_streets_indexed": len(osm_index.ways_by_norm_name),
        "osm_boundary_loaded": osm_index.boundary is not None,
        "osm_cache_hits": osm_index.cache_hits,
        "osm_overpass_ways": osm_index.overpass_ways_loaded,
        "osm_nominatim_ways": osm_index.nominatim_ways_loaded,
        "osm_errors": osm_index.network_errors[:5],
        **waze_stats,
        "albo_probe_summary": pending_batch.albo_probe_summary,
    }

    if dry_run:
        return {
            "dry_run": True,
            "stats": stats,
            "review_items": [item.model_dump() for item in merged_review_items],
            "resolutions": resolutions,
        }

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
    if waze_geocoder_override is None and waze_geocoder is not None:
        waze_geocoder.save_cache()

    review_payload = {
        "updated_at": now_dt.isoformat(timespec="seconds"),
        "count": len(merged_review_items),
        "items": [item.model_dump() for item in merged_review_items],
    }
    review_path.write_text(
        json.dumps(review_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    write_wme_draft_file(
        docs_dir,
        state_mgr,
        merged_review_items,
        now_dt,
        osm_index=osm_index if osm_index.total_ways > 0 else None,
    )

    status_path = docs_dir / "status.json"
    status_path.write_text(
        json.dumps(stats, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    preview_html = render_preview_html(
        events=active_events,
        review_items=merged_review_items,
        status=stats,
        base_pages_url=base_pages_url,
    )
    (docs_dir / "index.html").write_text(preview_html, encoding="utf-8")

    return stats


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
    waze_geocoder_override: Optional[WazeReverseGeocoder] = None,
    use_waze_geocoder: bool = True,
    analyze_fn: Optional[Callable[[RawOrdinance], OrdinanceAnalysis]] = None,
    portal_retry_delays: Optional[tuple[float, ...]] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Run one complete sync cycle: fetch -> parse -> analyze -> snap -> build -> validate -> render."""
    now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
    pending_batch = fetch_pending_ordinances(
        state_dir=state_dir,
        max_pages=max_pages,
        max_acts=max_acts,
        ordinances_override=ordinances_override,
        portal_retry_delays=portal_retry_delays,
        now=now_dt,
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

    analyses_by_id = {
        item.ordinance.source_id: analyzer(item.ordinance)
        for item in pending_batch.pending_items
    }

    return apply_precomputed_analyses(
        pending_batch,
        analyses_by_id,
        docs_dir=docs_dir,
        state_dir=state_dir,
        xsd_path=xsd_path,
        min_confidence=min_confidence,
        base_pages_url=base_pages_url,
        osm_index_override=osm_index_override,
        waze_geocoder_override=waze_geocoder_override,
        use_waze_geocoder=use_waze_geocoder,
        dry_run=False,
        analyzer_engine="gemini-api" if gemini_enabled else "heuristic",
        analyzer_model=gemini_telemetry["model_used"],
        gemini_telemetry=gemini_telemetry,
        gemini_enabled=gemini_enabled,
        now=now_dt,
    )


def refine_scheduled_geometries(
    *,
    docs_dir: Path = DEFAULT_DOCS_DIR,
    state_dir: Path = DEFAULT_STATE_DIR,
    xsd_path: Optional[Path] = DEFAULT_SCHEMA_PATH,
    base_pages_url: str = "https://1cman.github.io/brescia-waze-cifs-feed",
    osm_index_override: Optional[BresciaOsmIndex] = None,
    waze_geocoder_override: Optional[WazeReverseGeocoder] = None,
    use_waze_geocoder: bool = True,
    refresh_osm_streets: Optional[list[str]] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Idempotently refine scheduled event polylines (inset, densify, split oneway/loops, Waze align) without touching active events."""
    now_dt = (now or datetime.now(ROME_TZ)).astimezone(ROME_TZ)
    now_iso = now_dt.isoformat(timespec="seconds")

    state_mgr = StateManager(state_dir)
    state_mgr.refresh_and_prune(now=now_dt)

    osm_cache_path = state_dir / "osm_cache.json"
    if osm_index_override is not None:
        osm_index = osm_index_override
    else:
        boundary = BresciaBoundary.load_cache(state_dir / "brescia_boundary.json")
        osm_index = BresciaOsmIndex(allow_network_geocode=False, boundary=boundary)
        osm_index.load_cache(osm_cache_path)

    osm_refreshed_ways = 0
    if refresh_osm_streets:
        for st in refresh_osm_streets:
            osm_refreshed_ways += osm_index.refresh_street_from_osm_api(st)

    waze_geocoder: Optional[WazeReverseGeocoder]
    if waze_geocoder_override is not None:
        waze_geocoder = waze_geocoder_override
    elif use_waze_geocoder:
        waze_geocoder = WazeReverseGeocoder.from_env(
            cache_path=state_dir / "waze_streets_cache.json"
        )
    else:
        waze_geocoder = None

    updated_events = 0
    split_events = 0

    for eid, ev in list(state_mgr.events.items()):
        if ev.status != "scheduled":
            continue
        if state_mgr.is_event_suppressed(ev)[0]:
            continue
        coords = parse_polyline_coords(ev.polyline)
        parts = osm_index.refine_event_polyline(
            ev.street, coords, ev.direction, waze_geocoder=waze_geocoder
        )
        if len(parts) == 1:
            part = parts[0]
            if (
                part.polyline != ev.polyline
                or part.direction != ev.direction
                or part.street_name != ev.street
            ):
                ev.polyline = part.polyline
                ev.direction = part.direction
                ev.street = part.street_name
                ev.updatetime = now_iso
                updated_events += 1
        else:
            base_id = re.sub(r"-P\d+$", "", eid)
            del state_mgr.events[eid]
            existing_nums = {
                int(m.group(1))
                for k in state_mgr.events
                if (m := re.fullmatch(re.escape(base_id) + r"-P(\d+)", k))
            }
            next_num = 1
            for part in parts:
                while next_num in existing_nums:
                    next_num += 1
                existing_nums.add(next_num)
                new_id = f"{base_id}-P{next_num}"
                state_mgr.events[new_id] = ev.model_copy(
                    update={
                        "id": new_id,
                        "street": part.street_name,
                        "polyline": part.polyline,
                        "direction": part.direction,
                        "updatetime": now_iso,
                    }
                )
            split_events += 1

    active_events = state_mgr.active_feed_events(now=now_dt)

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
    if osm_index_override is None and refresh_osm_streets and osm_refreshed_ways > 0:
        osm_index.save_cache(osm_cache_path)
    if waze_geocoder_override is None and waze_geocoder is not None:
        waze_geocoder.save_cache()

    closures_count = sum(1 for e in active_events if e.type == "ROAD_CLOSED")
    incidents_count = sum(1 for e in active_events if e.type != "ROAD_CLOSED")
    waze_stats = {
        "waze_geocoder_enabled": bool(waze_geocoder and waze_geocoder.enabled),
        "waze_api_calls": waze_geocoder.api_calls if waze_geocoder else 0,
        "waze_cache_hits": waze_geocoder.cache_hits if waze_geocoder else 0,
        "waze_alignments_applied": waze_geocoder.alignments_applied if waze_geocoder else 0,
        "waze_errors": waze_geocoder.network_errors[:5] if waze_geocoder else [],
    }

    status_path = docs_dir / "status.json"
    status_payload: dict[str, Any] = {}
    if status_path.exists():
        try:
            status_payload = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            status_payload = {}
    status_payload.update(
        {
            "timestamp": now_iso,
            "accepted_events": len(active_events),
            "closures_count": closures_count,
            "incidents_count": incidents_count,
            **waze_stats,
        }
    )
    status_path.write_text(
        json.dumps(status_payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    review_items: list[ReviewItem] = []
    rev_path = docs_dir / "review_needed.json"
    if rev_path.exists():
        raw_rev = json.loads(rev_path.read_text(encoding="utf-8"))
        review_items = [ReviewItem.model_validate(x) for x in raw_rev.get("items", [])]

    write_wme_draft_file(
        docs_dir,
        state_mgr,
        review_items,
        now_dt,
        osm_index=osm_index if osm_index.total_ways > 0 else None,
    )

    preview_html = render_preview_html(
        events=active_events,
        review_items=review_items,
        status=status_payload,
        base_pages_url=base_pages_url,
    )
    (docs_dir / "index.html").write_text(preview_html, encoding="utf-8")

    return {
        "timestamp": now_iso,
        "osm_refreshed_ways": osm_refreshed_ways,
        "updated_events": updated_events,
        "split_events": split_events,
        "accepted_events": len(active_events),
        "closures_count": closures_count,
        "incidents_count": incidents_count,
        **waze_stats,
    }
