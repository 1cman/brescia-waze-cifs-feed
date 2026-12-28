"""Command-line interface for Brescia Waze CIFS v2 pipeline."""

from __future__ import annotations

import argparse
import difflib
import json
import logging
from pathlib import Path
import sys

from brescia_waze.cifs.state_manager import StateManager
from brescia_waze.cifs.validator import validate_feed_directory
from brescia_waze.config import (
    DEFAULT_DOCS_DIR,
    DEFAULT_SCHEMA_PATH,
    DEFAULT_STATE_DIR,
    MIN_CONFIDENCE,
)
from brescia_waze.fetchers.albo_brescia import probe_portal
from brescia_waze.geo.osm_snapper import (
    BresciaBoundary,
    BresciaOsmIndex,
    normalize_street_name,
)
from brescia_waze.geo.waze_geocoder import WazeReverseGeocoder
from brescia_waze.models import OrdinanceAnalysis, PendingBatch, ReviewItem
from brescia_waze.pipeline import (
    apply_precomputed_analyses,
    fetch_pending_ordinances,
    refine_scheduled_geometries,
    run_sync,
)
from brescia_waze.preview.render_map import render_preview_html


def load_analyses_map(path: Path) -> dict[str, OrdinanceAnalysis]:
    """Load and validate a mapping of source_id -> OrdinanceAnalysis from JSON."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    payload = raw.get("analyses") if (
        isinstance(raw.get("analyses"), dict)
        and set(raw.keys()) <= {"analyses", "schema_version", "generated_at", "model"}
    ) else raw
    if not isinstance(payload, dict):
        raise ValueError(f"Expected analyses object mapping source_id -> OrdinanceAnalysis in {path}")
    return {
        str(source_id): OrdinanceAnalysis.model_validate(item)
        for source_id, item in payload.items()
    }


def lookup_osm_street(
    query: str,
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    offline_cache_only: bool = False,
) -> dict:
    """Resolve exact and fuzzy Brescia OSM street matches without modifying state files."""
    cache_path = state_dir / "osm_cache.json"
    boundary_path = state_dir / "brescia_boundary.json"

    if offline_cache_only:
        boundary = BresciaBoundary.load_cache(boundary_path)
        idx = BresciaOsmIndex(allow_network_geocode=False, boundary=boundary)
        idx.load_cache(cache_path)
    else:
        idx = BresciaOsmIndex.load_streets_from_overpass(
            [query],
            cache_path=cache_path,
            boundary_path=boundary_path if boundary_path.exists() else None,
        )
        canon_check, ways_check, _ = idx.find_street_ways_checked(query)
        if not canon_check or not ways_check:
            idx.fetch_street_from_nominatim(query)

    norm_q = normalize_street_name(query)
    canon, exact_ways, ambig_err = idx.find_street_ways_checked(query)
    exact_matches: list[dict] = []
    if canon and exact_ways:
        exact_matches.append(
            {
                "street_name": canon,
                "norm_name": normalize_street_name(canon),
                "way_count": len(exact_ways),
            }
        )

    keys = list(idx.ways_by_norm_name.keys())
    candidate_keys: list[str] = []
    if norm_q and keys:
        for k in difflib.get_close_matches(norm_q, keys, n=8, cutoff=0.55):
            if k not in candidate_keys:
                candidate_keys.append(k)
        q_tokens = {t for t in norm_q.split() if len(t) >= 4}
        for k in keys:
            if k in candidate_keys:
                continue
            if norm_q in k or k in norm_q or (q_tokens and (q_tokens & set(k.split()))):
                candidate_keys.append(k)
                if len(candidate_keys) >= 10:
                    break

    exact_norms = {m["norm_name"] for m in exact_matches}
    fuzzy_matches: list[dict] = []
    for k in candidate_keys:
        if k in exact_norms:
            continue
        ways = idx.ways_by_norm_name.get(k) or []
        if ways:
            fuzzy_matches.append(
                {
                    "street_name": ways[0].name,
                    "norm_name": k,
                    "way_count": len(ways),
                }
            )

    result: dict = {
        "query": query,
        "normalized_query": norm_q,
        "exact_matches": exact_matches,
        "fuzzy_matches": fuzzy_matches,
        "network_errors": idx.network_errors,
    }
    if ambig_err:
        result["ambiguous_note"] = ambig_err
    return result


def _cmd_probe(args: argparse.Namespace) -> int:
    report = probe_portal()
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Probe OK={report.get('ok')} -> {out_path}")
    primary = report.get("primary") or {}
    if primary:
        print(f"Final URL: {primary.get('final_url')}")
        print(f"Page title: {primary.get('page_title')}")
        print(f"Forms found: {len(primary.get('forms', []))}")
        for f_idx, form in enumerate(primary.get("forms", [])):
            print(f"  Form[{f_idx}] method={form.get('method')} action={form.get('action')}")
            for fld in form.get("fields", []):
                if fld.get("tag") == "select":
                    opts = [f"{o.get('value')}={o.get('label')}" for o in fld.get("options", [])[:15]]
                    print(f"    select {fld.get('name')}: {opts}")
        print(f"Table headers: {primary.get('table_headers')}")
        print(f"Parsed rows: {primary.get('parsed_count')} / raw rows: {primary.get('table_row_count')}")
        for row in primary.get("sample_rows", [])[:5]:
            print(f"  Row id={row.get('source_id')} act={row.get('act_number')}/{row.get('act_year')} cat={row.get('category')!r} title={row.get('title', '')[:90]!r}")
        print(f"Sample detail: {json.dumps(primary.get('sample_detail', {}), ensure_ascii=False)[:900]}")
    else:
        print(json.dumps(report.get("attempts", []), indent=2, ensure_ascii=False)[:2500])
    return 0 if report.get("ok") else 1


def _cmd_fetch_pending(args: argparse.Namespace) -> int:
    batch = fetch_pending_ordinances(
        state_dir=Path(args.state_dir),
        max_pages=args.max_pages,
        max_acts=args.max_acts,
        portal_retry_delays=() if getattr(args, "no_portal_wait", False) else None,
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        batch.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    summary = {
        "output": str(out_path),
        "fetched_at": batch.fetched_at,
        "fetched_candidates": batch.fetched_candidates,
        "pending_count": len(batch.pending_items),
        "active_events_count": len(batch.active_events),
        "pending_source_ids": [i.ordinance.source_id for i in batch.pending_items],
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


def _cmd_apply_analyses(args: argparse.Namespace) -> int:
    pending_path = Path(args.pending)
    analyses_path = Path(args.analyses)
    pending_batch = PendingBatch.model_validate_json(
        pending_path.read_text(encoding="utf-8")
    )
    analyses_map = load_analyses_map(analyses_path)
    result = apply_precomputed_analyses(
        pending_batch,
        analyses_map,
        docs_dir=Path(args.docs_dir),
        state_dir=Path(args.state_dir),
        xsd_path=Path(args.xsd) if args.xsd else None,
        min_confidence=args.min_confidence,
        base_pages_url=args.base_pages_url,
        use_waze_geocoder=not bool(args.no_waze_geocode),
        dry_run=bool(args.dry_run),
        analyzer_engine="antigravity-agent",
        analyzer_model=args.analyzer_model,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_lookup_osm_street(args: argparse.Namespace) -> int:
    result = lookup_osm_street(
        args.query,
        state_dir=Path(args.state_dir),
        offline_cache_only=bool(args.offline_cache_only),
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    stats = run_sync(
        docs_dir=Path(args.docs_dir),
        state_dir=Path(args.state_dir),
        xsd_path=Path(args.xsd) if args.xsd else None,
        max_pages=args.max_pages,
        max_acts=args.max_acts,
        min_confidence=args.min_confidence,
        base_pages_url=args.base_pages_url,
        use_waze_geocoder=not bool(args.no_waze_geocode),
        portal_retry_delays=() if getattr(args, "no_portal_wait", False) else None,
    )
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    xsd_path = Path(args.xsd) if args.xsd else None
    errors = validate_feed_directory(Path(args.docs_dir), xsd_path=xsd_path)
    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1
    print("All CIFS XML and JSON feeds validated successfully.")
    return 0


def _cmd_render_preview(args: argparse.Namespace) -> int:
    docs_dir = Path(args.docs_dir)
    state_mgr = StateManager(Path(args.state_dir))
    events = state_mgr.active_feed_events()
    review_items: list[ReviewItem] = []
    rev_path = docs_dir / "review_needed.json"
    if rev_path.exists():
        raw = json.loads(rev_path.read_text(encoding="utf-8"))
        review_items = [ReviewItem.model_validate(x) for x in raw.get("items", [])]
    status_path = docs_dir / "status.json"
    status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from brescia_waze.cifs.wme_draft import write_wme_draft_file
    from brescia_waze.config import TIMEZONE_NAME

    write_wme_draft_file(
        docs_dir,
        state_mgr,
        review_items,
        datetime.now(ZoneInfo(TIMEZONE_NAME)),
    )
    html_out = render_preview_html(
        events=events,
        review_items=review_items,
        status=status,
        base_pages_url=args.base_pages_url,
    )
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "index.html").write_text(html_out, encoding="utf-8")
    print(f"Rendered {docs_dir / 'index.html'} with {len(events)} events.")
    return 0


def _cmd_refine_geometries(args: argparse.Namespace) -> int:
    stats = refine_scheduled_geometries(
        docs_dir=Path(args.docs_dir),
        state_dir=Path(args.state_dir),
        xsd_path=Path(args.xsd) if args.xsd else None,
        base_pages_url=args.base_pages_url,
        use_waze_geocoder=not bool(args.no_waze_geocode),
        refresh_osm_streets=args.refresh_osm_street,
    )
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    return 0


def _cmd_waze_reverse_geocode(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir)
    geocoder = WazeReverseGeocoder.from_env(
        cache_path=state_dir / "waze_streets_cache.json"
    )
    res = geocoder.reverse_geocode(args.lat, args.lon)
    if args.save_cache:
        geocoder.save_cache()
    payload = {
        "enabled": geocoder.enabled,
        "lat": round(float(args.lat), 6),
        "lon": round(float(args.lon), 6),
        "candidates": (
            [
                {"street_names": c.street_names, "distance": c.distance}
                for c in res.candidates
            ]
            if res is not None
            else []
        ),
        "network_errors": geocoder.network_errors,
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0 if res is not None else 1


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = argparse.ArgumentParser(prog="brescia-waze")
    sub = parser.add_subparsers(dest="command", required=True)

    p_probe = sub.add_parser("probe", help="Inspect live Brescia Albo Pretorio portal structure")
    p_probe.add_argument("--output", default="docs/probe_report.json")
    p_probe.set_defaults(func=_cmd_probe)

    p_fetch = sub.add_parser(
        "fetch-pending",
        help="Fetch unprocessed Albo Pretorio ordinances and extract PDF text for agent analysis",
    )
    p_fetch.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_fetch.add_argument("--max-pages", type=int, default=3)
    p_fetch.add_argument("--max-acts", type=int, default=40)
    p_fetch.add_argument("--output", default="/tmp/pending_ordinances.json")
    p_fetch.add_argument(
        "--no-portal-wait",
        action="store_true",
        help="Fail immediately if Albo Pretorio is unreachable instead of multi-round DNS backoff",
    )
    p_fetch.set_defaults(func=_cmd_fetch_pending)

    p_apply = sub.add_parser(
        "apply-analyses",
        help="Validate and snap precomputed OrdinanceAnalysis JSON to OSM and generate CIFS feeds",
    )
    p_apply.add_argument("--pending", required=True)
    p_apply.add_argument("--analyses", required=True)
    p_apply.add_argument("--docs-dir", default=str(DEFAULT_DOCS_DIR))
    p_apply.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_apply.add_argument("--xsd", default=str(DEFAULT_SCHEMA_PATH))
    p_apply.add_argument("--min-confidence", type=float, default=MIN_CONFIDENCE)
    p_apply.add_argument(
        "--base-pages-url",
        default="https://1cman.github.io/brescia-waze-cifs-feed",
    )
    p_apply.add_argument("--dry-run", action="store_true")
    p_apply.add_argument("--no-waze-geocode", action="store_true")
    p_apply.add_argument("--analyzer-model", default="Antigravity Agent (Flash)")
    p_apply.set_defaults(func=_cmd_apply_analyses)

    p_lookup = sub.add_parser(
        "lookup-osm-street",
        help="Verify exact or fuzzy Brescia OSM street names without modifying state",
    )
    p_lookup.add_argument("--query", required=True)
    p_lookup.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_lookup.add_argument("--offline-cache-only", action="store_true")
    p_lookup.set_defaults(func=_cmd_lookup_osm_street)

    p_sync = sub.add_parser("sync", help="Fetch, parse, snap, build, and validate CIFS feeds")
    p_sync.add_argument("--docs-dir", default=str(DEFAULT_DOCS_DIR))
    p_sync.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_sync.add_argument("--xsd", default=str(DEFAULT_SCHEMA_PATH))
    p_sync.add_argument("--max-pages", type=int, default=3)
    p_sync.add_argument("--max-acts", type=int, default=40)
    p_sync.add_argument("--min-confidence", type=float, default=MIN_CONFIDENCE)
    p_sync.add_argument(
        "--base-pages-url",
        default="https://1cman.github.io/brescia-waze-cifs-feed",
    )
    p_sync.add_argument("--no-waze-geocode", action="store_true")
    p_sync.add_argument(
        "--no-portal-wait",
        action="store_true",
        help="Fail immediately if Albo Pretorio is unreachable instead of multi-round DNS backoff",
    )
    p_sync.set_defaults(func=_cmd_sync)

    p_val = sub.add_parser("validate", help="Validate generated CIFS feeds")
    p_val.add_argument("--docs-dir", default=str(DEFAULT_DOCS_DIR))
    p_val.add_argument("--xsd", default=str(DEFAULT_SCHEMA_PATH))
    p_val.set_defaults(func=_cmd_validate)

    p_ren = sub.add_parser("render-preview", help="Render Leaflet preview map")
    p_ren.add_argument("--docs-dir", default=str(DEFAULT_DOCS_DIR))
    p_ren.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_ren.add_argument(
        "--base-pages-url",
        default="https://1cman.github.io/brescia-waze-cifs-feed",
    )
    p_ren.set_defaults(func=_cmd_render_preview)

    p_ref = sub.add_parser(
        "refine-geometries",
        help="Idempotently refine scheduled event polylines (inset, densify, split oneway/loops)",
    )
    p_ref.add_argument("--docs-dir", default=str(DEFAULT_DOCS_DIR))
    p_ref.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_ref.add_argument("--xsd", default=str(DEFAULT_SCHEMA_PATH))
    p_ref.add_argument(
        "--base-pages-url",
        default="https://1cman.github.io/brescia-waze-cifs-feed",
    )
    p_ref.add_argument("--no-waze-geocode", action="store_true")
    p_ref.add_argument(
        "--refresh-osm-street",
        action="append",
        default=None,
        help="Refresh specified street(s) from live OSM API v0.6 before refining",
    )
    p_ref.set_defaults(func=_cmd_refine_geometries)

    p_waze = sub.add_parser(
        "waze-reverse-geocode",
        help="Query Waze Partner Hub streetsInfo reverse geocoding for a coordinate",
    )
    p_waze.add_argument("--lat", type=float, required=True)
    p_waze.add_argument("--lon", type=float, required=True)
    p_waze.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    p_waze.add_argument("--save-cache", action="store_true")
    p_waze.set_defaults(func=_cmd_waze_reverse_geocode)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
