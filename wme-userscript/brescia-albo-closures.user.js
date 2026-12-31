// ==UserScript==
// @name         Brescia Albo Closures Assistant (WME SDK)
// @namespace    https://github.com/1cman/brescia-waze-cifs-feed
// @version      1.0.2
// @description  Assistente WME SDK ufficiale (Closure Assistance) per ispezionare e applicare in WME le ordinanze stradali dell'Albo Pretorio di Brescia sui veri segmenti Waze.
// @author       1cman
// @match        https://www.waze.com/editor*
// @match        https://www.waze.com/*/editor*
// @match        https://waze.com/editor*
// @match        https://waze.com/*/editor*
// @match        https://beta.waze.com/editor*
// @match        https://beta.waze.com/*/editor*
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      1cman.github.io
// @connect      raw.githubusercontent.com
// @updateURL    https://raw.githubusercontent.com/1cman/brescia-waze-cifs-feed/main/wme-userscript/brescia-albo-closures.user.js
// @downloadURL  https://raw.githubusercontent.com/1cman/brescia-waze-cifs-feed/main/wme-userscript/brescia-albo-closures.user.js
// ==/UserScript==

(function () {
  "use strict";

  const PAGE_WINDOW = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;
  const DRAFT_URL = "https://1cman.github.io/brescia-waze-cifs-feed/wme-closures-draft.json";
  const OVERLAY_LAYER_NAME = "brescia_albo_closures_overlay";
  const PEDESTRIAN_ROAD_TYPES = new Set([5, 10, 16, 19]);
  const MAX_SCHEDULE_RANGES = 150;
  const DAY_INDEX_BY_NAME = {
    sunday: 0,
    monday: 1,
    tuesday: 2,
    wednesday: 3,
    thursday: 4,
    friday: 5,
    saturday: 6,
  };

  let wmeSDK = null;
  let draftData = { items: [], wme_pedestrian_streets: [], updated_at: "" };
  let activeFilter = "all";
  let selectedItem = null;
  let selectedCardEl = null;
  let pendingMatchAfterLoad = false;
  let matchRequestToken = 0;
  let matchStatusNotice = "";
  let lastMatchedSegments = [];
  let lastPedestrianHits = [];
  let overlayReady = false;
  let ui = {};

  function toPageData(value) {
    if (value === null || value === undefined || typeof value !== "object") {
      return value;
    }
    const serialized = JSON.stringify(value);
    if (typeof cloneInto === "function") {
      try {
        return cloneInto(JSON.parse(serialized), PAGE_WINDOW);
      } catch (_e) {
        // Fallback below
      }
    }
    if (PAGE_WINDOW && PAGE_WINDOW.JSON && typeof PAGE_WINDOW.JSON.parse === "function") {
      try {
        return PAGE_WINDOW.JSON.parse(serialized);
      } catch (_e) {
        // Fallback below
      }
    }
    return value;
  }

  function toPageEventArgs(eventName, eventHandler) {
    const handler =
      typeof exportFunction === "function" ? exportFunction(eventHandler, PAGE_WINDOW) : eventHandler;
    if (PAGE_WINDOW && typeof PAGE_WINDOW.Object === "function") {
      try {
        const obj = new PAGE_WINDOW.Object();
        obj.eventName = eventName;
        obj.eventHandler = handler;
        return obj;
      } catch (_e) {
        // Fallback below
      }
    }
    return { eventName, eventHandler: handler };
  }

  function normalizeStreetName(name) {
    if (!name) return "";
    return String(name)
      .normalize("NFKD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase()
      .replace(/[’']/g, " ")
      .replace(/\bv\.le\b|\bvle\b/g, "viale")
      .replace(/\bp\.zza\b|\bp\.za\b|\bpza\b/g, "piazza")
      .replace(/\bp\.le\b|\bple\b/g, "piazzale")
      .replace(/\bc\.so\b|\bcso\b/g, "corso")
      .replace(/\bf\.lli\b|\bflli\b/g, "fratelli")
      .replace(/\bvill\.?\b/g, "villaggio")
      .replace(/\bq\.re\b|\bqre\b/g, "quartiere")
      .replace(/[^a-z0-9\s]/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function haversineMeters(lat1, lon1, lat2, lon2) {
    const R = 6371000;
    const rad = Math.PI / 180;
    const phi1 = lat1 * rad;
    const phi2 = lat2 * rad;
    const dphi = (lat2 - lat1) * rad;
    const dlam = (lon2 - lon1) * rad;
    const a =
      Math.sin(dphi / 2) * Math.sin(dphi / 2) +
      Math.cos(phi1) * Math.cos(phi2) * Math.sin(dlam / 2) * Math.sin(dlam / 2);
    return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0, 1 - a)));
  }

  function bearingDeg(a, b) {
    const rad = Math.PI / 180;
    const lat1 = a[0] * rad;
    const lat2 = b[0] * rad;
    const dlon = (b[1] - a[1]) * rad;
    const y = Math.sin(dlon) * Math.cos(lat2);
    const x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dlon);
    return (Math.atan2(y, x) / rad + 360) % 360;
  }

  function angleDiffDeg(a, b) {
    return Math.abs(((a - b + 180) % 360 + 360) % 360 - 180);
  }

  function parsePolyline(polyStr) {
    const parts = String(polyStr || "").trim().split(/\s+/).map(Number);
    const pts = [];
    for (let i = 0; i + 1 < parts.length; i += 2) {
      if (Number.isFinite(parts[i]) && Number.isFinite(parts[i + 1])) {
        pts.push([parts[i], parts[i + 1]]);
      }
    }
    return pts;
  }

  function distancePointToPolyline(pt, poly) {
    if (!poly.length) return Infinity;
    if (poly.length === 1) return haversineMeters(pt[0], pt[1], poly[0][0], poly[0][1]);
    const cosLat = Math.cos((pt[0] * Math.PI) / 180) || 1;
    let best = Infinity;
    for (let i = 0; i < poly.length - 1; i++) {
      const a = poly[i];
      const b = poly[i + 1];
      const ax = a[1] * cosLat;
      const ay = a[0];
      const bx = b[1] * cosLat;
      const by = b[0];
      const px = pt[1] * cosLat;
      const py = pt[0];
      const dx = bx - ax;
      const dy = by - ay;
      const denom = dx * dx + dy * dy;
      const t = denom === 0 ? 0 : Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / denom));
      const projLat = a[0] + t * (b[0] - a[0]);
      const projLon = a[1] + t * (b[1] - a[1]);
      const d = haversineMeters(pt[0], pt[1], projLat, projLon);
      if (d < best) best = d;
    }
    return best;
  }

  function segmentLatLngCoords(seg) {
    const coords = seg && seg.geometry && Array.isArray(seg.geometry.coordinates)
      ? seg.geometry.coordinates
      : [];
    return coords.map((c) => [c[1], c[0]]);
  }

  function segmentStreetNames(seg) {
    const names = [];
    const ids = [];
    if (seg.primaryStreetId != null) ids.push(seg.primaryStreetId);
    if (Array.isArray(seg.alternateStreetIds)) {
      seg.alternateStreetIds.forEach((id) => {
        if (id != null) ids.push(id);
      });
    }
    ids.forEach((sid) => {
      try {
        const st = wmeSDK.DataModel.Streets.getById(toPageData({ streetId: sid }));
        if (st && st.name) names.push(st.name);
      } catch (_e) {
        // Ignore unavailable street records
      }
    });
    return names;
  }

  function isStreetNameCompatible(targetNorm, candidateName) {
    const candNorm = normalizeStreetName(candidateName);
    if (!targetNorm || !candNorm) return false;
    if (targetNorm === candNorm) return true;
    if (targetNorm.length >= 6 && (candNorm.includes(targetNorm) || targetNorm.includes(candNorm))) {
      return true;
    }
    const stripPrefix = (s) => s.replace(/^(via|viale|corso|piazza|piazzale|largo|vicolo|strada)\s+/, "");
    return stripPrefix(targetNorm) === stripPrefix(candNorm) && stripPrefix(targetNorm).length >= 5;
  }

  function getSegmentDirections(seg) {
    const fwd = seg.isAtoB !== undefined ? Boolean(seg.isAtoB) : Boolean(seg.fwdDirection);
    const rev = seg.isBtoA !== undefined ? Boolean(seg.isBtoA) : Boolean(seg.revDirection);
    const twoWay = seg.isTwoWay !== undefined ? Boolean(seg.isTwoWay) : fwd && rev;
    return { isAtoB: fwd || twoWay, isBtoA: rev || twoWay, isTwoWay: twoWay };
  }

  function computeTargetBearingFromItem(item, poly) {
    if (poly.length >= 2) {
      return bearingDeg(poly[0], poly[poly.length - 1]);
    }
    const txt = String(item.direction_description || "").toLowerCase();
    if (/nord/.test(txt) && !/est|ovest|sud/.test(txt)) return 0;
    if (/est/.test(txt) && !/nord|sud|ovest/.test(txt)) return 90;
    if (/sud/.test(txt) && !/est|ovest|nord/.test(txt)) return 180;
    if (/ovest/.test(txt) && !/nord|sud|est/.test(txt)) return 270;
    return null;
  }

  function decideClosureDirectionsForSegment(seg, item, poly, overrideMode) {
    const dir = getSegmentDirections(seg);
    const coords = segmentLatLngCoords(seg);
    const segBearing = coords.length >= 2 ? bearingDeg(coords[0], coords[coords.length - 1]) : null;
    const out = [];

    if (overrideMode === "BOTH") {
      if (dir.isAtoB) out.push(true);
      if (dir.isBtoA) out.push(false);
      return out;
    }
    if (overrideMode === "A_TO_B") {
      return dir.isAtoB ? [true] : [];
    }
    if (overrideMode === "B_TO_A") {
      return dir.isBtoA ? [false] : [];
    }

    // Auto mode
    if (item.direction === "BOTH_DIRECTIONS" || (!item.direction && dir.isTwoWay)) {
      if (dir.isAtoB) out.push(true);
      if (dir.isBtoA) out.push(false);
      return out;
    }
    if (dir.isAtoB && !dir.isBtoA) return [true];
    if (dir.isBtoA && !dir.isAtoB) return [false];

    const targetBearing = computeTargetBearingFromItem(item, poly);
    if (targetBearing != null && segBearing != null) {
      return angleDiffDeg(segBearing, targetBearing) <= 90 ? [true] : [false];
    }
    if (dir.isAtoB) out.push(true);
    if (dir.isBtoA) out.push(false);
    return out;
  }

  function expandClosureWindows(item) {
    const startMs = Date.parse(item.starttime || "");
    const endMs = Date.parse(item.endtime || "");
    if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) {
      return [];
    }
    const schedule = item.schedule && typeof item.schedule === "object" ? item.schedule : {};
    const scheduleKeys = Object.keys(schedule);
    if (!scheduleKeys.length) {
      return [{ startDate: startMs, endDate: endMs }];
    }

    const windows = [];
    const cur = new Date(startMs);
    cur.setHours(0, 0, 0, 0);
    const endDateObj = new Date(endMs);
    while (cur.getTime() <= endDateObj.getTime() && windows.length < MAX_SCHEDULE_RANGES) {
      const dow = cur.getDay();
      const dayEntries = [];
      Object.entries(schedule).forEach(([dayName, val]) => {
        if (DAY_INDEX_BY_NAME[dayName] === dow) {
          const arr = Array.isArray(val) ? val : String(val).split(",");
          arr.forEach((rng) => dayEntries.push(String(rng).trim()));
        }
      });
      dayEntries.forEach((rng) => {
        const m = rng.match(/^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$/);
        if (!m || windows.length >= MAX_SCHEDULE_RANGES) return;
        const wStart = new Date(cur);
        wStart.setHours(Number(m[1]), Number(m[2]), 0, 0);
        const wEnd = new Date(cur);
        wEnd.setHours(Number(m[3]), Number(m[4]), 0, 0);
        if (wEnd.getTime() > wStart.getTime() && wEnd.getTime() > startMs && wStart.getTime() < endMs) {
          windows.push({
            startDate: Math.max(startMs, wStart.getTime()),
            endDate: Math.min(endMs, wEnd.getTime()),
          });
        }
      });
      cur.setDate(cur.getDate() + 1);
    }
    return windows.length ? windows : [{ startDate: startMs, endDate: endMs }];
  }

  function ensureOverlayLayer() {
    if (overlayReady) return true;
    try {
      wmeSDK.Map.addLayer(
        toPageData({
          layerName: OVERLAY_LAYER_NAME,
          styleRules: [
            {
              style: {
                strokeColor: "#0284c7",
                strokeOpacity: 0.9,
                strokeWidth: 8,
                strokeDashstyle: "dash",
                fillColor: "#0284c7",
                fillOpacity: 0.45,
                pointRadius: 10,
              },
            },
          ],
        })
      );
      overlayReady = true;
    } catch (err) {
      const msg = String((err && err.message) || err || "");
      if (/already exists/i.test(msg)) {
        overlayReady = true;
      } else {
        console.warn("[Brescia Albo] addLayer failed:", err);
        return false;
      }
    }
    try {
      wmeSDK.Map.setLayerVisibility(toPageData({ layerName: OVERLAY_LAYER_NAME, visibility: true }));
    } catch (_e) {
      // Ignore visibility errors
    }
    return overlayReady;
  }

  function buildCleanGeoJsonCoords(poly) {
    const coords = [];
    for (let i = 0; i < poly.length; i++) {
      const lat = Number(poly[i][0]);
      const lon = Number(poly[i][1]);
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) continue;
      if (coords.length > 0) {
        const prev = coords[coords.length - 1];
        if (prev[0] === lon && prev[1] === lat) continue;
      }
      coords.push([lon, lat]);
    }
    return coords;
  }

  function drawOverlay(item) {
    if (!ensureOverlayLayer()) return;
    try {
      wmeSDK.Map.removeAllFeaturesFromLayer(toPageData({ layerName: OVERLAY_LAYER_NAME }));
    } catch (_e) {
      // Ignore if layer is empty
    }
    const poly = parsePolyline(item.polyline);
    const geojsonCoords = buildCleanGeoJsonCoords(poly);
    try {
      if (geojsonCoords.length >= 2) {
        wmeSDK.Map.addFeatureToLayer(
          toPageData({
            layerName: OVERLAY_LAYER_NAME,
            feature: {
              id: "brescia-albo-draft-line",
              type: "Feature",
              geometry: { type: "LineString", coordinates: geojsonCoords },
              properties: { name: String(item.street || "") },
            },
          })
        );
      } else if (
        Array.isArray(item.center) &&
        item.center.length === 2 &&
        Number.isFinite(Number(item.center[0])) &&
        Number.isFinite(Number(item.center[1]))
      ) {
        wmeSDK.Map.addFeatureToLayer(
          toPageData({
            layerName: OVERLAY_LAYER_NAME,
            feature: {
              id: "brescia-albo-draft-pt",
              type: "Feature",
              geometry: { type: "Point", coordinates: [Number(item.center[1]), Number(item.center[0])] },
              properties: { name: String(item.street || "") },
            },
          })
        );
      }
    } catch (err) {
      console.warn("[Brescia Albo] addFeatureToLayer failed:", err);
    }
  }

  function findMatchingWmeSegments(item) {
    const poly = parsePolyline(item.polyline);
    const center =
      Array.isArray(item.center) &&
      item.center.length === 2 &&
      Number.isFinite(Number(item.center[0])) &&
      Number.isFinite(Number(item.center[1]))
        ? [Number(item.center[0]), Number(item.center[1])]
        : poly.length
          ? poly[Math.floor(poly.length / 2)]
          : null;
    const targetNorm = normalizeStreetName(item.street);
    const allSegs = wmeSDK.DataModel.Segments.getAll() || [];
    const closures = wmeSDK.DataModel.RoadClosures.getAll() || [];
    const closuresBySeg = new Map();
    closures.forEach((c) => {
      if (!closuresBySeg.has(c.segmentId)) closuresBySeg.set(c.segmentId, []);
      closuresBySeg.get(c.segmentId).push(c);
    });

    const drivable = [];
    const pedestrian = [];

    allSegs.forEach((seg) => {
      const names = segmentStreetNames(seg);
      if (!names.some((n) => isStreetNameCompatible(targetNorm, n))) return;
      const coords = segmentLatLngCoords(seg);
      if (!coords.length) return;
      const mid = coords[Math.floor(coords.length / 2)];
      let dist = Infinity;
      if (poly.length >= 2) {
        dist = Math.min(
          distancePointToPolyline(mid, poly),
          distancePointToPolyline(coords[0], poly),
          distancePointToPolyline(coords[coords.length - 1], poly)
        );
        if (dist > 35) return;
      } else if (center) {
        dist = haversineMeters(mid[0], mid[1], center[0], center[1]);
        if (dist > 120) return;
      } else {
        dist = 0;
      }

      const info = {
        seg,
        names,
        dist,
        existingClosures: closuresBySeg.get(seg.id) || [],
      };
      if (seg.isDrivable === false || PEDESTRIAN_ROAD_TYPES.has(Number(seg.roadType))) {
        pedestrian.push(info);
      } else {
        drivable.push(info);
      }
    });

    return { drivable, pedestrian, poly };
  }

  function renderMatchStatus() {
    if (!ui.matchBox) return;
    ui.matchBox.innerHTML = "";
    if (!selectedItem) {
      ui.matchBox.textContent = "Seleziona un'ordinanza dall'elenco per centrare la mappa e individuare i segmenti WME.";
      return;
    }

    const title = document.createElement("div");
    title.style.fontWeight = "700";
    title.textContent = `${selectedItem.street} (Ord. ${selectedItem.act_number})`;
    ui.matchBox.appendChild(title);

    if (selectedItem.direction_description || selectedItem.from_landmark || selectedItem.to_landmark) {
      const meta = document.createElement("div");
      meta.style.fontSize = "11px";
      meta.style.color = "#475569";
      const parts = [];
      if (selectedItem.from_landmark) parts.push(`da ${selectedItem.from_landmark}`);
      if (selectedItem.to_landmark) parts.push(`a ${selectedItem.to_landmark}`);
      if (selectedItem.direction_description) parts.push(selectedItem.direction_description);
      meta.textContent = parts.join(" · ");
      ui.matchBox.appendChild(meta);
    }

    if (matchStatusNotice) {
      const notice = document.createElement("div");
      notice.style.cssText = "margin-top:5px;font-size:11px;color:#0369a1;font-weight:600;";
      notice.textContent = matchStatusNotice;
      ui.matchBox.appendChild(notice);
    }

    if (lastPedestrianHits.length > 0) {
      const warn = document.createElement("div");
      warn.style.cssText = "margin-top:6px;padding:6px;border-radius:4px;background:#fef2f2;border:1px solid #fecaca;color:#991b1b;font-size:11px;";
      warn.textContent = `⚠ Trovati ${lastPedestrianHits.length} segmenti PEDONALI in WME (esclusi dalla selezione).`;
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.textContent = `Copia "${selectedItem.street}" per manual_overrides.json`;
      copyBtn.style.cssText = "display:block;margin-top:4px;font-size:11px;cursor:pointer;";
      copyBtn.addEventListener("click", () => {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(selectedItem.street);
          copyBtn.textContent = "Nome copiato!";
        }
      });
      warn.appendChild(copyBtn);
      ui.matchBox.appendChild(warn);
    }

    const existingCount = lastMatchedSegments.reduce((acc, m) => acc + m.existingClosures.length, 0);
    const summary = document.createElement("div");
    summary.style.cssText = "margin-top:6px;font-size:11px;";
    summary.textContent = `Segmenti WME veicolari trovati: ${lastMatchedSegments.length}` + (existingCount ? ` · Chiusure già presenti: ${existingCount}` : "");
    ui.matchBox.appendChild(summary);

    if (existingCount > 0) {
      const dupWarn = document.createElement("div");
      dupWarn.style.cssText = "margin-top:4px;padding:4px 6px;border-radius:4px;background:#fffbeb;border:1px solid #fde68a;color:#92400e;font-size:11px;";
      dupWarn.textContent = "Attenzione: su uno o più segmenti esistono già chiusure in WME (Feed o Editor). Verifica prima di aggiungerne altre.";
      ui.matchBox.appendChild(dupWarn);
    }

    const rematchBtn = document.createElement("button");
    rematchBtn.type = "button";
    rematchBtn.textContent = "Riesegui ricerca qui";
    rematchBtn.style.cssText = "margin-top:6px;font-size:11px;padding:2px 7px;cursor:pointer;";
    rematchBtn.addEventListener("click", () => {
      pendingMatchAfterLoad = false;
      matchStatusNotice = "";
      runMatchOnLoadedMap();
    });
    ui.matchBox.appendChild(rematchBtn);
  }

  function runMatchOnLoadedMap() {
    if (!selectedItem) return;
    try {
      const { drivable, pedestrian, poly } = findMatchingWmeSegments(selectedItem);
      lastMatchedSegments = drivable;
      lastPedestrianHits = pedestrian;

      const ids = drivable.map((m) => m.seg.id);
      if (ids.length) {
        try {
          wmeSDK.Editing.setSelection(toPageData({ selection: { ids, objectType: "segment" } }));
        } catch (err) {
          console.warn("[Brescia Albo] setSelection failed:", err);
        }
      }
      const mode = ui.dirSelect ? ui.dirSelect.value : "AUTO";
      const previewDirs = drivable.map((m) =>
        decideClosureDirectionsForSegment(m.seg, selectedItem, poly, mode)
      );
      renderMatchStatus();
      if (ui.applyBtn) {
        const count = previewDirs.reduce((a, d) => a + d.length, 0);
        ui.applyBtn.textContent = `Applica chiusura in WME (${count} direz. su ${ids.length} seg.)`;
      }
    } catch (err) {
      console.error("[Brescia Albo] Errore ricerca segmenti WME:", err);
      matchStatusNotice = `Errore ricerca segmenti: ${(err && err.message) || err}`;
      renderMatchStatus();
    }
  }

  function centerMapOnTarget(target, zoomLevel) {
    const lonLat = { lat: Number(target.lat), lon: Number(target.lon) };
    try {
      wmeSDK.Map.setMapCenter(toPageData({ lonLat, zoomLevel }));
      return;
    } catch (err) {
      console.warn("[Brescia Albo] setMapCenter con zoomLevel fallito, provo fallback:", err);
    }
    wmeSDK.Map.setMapCenter(toPageData({ lonLat }));
    if (typeof wmeSDK.Map.setZoomLevel === "function") {
      wmeSDK.Map.setZoomLevel(toPageData({ zoomLevel }));
    }
  }

  function isWmeMapLoading() {
    try {
      return Boolean(wmeSDK && wmeSDK.State && typeof wmeSDK.State.isMapLoading === "function" && wmeSDK.State.isMapLoading());
    } catch (_e) {
      return false;
    }
  }

  function focusAndMatchItem(item, cardEl) {
    selectedItem = item;
    lastMatchedSegments = [];
    lastPedestrianHits = [];
    if (selectedCardEl && selectedCardEl !== cardEl) {
      selectedCardEl.style.border = "1px solid #cbd5e1";
      selectedCardEl.style.background = "#fff";
    }
    if (cardEl) {
      selectedCardEl = cardEl;
      cardEl.style.border = "2px solid #0284c7";
      cardEl.style.background = "#f0f9ff";
    }

    const poly = parsePolyline(item.polyline);
    const target =
      Array.isArray(item.center) &&
      item.center.length === 2 &&
      Number.isFinite(Number(item.center[0])) &&
      Number.isFinite(Number(item.center[1]))
        ? { lat: Number(item.center[0]), lon: Number(item.center[1]) }
        : poly.length
          ? { lat: poly[Math.floor(poly.length / 2)][0], lon: poly[Math.floor(poly.length / 2)][1] }
          : null;

    if (!target) {
      pendingMatchAfterLoad = false;
      matchStatusNotice = "Coordinate non disponibili per questa ordinanza: centra la mappa manualmente e premi 'Riesegui ricerca qui'.";
      runMatchOnLoadedMap();
      if (ui.matchBox && typeof ui.matchBox.scrollIntoView === "function") {
        ui.matchBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
      }
      return;
    }

    matchStatusNotice = "Centramento mappa e ricerca segmenti WME in corso...";
    renderMatchStatus();
    if (ui.matchBox && typeof ui.matchBox.scrollIntoView === "function") {
      ui.matchBox.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }

    const token = ++matchRequestToken;
    pendingMatchAfterLoad = true;

    try {
      centerMapOnTarget(target, 17);
    } catch (err) {
      pendingMatchAfterLoad = false;
      console.error("[Brescia Albo] setMapCenter failed:", err);
      matchStatusNotice = `Errore centramento mappa: ${(err && err.message) || err}`;
      renderMatchStatus();
      return;
    }

    try {
      drawOverlay(item);
    } catch (err) {
      console.warn("[Brescia Albo] drawOverlay failed:", err);
    }

    // Attempt early match if area data is already cached, without cancelling wme-map-data-loaded when 0 results yet
    setTimeout(() => {
      if (token !== matchRequestToken || !pendingMatchAfterLoad || selectedItem !== item) return;
      if (isWmeMapLoading()) return;
      runMatchOnLoadedMap();
      if (lastMatchedSegments.length > 0 || lastPedestrianHits.length > 0) {
        pendingMatchAfterLoad = false;
        matchStatusNotice = "";
        renderMatchStatus();
      }
    }, 700);

    // Final fallback if wme-map-data-loaded does not fire (e.g. map already centered on same tile)
    setTimeout(() => {
      if (token !== matchRequestToken || !pendingMatchAfterLoad || selectedItem !== item) return;
      if (!isWmeMapLoading()) {
        pendingMatchAfterLoad = false;
        matchStatusNotice = "";
      }
      runMatchOnLoadedMap();
    }, 2800);
  }

  function applyClosuresToSelection() {
    if (!selectedItem) {
      alert("Seleziona prima un'ordinanza dall'elenco.");
      return;
    }
    const sel = wmeSDK.Editing.getSelection();
    const segIds = sel && sel.objectType === "segment" && Array.isArray(sel.ids) ? sel.ids : [];
    if (!segIds.length) {
      alert("Nessun segmento selezionato in WME.");
      return;
    }
    const windows = expandClosureWindows(selectedItem);
    if (!windows.length) {
      alert("Date/orari mancanti o non validi per questa ordinanza (controlla il PDF).");
      return;
    }
    const poly = parsePolyline(selectedItem.polyline);
    const overrideMode = ui.dirSelect ? ui.dirSelect.value : "AUTO";
    const fromNodeClosed = Boolean(ui.closeStartNode && ui.closeStartNode.checked);
    const isPermanent = Boolean(ui.permanentCheck && ui.permanentCheck.checked);
    const desc = selectedItem.description || `Ord. ${selectedItem.act_number}`;

    let added = 0;
    let errors = 0;
    segIds.forEach((segId) => {
      const seg = wmeSDK.DataModel.Segments.getById(toPageData({ segmentId: segId }));
      if (!seg || seg.isDrivable === false || PEDESTRIAN_ROAD_TYPES.has(Number(seg.roadType))) return;
      const dirs = decideClosureDirectionsForSegment(seg, selectedItem, poly, overrideMode);
      dirs.forEach((isForward) => {
        windows.forEach((w) => {
          try {
            wmeSDK.DataModel.RoadClosures.addClosure(
              toPageData({
                segmentId: segId,
                isForward,
                startDate: w.startDate,
                endDate: w.endDate,
                description: desc,
                fromNodeClosed,
                isPermanent,
                trafficEventId: null,
              })
            );
            added += 1;
          } catch (err) {
            errors += 1;
            console.error("[Brescia Albo] addClosure failed", segId, err);
          }
        });
      });
    });

    if (ui.feedback) {
      ui.feedback.textContent = `Create ${added} chiusure nel DataModel locale` + (errors ? ` (${errors} errori in console)` : "") + ". Verifica frecce/date e premi Salva in WME.";
    }
  }

  function renderList() {
    if (!ui.list) return;
    ui.list.innerHTML = "";
    selectedCardEl = null;
    const filtered = (draftData.items || []).filter((it) => {
      if (activeFilter === "review") return it.status === "review" || it.status === "suppressed";
      if (activeFilter === "closed") return it.type === "ROAD_CLOSED";
      if (activeFilter === "hazard") return it.type && it.type !== "ROAD_CLOSED";
      return true;
    });

    if (ui.meta) {
      ui.meta.textContent = `Aggiornato: ${draftData.updated_at || "N/D"} · ${filtered.length}/${(draftData.items || []).length} voci`;
    }

    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.style.cssText = "padding:10px;color:#64748b;font-size:12px;";
      empty.textContent = "Nessuna ordinanza per questo filtro.";
      ui.list.appendChild(empty);
      return;
    }

    filtered.forEach((item) => {
      const card = document.createElement("div");
      const isSelected = Boolean(selectedItem && selectedItem.id === item.id);
      card.style.cssText = isSelected
        ? "border:2px solid #0284c7;border-radius:6px;padding:7px;margin-bottom:6px;background:#f0f9ff;font-size:11.5px;"
        : "border:1px solid #cbd5e1;border-radius:6px;padding:7px;margin-bottom:6px;background:#fff;font-size:11.5px;";
      if (isSelected) selectedCardEl = card;

      const top = document.createElement("div");
      top.style.cssText = "display:flex;justify-content:space-between;gap:6px;align-items:center;";
      const streetEl = document.createElement("strong");
      streetEl.textContent = item.street;
      const badge = document.createElement("span");
      const badgeColors = {
        active: "#15803d",
        scheduled: "#0369a1",
        review: "#b45309",
        suppressed: "#b91c1c",
      };
      badge.style.cssText = `background:${badgeColors[item.status] || "#475569"};color:#fff;border-radius:99px;padding:1px 6px;font-size:10px;font-weight:700;`;
      badge.textContent = item.status.toUpperCase();
      top.appendChild(streetEl);
      top.appendChild(badge);
      card.appendChild(top);

      const desc = document.createElement("div");
      desc.style.cssText = "color:#334155;margin-top:2px;";
      desc.textContent = `${item.description || ""} (Ord. ${item.act_number})`;
      card.appendChild(desc);

      if (item.reason) {
        const reason = document.createElement("div");
        reason.style.cssText = "color:#92400e;margin-top:2px;font-size:10.5px;";
        reason.textContent = item.reason;
        card.appendChild(reason);
      }

      const actions = document.createElement("div");
      actions.style.cssText = "display:flex;gap:6px;margin-top:5px;align-items:center;flex-wrap:wrap;";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "Centra e trova segmenti WME";
      btn.style.cssText = "font-size:11px;padding:2px 6px;cursor:pointer;";
      btn.addEventListener("click", () => focusAndMatchItem(item, card));
      actions.appendChild(btn);

      if (item.pdf_url) {
        const pdf = document.createElement("a");
        pdf.href = item.pdf_url;
        pdf.target = "_blank";
        pdf.rel = "noopener";
        pdf.textContent = "PDF";
        pdf.style.fontSize = "11px";
        actions.appendChild(pdf);
      }
      if (item.source_url) {
        const albo = document.createElement("a");
        albo.href = item.source_url;
        albo.target = "_blank";
        albo.rel = "noopener";
        albo.textContent = "Albo";
        albo.style.fontSize = "11px";
        actions.appendChild(albo);
      }
      card.appendChild(actions);
      ui.list.appendChild(card);
    });
  }

  function fetchDraft() {
    if (ui.meta) ui.meta.textContent = "Caricamento bozze Brescia...";
    const url = `${DRAFT_URL}?t=${Date.now()}`;
    const handleJson = (text) => {
      try {
        draftData = JSON.parse(text);
        renderList();
      } catch (err) {
        console.error("[Brescia Albo] Invalid JSON", err);
        if (ui.meta) ui.meta.textContent = "Errore parsing JSON bozze.";
      }
    };

    if (typeof GM_xmlhttpRequest === "function") {
      GM_xmlhttpRequest({
        method: "GET",
        url,
        onload(resp) {
          if (resp.status >= 200 && resp.status < 300) {
            handleJson(resp.responseText);
            return;
          }
          if (ui.meta) ui.meta.textContent = `Errore HTTP ${resp.status} caricando draft JSON.`;
        },
        onerror() {
          fetch(url)
            .then((r) => (r.ok ? r.text() : Promise.reject(new Error(`HTTP ${r.status}`))))
            .then(handleJson)
            .catch(() => {
              if (ui.meta) ui.meta.textContent = "Errore di rete caricando draft JSON.";
            });
        },
      });
      return;
    }

    fetch(url)
      .then((r) => (r.ok ? r.text() : Promise.reject(new Error(`HTTP ${r.status}`))))
      .then(handleJson)
      .catch(() => {
        if (ui.meta) ui.meta.textContent = "Errore di rete caricando draft JSON.";
      });
  }

  async function init(sdk) {
    wmeSDK = sdk;
    if (wmeSDK.State && typeof wmeSDK.State.isReady === "function" && !wmeSDK.State.isReady()) {
      await wmeSDK.Events.once(toPageData({ eventName: "wme-ready" }));
    }

    const { tabLabel, tabPane } = await wmeSDK.Sidebar.registerScriptTab();
    tabLabel.textContent = "Brescia Albo";
    tabLabel.title = "Ordinanze Albo Pretorio Brescia (WME SDK)";

    tabPane.innerHTML = "";
    const wrap = document.createElement("div");
    wrap.style.cssText = "padding:8px;font-family:system-ui,sans-serif;color:#0f172a;";

    const header = document.createElement("div");
    header.style.cssText = "display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;";
    const h = document.createElement("strong");
    h.textContent = "Brescia Albo Closures";
    const refreshBtn = document.createElement("button");
    refreshBtn.type = "button";
    refreshBtn.textContent = "Aggiorna";
    refreshBtn.style.cssText = "font-size:11px;padding:2px 8px;cursor:pointer;";
    refreshBtn.addEventListener("click", fetchDraft);
    header.appendChild(h);
    header.appendChild(refreshBtn);
    wrap.appendChild(header);

    ui.meta = document.createElement("div");
    ui.meta.style.cssText = "font-size:11px;color:#475569;margin-bottom:6px;";
    wrap.appendChild(ui.meta);

    const filterRow = document.createElement("select");
    filterRow.style.cssText = "width:100%;margin-bottom:8px;padding:4px;font-size:12px;";
    [
      ["all", "Tutte le voci"],
      ["review", "Solo Revisione / Soppresse"],
      ["closed", "Solo Chiusure (ROAD_CLOSED)"],
      ["hazard", "Solo Cantieri (HAZARD)"],
    ].forEach(([val, lbl]) => {
      const opt = document.createElement("option");
      opt.value = val;
      opt.textContent = lbl;
      filterRow.appendChild(opt);
    });
    filterRow.addEventListener("change", () => {
      activeFilter = filterRow.value;
      renderList();
    });
    wrap.appendChild(filterRow);

    ui.matchBox = document.createElement("div");
    ui.matchBox.style.cssText = "border:1px solid #93c5fd;background:#eff6ff;border-radius:6px;padding:7px;margin-bottom:8px;font-size:11.5px;";
    wrap.appendChild(ui.matchBox);

    const ctrlBox = document.createElement("div");
    ctrlBox.style.cssText = "margin-bottom:8px;padding:7px;border:1px solid #e2e8f0;border-radius:6px;background:#f8fafc;font-size:11.5px;";
    const dirLabel = document.createElement("label");
    dirLabel.textContent = "Direzione: ";
    ui.dirSelect = document.createElement("select");
    ui.dirSelect.style.cssText = "margin-left:4px;font-size:11px;";
    [
      ["AUTO", "Auto (da ordinanza/WME)"],
      ["A_TO_B", "Solo A → B"],
      ["B_TO_A", "Solo B → A"],
      ["BOTH", "Entrambi i sensi"],
    ].forEach(([v, l]) => {
      const o = document.createElement("option");
      o.value = v;
      o.textContent = l;
      ui.dirSelect.appendChild(o);
    });
    ui.dirSelect.addEventListener("change", () => {
      if (selectedItem) runMatchOnLoadedMap();
    });
    dirLabel.appendChild(ui.dirSelect);
    ctrlBox.appendChild(dirLabel);

    const chkRow = document.createElement("div");
    chkRow.style.cssText = "display:flex;gap:10px;margin-top:5px;flex-wrap:wrap;";
    const lblStart = document.createElement("label");
    ui.closeStartNode = document.createElement("input");
    ui.closeStartNode.type = "checkbox";
    lblStart.appendChild(ui.closeStartNode);
    lblStart.appendChild(document.createTextNode(" Chiudi nodo iniziale"));
    const lblPerm = document.createElement("label");
    ui.permanentCheck = document.createElement("input");
    ui.permanentCheck.type = "checkbox";
    ui.permanentCheck.checked = false;
    lblPerm.appendChild(ui.permanentCheck);
    lblPerm.appendChild(document.createTextNode(" Permanente"));
    chkRow.appendChild(lblStart);
    chkRow.appendChild(lblPerm);
    ctrlBox.appendChild(chkRow);

    ui.applyBtn = document.createElement("button");
    ui.applyBtn.type = "button";
    ui.applyBtn.textContent = "Applica chiusura in WME";
    ui.applyBtn.style.cssText = "width:100%;margin-top:6px;padding:5px;background:#0284c7;color:#fff;border:none;border-radius:5px;font-weight:700;cursor:pointer;font-size:12px;";
    ui.applyBtn.addEventListener("click", applyClosuresToSelection);
    ctrlBox.appendChild(ui.applyBtn);

    ui.feedback = document.createElement("div");
    ui.feedback.style.cssText = "margin-top:5px;font-size:11px;color:#0f766e;";
    ctrlBox.appendChild(ui.feedback);
    wrap.appendChild(ctrlBox);

    ui.list = document.createElement("div");
    wrap.appendChild(ui.list);
    tabPane.appendChild(wrap);

    wmeSDK.Events.on(
      toPageEventArgs("wme-map-data-loaded", () => {
        if (pendingMatchAfterLoad && selectedItem) {
          pendingMatchAfterLoad = false;
          matchStatusNotice = "";
          runMatchOnLoadedMap();
        }
      })
    );

    renderMatchStatus();
    fetchDraft();
    console.info("[Brescia Albo] Tab WME SDK registrata con successo.");
  }

  function bootstrap(attempt = 0) {
    const sdkReadyPromise = PAGE_WINDOW.SDK_INITIALIZED || window.SDK_INITIALIZED;
    const getSdkFn = PAGE_WINDOW.getWmeSdk || window.getWmeSdk;

    if (sdkReadyPromise && typeof sdkReadyPromise.then === "function") {
      sdkReadyPromise
        .then(() => {
          const factory = PAGE_WINDOW.getWmeSdk || window.getWmeSdk;
          if (typeof factory !== "function") {
            console.error("[Brescia Albo] getWmeSdk non trovato dopo SDK_INITIALIZED.");
            return;
          }
          const sdk = factory(
            toPageData({
              scriptId: "brescia-albo-closures",
              scriptName: "Brescia Albo Closures",
            })
          );
          return init(sdk);
        })
        .catch((err) => {
          console.error("[Brescia Albo] Errore inizializzazione WME SDK:", err);
        });
      return;
    }

    if (typeof getSdkFn === "function") {
      try {
        const sdk = getSdkFn(
          toPageData({
            scriptId: "brescia-albo-closures",
            scriptName: "Brescia Albo Closures",
          })
        );
        init(sdk).catch((err) => {
          console.error("[Brescia Albo] Errore inizializzazione WME SDK:", err);
        });
      } catch (err) {
        console.error("[Brescia Albo] Errore chiamata getWmeSdk:", err);
      }
      return;
    }

    if (attempt < 150) {
      setTimeout(() => bootstrap(attempt + 1), 200);
    } else {
      console.error(
        "[Brescia Albo] Timeout attesa WME SDK (SDK_INITIALIZED / getWmeSdk non trovati)."
      );
    }
  }

  bootstrap();
})();
