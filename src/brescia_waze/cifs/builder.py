"""Waze CIFS v2 XML and JSON feed serializer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable
import xml.etree.ElementTree as ET

from brescia_waze.models import CifsEvent


def events_to_cifs_xml(events: Iterable[CifsEvent]) -> str:
    """Serialize CifsEvent items to Waze CIFS v2 XML."""
    root = ET.Element(
        "incidents",
        {"xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance"},
    )

    for ev in events:
        inc = ET.SubElement(root, "incident", {"id": ev.id})
        ET.SubElement(inc, "creationtime").text = ev.creationtime
        ET.SubElement(inc, "updatetime").text = ev.updatetime
        ET.SubElement(inc, "description").text = ev.description
        ET.SubElement(inc, "type").text = ev.type
        if ev.subtype:
            ET.SubElement(inc, "subtype").text = ev.subtype

        loc = ET.SubElement(inc, "location")
        ET.SubElement(loc, "street").text = ev.street
        ET.SubElement(loc, "polyline").text = ev.polyline
        ET.SubElement(loc, "direction").text = ev.direction

        ET.SubElement(inc, "starttime").text = ev.starttime
        if ev.endtime:
            ET.SubElement(inc, "endtime").text = ev.endtime

        if ev.schedule:
            sched_el = ET.SubElement(inc, "schedule")
            for day_name, ranges in ev.schedule.items():
                for rng in ranges:
                    ET.SubElement(sched_el, day_name).text = rng

    ET.indent(root, space="  ")
    xml_body = ET.tostring(root, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_body}\n'


def events_to_cifs_json(events: Iterable[CifsEvent]) -> str:
    """Serialize CifsEvent items to Waze CIFS v2 JSON."""
    items = []
    for ev in events:
        obj: dict = {
            "id": ev.id,
            "creationtime": ev.creationtime,
            "updatetime": ev.updatetime,
            "description": ev.description,
            "type": ev.type,
            "subtype": ev.subtype,
            "location": {
                "street": ev.street,
                "polyline": ev.polyline,
                "direction": ev.direction,
            },
            "starttime": ev.starttime,
            "endtime": ev.endtime,
        }
        if ev.schedule:
            obj["schedule"] = ev.schedule
        items.append(obj)

    return json.dumps({"incidents": items}, indent=2, ensure_ascii=False) + "\n"


def write_feed_files(events: list[CifsEvent], docs_dir: Path) -> dict[str, Path]:
    """Write closures, incidents, and combined CIFS XML + JSON feeds to docs_dir."""
    docs_dir.mkdir(parents=True, exist_ok=True)
    closures = [e for e in events if e.type == "ROAD_CLOSED"]
    incidents = [e for e in events if e.type != "ROAD_CLOSED"]

    outputs = {
        "closures_xml": docs_dir / "waze-cifs-closures.xml",
        "closures_json": docs_dir / "waze-cifs-closures.json",
        "incidents_xml": docs_dir / "waze-cifs-incidents.xml",
        "incidents_json": docs_dir / "waze-cifs-incidents.json",
        "all_xml": docs_dir / "waze-cifs-all.xml",
        "all_json": docs_dir / "waze-cifs-all.json",
    }

    outputs["closures_xml"].write_text(events_to_cifs_xml(closures), encoding="utf-8")
    outputs["closures_json"].write_text(events_to_cifs_json(closures), encoding="utf-8")
    outputs["incidents_xml"].write_text(events_to_cifs_xml(incidents), encoding="utf-8")
    outputs["incidents_json"].write_text(events_to_cifs_json(incidents), encoding="utf-8")
    outputs["all_xml"].write_text(events_to_cifs_xml(events), encoding="utf-8")
    outputs["all_json"].write_text(events_to_cifs_json(events), encoding="utf-8")
    return outputs
