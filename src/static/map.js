"use strict";

// Карта кладбища: все участки из базы пользователя рисуются на canvas-тайлах.
// Адрес: /map?cemetery=<id>[&gid=<global_id>]#map=<z>/<lat>/<lon>[&layer=sat]

const COORD_SCALE = 1e7;
const INDEX_CELL_ZOOM = 20; // размер ячейки сеточного индекса — тайл 20-го зума
const PLOTS_MIN_ZOOM = 13; // мельче участки не рисуются
const NUMBER_LABEL_ZOOM = 21; // с этого зума подписываются номера мест (на 20-м они слипаются)
const SECTION_LABEL_ZOOM = 16; // с этого зума подписываются участки (кварталы)

const KIND_REGULAR = 0;
const KIND_NO_TOMBSTONE = 1;
const KIND_COLUMBARIUM = 2;

const STYLES = {
  [KIND_REGULAR]: { stroke: "#7c3aed", fill: "rgba(124, 58, 237, 0.16)", dash: null, label: "Есть надписи в реестре" },
  [KIND_NO_TOMBSTONE]: { stroke: "#06b6d4", fill: "rgba(6, 182, 212, 0.16)", dash: [4, 3], label: "Нет надписей в реестре" },
  [KIND_COLUMBARIUM]: { stroke: "#e8790c", fill: "rgba(232, 121, 12, 0.22)", dash: null, label: "Колумбарий" },
};
// Выбранный участок: красная рамка и жёлтая заливка (видна и на мелких зумах)
const SELECTED_STYLE = { color: "#d9534f", weight: 3, fill: true, fillColor: "#facc15", fillOpacity: 0.75, interactive: false };
const HOVER_STYLE = { color: "#4c1d95", weight: 3, fill: false, interactive: false };

const params = new URLSearchParams(window.location.search);
const cemeteryId = parseInt(params.get("cemetery") || "", 10) || null;
let selectedGid = parseInt(params.get("gid") || "", 10) || null;

// ---------------------------------------------------------------------------
// Связь с сервером: вкладка карты, как и главная, не даёт серверу остановиться.

const CLIENT_ID = `map-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;

function showServerStopped() {
  if (document.querySelector(".server-stopped")) return;
  const el = document.createElement("div");
  el.className = "server-stopped";
  el.textContent = "Локальный сервер остановлен. Запустите программу снова, чтобы продолжить работу с картой.";
  document.body.appendChild(el);
}

async function sendHeartbeat() {
  try {
    await fetch(`/api/heartbeat?client_id=${encodeURIComponent(CLIENT_ID)}`, { method: "POST" });
  } catch (err) {
    showServerStopped();
  }
}
setInterval(sendHeartbeat, 60000);
sendHeartbeat();
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") sendHeartbeat();
});
window.addEventListener("pagehide", () => {
  if (navigator.sendBeacon) {
    navigator.sendBeacon(`/api/client/close?client_id=${encodeURIComponent(CLIENT_ID)}`);
  }
});

// ---------------------------------------------------------------------------
// Вспомогательные функции

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function setStatus(text) {
  document.getElementById("mapStatus").textContent = text;
}

function showNotice(text) {
  const el = document.getElementById("mapNotice");
  el.textContent = text;
  el.hidden = !text;
}

function formatCount(n) {
  return n.toLocaleString("ru-RU");
}

// Нормированная проекция Меркатора: (0..1, 0..1), как у тайлов, без масштаба зума.
function lonToMx(lon) {
  return (lon + 180) / 360;
}
function latToMy(lat) {
  const s = Math.sin((lat * Math.PI) / 180);
  return 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI);
}
function mxToLon(mx) {
  return mx * 360 - 180;
}
function myToLat(my) {
  return (Math.atan(Math.sinh(Math.PI * (1 - 2 * my))) * 180) / Math.PI;
}

// ---------------------------------------------------------------------------
// Раскодирование контуров (формат src/geometry.py: zigzag-varint, дельты от предыдущей вершины)

function decodePlots(data) {
  const bin = atob(data.rings);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);

  const n = data.gid.length;
  // Каждая вершина — минимум 2 байта, поэтому вершин не больше bytes.length / 2.
  const maxVertices = Math.floor(bytes.length / 2);
  const xs = new Float64Array(maxVertices);
  const ys = new Float64Array(maxVertices);
  const start = new Uint32Array(n + 1);
  const minX = new Float64Array(n), minY = new Float64Array(n);
  const maxX = new Float64Array(n), maxY = new Float64Array(n);
  const cx = new Float64Array(n), cy = new Float64Array(n);

  let pos = 0;
  let v = 0;
  const readVarint = () => {
    let result = 0;
    let mul = 1;
    let byte;
    do {
      byte = bytes[pos++];
      result += (byte & 0x7f) * mul;
      mul *= 128;
    } while (byte >= 0x80);
    // zigzag: чётные — неотрицательные, нечётные — отрицательные
    return result % 2 === 0 ? result / 2 : -(result + 1) / 2;
  };

  for (let i = 0; i < n; i++) {
    const end = pos + data.ring_len[i];
    start[i] = v;
    let x = 0, y = 0;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, sx = 0, sy = 0;
    while (pos < end) {
      x += readVarint();
      y += readVarint();
      const mx = lonToMx(x / COORD_SCALE);
      const my = latToMy(y / COORD_SCALE);
      xs[v] = mx;
      ys[v] = my;
      v++;
      if (mx < x0) x0 = mx;
      if (mx > x1) x1 = mx;
      if (my < y0) y0 = my;
      if (my > y1) y1 = my;
      sx += mx;
      sy += my;
    }
    const count = v - start[i];
    minX[i] = x0; minY[i] = y0; maxX[i] = x1; maxY[i] = y1;
    cx[i] = sx / count;
    cy[i] = sy / count;
  }
  start[n] = v;

  return {
    n, xs, ys, start, minX, minY, maxX, maxY, cx, cy,
    gid: data.gid,
    kind: data.kind,
    section: data.section,
    sections: data.sections,
    number: data.number,
  };
}

// ---------------------------------------------------------------------------
// Сеточный индекс: ячейка — тайл INDEX_CELL_ZOOM; участок попадает во все ячейки своего bbox.

function buildIndex(plots) {
  const cells = 2 ** INDEX_CELL_ZOOM;
  const buckets = new Map();
  for (let i = 0; i < plots.n; i++) {
    const cx0 = Math.floor(plots.minX[i] * cells), cx1 = Math.floor(plots.maxX[i] * cells);
    const cy0 = Math.floor(plots.minY[i] * cells), cy1 = Math.floor(plots.maxY[i] * cells);
    for (let cxi = cx0; cxi <= cx1; cxi++) {
      for (let cyi = cy0; cyi <= cy1; cyi++) {
        const key = cxi * cells + cyi;
        let b = buckets.get(key);
        if (!b) {
          b = [];
          buckets.set(key, b);
        }
        b.push(i);
      }
    }
  }
  const stamp = new Uint32Array(plots.n);
  let query = 0;

  // Участки, bbox которых пересекает прямоугольник (в нормированных координатах).
  return function search(x0, y0, x1, y1) {
    query++;
    const out = [];
    const cx0 = Math.floor(x0 * cells), cx1 = Math.floor(x1 * cells);
    const cy0 = Math.floor(y0 * cells), cy1 = Math.floor(y1 * cells);
    for (let cxi = cx0; cxi <= cx1; cxi++) {
      for (let cyi = cy0; cyi <= cy1; cyi++) {
        const b = buckets.get(cxi * cells + cyi);
        if (!b) continue;
        for (const i of b) {
          if (stamp[i] === query) continue;
          stamp[i] = query;
          if (plots.maxX[i] < x0 || plots.minX[i] > x1 || plots.maxY[i] < y0 || plots.minY[i] > y1) continue;
          out.push(i);
        }
      }
    }
    return out;
  };
}

function pointInPlot(plots, i, x, y) {
  let inside = false;
  const s = plots.start[i], e = plots.start[i + 1];
  for (let a = s, b = e - 1; a < e; b = a++) {
    const xa = plots.xs[a], ya = plots.ys[a], xb = plots.xs[b], yb = plots.ys[b];
    if ((ya > y) !== (yb > y) && x < ((xb - xa) * (y - ya)) / (yb - ya) + xa) inside = !inside;
  }
  return inside;
}

function plotLatLngs(plots, i) {
  const out = [];
  for (let v = plots.start[i]; v < plots.start[i + 1]; v++) {
    out.push([myToLat(plots.ys[v]), mxToLon(plots.xs[v])]);
  }
  return out;
}

function plotBounds(plots, i) {
  return L.latLngBounds(
    [myToLat(plots.maxY[i]), mxToLon(plots.minX[i])],
    [myToLat(plots.minY[i]), mxToLon(plots.maxX[i])],
  );
}

// ---------------------------------------------------------------------------
// Слой участков: каждый тайл — canvas, на нём рисуются участки, пересекающие тайл.
// Тайлы рисуются асинхронно, порциями между кадрами: на мелких зумах в тайл попадают
// десятки тысяч участков, и синхронная отрисовка замораживала страницу на десятки секунд.

const SMALL_PLOT_PX = 3; // участок мельче (по большей стороне, CSS px) — закрашенный прямоугольник без контура
const DASH_MIN_PX = 12; // у участков мельче пунктир не различим — рисуется сплошная линия
const SMALL_PLOT_ALPHA = 0.85; // непрозрачность мелких участков: близко к виду плотно стоящих контуров
const RENDER_SLICE_MS = 12; // сколько рисовать тайлы подряд, прежде чем отдать управление браузеру

function packedColor(hex, alpha) {
  const r = parseInt(hex.slice(1, 3), 16), g = parseInt(hex.slice(3, 5), 16), b = parseInt(hex.slice(5, 7), 16);
  const a = Math.round(alpha * 255);
  // ImageData — RGBA по байтам; Uint32Array на little-endian читает их в обратном порядке
  return ((a << 24) | (b << 16) | (g << 8) | r) >>> 0;
}

const SMALL_COLORS = {
  [KIND_REGULAR]: packedColor(STYLES[KIND_REGULAR].stroke, SMALL_PLOT_ALPHA),
  [KIND_NO_TOMBSTONE]: packedColor(STYLES[KIND_NO_TOMBSTONE].stroke, SMALL_PLOT_ALPHA),
  [KIND_COLUMBARIUM]: packedColor(STYLES[KIND_COLUMBARIUM].stroke, SMALL_PLOT_ALPHA),
};
const KIND_ORDER = [KIND_NO_TOMBSTONE, KIND_REGULAR, KIND_COLUMBARIUM]; // позже — поверх

const PlotLayer = L.GridLayer.extend({
  initialize(plots, search, options) {
    L.GridLayer.prototype.initialize.call(this, options);
    this._plots = plots;
    this._search = search;
    this._queue = [];
    this._channel = new MessageChannel();
    this._channel.port1.onmessage = () => this._renderQueued();
    this._scheduled = false;
  },

  // Два параметра: Leaflet считает тайл асинхронным и ждёт вызова done.
  createTile(coords, done) {
    const tile = L.DomUtil.create("canvas", "leaflet-tile");
    const size = this.getTileSize();
    const ratio = window.devicePixelRatio || 1;
    tile.width = size.x * ratio;
    tile.height = size.y * ratio;
    if (coords.z < PLOTS_MIN_ZOOM) {
      setTimeout(() => done(null, tile), 0);
      return tile;
    }
    this._queue.push({ tile, coords, done, ratio });
    if (!this._scheduled) {
      this._scheduled = true;
      this._channel.port2.postMessage(null);
    }
    return tile;
  },

  _renderQueued() {
    this._scheduled = false;
    const t0 = performance.now();
    while (this._queue.length) {
      const job = this._queue.shift();
      // Тайл уже убран с карты (карту сдвинули или сменили зум) — рисовать незачем.
      if (job.tile.isConnected) this._drawTile(job.tile, job.coords, job.ratio);
      job.done(null, job.tile);
      if (performance.now() - t0 > RENDER_SLICE_MS) break;
    }
    if (this._benchHook) this._benchHook(performance.now() - t0);
    if (this._queue.length) {
      this._scheduled = true;
      // setTimeout, а не postMessage: даёт браузеру отрисовать кадр между порциями
      setTimeout(() => this._renderQueued(), 0);
    }
  },

  _drawTile(tile, coords, ratio) {
    const size = this.getTileSize();
    const scale = size.x * 2 ** coords.z;
    const ox = coords.x * size.x;
    const oy = coords.y * size.y;
    const ids = this._search(ox / scale, oy / scale, (ox + size.x) / scale, (oy + size.y) / scale);
    if (!ids.length) return;

    const ctx = tile.getContext("2d");
    const plots = this._plots;
    const smallMax = SMALL_PLOT_PX / scale;
    const dashMin = DASH_MIN_PX / scale;
    const small = { [KIND_REGULAR]: [], [KIND_NO_TOMBSTONE]: [], [KIND_COLUMBARIUM]: [] };
    const solid = { [KIND_REGULAR]: [], [KIND_NO_TOMBSTONE]: [], [KIND_COLUMBARIUM]: [] };
    const dashed = { [KIND_REGULAR]: [], [KIND_NO_TOMBSTONE]: [], [KIND_COLUMBARIUM]: [] };
    let smallCount = 0;
    for (const i of ids) {
      const k = plots.kind[i];
      const extent = Math.max(plots.maxX[i] - plots.minX[i], plots.maxY[i] - plots.minY[i]);
      if (extent < smallMax) {
        small[k].push(i);
        smallCount++;
      } else if (STYLES[k].dash && extent >= dashMin) {
        dashed[k].push(i);
      } else {
        solid[k].push(i);
      }
    }

    // Мелкие участки — прямоугольник своего bbox прямо в пикселях тайла (не меньше пикселя).
    if (smallCount) {
      const w = tile.width, h = tile.height;
      const image = ctx.createImageData(w, h);
      const pixels = new Uint32Array(image.data.buffer);
      const k = scale * ratio;
      const kx = ox * ratio, ky = oy * ratio;
      for (const kind of KIND_ORDER) {
        const color = SMALL_COLORS[kind];
        for (const i of small[kind]) {
          // Округление, а не floor: зазор между соседями шире полупикселя остаётся виден.
          const ax = Math.round(plots.minX[i] * k - kx), bx = Math.round(plots.maxX[i] * k - kx);
          const ay = Math.round(plots.minY[i] * k - ky), by = Math.round(plots.maxY[i] * k - ky);
          const x0 = Math.max(0, ax), x1 = Math.min(w - 1, bx > ax ? bx - 1 : ax);
          const y0 = Math.max(0, ay), y1 = Math.min(h - 1, by > ay ? by - 1 : ay);
          for (let y = y0; y <= y1; y++) {
            pixels.fill(color, y * w + x0, y * w + x1 + 1);
          }
        }
      }
      ctx.putImageData(image, 0, 0);
    }

    ctx.scale(ratio, ratio);
    const lineWidth = coords.z <= 16 ? 0.5 : 1;
    ctx.lineWidth = lineWidth;
    for (const kind of KIND_ORDER) {
      const st = STYLES[kind];
      for (const [list, dash] of [[solid[kind], null], [dashed[kind], st.dash]]) {
        if (!list.length) continue;
        ctx.beginPath();
        for (const i of list) {
          const s = plots.start[i], e = plots.start[i + 1];
          ctx.moveTo(plots.xs[s] * scale - ox, plots.ys[s] * scale - oy);
          for (let v = s + 1; v < e; v++) {
            ctx.lineTo(plots.xs[v] * scale - ox, plots.ys[v] * scale - oy);
          }
          ctx.closePath();
        }
        ctx.fillStyle = st.fill;
        ctx.fill();
        ctx.strokeStyle = st.stroke;
        ctx.setLineDash(dash || []);
        ctx.stroke();
      }
    }

    if (coords.z >= NUMBER_LABEL_ZOOM) {
      ctx.setLineDash([]);
      ctx.font = `${coords.z >= 22 ? 12 : 10}px -apple-system, "Segoe UI", Roboto, sans-serif`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.lineWidth = 3;
      ctx.strokeStyle = "rgba(255, 255, 255, 0.9)";
      ctx.fillStyle = "#0f172a";
      for (const i of ids) {
        const label = plots.number[i];
        if (!label) continue;
        const x = plots.cx[i] * scale - ox;
        const y = plots.cy[i] * scale - oy;
        // Подпись рисует тот тайл, в котором центр участка.
        if (x < 0 || y < 0 || x >= size.x || y >= size.y) continue;
        ctx.strokeText(label, x, y);
        ctx.fillText(label, x, y);
      }
    }
  },
});

// ---------------------------------------------------------------------------
// Карта, подложки, элементы управления

const map = L.map("map", { zoomControl: true, minZoom: 10, maxZoom: 22, zoomSnap: 1 });

const baseLayers = {
  osm: L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxNativeZoom: 19,
    maxZoom: 22,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a> contributors',
  }),
  sat: L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {
    maxNativeZoom: 19,
    maxZoom: 22,
    attribution: "Снимки &copy; Esri, Maxar, Earthstar Geographics и сообщество пользователей ГИС",
  }),
};
let baseLayerKey = "osm";

L.control.layers(
  { "Схема (OpenStreetMap)": baseLayers.osm, "Спутник (Esri)": baseLayers.sat },
  null,
  { collapsed: true },
).addTo(map);
L.control.scale({ imperial: false }).addTo(map);

const legend = L.control({ position: "bottomleft" });
legend.onAdd = () => {
  const div = L.DomUtil.create("div", "map-legend");
  const items = [KIND_REGULAR, KIND_NO_TOMBSTONE, KIND_COLUMBARIUM].map((k) => {
    const st = STYLES[k];
    const border = st.dash ? "dashed" : "solid";
    return `<div class="map-legend-item"><span class="map-legend-swatch" style="background:${st.fill};border-color:${st.stroke};border-style:${border}"></span>${st.label}</div>`;
  });
  items.push(`<div class="map-legend-item"><span class="map-legend-swatch" style="background:${SELECTED_STYLE.fillColor};border-color:${SELECTED_STYLE.color};border-width:2.5px"></span>Выбранный участок</div>`);
  div.innerHTML = items.join("");
  return div;
};
legend.addTo(map);

// ---------------------------------------------------------------------------
// Состояние в адресе: #map=<z>/<lat>/<lon>&layer=sat

function readHashView() {
  const hash = new URLSearchParams(window.location.hash.slice(1));
  const layer = hash.get("layer") === "sat" ? "sat" : "osm";
  const m = (hash.get("map") || "").split("/").map(Number);
  const view = m.length === 3 && m.every(Number.isFinite) ? { zoom: m[0], center: [m[1], m[2]] } : null;
  return { view, layer };
}

function writeUrl() {
  const q = new URLSearchParams();
  if (cemeteryId) q.set("cemetery", String(cemeteryId));
  if (selectedGid) q.set("gid", String(selectedGid));
  const c = map.getCenter();
  let hash = `map=${map.getZoom()}/${c.lat.toFixed(6)}/${c.lng.toFixed(6)}`;
  if (baseLayerKey === "sat") hash += "&layer=sat";
  const url = `${window.location.pathname}?${q.toString()}#${hash}`;
  window.history.replaceState(null, "", url);
}

const initialHash = readHashView();
baseLayerKey = initialHash.layer;
baseLayers[baseLayerKey].addTo(map);
map.on("baselayerchange", (e) => {
  baseLayerKey = e.layer === baseLayers.sat ? "sat" : "osm";
  writeUrl();
});

// ---------------------------------------------------------------------------
// Копирование в буфер — как в результатах поиска на главной странице (app.js).

const COPY_ICON_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>`;
const CHECK_ICON_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>`;

async function copyTextToClipboard(text, btn) {
  if (!text) return;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    if (btn) {
      if (btn._copyTimer) clearTimeout(btn._copyTimer);
      if (!btn.dataset.origHtml) btn.dataset.origHtml = btn.innerHTML;
      btn.classList.add("copied");
      btn.innerHTML = btn.classList.contains("copy-block-btn")
        ? `${CHECK_ICON_SVG}<span>Скопировано</span>`
        : CHECK_ICON_SVG;
      btn._copyTimer = setTimeout(() => {
        btn.classList.remove("copied");
        if (btn.dataset.origHtml) btn.innerHTML = btn.dataset.origHtml;
      }, 1300);
    }
  } catch (err) {
    console.error("Не удалось скопировать в буфер:", err);
  }
}

// Попап Leaflet гасит всплытие щелчков, поэтому слушаем на фазе перехвата.
document.addEventListener("click", (e) => {
  const btn = e.target.closest && e.target.closest(".plot-popup [data-copy-text]");
  if (!btn) return;
  e.preventDefault();
  copyTextToClipboard(btn.getAttribute("data-copy-text"), btn);
}, true);

// ---------------------------------------------------------------------------
// Карточка участка (из локальной базы через /api/search)

async function fetchPlot(gid) {
  const res = await fetch(`/api/search?global_id=${encodeURIComponent(gid)}&limit=1`);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Ошибка запроса");
  return data.results && data.results.length ? data.results[0] : null;
}

// Пустой участок: речь о данных реестра, а не о том, что на месте ничего нет.
function noPersonsText(plot) {
  return plot.has_tombstone
    ? "Надписи с этого участка в реестр не внесены"
    : "В базе данных нет сведений о надгробии и надписях этого участка";
}

// Карточка в стиле результатов поиска на главной странице.
function renderPlotPopup(plot) {
  if (!plot) return '<div class="plot-popup"><div class="plot-popup-note">Участок не найден в базе.</div></div>';
  const sectionSearch = new URLSearchParams({
    cemetery_id: String(plot.cemetery_id),
    place_number: plot.plot_section || "",
  });
  const sectionHtml = plot.plot_section
    ? `<div>Участок / колумбарий: <a class="plot-popup-inline-link" href="/?${escapeHtml(sectionSearch.toString())}" target="_blank" rel="noopener" ` +
      `title="Показать в поиске все захоронения на участке ${escapeHtml(plot.plot_section)} кладбища «${escapeHtml(plot.cemetery_name)}»">${escapeHtml(plot.plot_section)}</a></div>`
    : "";
  const gidHtml = `<div>global_id: <a class="plot-popup-inline-link" href="/?global_id=${plot.global_id}" target="_blank" rel="noopener" ` +
    `title="Открыть участок в поиске"><code>${plot.global_id}</code></a></div>`;
  const meta = `<div>Тип: ${escapeHtml(plot.grave_type_label)}</div>` + sectionHtml +
    (plot.area !== null ? `<div>Площадь: ${escapeHtml(plot.area)} м²</div>` : "") + gidHtml;
  // Текст для копирования — тот же, что у карточки на главной странице.
  const plotCopyText = [
    plot.cemetery_name,
    `Тип: ${plot.grave_type_label}`,
    plot.plot_section ? `Участок / колумбарий: ${plot.plot_section}` : null,
    plot.place_number ? `Шифр: ${plot.place_number}` : null,
    plot.area !== null ? `Площадь: ${plot.area} м²` : null,
    (plot.lat !== null && plot.lon !== null) ? `Координаты: ${plot.lat.toFixed(6)}, ${plot.lon.toFixed(6)}` : null,
    `global_id: ${plot.global_id}`,
  ].filter(Boolean).join("\n");
  const personCopyLines = [];
  const persons = (plot.persons || []).map((p) => {
    const fio = p.fio_display || (p.dates_display ? "" : (p.raw_line || "").trim());
    const dates = p.dates_display || "";
    const fioText = fio || "ФИО не указано";
    const copyLine = dates ? `${fioText} ${dates}` : fioText;
    personCopyLines.push(copyLine);
    // Пробел между ФИО и датами — обычный текст: при копировании выделения они не склеиваются.
    const fioCls = "plot-popup-fio" + (fio ? "" : " empty-fio") + (dates ? "" : " full-width");
    return `<li class="plot-popup-person"><span class="${fioCls}">${escapeHtml(fioText)}</span>` +
      // Возраст показывается при наведении через CSS (::before из data-age) и не копируется.
      (dates ? ` <span class="plot-popup-dates"${p.age_display ? ` data-age="${escapeHtml(p.age_display)}"` : ""}>${escapeHtml(dates)}</span>` : "") +
      `<button type="button" class="copy-icon-btn copy-person-btn" data-copy-text="${escapeHtml(copyLine)}" title="Скопировать ФИО и даты" aria-label="Скопировать ФИО и даты">${COPY_ICON_SVG}</button></li>`;
  }).join("");
  const personsHtml = persons
    ? `<div class="plot-popup-persons-block"><ul class="plot-popup-persons">${persons}</ul>` +
      `<div class="plot-popup-persons-footer"><button type="button" class="copy-block-btn" data-copy-text="${escapeHtml(personCopyLines.join("\n"))}" title="Скопировать все имена и даты на участке">${COPY_ICON_SVG}<span>Копировать весь список</span></button></div></div>`
    : `<div class="plot-popup-note">${escapeHtml(noPersonsText(plot))}</div>`;
  const links = [`<a class="ext-link plot-popup-link-wide" href="/?global_id=${plot.global_id}" target="_blank" rel="noopener">Открыть в поиске</a>`];
  const externalMaps = [
    [plot.ya_url, "Яндекс.Карты", ""],
    [plot.google_url, "Google Карты", ""],
    [plot.osm_url, "OpenStreetMap", ""],
    [plot.nakarte_url, "nakarte.me", "nakarte.me (слой Bing Satellite)"],
  ];
  for (const [url, label, title] of externalMaps) {
    if (!url) continue;
    const titleAttr = title ? ` title="${escapeHtml(title)}"` : "";
    links.push(`<a class="ext-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer"${titleAttr}>${label}</a>`);
  }
  return `
    <div class="plot-popup">
      <div class="plot-popup-info">
        <div class="plot-popup-header">
          <span class="plot-popup-title">${escapeHtml(plot.place_number || plot.cemetery_name)}</span>
          <button type="button" class="copy-icon-btn copy-plot-btn" data-copy-text="${escapeHtml(plotCopyText)}" title="Скопировать сведения о захоронении" aria-label="Скопировать сведения о захоронении">${COPY_ICON_SVG}</button>
        </div>
        <div class="plot-popup-meta">${meta}</div>
      </div>
      ${personsHtml}
      <div class="plot-popup-links">${links.join("")}</div>
    </div>`;
}

// Ширина области содержимого попапа. Замер 2026-12-09 в браузере на 71 366 надписях с датами
// с 12 кладбищ (настоящие элементы .plot-popup-fio): ФИО у 95% надписей не шире 237 px (у 99% —
// 262 px). Колонка ФИО — 100% − 200 px (даты 165 px + кнопка копирования); отступы строк (12 px)
// список забирает у полей попапа (margin 0 −6px), плюс место под полосу прокрутки (15 px):
// 237 + 200 + 15 = 452.
const POPUP_CONTENT_WIDTH = 452;
// Поля вокруг содержимого: отступы .leaflet-popup-content (2 × 14), рамка (2), autoPanPadding (2 × 20).
const POPUP_CHROME_WIDTH = 70;

// Попап не шире окна: на узком экране сужается, имена тогда переносятся.
function popupWidth() {
  return Math.max(200, Math.min(POPUP_CONTENT_WIDTH, map.getSize().x - POPUP_CHROME_WIDTH));
}

function popupOptions() {
  const width = popupWidth();
  return { minWidth: width, maxWidth: width, autoPanPadding: [20, 20] };
}

// При изменении размера окна открытый попап подстраивает ширину.
map.on("resize", () => {
  map.eachLayer((layer) => {
    if (layer instanceof L.Popup) {
      L.setOptions(layer, popupOptions());
      layer.update();
    }
  });
});

async function openPlotPopup(latlng, gid) {
  const popup = L.popup(popupOptions())
    .setLatLng(latlng)
    .setContent('<div class="plot-popup"><div class="plot-popup-note">Загрузка…</div></div>')
    .openOn(map);
  try {
    const plot = await fetchPlot(gid);
    popup.setContent(renderPlotPopup(plot));
  } catch (err) {
    popup.setContent(`<div class="plot-popup"><div class="plot-popup-note">Не удалось загрузить карточку: ${escapeHtml(err.message)}</div></div>`);
  }
  return popup;
}

// ---------------------------------------------------------------------------
// Список кладбищ в шапке

async function loadCemeteryList() {
  const select = document.getElementById("cemeterySelect");
  try {
    const res = await fetch("/api/meta");
    const meta = await res.json();
    for (const c of meta.cemeteries || []) {
      const opt = document.createElement("option");
      opt.value = String(c.id);
      opt.textContent = `${c.name} (${formatCount(c.plot_count)})`;
      if (c.id === cemeteryId) opt.selected = true;
      select.appendChild(opt);
    }
  } catch (err) {
    showServerStopped();
  }
  select.addEventListener("change", () => {
    if (select.value) window.location.href = `/map?cemetery=${encodeURIComponent(select.value)}`;
  });
}

// ---------------------------------------------------------------------------
// Главный сценарий

async function main() {
  loadCemeteryList();
  if (!cemeteryId) {
    map.setView([55.75, 37.62], 10);
    setStatus("Выберите кладбище в списке.");
    return;
  }

  setStatus("Загрузка контуров участков…");
  let data;
  try {
    const res = await fetch(`/api/cemetery/${cemeteryId}/geometry`);
    data = await res.json();
    if (!res.ok) throw new Error(data.error || "Ошибка загрузки");
  } catch (err) {
    map.setView([55.75, 37.62], 10);
    setStatus(`Не удалось загрузить карту: ${err.message}`);
    return;
  }
  document.title = `${data.name} — карта кладбища`;

  const plots = decodePlots(data);
  const search = buildIndex(plots);
  const indexByGid = new Map();
  for (let i = 0; i < plots.n; i++) indexByGid.set(plots.gid[i], i);

  const missing = data.plots_total - plots.n;
  if (missing > 0) {
    showNotice(
      plots.n === 0
        ? "У участков этого кладбища нет контуров: база создана старой версией программы. " +
          "Переимпортируйте выгрузку (кнопка «Импорт» на странице поиска), чтобы увидеть участки на карте."
        : `У ${formatCount(missing)} из ${formatCount(data.plots_total)} участков нет контуров — они не показаны. ` +
          "Если выгрузка содержит контуры, переимпортируйте её."
    );
  }
  setStatus(`${data.name}: на карте ${formatCount(plots.n)} участков`);

  const layer = new PlotLayer(plots, search, { maxZoom: 22, pane: "overlayPane" });
  layer.addTo(map);

  // Подписи участков (кварталов): центр — среднее центров мест участка.
  const sectionSum = plots.sections.map(() => ({ x: 0, y: 0, n: 0 }));
  for (let i = 0; i < plots.n; i++) {
    const s = plots.section[i];
    if (s < 0) continue;
    sectionSum[s].x += plots.cx[i];
    sectionSum[s].y += plots.cy[i];
    sectionSum[s].n++;
  }
  const sectionLabels = L.layerGroup(
    plots.sections.map((name, s) => {
      const c = sectionSum[s];
      if (!c.n) return null;
      return L.marker([myToLat(c.y / c.n), mxToLon(c.x / c.n)], {
        interactive: false,
        keyboard: false,
        icon: L.divIcon({ className: "section-label", html: escapeHtml(name), iconSize: null }),
      });
    }).filter(Boolean),
  );
  const syncSectionLabels = () => {
    const show = map.getZoom() >= SECTION_LABEL_ZOOM;
    if (show && !map.hasLayer(sectionLabels)) sectionLabels.addTo(map);
    if (!show && map.hasLayer(sectionLabels)) map.removeLayer(sectionLabels);
  };
  map.on("zoomend", syncSectionLabels);

  // Выбранный и наведённый участки — отдельные векторные контуры поверх тайлов.
  let selectedOutline = null;
  const hoverOutline = L.polygon([], HOVER_STYLE);
  let hovered = -1;

  const selectPlot = (i) => {
    if (selectedOutline) map.removeLayer(selectedOutline);
    selectedOutline = L.polygon(plotLatLngs(plots, i), SELECTED_STYLE).addTo(map);
    selectedGid = plots.gid[i];
    writeUrl();
  };

  const plotAt = (latlng) => {
    if (map.getZoom() < PLOTS_MIN_ZOOM) return -1;
    const x = lonToMx(latlng.lng);
    const y = latToMy(latlng.lat);
    const eps = 1e-12;
    for (const i of search(x - eps, y - eps, x + eps, y + eps)) {
      if (pointInPlot(plots, i, x, y)) return i;
    }
    return -1;
  };

  let pendingMove = null;
  map.on("mousemove", (e) => {
    pendingMove = e.latlng;
    requestAnimationFrame(() => {
      if (!pendingMove) return;
      const i = plotAt(pendingMove);
      pendingMove = null;
      if (i === hovered) return;
      hovered = i;
      if (i < 0) {
        map.removeLayer(hoverOutline);
        map.getContainer().style.cursor = "";
      } else {
        hoverOutline.setLatLngs(plotLatLngs(plots, i));
        if (!map.hasLayer(hoverOutline)) hoverOutline.addTo(map);
        map.getContainer().style.cursor = "pointer";
      }
    });
  });

  map.on("click", (e) => {
    const i = plotAt(e.latlng);
    if (i < 0) return;
    selectPlot(i);
    openPlotPopup(e.latlng, plots.gid[i]);
  });

  // Открытие на участке: центр bbox, зум clamp(getBoundsZoom − 1, 17..20), попап через 200 мс.
  const flyToPlot = (i, withPopup) => {
    const bounds = plotBounds(plots, i);
    const zoom = Math.min(20, Math.max(17, map.getBoundsZoom(bounds) - 1));
    map.setView(bounds.getCenter(), zoom);
    if (withPopup) setTimeout(() => openPlotPopup(bounds.getCenter(), plots.gid[i]), 200);
  };

  const toPlotControl = L.control({ position: "topleft" });
  toPlotControl.onAdd = () => {
    const div = L.DomUtil.create("div", "leaflet-bar");
    const btn = L.DomUtil.create("button", "map-to-plot", div);
    btn.type = "button";
    btn.textContent = "К участку";
    btn.title = "Вернуться к выбранному участку";
    L.DomEvent.disableClickPropagation(div);
    L.DomEvent.on(btn, "click", () => {
      const i = selectedGid ? indexByGid.get(selectedGid) : undefined;
      if (i !== undefined) flyToPlot(i, false);
    });
    return div;
  };

  // Начальный вид: из адреса, иначе на выбранном участке, иначе всё кладбище.
  const selectedIndex = selectedGid ? indexByGid.get(selectedGid) : undefined;
  if (initialHash.view) {
    map.setView(initialHash.view.center, initialHash.view.zoom);
    if (selectedIndex !== undefined) {
      setTimeout(() => openPlotPopup(plotBounds(plots, selectedIndex).getCenter(), selectedGid), 200);
    }
  } else if (selectedIndex !== undefined) {
    flyToPlot(selectedIndex, true);
  } else if (plots.n > 0) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (let i = 0; i < plots.n; i++) {
      x0 = Math.min(x0, plots.minX[i]); x1 = Math.max(x1, plots.maxX[i]);
      y0 = Math.min(y0, plots.minY[i]); y1 = Math.max(y1, plots.maxY[i]);
    }
    map.fitBounds([[myToLat(y1), mxToLon(x0)], [myToLat(y0), mxToLon(x1)]]);
  } else {
    map.setView([55.75, 37.62], 10);
  }

  if (selectedIndex !== undefined) {
    selectPlot(selectedIndex);
    toPlotControl.addTo(map);
  }

  // Выбранный участок без контура: показать точку по координатам центра, если они есть.
  if (selectedGid && selectedIndex === undefined) {
    try {
      const plot = await fetchPlot(selectedGid);
      if (plot && plot.lat !== null && plot.lon !== null) {
        const marker = L.circleMarker([plot.lat, plot.lon], { radius: 8, color: SELECTED_STYLE.color, weight: 3, fillColor: SELECTED_STYLE.fillColor, fillOpacity: SELECTED_STYLE.fillOpacity })
          .addTo(map)
          .bindPopup(renderPlotPopup(plot), popupOptions());
        if (!initialHash.view) map.setView([plot.lat, plot.lon], 19);
        marker.openPopup();
      }
    } catch (err) {
      setStatus(`Не удалось загрузить участок: ${err.message}`);
    }
  }

  syncSectionLabels();
  map.on("moveend", writeUrl);
  writeUrl();

}

main();
