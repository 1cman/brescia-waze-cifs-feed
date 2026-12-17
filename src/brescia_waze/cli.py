"""Command-line interface for Brescia Waze CIFS v2 pipeline."""

from __future__ import annotations

import argparse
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
from brescia_waze.models import ReviewItem
from brescia_waze.pipeline import run_sync
from brescia_waze.preview.render_map import render_preview_html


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


def _cmd_sync(args: argparse.Namespace) -> int:
    stats = run_sync(
        docs_dir=Path(args.docs_dir),
        state_dir=Path(args.state_dir),
        xsd_path=Path(args.xsd) if args.xsd else None,
        max_pages=args.max_pages,
        max_acts=args.max_acts,
        min_confidence=args.min_confidence,
        base_pages_url=args.base_pages_url,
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

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
