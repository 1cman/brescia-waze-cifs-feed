"""Generate self-contained Leaflet HTML preview map and Partner Hub guide."""

from __future__ import annotations

import html
import json
from typing import Any

from brescia_waze.config import BRESCIA_CENTER
from brescia_waze.models import CifsEvent, ReviewItem


def _polyline_midpoint(polyline: str) -> tuple[float, float] | None:
    parts = (polyline or "").strip().split()
    if len(parts) < 4 or len(parts) % 2 != 0:
        return None
    try:
        pts = [(float(parts[i]), float(parts[i + 1])) for i in range(0, len(parts), 2)]
    except ValueError:
        return None
    return pts[len(pts) // 2]


def render_preview_html(
    events: list[CifsEvent],
    review_items: list[ReviewItem],
    status: dict[str, Any],
    base_pages_url: str = "https://1cman.github.io/brescia-waze-cifs-feed",
) -> str:
    """Render docs/index.html with Leaflet map, tables, and Waze Partner Hub feed links."""
    base_url = base_pages_url.rstrip("/")
    closures_xml = f"{base_url}/waze-cifs-closures.xml"
    incidents_xml = f"{base_url}/waze-cifs-incidents.xml"
    all_xml = f"{base_url}/waze-cifs-all.xml"
    all_json = f"{base_url}/waze-cifs-all.json"
    wme_draft_json = f"{base_url}/wme-closures-draft.json"
    wme_userscript_url = "https://raw.githubusercontent.com/1cman/brescia-waze-cifs-feed/main/wme-userscript/brescia-albo-closures.user.js"

    closures_count = sum(1 for e in events if e.type == "ROAD_CLOSED")
    incidents_count = sum(1 for e in events if e.type != "ROAD_CLOSED")
    updated_at = html.escape(str(status.get("timestamp", "N/D")))
    analyzer_engine = str(status.get("analyzer_engine") or "")
    if analyzer_engine == "antigravity-agent":
        model_label = str(status.get("analyzer_model") or "Antigravity Agent")
        newly_analyzed = int(status.get("newly_analyzed") or 0)
        if newly_analyzed > 0:
            gemini_status = f"Attiva ({model_label}: {newly_analyzed} nuovi atti analizzati)"
        else:
            gemini_status = f"Attiva ({model_label}: nessun nuovo atto)"
    else:
        gemini_model = str(status.get("gemini_model") or "gemini-3.5-flash-lite")
        gemini_succeeded = int(status.get("gemini_calls_succeeded") or 0)
        gemini_failed = int(status.get("gemini_calls_failed") or 0)
        gemini_last_error = status.get("gemini_last_error")
        if status.get("gemini_enabled"):
            if gemini_succeeded > 0:
                gemini_status = f"Attiva ({gemini_model}: {gemini_succeeded} atti analizzati)"
            elif gemini_failed > 0:
                gemini_status = (
                    f"Errore Gemini ({gemini_last_error or 'N/D'}) — usato fallback deterministico"
                )
            else:
                gemini_status = f"Attiva ({gemini_model})"
        else:
            gemini_status = "Fallback deterministico (imposta GEMINI_API_KEY nei GitHub Secrets)"
    osm_streets = int(status.get("osm_streets_indexed") or 0)
    osm_ways = int(status.get("osm_ways_loaded") or 0)

    events_json_safe = json.dumps(
        [e.model_dump() for e in events], ensure_ascii=False
    ).replace("</", "<\\/")

    event_rows_html = ""
    if events:
        row_parts = []
        for ev in events:
            badge_cls = "badge-closed" if ev.type == "ROAD_CLOSED" else "badge-hazard"
            dir_badge = (
                '<span class="badge badge-dir">→ Senso unico</span>'
                if ev.direction == "ONE_DIRECTION"
                else '<span class="badge badge-dir">⇄ Doppio senso</span>'
            )
            mid = _polyline_midpoint(ev.polyline)
            wme_link = (
                f' · <a href="https://www.waze.com/editor?env=row&amp;lat={mid[0]:.6f}&amp;lon={mid[1]:.6f}&amp;zoomLevel=17" target="_blank" rel="noopener">Apri in WME</a>'
                if mid
                else ""
            )
            pdf_link = (
                f'<a href="{html.escape(ev.pdf_url)}" target="_blank" rel="noopener">PDF</a>'
                if ev.pdf_url
                else "—"
            )
            detail_link = (
                f'<a href="{html.escape(ev.source_url)}" target="_blank" rel="noopener">Albo</a>'
                if ev.source_url
                else "—"
            )
            row_parts.append(
                f"<tr>"
                f"<td><code>{html.escape(ev.id)}</code></td>"
                f"<td><strong>{html.escape(ev.street)}</strong> {dir_badge}<br><small>{html.escape(ev.description)}</small></td>"
                f'<td><span class="badge {badge_cls}">{html.escape(ev.type)}</span><br><small>{html.escape(ev.subtype)}</small></td>'
                f"<td><small>{html.escape(ev.starttime)}<br>→ {html.escape(ev.endtime)}</small></td>"
                f"<td>{html.escape(ev.status)} ({ev.confidence:.2f})</td>"
                f"<td>{pdf_link} · {detail_link}{wme_link}</td>"
                f"</tr>"
            )
        event_rows_html = "\n".join(row_parts)
    else:
        event_rows_html = (
            '<tr><td colspan="6" class="empty">Nessuna chiusura o cantiere attivo al momento nel feed (il file XML è comunque valido per il Waze Partner Hub).</td></tr>'
        )

    review_rows_html = ""
    if review_items:
        rev_parts = []
        for item in review_items:
            pdf_link = (
                f'<a href="{html.escape(item.pdf_url)}" target="_blank" rel="noopener">PDF</a>'
                if item.pdf_url
                else "—"
            )
            detail_link = (
                f'<a href="{html.escape(item.detail_url)}" target="_blank" rel="noopener">Albo</a>'
                if item.detail_url
                else "—"
            )
            rev_parts.append(
                f"<tr>"
                f"<td><code>{html.escape(item.act_number)}</code></td>"
                f"<td>{html.escape(item.extracted_street or '—')}</td>"
                f"<td>{html.escape(item.title[:160])}</td>"
                f"<td>{html.escape(item.reason)}</td>"
                f"<td>{item.confidence:.2f}</td>"
                f"<td>{pdf_link} · {detail_link}</td>"
                f"</tr>"
            )
        review_rows_html = "\n".join(rev_parts)
    else:
        review_rows_html = (
            '<tr><td colspan="6" class="empty">Nessuna ordinanza in attesa di revisione manuale.</td></tr>'
        )

    return f"""<!DOCTYPE html>
<html lang="it">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Brescia Waze CIFS v2 Feed — Anteprima Mappa e Stato</title>
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="">
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #f8fafc;
      --card: #ffffff;
      --text: #0f172a;
      --muted: #475569;
      --border: #e2e8f0;
      --accent: #0284c7;
      --closed: #dc2626;
      --hazard: #d97706;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0f172a;
        --card: #1e293b;
        --text: #f1f5f9;
        --muted: #94a3b8;
        --border: #334155;
        --accent: #38bdf8;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .container {{ max-width: 1200px; margin: 0 auto; padding: 1.5rem 1rem 3rem; }}
    header {{ margin-bottom: 1.5rem; }}
    h1 {{ margin: 0 0 0.25rem; font-size: 1.65rem; }}
    h2 {{ margin: 1.75rem 0 0.75rem; font-size: 1.2rem; }}
    .meta {{ color: var(--muted); font-size: 0.92rem; }}
    .cards {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 0.85rem;
      margin: 1rem 0 1.25rem;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 0.9rem 1rem;
    }}
    .card .label {{ font-size: 0.8rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
    .card .value {{ font-size: 1.6rem; font-weight: 700; margin-top: 0.15rem; }}
    .feed-box {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 1rem;
      margin-bottom: 1.25rem;
    }}
    .feed-row {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.5rem;
      margin: 0.45rem 0;
    }}
    .feed-row label {{ min-width: 210px; font-weight: 600; font-size: 0.9rem; }}
    .feed-row code {{
      flex: 1;
      min-width: 260px;
      background: rgba(148, 163, 184, 0.14);
      padding: 0.3rem 0.55rem;
      border-radius: 6px;
      font-size: 0.84rem;
      overflow-x: auto;
    }}
    button.copy-btn {{
      cursor: pointer;
      border: 1px solid var(--border);
      background: var(--accent);
      color: #fff;
      font-weight: 600;
      border-radius: 6px;
      padding: 0.35rem 0.7rem;
      font-size: 0.82rem;
    }}
    button.copy-btn:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
    #map {{
      height: 430px;
      width: 100%;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card);
    }}
    .table-wrap {{
      overflow-x: auto;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
    th, td {{ text-align: left; padding: 0.65rem 0.75rem; border-bottom: 1px solid var(--border); vertical-align: top; }}
    th {{ font-size: 0.8rem; text-transform: uppercase; color: var(--muted); }}
    .empty {{ text-align: center; color: var(--muted); padding: 1.5rem; }}
    .badge {{
      display: inline-block;
      padding: 0.15rem 0.45rem;
      border-radius: 999px;
      font-size: 0.74rem;
      font-weight: 700;
      color: #fff;
    }}
    .badge-closed {{ background: var(--closed); }}
    .badge-hazard {{ background: var(--hazard); }}
    .badge-dir {{ background: #334155; font-weight: 600; margin-left: 0.35rem; }}
    @media (prefers-color-scheme: dark) {{
      .badge-dir {{ background: #475569; }}
    }}
    a {{ color: var(--accent); }}
    .sr-status {{ font-size: 0.85rem; color: var(--muted); margin-top: 0.35rem; min-height: 1.2em; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>Comune di Brescia → Feed Waze CIFS v2</h1>
      <p class="meta">
        Ultimo aggiornamento: <strong>{updated_at}</strong> · Estrazione AI: <strong>{html.escape(gemini_status)}</strong> · OSM: <strong>{osm_streets} vie / {osm_ways} segmenti</strong>
      </p>
    </header>

    <section class="cards" aria-label="Riepilogo feed">
      <div class="card">
        <div class="label">Chiusure totali (ROAD_CLOSED)</div>
        <div class="value" style="color: var(--closed);">{closures_count}</div>
      </div>
      <div class="card">
        <div class="label">Cantieri / Restringimenti (HAZARD)</div>
        <div class="value" style="color: var(--hazard);">{incidents_count}</div>
      </div>
      <div class="card">
        <div class="label">In coda revisione</div>
        <div class="value">{len(review_items)}</div>
      </div>
      <div class="card">
        <div class="label">Atti analizzati (ultimo run)</div>
        <div class="value">{int(status.get("newly_analyzed", 0))}</div>
      </div>
    </section>

    <section class="feed-box" aria-label="URL per Waze Partner Hub">
      <h2 style="margin-top:0;">URL ufficiali per Waze Partner Hub (CIFS v2)</h2>
      <div class="feed-row">
        <label>Road Closures (XML):</label>
        <code>{html.escape(closures_xml)}</code>
        <button class="copy-btn" type="button" data-copy="{html.escape(closures_xml)}">Copia URL</button>
      </div>
      <div class="feed-row">
        <label>Disruptions &amp; Incidents (XML):</label>
        <code>{html.escape(incidents_xml)}</code>
        <button class="copy-btn" type="button" data-copy="{html.escape(incidents_xml)}">Copia URL</button>
      </div>
      <div class="feed-row">
        <label>Feed Combinato (XML):</label>
        <code>{html.escape(all_xml)}</code>
        <button class="copy-btn" type="button" data-copy="{html.escape(all_xml)}">Copia URL</button>
      </div>
      <div class="feed-row">
        <label>Feed Combinato (JSON):</label>
        <code>{html.escape(all_json)}</code>
        <button class="copy-btn" type="button" data-copy="{html.escape(all_json)}">Copia URL</button>
      </div>
      <div class="feed-row">
        <label>Bozze WME / Revisione (JSON):</label>
        <code>{html.escape(wme_draft_json)}</code>
        <button class="copy-btn" type="button" data-copy="{html.escape(wme_draft_json)}">Copia URL</button>
      </div>
      <div class="feed-row">
        <label>Userscript WME SDK (Tampermonkey):</label>
        <code>{html.escape(wme_userscript_url)}</code>
        <a href="{html.escape(wme_userscript_url)}" target="_blank" rel="noopener" style="font-weight:600;font-size:0.86rem;">Installa / Apri script</a>
      </div>
      <div class="sr-status" id="copy-status" aria-live="polite"></div>
    </section>

    <section aria-label="Mappa interattiva">
      <h2>Mappa di controllo polilinee ({len(events)} eventi)</h2>
      <div id="map"></div>
    </section>

    <section aria-label="Eventi nel feed">
      <h2>Eventi pubblicati nel feed Waze</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>ID CIFS</th>
              <th>Strada e Descrizione</th>
              <th>Tipo / Sottotipo</th>
              <th>Finestra temporale</th>
              <th>Stato (Conf.)</th>
              <th>Fonte Albo</th>
            </tr>
          </thead>
          <tbody>
            {event_rows_html}
          </tbody>
        </table>
      </div>
    </section>

    <section aria-label="Coda di revisione manuale">
      <h2>Ordinanze in revisione manuale ({len(review_items)})</h2>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Atto</th>
              <th>Via rilevata</th>
              <th>Oggetto Albo</th>
              <th>Motivo esclusione automatica</th>
              <th>Conf.</th>
              <th>Allegati</th>
            </tr>
          </thead>
          <tbody>
            {review_rows_html}
          </tbody>
        </table>
      </div>
    </section>
  </div>

  <script id="feed-events-data" type="application/json">{events_json_safe}</script>
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
  <script>
    (function () {{
      var statusEl = document.getElementById("copy-status");
      document.querySelectorAll("button[data-copy]").forEach(function (btn) {{
        btn.addEventListener("click", function () {{
          var txt = btn.getAttribute("data-copy") || "";
          if (navigator.clipboard && navigator.clipboard.writeText) {{
            navigator.clipboard.writeText(txt).then(function () {{
              statusEl.textContent = "URL copiato negli appunti: " + txt;
            }});
          }}
        }});
      }});

      if (typeof L === "undefined") {{
        return;
      }}
      function bearingDeg(a, b) {{
        var rad = Math.PI / 180;
        var lat1 = a[0] * rad, lat2 = b[0] * rad;
        var dlon = (b[1] - a[1]) * rad;
        var y = Math.sin(dlon) * Math.cos(lat2);
        var x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dlon);
        return (Math.atan2(y, x) / rad + 360) % 360;
      }}

      var map = L.map("map").setView([{BRESCIA_CENTER[0]}, {BRESCIA_CENTER[1]}], 13);
      L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
        maxZoom: 19,
        attribution: "&copy; OpenStreetMap contributors"
      }}).addTo(map);

      var dataNode = document.getElementById("feed-events-data");
      var events = dataNode ? JSON.parse(dataNode.textContent || "[]") : [];
      var bounds = [];

      events.forEach(function (ev) {{
        var nums = (ev.polyline || "").trim().split(/\\s+/).map(Number);
        var latlngs = [];
        for (var i = 0; i + 1 < nums.length; i += 2) {{
          latlngs.push([nums[i], nums[i + 1]]);
          bounds.push([nums[i], nums[i + 1]]);
        }}
        if (latlngs.length >= 2) {{
          var color = ev.type === "ROAD_CLOSED" ? "#dc2626" : "#d97706";
          var line = L.polyline(latlngs, {{ color: color, weight: 6, opacity: 0.85 }}).addTo(map);
          var midIdx = Math.floor(latlngs.length / 2);
          var midPt = latlngs[midIdx];

          if (ev.direction === "ONE_DIRECTION") {{
            var a = latlngs[Math.max(0, midIdx - 1)];
            var b = latlngs[Math.min(latlngs.length - 1, midIdx === 0 ? 1 : midIdx)];
            if (a[0] === b[0] && a[1] === b[1] && latlngs.length >= 2) {{
              a = latlngs[0];
              b = latlngs[latlngs.length - 1];
            }}
            var angle = bearingDeg(a, b);
            var arrowIcon = L.divIcon({{
              className: "",
              iconSize: [22, 22],
              iconAnchor: [11, 11],
              html: '<svg width="22" height="22" viewBox="0 0 24 24" style="transform: rotate(' + angle.toFixed(1) + 'deg); pointer-events:none;" aria-hidden="true">' +
                    '<polygon points="12,2 20,20 12,15 4,20" fill="' + color + '" stroke="#ffffff" stroke-width="1.8"/></svg>'
            }});
            L.marker(midPt, {{ icon: arrowIcon, interactive: false, keyboard: false }}).addTo(map);
          }}

          var box = document.createElement("div");
          var strong = document.createElement("strong");
          strong.textContent = ev.street + " (" + ev.type + ")";
          box.appendChild(strong);
          box.appendChild(document.createElement("br"));
          var dirTxt = ev.direction === "ONE_DIRECTION" ? "→ Senso unico" : "⇄ Doppio senso";
          var desc = document.createTextNode(ev.description + " | " + dirTxt + " | " + ev.starttime + " -> " + ev.endtime);
          box.appendChild(desc);
          box.appendChild(document.createElement("br"));
          var wmeA = document.createElement("a");
          wmeA.href = "https://www.waze.com/editor?env=row&lat=" + midPt[0].toFixed(6) + "&lon=" + midPt[1].toFixed(6) + "&zoomLevel=17";
          wmeA.target = "_blank";
          wmeA.rel = "noopener";
          wmeA.textContent = "Apri in WME";
          box.appendChild(wmeA);
          line.bindPopup(box);
        }}
      }});

      if (bounds.length > 0) {{
        map.fitBounds(bounds, {{ padding: [30, 30] }});
      }}
    }})();
  </script>
</body>
</html>
"""
