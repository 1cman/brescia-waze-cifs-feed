"""Validation for Waze CIFS v2 XML, JSON, geometry, and timing constraints."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Optional
import xml.etree.ElementTree as ET

from brescia_waze.cifs.state_manager import count_schedule_time_ranges, parse_iso_rome
from brescia_waze.config import (
    BRESCIA_BBOX,
    MAX_DESCRIPTION_LEN,
    MAX_POLYLINE_METERS,
    MAX_TIME_RANGES,
    MIN_POLYLINE_METERS,
)
from brescia_waze.geo.osm_snapper import polyline_length_meters

try:
    from lxml import etree as lxml_etree
except ImportError:  # pragma: no cover - optional in offline minimal VM
    lxml_etree = None  # type: ignore[assignment]


_ISO_TZ_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z)$"
)
_ALLOWED_TYPES = {"ROAD_CLOSED", "HAZARD", "ACCIDENT", "POLICE", "CHIT_CHAT", "JAM"}
_ALLOWED_DIRECTIONS = {"BOTH_DIRECTIONS", "ONE_DIRECTION"}


def parse_polyline_coords(poly_str: str) -> list[tuple[float, float]]:
    parts = (poly_str or "").strip().split()
    if len(parts) < 4 or len(parts) % 2 != 0:
        raise ValueError(f"Invalid polyline coordinate count ({len(parts)} tokens)")
    coords: list[tuple[float, float]] = []
    for i in range(0, len(parts), 2):
        coords.append((float(parts[i]), float(parts[i + 1])))
    return coords


def validate_cifs_xml_semantic(xml_text: str) -> list[str]:
    """Validate semantic, geometric, and Waze Partner Hub rules on CIFS XML."""
    errors: list[str] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        return [f"XML syntax error: {exc}"]

    if root.tag != "incidents":
        errors.append(f"Root tag must be 'incidents', got '{root.tag}'")
        return errors

    seen_ids: set[str] = set()
    min_lat, min_lon, max_lat, max_lon = BRESCIA_BBOX

    for inc in root.findall("incident"):
        eid = inc.attrib.get("id", "").strip()
        if len(eid) < 3:
            errors.append(f"Incident id '{eid}' must be at least 3 characters")
        elif eid in seen_ids:
            errors.append(f"Duplicate incident id '{eid}'")
        else:
            seen_ids.add(eid)

        ev_type = (inc.findtext("type") or "").strip()
        if ev_type not in _ALLOWED_TYPES:
            errors.append(f"[{eid}] Invalid type '{ev_type}'")

        desc = (inc.findtext("description") or "").strip()
        if not desc:
            errors.append(f"[{eid}] Missing description")
        elif len(desc) > MAX_DESCRIPTION_LEN:
            errors.append(
                f"[{eid}] description length {len(desc)} exceeds {MAX_DESCRIPTION_LEN} chars"
            )

        # CIFS v2 places street/polyline/direction directly under <incident> (location is deprecated)
        loc = inc.find("location")
        street = ((inc.findtext("street") or (loc.findtext("street") if loc is not None else "")) or "").strip()
        direction = ((inc.findtext("direction") or (loc.findtext("direction") if loc is not None else "")) or "").strip()
        poly_str = ((inc.findtext("polyline") or (loc.findtext("polyline") if loc is not None else "")) or "").strip()

        if len(street) < 2:
            errors.append(f"[{eid}] Missing or too short <street>")

        if direction not in _ALLOWED_DIRECTIONS:
            errors.append(f"[{eid}] Invalid <direction> '{direction}'")

        try:
            coords = parse_polyline_coords(poly_str)
            for lat, lon in coords:
                if not (min_lat - 0.05 <= lat <= max_lat + 0.05 and min_lon - 0.05 <= lon <= max_lon + 0.05):
                    errors.append(f"[{eid}] Coordinate ({lat}, {lon}) outside Brescia bbox")
                    break
            length_m = polyline_length_meters(coords)
            if length_m < MIN_POLYLINE_METERS:
                errors.append(
                    f"[{eid}] Polyline length {length_m:.1f}m < {MIN_POLYLINE_METERS}m minimum"
                )
            if length_m > MAX_POLYLINE_METERS:
                errors.append(
                    f"[{eid}] Polyline length {length_m:.1f}m > {MAX_POLYLINE_METERS}m maximum"
                )
        except ValueError as exc:
            errors.append(f"[{eid}] {exc}")

        start_str = (inc.findtext("starttime") or "").strip()
        end_str = (inc.findtext("endtime") or "").strip()
        start_dt: Optional[datetime] = None
        end_dt: Optional[datetime] = None

        if not _ISO_TZ_RE.match(start_str):
            errors.append(f"[{eid}] Invalid ISO-8601+TZ starttime '{start_str}'")
        else:
            start_dt = parse_iso_rome(start_str)

        if end_str:
            if not _ISO_TZ_RE.match(end_str):
                errors.append(f"[{eid}] Invalid ISO-8601+TZ endtime '{end_str}'")
            else:
                end_dt = parse_iso_rome(end_str)

        if start_dt and end_dt and end_dt <= start_dt:
            errors.append(f"[{eid}] endtime ({end_str}) must be after starttime ({start_str})")

        sched_el = inc.find("schedule")
        if sched_el is not None and start_dt and end_dt:
            sched_dict: dict[str, list[str]] = {}
            for child in sched_el:
                raw_txt = (child.text or "").strip()
                if raw_txt:
                    parts = [p.strip() for p in raw_txt.split(",") if p.strip()]
                    sched_dict.setdefault(child.tag, []).extend(parts)
            rng_count = count_schedule_time_ranges(start_dt, end_dt, sched_dict)
            if rng_count > MAX_TIME_RANGES:
                errors.append(
                    f"[{eid}] Schedule time ranges ({rng_count}) exceed {MAX_TIME_RANGES}"
                )

    return errors


def validate_cifs_json_semantic(json_text: str) -> list[str]:
    """Validate CIFS JSON feed structure and key rules."""
    errors: list[str] = []
    try:
        payload = json.loads(json_text)
    except json.JSONDecodeError as exc:
        return [f"JSON syntax error: {exc}"]

    if not isinstance(payload, dict) or not isinstance(payload.get("incidents"), list):
        return ["JSON root must be an object with an 'incidents' array"]

    seen: set[str] = set()
    for inc in payload["incidents"]:
        eid = str(inc.get("id", "")).strip()
        if not eid:
            errors.append("JSON incident missing 'id'")
        elif eid in seen:
            errors.append(f"Duplicate JSON incident id '{eid}'")
        seen.add(eid)
        loc = inc.get("location") or {}
        if not loc.get("street") or not loc.get("polyline"):
            errors.append(f"[{eid}] Missing location.street or location.polyline")
    return errors


def validate_xml_against_xsd(xml_path: Path, xsd_path: Path) -> list[str]:
    """Validate XML file against official cifsv2.xsd via lxml or xmllint."""
    if not xsd_path.exists():
        return []

    if lxml_etree is not None:
        try:
            schema_doc = lxml_etree.parse(str(xsd_path))
            schema = lxml_etree.XMLSchema(schema_doc)
            xml_doc = lxml_etree.parse(str(xml_path))
            if not schema.validate(xml_doc):
                return [str(err) for err in schema.error_log]
            return []
        except Exception as exc:
            return [f"XSD validation error ({xml_path.name}): {exc}"]

    if shutil.which("xmllint"):
        proc = subprocess.run(
            ["xmllint", "--noout", "--schema", str(xsd_path), str(xml_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0:
            return [proc.stderr.strip() or f"xmllint failed for {xml_path}"]
        return []

    return []


def validate_feed_directory(
    docs_dir: Path, xsd_path: Optional[Path] = None
) -> list[str]:
    """Run semantic and XSD validation on all waze-cifs-* XML/JSON files in docs_dir."""
    errors: list[str] = []
    xml_files = sorted(docs_dir.glob("waze-cifs-*.xml"))
    json_files = sorted(docs_dir.glob("waze-cifs-*.json"))

    if not xml_files:
        return [f"No waze-cifs-*.xml files found in {docs_dir}"]

    for xf in xml_files:
        errs = validate_cifs_xml_semantic(xf.read_text(encoding="utf-8"))
        errors.extend(f"{xf.name}: {e}" for e in errs)
        if xsd_path is not None and xsd_path.exists():
            xsd_errs = validate_xml_against_xsd(xf, xsd_path)
            errors.extend(f"{xf.name} [XSD]: {e}" for e in xsd_errs)

    for jf in json_files:
        errs = validate_cifs_json_semantic(jf.read_text(encoding="utf-8"))
        errors.extend(f"{jf.name}: {e}" for e in errs)

    return errors
