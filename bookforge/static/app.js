"use strict";
const $ = id => document.getElementById(id);
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

const paths = {
  arrow: "M4 12h16m-6-6 6 6-6 6",
  books: "M3 4h4v16H3zM10 4h3v16h-3zM15 5l4-1 3 15-4 1zM3 8h4",
  panel: "M3 4h18v16H3zM9 4v16", plus: "M5 12h14M12 5v14", minus: "M5 12h14",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6",
  grid: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
  theme: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 3v18",
  command: "M4 6l6 6-6 6M12 18h8", lock: "M5 10h14v10H5zM8 10V7a4 4 0 0 1 8 0v3",
  contents: "M4 6h1m4 0h11M4 12h1m4 0h11M4 18h1m4 0h11",
  download: "M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
  trash: "M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
  close: "M6 6l12 12M18 6 6 18", retry: "M4 10a8 8 0 1 1 1 7M4 4v6h6",
  convert: "M6 7h12M15 4l3 3-3 3M18 17H6M9 14l-3 3 3 3",
  bookmark: "M6 4h12a1 1 0 0 1 1 1v15l-7-4-7 4V5a1 1 0 0 1 1-1z"
};
function icon(name) {
  const create = tag => document.createElementNS("http://www.w3.org/2000/svg", tag);
  const svg = create("svg"), path = create("path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon");
  path.setAttribute("d", paths[name]);
  svg.append(path);
  return svg;
}
document.querySelectorAll("[data-icon]").forEach(n => n.prepend(icon(n.dataset.icon)));

function toast(message, error = false) {
  const item = el("div", {className: error ? "toast error" : "toast"}, message);
  item.append(el("button", {title:"Dismiss", onclick: () => item.remove()}, icon("close")));
  $("toasts").append(item);
  setTimeout(() => item.remove(), error ? 9000 : 3500);
}
async function api(path, options = {}) {
  const response = await fetch("/api/" + path, {
    headers: {"X-BookForge":"1"}, signal: AbortSignal.timeout(120000), ...options
  });
  const data = await response.json().catch(() => { throw new Error("BookForge lost the connection. Try again."); });
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}

const DEFAULT_EXPORT_FORMATS = [
  {id:"pdf", label:"PDF", ext:".pdf", desc:"Fixed-layout document"},
  {id:"epub", label:"EPUB", ext:".epub", desc:"Reflowable ebook"},
  {id:"azw3", label:"AZW3", ext:".azw3", desc:"Modern Kindle ebook"},
  {id:"mobi", label:"MOBI", ext:".mobi", desc:"Legacy Kindle ebook"},
  {id:"docx", label:"DOCX", ext:".docx", desc:"Word document"},
  {id:"txt", label:"TXT", ext:".txt", desc:"Plain text"},
  {id:"fb2", label:"FB2", ext:".fb2", desc:"FictionBook ebook"},
  {id:"rtf", label:"RTF", ext:".rtf", desc:"Rich text document"},
  {id:"cbz", label:"CBZ", ext:".cbz", desc:"Comic book archive"}
];

let books = [], exportFormats = DEFAULT_EXPORT_FORMATS, timer, clockTimer, clockOffset = 0, revision = 0, offline = false;
let book = null, convertBookId = null, zoom = 0, current = 0, anchorPage = 0, scrollOffset = 0, hits = [], bookmarks = [], saveTimer;
let opening = 0, searching = 0, bookmarksReq = 0, restoring = false, pendingBookmarkPage = 0, lastPagesWidth = 0;
let unsupported = {}, supported = null;
let themeTouched = false, sidebarTouched = false;
const clamp01 = v => Math.max(0, Math.min(1, Number.isFinite(v) ? v : 0));
const clampZoom = v => (typeof v === "number" && Number.isFinite(v) && v > 0) ? Math.max(0.4, Math.min(v, 4)) : 0;
const convertDialog = $("convert-dialog");
const narrow = matchMedia("(max-width: 760px)");
function saveSetting(key, value) {
  fetch("/api/settings", {
    method: "PUT",
    headers: {"X-BookForge": "1", "Content-Type": "application/json"},
    body: JSON.stringify({[key]: value}),
    keepalive: true
  }).catch(() => {});
}
function sidebar(show, persistSetting = false) {
  document.body.classList.toggle("collapsed", !show);
  if (!narrow.matches) {
    const state = show ? "open" : "closed";
    localStorage.setItem("sidebar", state);
    if (persistSetting) { sidebarTouched = true; saveSetting("sidebar", state); }
  }
}
function restoreSidebar() { sidebar(!narrow.matches && localStorage.getItem("sidebar") !== "closed", false); }
restoreSidebar();
narrow.onchange = restoreSidebar;
$("collapse").onclick = $("scrim").onclick = () => sidebar(false, true);
$("expand").onclick = () => sidebar(true, true);
function theme(value, persistSetting = false) {
  if (!["dark", "light", "sepia"].includes(value)) value = "dark";
  document.body.dataset.theme = $("theme").value = value;
  localStorage.setItem("theme", value);
  if (persistSetting) { themeTouched = true; saveSetting("theme", value); }
}
theme(localStorage.getItem("theme") || "dark", false);
$("theme").onchange = () => theme($("theme").value, true);
async function loadSettings() {
  try {
    const res = await fetch("/api/settings", {headers: {"X-BookForge": "1"}});
    if (!res.ok) return;
    const data = await res.json();
    if (!data || typeof data !== "object") return;
    if (!themeTouched && typeof data.theme === "string" && ["dark", "light", "sepia"].includes(data.theme)) {
      theme(data.theme, false);
    }
    if (!sidebarTouched && (data.sidebar === "open" || data.sidebar === "closed")) {
      localStorage.setItem("sidebar", data.sidebar);
      if (!narrow.matches) sidebar(data.sidebar === "open", false);
    }
  } catch {}
}
loadSettings();

async function refresh(ids = null) {
  clearTimeout(timer);
  const request = ++revision;
  try {
    const partial = ids && ids.length <= 100;
    const data = await api(partial ? "books?ids=" + ids.join(",") : "books");
    if (request !== revision) return;
    if (partial && data.books.length !== ids.length) return refresh();
    offline = false;
    if (typeof data.now === "number") clockOffset = data.now - Date.now() / 1000;
    if (Array.isArray(data.exportFormats) && data.exportFormats.length) exportFormats = data.exportFormats;
    const before = new Map(books.map(b => [b.id, b]));
    for (const b of data.books) {
      const prior = before.get(b.id);
      if (prior && unsaved.has(b.id)) {
        b.progress = prior.progress;
        b.scroll_offset = prior.scroll_offset;
        b.zoom = prior.zoom;
      }
      if (prior && prior.status !== b.status && b.status === "failed") toast(b.name + ": " + b.error, true);
      if (prior) {
        const prevExports = getExports(prior), nextExports = getExports(b);
        for (const [fmt, exp] of Object.entries(nextExports)) {
          const prev = prevExports[fmt];
          if (!prev || prev.status === exp.status) continue;
          const label = fmtLabel(fmt);
          if (exp.status === "ready") toast(`${b.name} (${label}) is ready to download`);
          else if (exp.status === "failed") toast(`${b.name} (${label}): ${exp.error || "Conversion failed"}`, true);
        }
      }
    }
    if (partial) {
      const updates = new Map(data.books.map(b => [b.id, b]));
      books = books.map(b => updates.get(b.id) || b);
    } else {
      books = data.books;
      supported = new Set(data.formats);
      unsupported = data.unsupported || {};
      $("formats").textContent = data.formats.map(f => "." + f).join("  ");
    }
    drawLibrary();
    updateReaderConvertButton();
    if (convertDialog.open && convertBookId) syncConvertDialog();
    const jobs = books.filter(b => busy(b) || Object.values(getExports(b)).some(expBusy)).map(b => b.id);
    const active = jobs.length > 0;
    if (active) timer = setTimeout(() => refresh(jobs), document.hidden ? 5000 : 1000);
    else if (partial) timer = setTimeout(refresh, 0);
    if (active && !clockTimer) clockTimer = setInterval(tickClocks, 1000);
    else if (!active && clockTimer) { clearInterval(clockTimer); clockTimer = null; }
  } catch (error) {
    if (request !== revision) return;
    if (!offline) toast("Could not load the library. Retrying… " + error.message, true);
    offline = true;
    timer = setTimeout(refresh, 4000);
  }
}
const busy = b => ["queued", "converting"].includes(b.status);
const expBusy = e => !!e && ["queued", "converting"].includes(e.status);
const getExports = b => (b && b.exports && typeof b.exports === "object") ? b.exports : {};
const fmtOrder = fmt => {
  const i = exportFormats.findIndex(f => f.id === fmt);
  return i === -1 ? 999 : i;
};
const fmtLabel = fmt => exportFormats.find(f => f.id === fmt)?.label || String(fmt).toUpperCase();
const sortedExports = (b, pred) => Object.values(getExports(b))
  .filter(e => e && e.format && pred(e))
  .sort((a, c) => fmtOrder(a.format) - fmtOrder(c.format));
const activeExports = b => sortedExports(b, expBusy);
const readyExports = b => sortedExports(b, e => e.status === "ready");
const hasPercent = b => typeof b.conv_percent === "number" && Number.isFinite(b.conv_percent);
const expHasPercent = e => typeof e?.percent === "number" && Number.isFinite(e.percent);
function expDetailText(e) {
  if (typeof e?.total === "number" && e.total > 0 && typeof e.done === "number") return `${e.done}/${e.total}`;
  if (typeof e?.bytes === "number" && e.bytes > 0) return fmtBytes(e.bytes);
  return "";
}
function expSummary(e) {
  if (e.status === "queued") return "Queued · waiting…";
  const parts = [];
  if (expHasPercent(e)) parts.push(Math.round(e.percent) + "%");
  const detail = expDetailText(e);
  if (detail) parts.push(detail);
  parts.push(e.stage || "Converting");
  return parts.join(" · ");
}
function fmtElapsed(started) {
  const secs = Math.max(0, Math.floor(Date.now() / 1000 + clockOffset - started));
  const h = Math.floor(secs / 3600), m = Math.floor((secs % 3600) / 60), s = secs % 60;
  const pad = n => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}
function fmtBytes(bytes) {
  if (!bytes || bytes <= 0) return "";
  if (bytes >= 1024 * 1024) return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  return Math.max(1, Math.round(bytes / 1024)) + " KB";
}
function bookStarted(b) {
  return typeof b.conv_started === "number" ? b.conv_started : (typeof b.added === "number" ? b.added : null);
}
function convSummary(b) {
  if (b.status === "queued") return "Queued · waiting…";
  const parts = [];
  if (hasPercent(b)) parts.push(Math.round(b.conv_percent) + "%");
  if (typeof b.conv_total === "number" && b.conv_total > 0 && typeof b.conv_done === "number") {
    parts.push(`${b.conv_done}/${b.conv_total}`);
  } else if (typeof b.conv_bytes === "number" && b.conv_bytes > 0) {
    parts.push(fmtBytes(b.conv_bytes));
  }
  const stage = b.conv_stage || "Converting";
  parts.push(stage);
  return parts.join(" · ");
}
function tickClocks() {
  for (const node of document.querySelectorAll("[data-started]")) {
    const started = Number(node.dataset.started);
    if (Number.isFinite(started)) node.textContent = fmtElapsed(started);
  }
}
const rowCache = new Map();
function reconcileRows(parent, nodes) {
  const keep = new Set(nodes);
  for (const row of [...parent.children]) {
    if (!keep.has(row)) row.remove();
  }
  let next = parent.firstElementChild;
  for (const node of nodes) {
    if (node === next) next = next.nextElementSibling;
    else parent.insertBefore(node, next);
  }
}
const titles = new Intl.Collator(undefined, {numeric:true, sensitivity:"base"});
const displayTitle = b => b.name.replace(/\.(?:kepub\.epub|fb2\.zip|[a-z0-9]+)$/i, "")
  .replace(/\s*\([^()]*\b(?:z-library|1lib|z-lib)\.[^()]*\)\s*$/i, "").trim() || b.name;
const hasRead = b => !!(b.last_opened || b.progress || b.scroll_offset);
const finished = b => hasRead(b) && b.pages > 1 && b.progress >= b.pages - 1;
function readPercent(b) {
  if (!b.pages || !hasRead(b)) return 0;
  if (finished(b)) return 100;
  return Math.min(99, Math.floor(100 * (b.progress + (b.scroll_offset || 0)) / b.pages));
}
function matchesCollection(b) {
  if ($("collection").value === "all") return true;
  if (b.status !== "ready") return false;
  switch ($("collection").value) {
    case "reading": return hasRead(b) && !finished(b);
    case "unread": return !hasRead(b);
    case "finished": return finished(b);
    case "exports": return readyExports(b).length > 0;
  }
}
function coverUrl(b) {
  return "/api/books/" + b.id + "/page/0?w=480&v=" + (b.conv_updated || b.added);
}
function showResume(visible) {
  const recent = visible && books.reduce((best, b) => {
    if (b.status !== "ready" || !hasRead(b) || finished(b)) return best;
    return !best || b.last_opened > best.last_opened ? b : best;
  }, null);
  $("resume").hidden = !recent;
  if (!recent) return;
  const percent = readPercent(recent);
  const position = "Page " + (recent.progress + 1).toLocaleString() + " of " + recent.pages.toLocaleString();
  const key = [recent.id, recent.conv_updated, position, percent].join("/");
  if ($("resume").dataset.key === key) return;
  $("resume").dataset.key = key;
  $("resume-cover").src = coverUrl(recent);
  $("resume-title").textContent = displayTitle(recent);
  $("resume-position").textContent = position + " · " + percent + "% read";
  $("resume-progress").value = percent;
  $("resume-open").onclick = () => openBook(recent.id);
}

function setView(mode) {
  const compact = mode === "list";
  $("grid").classList.toggle("compact", compact);
  $("list-view").setAttribute("aria-pressed", compact);
  $("grid-view").setAttribute("aria-pressed", !compact);
  localStorage.setItem("view", compact ? "list" : "grid");
}
setView(localStorage.getItem("view"));
$("grid-view").onclick = () => setView("grid");
$("list-view").onclick = () => setView("list");
$("sort").value = localStorage.getItem("sort") || "added";
$("sort").onchange = () => {
  localStorage.setItem("sort", $("sort").value);
  drawLibrary();
};
$("collection").onchange = drawLibrary;
$("reset-filter").onclick = () => $("home").click();

function drawLibrary() {
  const needle = $("filter").value.trim().toLowerCase();
  const list = books.filter(b => (!needle || b.name.toLowerCase().includes(needle)) && matchesCollection(b));
  switch ($("sort").value) {
    case "title": list.sort((a,b) => titles.compare(displayTitle(a), displayTitle(b))); break;
    case "recent": list.sort((a,b) => (b.last_opened || 0) - (a.last_opened || 0)); break;
    case "progress": list.sort((a,b) => readPercent(b) - readPercent(a)); break;
  }
  const convJobs = [];
  for (const b of books) {
    for (const exp of activeExports(b)) convJobs.push({b, exp});
  }
  const unfiltered = !needle && $("collection").value === "all";
  $("home").classList.toggle("active", !book && unfiltered);
  $("count").textContent = books.length;
  const rows = [], usedRows = new Set();
  const appendSection = (name, group, render) => {
    if (!group.length) return;
    usedRows.add(name);
    if (!rowCache.has(name)) rowCache.set(name, {node:el("h2", {}, name)});
    rows.push(rowCache.get(name).node);
    for (const item of group) {
      // Keep rows that have not changed, so a poll only touches the ones that did.
      const b = item.b || item, key = b.id + (item.exp ? "/" + item.exp.format : "");
      const state = JSON.stringify(item.exp ? [b.name, item.exp] : [b.name, b.status, b.error, book?.id === b.id, busy(b) && b]);
      let cached = rowCache.get(key);
      if (cached?.state !== state) rowCache.set(key, cached = {state, node: render(item)});
      usedRows.add(key);
      rows.push(cached.node);
    }
  };
  const clampPct = v => Math.max(0, Math.min(100, Math.round(v)));
  const bookRow = b => {
    const tip = b.status === "converting" ? convSummary(b) : (b.error || b.status);
    const children = [el("i", {className:"dot"}), el("span", {className:"row-name"}, displayTitle(b))];
    if (b.status === "converting") {
      if (hasPercent(b)) children.push(el("small", {className:"row-pct"}, clampPct(b.conv_percent) + "%"));
      else if (bookStarted(b) !== null) {
        const t = el("small", {className:"row-pct"}, fmtElapsed(bookStarted(b)));
        t.dataset.started = bookStarted(b);
        children.push(t);
      }
    } else if (b.status === "queued") {
      children.push(el("small", {className:"row-pct"}, "queued"));
    }
    return el("button", {
      className: "row " + b.status + (book?.id === b.id ? " active" : ""),
      title: b.name + " · " + tip,
      onclick: () => {
        if (b.status === "ready") return openBook(b.id);
        closeBook();
        $(b.id)?.scrollIntoView({block:"center"});
      }
    }, ...children);
  };
  appendSection("In progress", list.filter(busy), bookRow);
  appendSection("Conversions", convJobs, ({b, exp}) => {
    const label = fmtLabel(exp.format);
    const children = [el("i", {className:"dot"}), el("span", {className:"row-name"}, `${b.name} → ${label}`)];
    if (exp.status === "converting") {
      if (expHasPercent(exp)) children.push(el("small", {className:"row-pct"}, clampPct(exp.percent) + "%"));
      else if (typeof exp.started === "number") {
        const t = el("small", {className:"row-pct"}, fmtElapsed(exp.started));
        t.dataset.started = exp.started;
        children.push(t);
      }
    } else {
      children.push(el("small", {className:"row-pct"}, "queued"));
    }
    return el("button", {
      className: "row " + exp.status,
      title: `${b.name} → ${label} · ${expSummary(exp)}`,
      onclick: () => openConvert(b.id)
    }, ...children);
  });
  appendSection("Needs attention", list.filter(b => b.status === "failed"), bookRow);
  appendSection("Ready", list.filter(b => b.status === "ready"), bookRow);
  if (!list.length) rows.push(el("p", {}, needle ? "No matching books" : "No books yet"));
  for (const key of rowCache.keys()) if (!usedRows.has(key)) rowCache.delete(key);
  reconcileRows($("list"), rows);
  $("library").hidden = !!book;
  $("empty").hidden = !!books.length;
  $("shelf").hidden = !books.length;
  $("heading").textContent = needle ? "Search results" : "Bookshelf";
  if (!book) {
    showResume(unfiltered);
    $("no-match").hidden = !!list.length;
    patchGrid(list);
  }
}

function patchGrid(list) {
  const grid = $("grid");
  const existing = new Map();
  for (const node of [...grid.children]) {
    if (node.id) existing.set(node.id, node);
  }
  const nodes = list.map(b => {
    const prev = existing.get(b.id);
    const key = [b.status, b.conv_updated, b.progress, b.scroll_offset, b.last_opened,
      b.warning, b.error, JSON.stringify(b.exports)].join("|");
    if (prev?.dataset.key === key) return prev;
    let node = prev;
    if (prev && b.status === "converting" && prev.dataset.status === "converting") {
      updateConvertingCard(prev, b);
    } else if (prev && b.status === "ready" && prev.dataset.status === "ready" && prev.dataset.cover === coverUrl(b)) {
      updateReadyCardExports(prev, b);
    } else node = card(b);
    node.dataset.key = key;
    return node;
  });
  reconcileRows(grid, nodes);
}

function readyStatusText(b) {
  const pagesLabel = b.pages === 1 ? " page" : " pages";
  let text = `${b.format.toUpperCase()} · ${b.pages.toLocaleString()}${pagesLabel}`;
  if (hasRead(b) && b.pages > 1) text += finished(b) ? " · Finished" : " · " + readPercent(b) + "% read";
  return text;
}

function updateReadyCardExports(node, b) {
  const meter = node.querySelector(".read-meter");
  meter.hidden = !hasRead(b) || b.pages < 2;
  meter.value = readPercent(b);
  const statusEl = node.querySelector(".status");
  if (statusEl) statusEl.textContent = readyStatusText(b);
  const warning = node.querySelector(".card-warning");
  if (warning) { warning.textContent = b.warning || ""; warning.hidden = !b.warning; }
  const wrap = node.querySelector(".card-exports");
  if (!wrap) return;
  const act = activeExports(b);
  const done = readyExports(b);
  wrap.hidden = !act.length && !done.length;
  if (wrap.hidden) {
    if (wrap.childElementCount) wrap.replaceChildren();
    return;
  }

  const existingActive = new Map();
  for (const chip of [...wrap.querySelectorAll(".exp-chip")]) {
    existingActive.set(chip.dataset.format, chip);
  }
  const activeNodes = act.map(exp => {
    const label = fmtLabel(exp.format);
    const pct = expHasPercent(exp) ? Math.max(0, Math.min(100, Math.round(exp.percent))) : null;
    const started = typeof exp.started === "number" ? exp.started : null;
    let chip = existingActive.get(exp.format);
    if (!chip) {
      const elapsed = el("span", {className:"exp-chip-time"});
      const pctEl = el("span", {className:"exp-chip-pct"});
      const fill = el("div", {className:"conv-fill"});
      const track = el("div", {className:"exp-chip-track"}, fill);
      chip = el("button", {
        type: "button",
        className: "exp-chip",
        onclick: () => openConvert(b.id)
      }, el("div", {className:"exp-chip-row"}, el("span", {className:"exp-chip-fmt"}, label), pctEl, elapsed), track);
      chip.dataset.format = exp.format;
    }
    chip.title = `${label}: ${expSummary(exp)}`;
    chip.classList.toggle("queued", exp.status === "queued");
    const pctEl = chip.querySelector(".exp-chip-pct");
    if (pctEl) pctEl.textContent = pct !== null ? pct + "%" : (exp.status === "queued" ? "queued" : "…");
    const elapsed = chip.querySelector(".exp-chip-time");
    if (elapsed) {
      if (started !== null && exp.status === "converting") {
        elapsed.dataset.started = started;
        elapsed.textContent = fmtElapsed(started);
      } else {
        delete elapsed.dataset.started;
        elapsed.textContent = "";
      }
    }
    const track = chip.querySelector(".exp-chip-track");
    const fill = chip.querySelector(".conv-fill");
    if (track && fill) {
      track.classList.toggle("indeterminate", pct === null);
      fill.style.width = pct !== null ? pct + "%" : "";
    }
    return chip;
  });

  const pillsSig = done.map(e => e.format).join(",");
  let pillsRow = wrap.querySelector(".exp-pills");
  if (done.length) {
    if (!pillsRow || pillsRow.dataset.sig !== pillsSig) {
      pillsRow = el("div", {className:"exp-pills"}, ...done.map(exp => {
        const label = fmtLabel(exp.format);
        return el("a", {
          className: "exp-pill",
          href: `/api/books/${b.id}/exports/${encodeURIComponent(exp.format)}`,
          download: "",
          title: `Download ${label}` + (exp.size ? ` (${fmtBytes(exp.size)})` : "")
        }, label);
      }));
      pillsRow.dataset.sig = pillsSig;
    }
  } else {
    pillsRow = null;
  }

  const desired = [...activeNodes, ...(pillsRow ? [pillsRow] : [])];
  const same = desired.length === wrap.children.length && desired.every((n, i) => n === wrap.children[i]);
  if (!same) wrap.replaceChildren(...desired);
}

function updateConvertingCard(node, b) {
  const pct = hasPercent(b) ? Math.max(0, Math.min(100, Math.round(b.conv_percent))) : null;
  const started = bookStarted(b);
  const metric = node.querySelector(".conv-pct-num");
  if (metric) metric.textContent = pct !== null ? pct + "%" : "…";
  const of = node.querySelector(".conv-of");
  if (of) of.hidden = pct === null;
  const elapsed = node.querySelector(".conv-elapsed");
  if (elapsed && started !== null) {
    elapsed.dataset.started = started;
    elapsed.textContent = fmtElapsed(started);
  }
  const detail = node.querySelector(".conv-detail");
  if (detail) {
    if (typeof b.conv_total === "number" && b.conv_total > 0 && typeof b.conv_done === "number") {
      detail.textContent = `${b.conv_done} / ${b.conv_total} pages`;
    } else if (typeof b.conv_bytes === "number" && b.conv_bytes > 0) {
      detail.textContent = fmtBytes(b.conv_bytes);
    } else {
      detail.textContent = "";
    }
  }
  const track = node.querySelector(".conv-track");
  const fill = node.querySelector(".conv-fill");
  if (track && fill) {
    track.classList.toggle("indeterminate", pct === null);
    if (pct !== null) track.setAttribute("aria-valuenow", String(pct));
    else track.removeAttribute("aria-valuenow");
    fill.style.width = pct !== null ? pct + "%" : "";
  }
  const status = node.querySelector(".status");
  if (status) status.textContent = b.conv_stage || "Converting…";
}

function card(b) {
  const ready = b.status === "ready";
  const cover = el(ready ? "button" : "div", {className:"cover", title:b.name});
  const actions = el("div", {className:"actions"});
  if (ready) {
    cover.onclick = () => openBook(b.id);
    cover.append(el("img", {src:coverUrl(b), alt:"Open " + b.name, loading:"lazy", decoding:"async"}),
      el("progress", {className:"read-meter", max:100, ariaLabel:"Reading progress"}));
    actions.append(
      el("button", {onclick:cover.onclick}, "Read"),
      el("button", {className:"convert-btn", type:"button", title:"Convert & export", onclick:() => openConvert(b.id)}, icon("convert"), el("span", {}, "Convert"))
    );
  } else if (b.status === "converting") {
    cover.classList.add("cover-converting");
    const pct = hasPercent(b) ? Math.max(0, Math.min(100, Math.round(b.conv_percent))) : null;
    const started = bookStarted(b);
    const elapsedEl = el("span", {className:"conv-elapsed"}, started !== null ? fmtElapsed(started) : "00:00");
    if (started !== null) elapsedEl.dataset.started = started;
    const track = el("div", {
      className: "conv-track" + (pct === null ? " indeterminate" : ""),
      role: "progressbar",
      ariaLabel: "Conversion progress",
      ariaValueMin: "0",
      ariaValueMax: "100"
    }, el("div", {className:"conv-fill", style: pct !== null ? `width:${pct}%` : ""}));
    if (pct !== null) track.setAttribute("aria-valuenow", String(pct));
    const detail = el("span", {className:"conv-detail"});
    cover.append(
      el("div", {className:"conv-top"}, el("i", {className:"dot"}), el("span", {className:"conv-fmt"}, b.format.toUpperCase())),
      el("div", {className:"conv-pct"},
        el("span", {className:"conv-pct-num"}, pct !== null ? pct + "%" : "…"),
        el("span", {className:"conv-of", hidden: pct === null}, "/ 100%")
      ),
      el("div", {className:"conv-meta"}, elapsedEl, detail),
      track
    );
  } else {
    cover.append(el("i", {className:"dot"}), b.format.toUpperCase());
    if (b.status === "failed") actions.append(el("button", {onclick:() => change(b, true)}, icon("retry"), "Retry"));
  }
  if (busy(b)) actions.append(el("button", {onclick:() => cancelPreparing(b)}, "Cancel"));
  else actions.append(el("button", {
    className:"remove", title:"Delete from library", onclick:() => {
      $("remove-name").textContent = b.name;
      $("confirm").returnValue = "";
      $("confirm").onclose = () => { if ($("confirm").returnValue === "remove") change(b, false); };
      $("confirm").showModal();
    }
  }, icon("trash")));
  const info = ready
    ? readyStatusText(b)
    : b.status === "converting"
      ? (b.conv_stage || "Converting…")
      : (b.error || b.status + "…");
  const extra = ready ? [el("div", {className:"card-warning", hidden:true}), el("div", {className:"card-exports", hidden:true})] : [];
  const node = el("article", {className:"card " + b.status, id:b.id}, cover,
    el("strong", {title:b.name}, displayTitle(b)), el("div", {className:"status"}, info), ...extra, actions);
  node.dataset.status = b.status;
  if (ready) node.dataset.cover = coverUrl(b);
  if (b.status === "converting") updateConvertingCard(node, b);
  if (ready) updateReadyCardExports(node, b);
  return node;
}

function updateReaderConvertButton() {
  const btn = $("convert-open"), badge = $("convert-badge");
  if (!btn || !badge) return;
  if (!book) {
    badge.hidden = true;
    btn.classList.remove("has-active");
    btn.title = "Convert & export";
    return;
  }
  const currentBook = books.find(x => x.id === book.id);
  const act = activeExports(currentBook);
  if (act.length === 1) {
    const e = act[0];
    const pct = expHasPercent(e) ? Math.max(0, Math.min(100, Math.round(e.percent))) + "%" : "…";
    badge.textContent = `${fmtLabel(e.format)} · ${pct}`;
    badge.hidden = false;
    btn.classList.add("has-active");
    btn.title = `Convert & export · ${fmtLabel(e.format)} ${expSummary(e)}`;
  } else if (act.length > 1) {
    badge.textContent = String(act.length);
    badge.hidden = false;
    btn.classList.add("has-active");
    btn.title = `Convert & export · ${act.length} active conversions`;
  } else {
    badge.hidden = true;
    btn.classList.remove("has-active");
    btn.title = "Convert & export";
  }
}

function openConvert(id) {
  const target = books.find(x => x.id === id);
  if (!target) return;
  convertBookId = id;
  syncConvertDialog(true);
  if (!convertDialog.open) convertDialog.showModal();
}

function syncConvertDialog(fresh = false) {
  const target = books.find(x => x.id === convertBookId);
  if (!target) {
    if (convertDialog.open) convertDialog.close();
    return;
  }
  const origFmt = (target.format || "").toUpperCase();
  $("convert-title").textContent = target.name;
  $("convert-orig-fmt").textContent = origFmt;
  $("convert-orig-label").textContent = "Original · " + origFmt;
  $("convert-orig-dl").href = `/api/books/${target.id}/original`;
  const openFolderBtn = $("convert-open-folder");
  if (openFolderBtn) {
    openFolderBtn.onclick = () => api(`books/${target.id}/open-folder`, {method:"POST"}).catch(err => toast(err.message, true));
  }
  const listEl = $("convert-list");
  if (fresh) $("convert-body").scrollTop = 0;

  const exportsMap = getExports(target);
  const existing = new Map();
  for (const row of [...listEl.children]) {
    if (row.dataset.format) existing.set(row.dataset.format, row);
  }
  const rows = exportFormats.map(fmt => {
    let row = existing.get(fmt.id);
    if (!row || fresh || row.dataset.bookId !== target.id) {
      row = el("div", {className:"convert-row"},
        el("div", {className:"convert-info"},
          el("div", {className:"convert-fmt-line"},
            el("strong", {className:"convert-fmt-label"}, fmt.label),
            el("span", {className:"convert-fmt-desc"}, fmt.desc || "")
          ),
          el("div", {className:"convert-state"})
        ),
        el("div", {className:"convert-actions"})
      );
      row.dataset.format = fmt.id;
      row.dataset.bookId = target.id;
    }
    patchConvertRow(row, target, fmt, exportsMap[fmt.id]);
    return row;
  });
  const same = rows.length === listEl.children.length && rows.every((r, i) => r === listEl.children[i]);
  if (!same) listEl.replaceChildren(...rows);
}

function patchConvertRow(row, target, fmt, exp) {
  const state = exp?.status || "idle";
  const stateChanged = row.dataset.state !== state;
  row.dataset.state = state;
  row.className = "convert-row state-" + state;
  const stateBox = row.querySelector(".convert-state");
  const actionsBox = row.querySelector(".convert-actions");

  if (state === "queued" || state === "converting") {
    const pct = expHasPercent(exp) ? Math.max(0, Math.min(100, Math.round(exp.percent))) : null;
    const started = typeof exp.started === "number" ? exp.started : null;
    if (stateChanged) {
      const stageEl = el("span", {className:"convert-stage"});
      const detailEl = el("span", {className:"convert-detail"});
      const elapsedEl = el("span", {className:"convert-elapsed"});
      const fill = el("div", {className:"conv-fill"});
      const track = el("div", {
        className: "conv-track inline-track",
        role: "progressbar",
        ariaLabel: `${fmt.label} conversion progress`,
        ariaValueMin: "0",
        ariaValueMax: "100"
      }, fill);
      stateBox.replaceChildren(el("div", {className:"convert-meta"}, stageEl, detailEl, elapsedEl), track);
      const pctEl = el("span", {className:"convert-pct"});
      const cancelBtn = el("button", {
        type: "button",
        className: "btn-outline",
        onclick: () => deleteExport(target.id, fmt.id, true)
      }, "Cancel");
      actionsBox.replaceChildren(pctEl, cancelBtn);
    }
    const stageEl = stateBox.querySelector(".convert-stage");
    if (stageEl) stageEl.textContent = state === "queued" ? "Queued…" : (exp.stage || "Converting…");
    const detailEl = stateBox.querySelector(".convert-detail");
    if (detailEl) detailEl.textContent = expDetailText(exp);
    const elapsedEl = stateBox.querySelector(".convert-elapsed");
    if (elapsedEl) {
      if (started !== null && state === "converting") {
        elapsedEl.dataset.started = started;
        elapsedEl.textContent = fmtElapsed(started);
      } else {
        delete elapsedEl.dataset.started;
        elapsedEl.textContent = "";
      }
    }
    const track = stateBox.querySelector(".conv-track");
    const fill = stateBox.querySelector(".conv-fill");
    if (track && fill) {
      track.classList.toggle("indeterminate", pct === null);
      if (pct !== null) track.setAttribute("aria-valuenow", String(pct));
      else track.removeAttribute("aria-valuenow");
      fill.style.width = pct !== null ? pct + "%" : "";
    }
    const pctEl = actionsBox.querySelector(".convert-pct");
    if (pctEl) pctEl.textContent = pct !== null ? pct + "%" : "…";
  } else if (state === "ready") {
    if (stateChanged) {
      stateBox.replaceChildren(el("span", {className:"convert-ready-dot"}), el("span", {className:"convert-ready-text"}, "Ready"), el("span", {className:"convert-size"}));
      actionsBox.replaceChildren(
        el("a", {
          className: "btn-accent",
          href: `/api/books/${target.id}/exports/${encodeURIComponent(fmt.id)}`,
          download: "",
          title: `Download ${fmt.label}`
        }, icon("download"), el("span", {}, "Download")),
        el("button", {
          type: "button",
          className: "icon-btn",
          title: `Re-convert ${fmt.label}`,
          ariaLabel: `Re-convert ${fmt.label}`,
          onclick: () => startExport(target.id, fmt.id, true)
        }, icon("retry")),
        el("button", {
          type: "button",
          className: "icon-btn remove",
          title: `Delete ${fmt.label}`,
          ariaLabel: `Delete ${fmt.label}`,
          onclick: () => deleteExport(target.id, fmt.id, false)
        }, icon("trash"))
      );
    }
    const sizeEl = stateBox.querySelector(".convert-size");
    if (sizeEl) sizeEl.textContent = typeof exp.size === "number" && exp.size > 0 ? fmtBytes(exp.size) : "";
    const dl = actionsBox.querySelector("a.btn-accent");
    if (dl) dl.href = `/api/books/${target.id}/exports/${encodeURIComponent(fmt.id)}`;
  } else if (state === "failed") {
    if (stateChanged) {
      stateBox.replaceChildren(el("span", {className:"convert-error"}));
      actionsBox.replaceChildren(
        el("button", {
          type: "button",
          className: "btn-outline",
          onclick: () => startExport(target.id, fmt.id, true)
        }, icon("retry"), "Retry"),
        el("button", {
          type: "button",
          className: "btn-ghost",
          onclick: () => deleteExport(target.id, fmt.id, false)
        }, "Dismiss")
      );
    }
    const errEl = stateBox.querySelector(".convert-error");
    if (errEl) {
      const msg = exp.error || "Conversion failed";
      errEl.textContent = msg;
      errEl.title = msg;
    }
  } else {
    if (stateChanged) {
      stateBox.replaceChildren();
      actionsBox.replaceChildren(
        el("button", {
          type: "button",
          className: "btn-outline",
          onclick: () => startExport(target.id, fmt.id, false)
        }, "Convert")
      );
    }
  }
}

async function startExport(id, fmt, force = false) {
  try {
    const qs = `format=${encodeURIComponent(fmt)}` + (force ? "&force=1" : "");
    const res = await api(`books/${id}/convert?${qs}`, {method: "POST"});
    const target = books.find(x => x.id === id);
    if (target && res?.export) {
      const prevStatus = getExports(target)[fmt]?.status;
      target.exports = {...getExports(target), [fmt]: res.export};
      if (res.export.status === "ready" && prevStatus !== "ready") {
        toast(`${target.name} (${fmtLabel(fmt)}) is ready to download`);
      }
    }
    drawLibrary();
    updateReaderConvertButton();
    if (convertDialog.open && convertBookId === id) syncConvertDialog();
    refresh();
  } catch (error) {
    toast(error.message, true);
  }
}

async function deleteExport(id, fmt, isCancel = false) {
  try {
    const {export: kept} = await api(`books/${id}/exports/${encodeURIComponent(fmt)}`, {method: "DELETE"});
    const target = books.find(x => x.id === id);
    if (target && target.exports) {
      const next = {...target.exports};
      if (kept) next[fmt] = kept; else delete next[fmt];
      target.exports = next;
    }
    toast((isCancel ? `Cancelled ${fmtLabel(fmt)} conversion` : kept ? `Dismissed ${fmtLabel(fmt)} error` : `Deleted ${fmtLabel(fmt)} export`)
      + (kept ? ". The earlier file is still here." : ""));
    drawLibrary();
    updateReaderConvertButton();
    if (convertDialog.open && convertBookId === id) syncConvertDialog();
    refresh();
  } catch (error) {
    toast(error.message, true);
  }
}

function downloadOriginal(id) {
  const link = el("a", {href: `/api/books/${id}/original`, download: ""});
  document.body.append(link);
  link.click();
  link.remove();
}

$("convert-open").onclick = () => { if (book) openConvert(book.id); };
$("convert-close").onclick = () => convertDialog.close();
convertDialog.onclick = e => { if (e.target === convertDialog) convertDialog.close(); };
convertDialog.onclose = () => { convertBookId = null; };
async function cancelPreparing(b) {
  try { await api(`books/${b.id}/cancel`, {method:"POST"}); }
  catch (error) { toast(error.message, true); }
  refresh();
}
async function change(b, retry) {
  try {
    await api("books/" + b.id + (retry ? "/retry" : ""), {method: retry ? "POST" : "DELETE"});
    toast((retry ? "Retrying " : "Removed ") + b.name);
  } catch (error) { toast(error.message, true); }
  refresh();
}

function sendFile(file, bar, label) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", "/api/upload");
    xhr.setRequestHeader("X-BookForge", "1");
    xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));
    xhr.responseType = "json";
    xhr.upload.onprogress = e => {
      if (!e.lengthComputable) return;
      bar.value = e.loaded / e.total;
      label.textContent = Math.round(bar.value * 100) + "%";
    };
    xhr.onerror = xhr.onabort = () => reject(new Error("Upload interrupted"));
    xhr.onload = () => xhr.status === 200 ? resolve(xhr.response.id) :
      reject(new Error(xhr.response?.error || xhr.statusText));
    xhr.send(file);
  });
}
// Refusing a file here means a large one is not sent only to be turned away.
function refusal(name) {
  const lower = name.toLowerCase(), dot = lower.lastIndexOf(".");
  const ext = lower.endsWith(".fb2.zip") ? "fbz" : lower.endsWith(".kepub.epub") ? "kepub" : dot > 0 ? lower.slice(dot + 1) : "";
  if (Object.hasOwn(unsupported, ext)) return unsupported[ext];
  return supported && !supported.has(ext) ? (ext ? `.${ext} files are not supported` : "Files without an extension are not supported") : "";
}
let uploading = Promise.resolve();
// One batch at a time: the server only accepts two uploads at once.
function upload(files) { return uploading = uploading.then(() => uploadBatch(files)); }
async function uploadBatch(files) {
  files = files.filter(file => {
    const reason = refusal(file.name);
    if (reason) toast(file.name + " · " + reason, true);
    return !reason;
  });
  const pending = files.map(file => {
    const bar = el("progress", {value:0, max:1}), label = el("small", {}, "Waiting");
    const item = el("div", {}, el("span", {}, file.name), label, bar);
    $("transfers").append(item);
    return {file, bar, label, item};
  });
  for (const {file, bar, label, item} of pending) {
    label.textContent = "0%";
    try {
      const id = await sendFile(file, bar, label);
      if (books.some(b => b.id === id && b.status !== "failed")) toast(file.name + " is already in your library");
      refresh();
    } catch (error) { toast(file.name + " · " + error.message, true); }
    finally { item.remove(); }
  }
}
const add = () => $("files").click();
$("add").onclick = $("drop").onclick = $("more").onclick = add;
$("files").onchange = () => { upload([...$("files").files]); $("files").value = ""; };
$("filter").oninput = drawLibrary;
addEventListener("dragover", e => {
  if (!e.dataTransfer.types.includes("Files")) return;
  e.preventDefault();
  document.body.classList.add("dragging");
});
addEventListener("dragleave", e => { if (!e.relatedTarget) document.body.classList.remove("dragging"); });
addEventListener("drop", e => {
  e.preventDefault();
  document.body.classList.remove("dragging");
  upload([...e.dataTransfer.files]);
});
const PAGE_GAP = 16, PAGE_PADDING = 16, PAGE_OVERSCAN = 500, MAX_SCROLL_HEIGHT = 16_000_000;
const viewport = $("pages"), pageStrip = $("page-strip"), mountedPages = new Map();
let pageLayout = [], scrollScale = 1, scrollFrame = 0, activePageLoads = 0;
let chapters = [], chapterButton, seekPreview = false, openController;
const textCache = new Map(), searchCache = new Map();

function remember(cache, key, value, limit) {
  cache.set(key, value);
  if (cache.size > limit) cache.delete(cache.keys().next().value);
}

function updateNavigation(index, preview = false) {
  if (!book) return;
  const number = index + 1;
  const percent = number === pageLayout.length ? 100 : Math.floor(100 * index / pageLayout.length);
  const chapter = chapters.findLast(entry => entry.page <= number);
  const label = chapter?.title || displayTitle(book);
  $("chapter").textContent = preview ? "Page " + number.toLocaleString() + " · " + label : label;
  $("chapter").title = label;
  $("percent").textContent = percent + "%";
  $("seek").value = number;
  $("seek").setAttribute("aria-valuetext", "Page " + number + " of " + pageLayout.length);
  $("seek").style.setProperty("--read", (index / Math.max(1, pageLayout.length - 1)) * 100 + "%");
  if (preview) return;
  $("previous").disabled = index === 0;
  $("next").disabled = index >= pageLayout.length - 1;
  if (chapterButton !== chapter?.button) {
    chapterButton?.removeAttribute("aria-current");
    chapterButton = chapter?.button;
    chapterButton?.setAttribute("aria-current", "location");
  }
}
$("seek").oninput = () => {
  seekPreview = true;
  updateNavigation($("seek").valueAsNumber - 1, true);
};
$("seek").onchange = () => {
  seekPreview = false;
  go($("seek").valueAsNumber - 1);
  updateNavigation(current);
};
$("seek").onpointercancel = $("seek").onblur = () => {
  seekPreview = false;
  updateNavigation(current);
};
$("previous").onclick = () => go(current - 1);
$("next").onclick = () => go(current + 1);

function pageAt(offset) {
  let low = 0, high = pageLayout.length - 1;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (pageLayout[mid].top <= offset) low = mid; else high = mid - 1;
  }
  return low;
}

async function openBook(id) {
  openController?.abort();
  $("opening").hidden = true;
  if (book?.id === id) {
    if (narrow.matches) sidebar(false);
    $("pages").focus();
    return;
  }
  const request = ++opening;
  openController = new AbortController();
  const loading = setTimeout(() => {
    $("opening").querySelector("span").textContent = "Opening " + (books.find(b => b.id === id)?.name || "book") + "…";
    $("opening").hidden = false;
  }, 180);
  let next;
  try {
    const signal = AbortSignal.any([openController.signal, AbortSignal.timeout(120000)]);
    next = await api("books/" + id + "?compact=1", {signal});
    if (next.size_runs) {
      next.sizes = new Array(next.pages);
      let index = 0;
      for (const [count, w, h] of next.size_runs) {
        next.sizes.fill([w, h], index, index + count);
        index += count;
      }
      if (index !== next.pages) throw new Error("Incomplete page list. Reopen this book.");
    }
    if (!next.sizes?.length || next.sizes.some(size => !Array.isArray(size) ||
        !Number.isFinite(size[0]) || !Number.isFinite(size[1]) || size[0] <= 0 || size[1] <= 0)) {
      throw new Error("The book has invalid page dimensions. Try adding another copy.");
    }
  } catch (error) {
    if (request === opening && error.name !== "AbortError") toast(error.message, true);
    return;
  } finally {
    clearTimeout(loading);
    if (request === opening) $("opening").hidden = true;
  }
  if (request !== opening) return;
  persist();
  restoring = true;
  clearTimeout(saveTimer);
  const entry = books.find(b => b.id === id);
  if (entry && unsaved.has(id)) {
    next.progress = entry.progress;
    next.scroll_offset = entry.scroll_offset;
    next.zoom = entry.zoom;
  }
  book = next;
  if (entry) entry.last_opened = next.last_opened;
  textCache.clear();
  searchCache.clear();
  seekPreview = false;
  searching++;
  bookmarks = [];
  closeBookmarkForm();
  drawLibrary();
  if (narrow.matches) sidebar(false);
  hits = [];
  zoom = clampZoom(book.zoom);
  current = anchorPage = Math.max(0, Math.min(book.progress || 0, book.sizes.length - 1));
  scrollOffset = clamp01(typeof book.scroll_offset === "number" ? book.scroll_offset : 0);
  $("library").hidden = true;
  $("reader").hidden = false;
  $("title").textContent = displayTitle(book);
  $("total").textContent = "/ " + book.sizes.length;
  $("page").max = book.sizes.length;
  $("seek").max = book.sizes.length;
  $("navigation").hidden = book.sizes.length < 2;
  updateReaderConvertButton();
  $("results").replaceChildren();
  $("query").value = "";
  renderBookmarks();
  $("toc").replaceChildren();
  chapters = [];
  const toc = document.createDocumentFragment();
  for (const [level, title, page] of book.toc) {
    if (!Number.isInteger(page) || page < 1 || page > book.sizes.length) continue;
    const button = el("button", {textContent: title, onclick: () => go(page - 1)});
    button.style.paddingLeft = Math.min(5, Math.max(0, level - 1)) * 12 + 8 + "px";
    toc.append(button);
    chapters.push({title, page, button});
  }
  chapters.sort((a,b) => a.page - b.page);
  $("toc").append(toc);
  if (!chapters.length) $("toc").textContent = "No table of contents";
  $("side").hidden = true;
  $("zoom-fit").textContent = zoom ? Math.round(zoom * 100) + "%" : "Fit";
  layout(scrollOffset);
  lastPagesWidth = $("pages").clientWidth;
  updateBookmarkButton();
  loadBookmarks(book.id);
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (book === next) restoring = false;
  }));
  if (book.warning) toast(book.name + ": " + book.warning, true);
  $("pages").focus();
}

function layout(restoreOffset = null) {
  const keep = anchorPage;
  const ratio = restoreOffset !== null ? clamp01(restoreOffset) : scrollOffset;
  clearPages();
  const availableWidth = Math.max(1, viewport.clientWidth - 2 * PAGE_PADDING);
  let top = 0, widest = availableWidth;
  pageLayout = book.sizes.map(([w, h]) => {
    const scale = Math.min(availableWidth / Math.max(w, 1), 2.2) * (zoom || 1);
    const width = Math.max(1, w * scale), height = Math.max(1, h * scale);
    const page = {top, width, height, scale};
    top += height + PAGE_GAP;
    widest = Math.max(widest, width);
    return page;
  });
  pageStrip.style.width = `${widest}px`;
  pageStrip.style.height = `${Math.min(top, MAX_SCROLL_HEIGHT)}px`;
  // Keep the scrollbar usable even when the complete layout exceeds the browser's height limit.
  const scrollRange = viewport.scrollHeight - viewport.clientHeight;
  scrollScale = top > MAX_SCROLL_HEIGHT && scrollRange > 0
    ? (top + 2 * PAGE_PADDING - viewport.clientHeight) / scrollRange : 1;
  go(keep, ratio * (pageLayout[keep]?.height || 0), true);
  scrollOffset = ratio;
}

function clearPages() {
  for (const page of mountedPages.values()) page.controller?.abort();
  mountedPages.clear();
  pageStrip.replaceChildren();
}

function syncPages() {
  const top = viewport.scrollTop * scrollScale;
  const first = pageAt(top - PAGE_OVERSCAN - PAGE_PADDING);
  const last = pageAt(top + viewport.clientHeight + PAGE_OVERSCAN - PAGE_PADDING);
  for (const [index, page] of mountedPages) {
    if (index >= first && index <= last) continue;
    page.controller?.abort();
    page.node.remove();
    mountedPages.delete(index);
  }
  let next = null;
  for (let i = last; i >= first; i--) {
    const {top: pageTop, width, height} = pageLayout[i];
    let page = mountedPages.get(i);
    if (!page) {
      const node = el("div", {className: "page"});
      node.dataset.index = i;
      node.style.width = `${width}px`;
      node.style.height = `${height}px`;
      pageStrip.insertBefore(node, next);
      page = {node, started: false};
      mountedPages.set(i, page);
    }
    if (scrollScale !== 1 || !page.node.style.top) page.node.style.top = pageTop + (viewport.scrollTop - top) + "px";
    next = page.node;
  }
  loadNearbyPages();
}

function loadNearbyPages() {
  if (activePageLoads >= 2 || !book) return;
  const waiting = [...mountedPages].filter(([, page]) => !page.started);
  waiting.sort(([a], [b]) => Math.abs(a - current) - Math.abs(b - current));
  for (const [index, page] of waiting.slice(0, 2 - activePageLoads)) {
    page.started = true;
    page.controller = new AbortController();
    activePageLoads++;
    loadPage(index, page, book.id).catch(error => {
      if (page.node.isConnected) toast("Page " + (index + 1) + ": " + error.message, true);
    }).finally(() => {
      page.controller = null;
      activePageLoads--;
      loadNearbyPages();
    });
  }
}

async function loadPage(index, page, id) {
  const {node, controller: {signal}} = page;
  const {width, scale} = pageLayout[index];
  const pixels = Math.min(3000, Math.round(width * (devicePixelRatio || 1)));
  let imageUrl;
  try {
    const response = await fetch("/api/books/" + id + "/page/" + index + "?w=" + pixels + "&v=" + book.conv_updated,
      {signal: AbortSignal.any([signal, AbortSignal.timeout(120000)])});
    if (!response.ok) throw new Error("Page image unavailable");
    const blob = await response.blob();
    if (signal.aborted) return;
    imageUrl = URL.createObjectURL(blob);
    const image = el("img", {src: imageUrl, alt: `Page ${index + 1}`});
    await image.decode();
    if (signal.aborted) return;
    node.append(image);
    drawHits(node);
  } catch {
    if (signal.aborted) return;
    node.replaceChildren(el("button", {
      className: "page-retry", textContent: `Retry page ${index + 1}`, onclick: () => {
        node.replaceChildren();
        page.started = false;
        loadNearbyPages();
      }
    }));
    return;
  } finally {
    if (imageUrl) URL.revokeObjectURL(imageUrl);
  }
  if (book.reader_kind === "images") return;
  let lines = textCache.get(index);
  if (!lines) {
    try {
      lines = await api("books/" + id + "/text/" + index, {signal: AbortSignal.any([signal, AbortSignal.timeout(30000)])});
      if (!signal.aborted && lines.length <= 2000) remember(textCache, index, lines, 12);
    } catch { return; } // The page image is still usable without a text layer.
  }
  if (signal.aborted || !lines.length) return;
  const layer = el("div", {className: "layer"});
  const spans = lines.map(([x, y, w, h, text]) => {
    const span = el("span", {textContent: text + " "});
    span.style.cssText = `left:${x * scale}px;top:${y * scale}px;font-size:${h * scale * 0.85}px`;
    span.dataset.width = w * scale;
    return span;
  });
  for (const span of spans) layer.append(span);
  node.append(layer);
  // Stretch each line to the width of the printed one so selection lines up.
  const natural = spans.map(s => s.offsetWidth);
  spans.forEach((s, n) => { if (natural[n]) s.style.transform = `scaleX(${s.dataset.width / natural[n]})`; });
}

function drawHits(node) {
  const i = +node.dataset.index, {scale} = pageLayout[i];
  node.querySelectorAll(".hit").forEach(h => h.remove());
  for (const hit of hits.filter(h => h.page === i)) {
    const [x, y, w, h] = hit.rect.map(v => v * scale);
    const mark = el("div", { className: "hit" });
    mark.style.cssText = `left:${x}px;top:${y}px;width:${w}px;height:${h}px`;
    node.append(mark);
  }
}

// The page at the top edge of the view is what gets saved. "current" is the page being read,
// which can be the one after it, so restoring from that would jump ahead.
function updateAnchor() {
  anchorPage = pageAt(viewport.scrollTop * scrollScale + PAGE_GAP);
  scrollOffset = pageScrollRatio(anchorPage);
}

function pageScrollRatio(index) {
  const page = pageLayout[index];
  if (!page) return 0;
  const raw = (viewport.scrollTop * scrollScale - page.top) / page.height;
  return Math.max(0, Math.min(1, Math.round(raw * 10000) / 10000));
}

function go(index, offset = 0, silent = false) {
  const page = pageLayout[Math.max(0, Math.min(index, pageLayout.length - 1))];
  if (!page) return;
  viewport.scrollTop = (page.top + offset) / scrollScale;
  track(silent);
  if (!silent) persist();
}

function track(silent = false) {
  if (!book || !pageLayout.length) return;
  const previous = current;
  current = pageAt(viewport.scrollTop * scrollScale + viewport.clientHeight / 3 - PAGE_PADDING);
  if (previous !== current || silent || $("page").valueAsNumber !== current + 1) {
    if (document.activeElement !== $("page")) $("page").value = current + 1;
    if (!seekPreview) updateNavigation(current);
    updateBookmarkButton();
  }
  syncPages();
  if (silent === true || restoring) return;
  updateAnchor();
  clearTimeout(saveTimer);
  saveTimer = setTimeout(persist, 500);
}


function persist() {
  clearTimeout(saveTimer);
  if (!book || restoring) return;
  const z = zoom || 0;
  const ratio = scrollOffset;
  const prevPage = book.progress || 0;
  const prevScroll = clamp01(typeof book.scroll_offset === "number" ? book.scroll_offset : 0);
  const prevZoom = clampZoom(book.zoom);
  if (prevPage === anchorPage && Math.abs(prevScroll - ratio) < 0.001 && Math.abs(prevZoom - z) < 0.001) return;
  book.progress = anchorPage;
  book.scroll_offset = ratio;
  book.zoom = z || null;
  const entry = books.find(x => x.id === book.id);
  if (entry) {
    entry.progress = anchorPage;
    entry.scroll_offset = ratio;
    entry.zoom = z || null;
  }
  unsaved.set(book.id, `page=${anchorPage}&scroll=${ratio.toFixed(4)}&zoom=${z ? z.toFixed(4) : 0}`);
  saveProgress();
}
// Positions not yet stored, newest per book. Sent one at a time so an older one cannot arrive last.
const unsaved = new Map();
let savingProgress = false, saveFailed = false;
const postProgress = (id, qs) => api(`books/${id}/progress?${qs}`, {method:"POST", keepalive:true});
async function saveProgress() {
  if (savingProgress) return;
  savingProgress = true;
  while (unsaved.size) {
    const [id, qs] = unsaved.entries().next().value;
    try {
      await postProgress(id, qs);
      saveFailed = false;
      if (unsaved.get(id) === qs) unsaved.delete(id);
    } catch {
      if (!books.some(b => b.id === id)) { unsaved.delete(id); continue; }
      if (!saveFailed) toast("Could not save reading position. Retrying…", true);
      saveFailed = true;
      await new Promise(done => setTimeout(done, 3000));
    }
  }
  savingProgress = false;
}
addEventListener("pagehide", () => {
  persist();
  for (const [id, qs] of unsaved) postProgress(id, qs).catch(() => {});
});

function updateBookmarkButton() {
  const btn = $("toolbar-bookmark");
  if (!btn) return;
  const marked = !!book && bookmarks.some(b => b.page === current);
  btn.classList.toggle("is-bookmarked", marked);
  btn.title = marked ? `Page ${current + 1} bookmarked · Add bookmark (Ctrl+D / B)` : "Bookmark page (Ctrl+D / B)";
}

function renderBookmarks() {
  const box = $("bookmarks");
  if (!box) return;
  const sorted = [...bookmarks].sort((a, b) => (a.page - b.page) || ((a.id || 0) - (b.id || 0)));
  if (!sorted.length) {
    box.replaceChildren("No bookmarks yet");
    updateBookmarkButton();
    return;
  }
  box.replaceChildren(...sorted.map(bm => el("div", {className: "bookmark-row"},
    el("button", {
      type: "button",
      className: "bookmark-jump",
      title: `Jump to page ${bm.page + 1}`,
      onclick: () => go(bm.page)
    },
      el("small", {}, "p." + (bm.page + 1)),
      el("span", {}, bm.label || ("Page " + (bm.page + 1)))
    ),
    el("button", {
      type: "button",
      className: "bookmark-del",
      title: "Remove bookmark",
      ariaLabel: `Remove bookmark on page ${bm.page + 1}`,
      onclick: () => removeBookmark(bm.id)
    }, icon("close"))
  )));
  updateBookmarkButton();
}

async function loadBookmarks(id) {
  const req = ++bookmarksReq;
  try {
    const res = await fetch(`/api/books/${id}/bookmarks`, {headers: {"X-BookForge": "1"}});
    if (!res.ok) return;
    const data = await res.json();
    if (req !== bookmarksReq || book?.id !== id) return;
    bookmarks = Array.isArray(data) ? data : [];
    renderBookmarks();
  } catch {}
}

function openBookmarkForm() {
  if (!book) return;
  $("side").hidden = false;
  pendingBookmarkPage = current;
  $("bookmark-page-hint").textContent = "p." + (pendingBookmarkPage + 1);
  $("bookmark-label").value = "";
  $("bookmark-form").hidden = false;
  $("bookmark-form").scrollIntoView({block: "nearest"});
  $("bookmark-label").focus();
}

function closeBookmarkForm() {
  const form = $("bookmark-form");
  if (!form) return;
  form.hidden = true;
  $("bookmark-label").value = "";
}

async function addBookmark(page, rawLabel) {
  if (!book) return;
  const id = book.id;
  const label = rawLabel.trim() || `Page ${page + 1}`;
  try {
    const created = await api(`books/${id}/bookmarks?page=${page}&label=${encodeURIComponent(label)}`, {method: "POST"});
    if (book?.id !== id) return;
    if (created && typeof created === "object") bookmarks = [...bookmarks, created];
    closeBookmarkForm();
    renderBookmarks();
    toast(`Bookmarked p.${page + 1}`);
  } catch (error) {
    toast(error.message || "Could not save bookmark", true);
  }
}

async function removeBookmark(bid) {
  if (!book) return;
  const id = book.id;
  try {
    await api(`bookmarks/${bid}`, {method: "DELETE"});
    if (book?.id !== id) return;
    bookmarks = bookmarks.filter(b => b.id !== bid);
    renderBookmarks();
  } catch (error) {
    toast(error.message || "Could not remove bookmark", true);
  }
}

function closeBook() {
  opening++;
  openController?.abort();
  $("opening").hidden = true;
  chapterButton = null;
  chapters = [];
  $("toc").replaceChildren();
  textCache.clear();
  searchCache.clear();
  searching++;
  bookmarksReq++;
  persist();
  if (book) api("books/" + book.id + "/close", {method:"POST"}).catch(() => {});
  restoring = false;
  clearPages();
  pageLayout = [];
  pageStrip.style.width = pageStrip.style.height = "";
  book = null;
  bookmarks = [];
  scrollOffset = 0;
  lastPagesWidth = 0;
  closeBookmarkForm();
  $("title").textContent = "";
  $("reader").hidden = true;
  updateReaderConvertButton();
  updateBookmarkButton();
  if (narrow.matches) sidebar(false);
  drawLibrary();
  refresh();
}
function setZoom(value) {
  updateAnchor();
  const ratio = scrollOffset;
  zoom = value ? Math.max(0.4, Math.min(value, 4)) : 0;
  $("zoom-fit").textContent = zoom ? Math.round(zoom * 100) + "%" : "Fit";
  layout(ratio);
  scrollOffset = ratio;
  clearTimeout(saveTimer);
  saveTimer = setTimeout(persist, 500);
}
$("home").onclick = () => {
  $("filter").value = "";
  $("collection").value = "all";
  closeBook();
};
$("back").onclick = closeBook;
$("toggle-side").onclick = () => {
  $("side").hidden = !$("side").hidden;
  if (!$("side").hidden) {
    chapterButton?.scrollIntoView({block:"nearest"});
    $("query").focus({preventScroll:true});
  }
};
$("toolbar-bookmark").onclick = openBookmarkForm;
$("bookmark-add").onclick = openBookmarkForm;
$("bookmark-cancel").onclick = () => { closeBookmarkForm(); $("pages").focus(); };
$("bookmark-form").onsubmit = e => {
  e.preventDefault();
  addBookmark(pendingBookmarkPage, $("bookmark-label").value);
};
$("bookmark-label").onkeydown = e => {
  if (e.key === "Escape") {
    e.preventDefault();
    e.stopPropagation();
    closeBookmarkForm();
    $("pages").focus();
  }
};
$("zoom-in").onclick = () => setZoom((zoom || 1) * 1.2);
$("zoom-out").onclick = () => setZoom((zoom || 1) / 1.2);
$("zoom-fit").onclick = () => setZoom(0);
$("page").onchange = () => {
  const value = Math.trunc($("page").valueAsNumber);
  $("page").blur();
  go(Number.isFinite(value) ? value - 1 : current);
};
viewport.onscroll = () => {
  if (scrollFrame) return;
  scrollFrame = requestAnimationFrame(() => {
    scrollFrame = 0;
    track();
  });
};
$("search").onsubmit = async event => {
  event.preventDefault();
  const needle = $("query").value.trim(), request = ++searching;
  $("results").textContent = needle ? "Searching…" : "";
  hits = [];
  for (const {node} of mountedPages.values()) node.querySelectorAll(".hit").forEach(hit => hit.remove());
  try {
    const found = needle ? searchCache.get(needle) || await api("books/" + book.id + "/search?q=" + encodeURIComponent(needle)) : [];
    if (request !== searching) return;
    if (needle) remember(searchCache, needle, found, 6);
    hits = found;
    $("results").replaceChildren(...hits.map(hit => el("button", {
      onclick: () => go(hit.page, Math.max(0, hit.rect[1] * pageLayout[hit.page].scale - 100))
    }, el("small", {}, "p." + (hit.page + 1)), hit.text)));
    if (needle && !hits.length) $("results").textContent = "No matches. Scanned pages may have no searchable text.";
    for (const {node} of mountedPages.values()) {
      if (node.querySelector("img")) drawHits(node);
    }
  } catch (error) {
    if (request === searching) $("results").replaceChildren(error.message,
      el("button", {onclick: () => $("search").requestSubmit()}, "Retry search"));
  }
};
$("query").oninput = () => { if (!$("query").value) $("search").requestSubmit(); };
let resizeTimer;
new ResizeObserver(() => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => {
    if (!book) return;
    const width = $("pages").clientWidth;
    if (!width || width === lastPagesWidth) return;
    lastPagesWidth = width;
    layout(scrollOffset);
  }, 160);
}).observe($("pages"));

const palette = $("palette"), command = $("command"), choices = $("choices");
let selected = 0;
function commands() {
  const q = command.value.trim().toLowerCase();
  const options = [
    ["Add books", add, "plus"],
    ["All books", () => $("home").click(), "grid"],
    ...["dark","light","sepia"].map(t => ["Change theme to " + t, () => theme(t, true), "theme"]),
    ...books.filter(b => b.status === "ready").map(b => ["Open " + b.name, () => openBook(b.id), "books"])
  ];
  if (book) {
    const id = book.id;
    const bookCmds = [
      ["Add bookmark here", openBookmarkForm, "bookmark"],
      ["Open bookmarks", () => {
        $("side").hidden = false;
        $("bookmarks-heading").scrollIntoView({block: "start"});
      }, "bookmark"],
      ["Jump to page", () => { $("page").focus(); $("page").select(); }, "contents"],
      ["Convert & export…", () => openConvert(id), "convert"],
      ["Download original", () => downloadOriginal(id), "download"],
      ...exportFormats.map(f => ["Convert to " + f.label, () => { startExport(id, f.id, false); openConvert(id); }, "convert"])
    ];
    options.unshift(...bookCmds);
    const number = q.match(/^(?:(?:jump to )?page\s*)?(\d+)$/);
    if (number) options.unshift(["Jump to page " + number[1], () => go(+number[1] - 1), "contents"]);
  }
  selected = 0;
  choices.replaceChildren(...options.filter(([name]) => name.toLowerCase().includes(q)).map(([name, run, glyph]) =>
    el("button", {onclick:() => { palette.close(); run(); }}, icon(glyph), name)));
  if (!choices.children.length) choices.textContent = "No matches";
  choices.scrollTop = 0;
  choices.firstElementChild?.classList.add("active");
}
$("commands").onclick = () => {
  command.value = "";
  commands();
  palette.showModal();
  command.focus();
};
command.oninput = commands;
command.onkeydown = e => {
  const rows = choices.children;
  if (!rows.length) return;
  if (e.key === "Enter") rows[selected].click();
  if (["ArrowUp", "ArrowDown"].includes(e.key)) {
    e.preventDefault();
    rows[selected].classList.remove("active");
    selected = (selected + (e.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length;
    rows[selected].classList.add("active");
    rows[selected].scrollIntoView({block:"nearest"});
  }
};
palette.onclick = e => { if (e.target === palette) palette.close(); };
addEventListener("keydown", e => {
  if ($("confirm").open) return;
  const mod = e.ctrlKey || e.metaKey, key = e.key.toLowerCase();
  if (mod && key === "k") {
    e.preventDefault();
    if (convertDialog.open) convertDialog.close();
    return palette.open ? palette.close() : $("commands").click();
  }
  if (palette.open || convertDialog.open) return;
  if (mod && key === "b") {
    e.preventDefault();
    return sidebar(document.body.classList.contains("collapsed"), true);
  }
  if (mod && key === "d" && book) {
    e.preventDefault();
    return openBookmarkForm();
  }
  if (mod && key === "f" && book) {
    e.preventDefault();
    $("side").hidden = false;
    $("query").focus();
    $("query").select();
  }
  if (book && e.key === "Escape" && !$("bookmark-form").hidden) {
    e.preventDefault();
    closeBookmarkForm();
    $("pages").focus();
    return;
  }
  if (!book || e.target.matches("input, select, textarea") || mod) return;
  if (e.key === "Escape") closeBook();
  else if (key === "b") { e.preventDefault(); openBookmarkForm(); }
  else if (e.key === "+" || e.key === "=") $("zoom-in").click();
  else if (e.key === "-") $("zoom-out").click();
  else if (e.key === "0") setZoom(0);
  else if (e.key === "ArrowRight") go(current + 1);
  else if (e.key === "ArrowLeft") go(current - 1);
});
refresh();
