// SSA SQL Editor trên PoC: query lưu trên server (/ssa/queries), Run chạy thật bằng danh tính StarRocks của người
// dùng (/ssa/run), lịch sử chạy, định dạng SQL, explorer Workspace/Catalog. Hộp thoại "Share as API" gọi control
// API của DAPI như SSA thật sẽ gọi qua backend của nó với bearer token người dùng:
//   POST /sources/lookup  -> API đã dựng từ query này, SQL đã đổi so với lần chia sẻ chưa
//   POST /analyze         -> bảng đọc, cột trả về, literal nên thành tham số
//   POST /parameterize    -> thay literal đã chọn bằng :param; trả params, giá trị thử, date_range
//   GET  /me/groups       -> nhóm sở hữu người dùng chọn được
//   POST /preview         -> chạy thử đúng như Data API sẽ chạy
//   PUT  /apis/{name}/draft (kèm source) + POST /apis/{name}/publish (kèm owner_group)
"use strict";

let ME = null;
const $ = (q) => document.querySelector(q);
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) if (c !== null && c !== undefined && c !== false) el.append(c instanceof Node ? c : String(c));
  return el;
}
class ApiError extends Error { constructor(status, detail) { super(typeof detail === "string" ? detail : (detail?.message || JSON.stringify(detail))); this.status = status; this.detail = detail; } }
async function api(method, path, body) {
  const opts = { method, headers: { Accept: "application/json" }, credentials: "same-origin" };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  if (method !== "GET" && ME) opts.headers["X-CSRF-Token"] = ME.csrf;
  const r = await fetch("/portal/api" + path, opts);
  if (r.status === 401) { location.href = "/portal/auth/login?next=" + encodeURIComponent("/portal/ssa" + location.hash); throw new ApiError(401, "Not signed in"); }
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new ApiError(r.status, data?.detail ?? data);
  return data;
}
const errText = (e) => e instanceof ApiError ? e.message : String(e);

// ------------------------------------------------------------------ query đã lưu (server) + tab đang mở (trình duyệt)

const pad2 = (n) => String(n).padStart(2, "0");
const stamp = (d = new Date()) => `${d.toTimeString().slice(0, 8)} · ${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
const MIN_DESC = 30;   // = catalog.MIN_DESCRIPTION ở server
const TABS_KEY = "ssa-tabs-v1";
let saved = new Map();   // id -> query trên server (chưa xoá), mới sửa trước
let tabs = [];           // { id | null (chưa lưu), name, sql: bản đã lưu, draft?: nội dung đang sửa, result?: lần chạy cuối }
let cur = null;
const ref = (q) => `query:${q.id}`;
const ssa = (method, path, body) => api(method, "/ssa" + path, body);
const tabFrom = (q) => ({ id: q.id, name: q.name, sql: q.sql });
const blankTab = () => ({ id: null, name: `New Query ${stamp()}`, sql: "" });
const isDirty = (t) => t.draft !== undefined && t.draft !== t.sql;

async function loadSaved() {
  const r = await ssa("GET", "/queries");
  saved = new Map(r.items.map(q => [q.id, q]));
}
function persistTabs() {
  localStorage.setItem(TABS_KEY, JSON.stringify({ active: tabs.indexOf(cur), tabs: tabs.map(t => ({ id: t.id, name: t.name, draft: t.draft })) }));
}
function restoreTabs() {
  let st = null;
  try { st = JSON.parse(localStorage.getItem(TABS_KEY) || "null"); } catch { /* bỏ trạng thái hỏng */ }
  tabs = [];
  for (const t of st?.tabs || []) {
    const q = t.id == null ? null : saved.get(t.id);
    if (t.id != null && !q) continue;               // query đã xoá
    const tab = q ? tabFrom(q) : { id: null, name: t.name, sql: "" };
    if (t.draft !== undefined && t.draft !== tab.sql) tab.draft = t.draft;
    tabs.push(tab);
  }
  if (!tabs.length) { const first = saved.values().next().value; tabs.push(first ? tabFrom(first) : blankTab()); }
  cur = tabs[Math.min(Math.max(st?.active ?? 0, 0), tabs.length - 1)];
}

// ------------------------------------------------------------------ icon (nét kiểu lucide, vẽ bằng SVG)

const ICONS = {
  db: [["ellipse", { cx: 12, cy: 5, rx: 9, ry: 3 }], ["path", { d: "M3 5v14a9 3 0 0 0 18 0V5" }], ["path", { d: "M3 12a9 3 0 0 0 18 0" }]],
  "chevron-left": [["path", { d: "m15 18-6-6 6-6" }]], "chevron-right": [["path", { d: "m9 18 6-6-6-6" }]], "chevron-down": [["path", { d: "m6 9 6 6 6-6" }]],
  search: [["circle", { cx: 11, cy: 11, r: 8 }], ["path", { d: "m21 21-4.3-4.3" }]],
  moon: [["path", { d: "M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z" }]],
  bell: [["path", { d: "M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9" }], ["path", { d: "M10.3 21a1.94 1.94 0 0 0 3.4 0" }]],
  grid: [["rect", { x: 3, y: 3, width: 7, height: 7, rx: 1 }], ["rect", { x: 14, y: 3, width: 7, height: 7, rx: 1 }], ["rect", { x: 14, y: 14, width: 7, height: 7, rx: 1 }], ["rect", { x: 3, y: 14, width: 7, height: 7, rx: 1 }]],
  chart: [["path", { d: "M3 3v18h18" }], ["path", { d: "M18 17V9" }], ["path", { d: "M13 17V5" }], ["path", { d: "M8 17v-3" }]],
  compass: [["circle", { cx: 12, cy: 12, r: 10 }], ["path", { d: "m16.24 7.76-2.12 6.36-6.36 2.12 2.12-6.36 6.36-2.12z" }]],
  terminal: [["rect", { x: 3, y: 3, width: 18, height: 18, rx: 2 }], ["path", { d: "m7 11 2-2-2-2" }], ["path", { d: "M11 13h4" }]],
  "list-tree": [["path", { d: "M21 12h-8" }], ["path", { d: "M21 6H8" }], ["path", { d: "M21 18h-8" }], ["path", { d: "M3 6v4c0 1.1.9 2 2 2h3" }], ["path", { d: "M3 10v6c0 1.1.9 2 2 2h3" }]],
  file: [["path", { d: "M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" }], ["path", { d: "M14 2v4a2 2 0 0 0 2 2h4" }]],
  "file-code": [["path", { d: "M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" }], ["path", { d: "M14 2v4a2 2 0 0 0 2 2h4" }], ["path", { d: "m10 13-2 2 2 2" }], ["path", { d: "m14 17 2-2-2-2" }]],
  history: [["path", { d: "M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" }], ["path", { d: "M3 3v5h5" }], ["path", { d: "M12 7v5l4 2" }]],
  table: [["rect", { x: 3, y: 3, width: 18, height: 18, rx: 2 }], ["path", { d: "M3 9h18" }], ["path", { d: "M3 15h18" }], ["path", { d: "M12 3v18" }]],
  plug: [["path", { d: "M12 22v-5" }], ["path", { d: "M9 8V2" }], ["path", { d: "M15 8V2" }], ["path", { d: "M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z" }]],
  branch: [["path", { d: "M6 3v12" }], ["circle", { cx: 18, cy: 6, r: 3 }], ["circle", { cx: 6, cy: 18, r: 3 }], ["path", { d: "M18 9a9 9 0 0 1-9 9" }]],
  cpu: [["rect", { x: 4, y: 4, width: 16, height: 16, rx: 2 }], ["rect", { x: 9, y: 9, width: 6, height: 6, rx: 1 }], ["path", { d: "M15 2v2M15 20v2M2 15h2M2 9h2M20 15h2M20 9h2M9 2v2M9 20v2" }]],
  layers: [["path", { d: "m12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83Z" }], ["path", { d: "m22 17.65-9.17 4.16a2 2 0 0 1-1.66 0L2 17.65" }], ["path", { d: "m22 12.65-9.17 4.16a2 2 0 0 1-1.66 0L2 12.65" }]],
  users: [["path", { d: "M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2" }], ["circle", { cx: 9, cy: 7, r: 4 }], ["path", { d: "M22 21v-2a4 4 0 0 0-3-3.87" }], ["path", { d: "M16 3.13a4 4 0 0 1 0 7.75" }]],
  template: [["rect", { x: 3, y: 3, width: 18, height: 7, rx: 1 }], ["rect", { x: 3, y: 14, width: 9, height: 7, rx: 1 }], ["rect", { x: 16, y: 14, width: 5, height: 7, rx: 1 }]],
  folder: [["path", { d: "M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" }]],
  copy: [["rect", { x: 8, y: 8, width: 14, height: 14, rx: 2 }], ["path", { d: "M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2" }]],
  home: [["path", { d: "M15 21v-8a1 1 0 0 0-1-1h-4a1 1 0 0 0-1 1v8" }], ["path", { d: "M3 10a2 2 0 0 1 .709-1.528l7-5.999a2 2 0 0 1 2.582 0l7 5.999A2 2 0 0 1 21 10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z" }]],
  star: [["path", { d: "M12 2l3.09 6.26L22 9.27l-5 4.87 1.18 6.88L12 17.77l-6.18 3.25L7 14.14 2 9.27l6.91-1.01L12 2z" }]],
  trash: [["path", { d: "M3 6h18" }], ["path", { d: "M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6" }], ["path", { d: "M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2" }]],
  refresh: [["path", { d: "M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8" }], ["path", { d: "M21 3v5h-5" }], ["path", { d: "M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16" }], ["path", { d: "M8 16H3v5" }]],
  play: [["path", { d: "M6 3l14 9-14 9V3z" }]],
  save: [["path", { d: "M15.2 3a2 2 0 0 1 1.4.6l3.8 3.8a2 2 0 0 1 .6 1.4V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z" }], ["path", { d: "M17 21v-7a1 1 0 0 0-1-1H8a1 1 0 0 0-1 1v7" }], ["path", { d: "M7 3v4a1 1 0 0 0 1 1h7" }]],
  format: [["path", { d: "M21 6H3" }], ["path", { d: "M15 12H3" }], ["path", { d: "M17 18H3" }]],
  download: [["path", { d: "M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" }], ["path", { d: "m7 10 5 5 5-5" }], ["path", { d: "M12 15V3" }]],
  more: [["circle", { cx: 12, cy: 5, r: 1 }], ["circle", { cx: 12, cy: 12, r: 1 }], ["circle", { cx: 12, cy: 19, r: 1 }]],
  x: [["path", { d: "M18 6 6 18" }], ["path", { d: "m6 6 12 12" }]],
  plus: [["path", { d: "M5 12h14" }], ["path", { d: "M12 5v14" }]],
  share: [["path", { d: "M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8" }], ["path", { d: "m16 6-4-4-4 4" }], ["path", { d: "M12 2v13" }]],
  logout: [["path", { d: "M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" }], ["path", { d: "m16 17 5-5-5-5" }], ["path", { d: "M21 12H9" }]],
  chat: [["path", { d: "M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" }]],
  key: [["path", { d: "M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z" }], ["circle", { cx: 16.5, cy: 7.5, r: 0.5 }]],
};
const SVGNS = "http://www.w3.org/2000/svg";
function icon(name) {
  const svg = document.createElementNS(SVGNS, "svg");
  for (const [k, v] of Object.entries({ class: "i", viewBox: "0 0 24 24", fill: "none", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" })) svg.setAttribute(k, v);
  for (const [tag, a] of ICONS[name] || []) { const el = document.createElementNS(SVGNS, tag); for (const [k, v] of Object.entries(a)) el.setAttribute(k, v); svg.append(el); }
  return svg;
}
function fillIcons(root = document) {
  root.querySelectorAll("i[data-i]").forEach(el => { const s = icon(el.dataset.i); if (el.className) s.classList.add(...el.className.split(/\s+/)); el.replaceWith(s); });
}

// ------------------------------------------------------------------ tab + editor (textarea trong suốt phủ lên <pre> tô màu)

function renderTabs() {
  $("#tabs").replaceChildren(...tabs.map(t => h("div", { class: "tab" + (t === cur ? " on" : ""), role: "tab", "aria-selected": String(t === cur),
    title: t.id == null ? `${t.name} · not saved` : t.name, onclick: () => switchTo(t) },
    icon((t.draft ?? t.sql).trim() ? "file-code" : "file"), t.name,
    isDirty(t) ? h("span", { class: "dirty", title: "Unsaved changes" }) : null,
    h("button", { class: "icon-btn x", "aria-label": `Close ${t.name}`, onclick: (e) => { e.stopPropagation(); closeTab(t); } }, icon("x")))));
  $("#tabs .tab.on")?.scrollIntoView({ block: "nearest", inline: "nearest" });
}
let tabTimer;
const renderTabsLater = () => { clearTimeout(tabTimer); tabTimer = setTimeout(() => { keepDraft(); renderTabs(); persistTabs(); }, 250); };
function keepDraft() { if (!cur) return; const v = $("#sql").value; if (v !== cur.sql) cur.draft = v; else delete cur.draft; }
function switchTo(t) {
  if (t !== cur) { keepDraft(); cur = t; loadEditor(); }
  renderTabs(); renderResult(); refreshUses(); renderTree(); persistTabs();
}
function openQuery(q) {
  switchTo(tabs.find(t => t.id === q.id) || tabs[tabs.push(tabFrom(q)) - 1]);
  showEditor();
}
async function closeTab(t) {
  if (t === cur) keepDraft();
  if (isDirty(t) && !await confirmDlg(`Close "${t.name}"?`, "Your unsaved changes will be lost.", "Discard changes")) return;
  dropTab(t);
}
function dropTab(t) {
  const i = tabs.indexOf(t);
  tabs.splice(i, 1);
  if (!tabs.length) tabs.push(blankTab());
  if (t === cur) { cur = null; switchTo(tabs[Math.max(0, i - 1)]); } else { renderTabs(); persistTabs(); }
}
function newTab() { switchTo(tabs[tabs.push(blankTab()) - 1]); showEditor(); $("#sql").focus(); }
function confirmDlg(title, text, okLabel) {
  return new Promise(res => {
    const ok = h("button", { class: "primary" }, okLabel);
    const close = dialog(title, h("div", { class: "dlg-b" }, h("p", {}, text)),
      h("div", { class: "dlg-f" }, h("button", { onclick: () => { close(); res(false); } }, "Cancel"), ok));
    ok.onclick = () => { close(); res(true); };
    ok.focus();
  });
}
const safely = (fn) => async (...a) => { try { await fn(...a); } catch (e) { toast(errText(e), "bad"); } };

// ------------------------------------------------------------------ lưu

function applySaved(t, q) {
  saved.delete(q.id); saved = new Map([[q.id, q], ...saved]);
  Object.assign(t, { id: q.id, name: q.name, sql: q.sql });
  delete t.draft;
  if (t === cur) { syncEditor(); refreshUses(); }
  renderTabs(); renderTree(); persistTabs();
}
async function saveCurrent() {
  keepDraft();
  if (cur.id == null) return saveAs(true);
  applySaved(cur, await ssa("PUT", `/queries/${cur.id}`, { sql: cur.draft ?? cur.sql }));
  toast("Saved");
}
function saveAs(inPlace = false) {
  keepDraft();
  const t = cur, sql = t.draft ?? t.sql;
  return new Promise(res => ask(inPlace ? "Save query" : "Save as new query",
    [{ name: "name", label: "Name", value: inPlace ? t.name : `${t.name} copy` }], "Save", async (v) => {
      const q = await ssa("POST", "/queries", { name: v.name, sql });
      if (inPlace) applySaved(t, q);
      else { saved = new Map([[q.id, q], ...saved]); switchTo(tabs[tabs.push(tabFrom(q)) - 1]); }
      toast(`Saved "${q.name}"`); res(q);
    }));
}
function renameQuery(t) {
  if (t.id == null) return saveAs(true);
  ask("Rename query", [{ name: "name", label: "Name", value: t.name }], "Rename", async (v) => {
    const q = await ssa("PUT", `/queries/${t.id}`, { name: v.name });
    t.name = q.name; saved.set(q.id, { ...saved.get(q.id), name: q.name });
    renderTabs(); renderTree(); persistTabs();
  });
}
async function toggleFavorite(q) {
  const r = await ssa("PUT", `/queries/${q.id}`, { favorite: !q.favorite });
  saved.set(r.id, { ...saved.get(r.id), favorite: r.favorite });
  renderTree(); toast(r.favorite ? "Added to Favorites" : "Removed from Favorites");
}
async function trashQuery(id) {
  const q = saved.get(id);
  if (!q || !await confirmDlg(`Move "${q.name}" to Trash?`, "You can restore it from Trash.", "Move to Trash")) return;
  await ssa("DELETE", `/queries/${id}`);
  saved.delete(id);
  const t = tabs.find(x => x.id === id);
  if (t) dropTab(t);
  trash = null; renderTree(); toast(`Moved "${q.name}" to Trash`);
}

// ------------------------------------------------------------------ chạy SQL + kết quả

// Câu lệnh chứa con trỏ khi editor có nhiều câu (tách theo ; nằm ngoài chuỗi và comment).
function statementAt(text, pos) {
  const re = /--[^\n]*|\/\*[\s\S]*?\*\/|'(?:[^'\\]|''|\\.)*'|"(?:[^"\\]|\\.)*"|`[^`]*`|;/g;
  const parts = []; let start = 0, m;
  while ((m = re.exec(text))) if (m[0] === ";") { parts.push([start, m.index]); start = m.index + 1; }
  parts.push([start, text.length]);
  const real = parts.filter(([a, b]) => text.slice(a, b).replace(/--[^\n]*|\/\*[\s\S]*?\*\//g, "").trim());
  if (real.length <= 1) return text;
  const hit = real.find(([a, b]) => pos >= a && pos <= b + 1) || real.filter(([a]) => a <= pos).pop() || real[0];
  return text.slice(hit[0], hit[1]);
}
let running = false;
async function runSql(mode = "auto") {
  if (running) return;
  const ta = $("#sql"), v = ta.value;
  const sel = v.slice(ta.selectionStart, ta.selectionEnd);
  const sql = (mode === "all" ? v : sel.trim() ? sel : statementAt(v, ta.selectionStart)).trim();
  if (!sql) return toast("Nothing to run", "bad");
  const t = cur, limit = Number($("#limit").value);
  running = true; $("#run").disabled = true;
  t.result = { running: true, sql, started: Date.now() }; renderResult();
  try { t.result = { ...await ssa("POST", "/run", { sql, limit, query_id: t.id ?? undefined }), sql, limit, at: new Date() }; }
  catch (e) { t.result = { ok: false, error: errText(e), sql }; }
  finally { running = false; $("#run").disabled = false; }
  if (t === cur) renderResult();
}
const NUM_TYPES = /int|long|short|tiny|decimal|double|float|newdecimal/;
function renderResult() {
  const box = $("#results"), r = cur?.result;
  $("#export").disabled = !(r?.ok && r.rows.length);
  box.hidden = !r;
  if (!r) return;
  const head = h("div", { class: "res-head" });
  const close = h("button", { class: "icon-btn", "aria-label": "Close results", title: "Close results", onclick: () => { delete cur.result; renderResult(); } }, icon("x"));
  if (r.running) {
    head.append(h("span", { class: "spin" }), h("b", {}, "Running…"), h("span", { class: "grow" }));
    return box.replaceChildren(resizer(), head, h("div", { class: "res-body" }));
  }
  if (!r.ok) {
    head.append(h("span", { class: "err" }, "✕ Failed"), r.code ? h("code", {}, r.code) : "", r.ms ? `${fmtMs(r.ms)}` : "", h("span", { class: "grow" }), close);
    return box.replaceChildren(resizer(), head, h("div", { class: "res-body" }, h("pre", { class: "res-err" }, r.error)));
  }
  head.append(h("span", { class: "ok" }, "✓"), h("b", {}, `${fmtN(r.rows.length)} ${r.rows.length === 1 ? "row" : "rows"}`),
    r.truncated ? h("span", { class: "warn-t", title: "Raise LIMIT or narrow the query to see more" }, `limited to ${fmtN(r.limit)}`) : "",
    h("span", {}, fmtMs(r.ms)), h("span", {}, r.at.toLocaleTimeString("en-GB")), h("span", { class: "grow" }),
    h("button", { class: "ghost sm", onclick: exportCsv }, icon("download"), "CSV"), close);
  const num = r.columns.map(c => NUM_TYPES.test(c.type));
  const table = h("table", {}, h("thead", {}, h("tr", {}, h("th", { class: "rn" }, "#"), r.columns.map(c => h("th", { title: c.type }, c.name, h("span", { class: "t" }, c.type))))),
    h("tbody", {}, r.rows.map((row, i) => h("tr", {}, h("td", { class: "rn" }, i + 1),
      row.map((v, j) => v === null ? h("td", { class: num[j] ? "null num" : "null" }, "NULL") : h("td", { class: num[j] ? "num" : null, title: String(v).length > 40 ? String(v) : null }, typeof v === "object" ? JSON.stringify(v) : String(v)))))));
  box.replaceChildren(resizer(), head, h("div", { class: "res-body" }, r.rows.length ? table : h("p", { class: "hint pad" }, "The query returned no rows.")));
}
function resizer() {
  const bar = h("div", { class: "res-resize", role: "separator", "aria-orientation": "horizontal", title: "Drag to resize" });
  bar.addEventListener("pointerdown", (e) => {
    const box = $("#results"), start = e.clientY, h0 = box.getBoundingClientRect().height;
    const max = $(".editor").getBoundingClientRect().height - 220;
    bar.setPointerCapture(e.pointerId);
    const move = (ev) => { box.style.flexBasis = `${Math.min(max, Math.max(120, h0 + start - ev.clientY))}px`; };
    bar.addEventListener("pointermove", move);
    bar.addEventListener("pointerup", () => bar.removeEventListener("pointermove", move), { once: true });
  });
  return bar;
}
function exportCsv() {
  const r = cur?.result;
  if (!r?.ok) return;
  const cell = (v) => v === null ? "" : /[",\n\r]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v);
  const text = [r.columns.map(c => cell(c.name)).join(","), ...r.rows.map(row => row.map(v => cell(typeof v === "object" && v !== null ? JSON.stringify(v) : v)).join(","))].join("\r\n");
  download(`${slug(cur.name)}.csv`, "﻿" + text, "text/csv");
}

// ------------------------------------------------------------------ format, lịch sử

async function formatSql() {
  const ta = $("#sql");
  const r = await ssa("POST", "/format", { sql: ta.value });
  ta.focus(); ta.select();
  if (!document.execCommand("insertText", false, r.sql)) ta.value = r.sql;   // giữ Ctrl+Z
  ta.setSelectionRange(0, 0); syncEditor(); renderTabsLater();
}
async function showHistory() {
  const r = await ssa("GET", "/history?limit=200");
  const rows = r.items.map(x => h("tr", {},
    h("td", { class: "nowrap" }, fmtT(x.ts)),
    h("td", {}, x.query_name || h("span", { class: "hint" }, "—")),
    h("td", { class: "sqlcell", title: x.sql }, x.sql.replace(/\s+/g, " ").slice(0, 140)),
    h("td", {}, x.status === "ok" ? h("span", { class: "pill good" }, "Succeeded") : h("span", { class: "pill bad", title: x.error || "" }, "Failed")),
    h("td", { class: "num" }, x.status === "ok" ? fmtN(x.rows) : ""), h("td", { class: "num nowrap" }, fmtMs(x.ms)),
    h("td", {}, h("button", { class: "ghost sm", onclick: () => {
      close();
      const t = blankTab(); t.name = x.query_name ? `${x.query_name} · ${fmtT(x.ts)}` : `History · ${fmtT(x.ts)}`; t.draft = x.sql;
      switchTo(tabs[tabs.push(t) - 1]); loadEditor(); showEditor();
    } }, "Open"))));
  const close = dialog("Query history", h("div", { class: "dlg-b" },
    rows.length ? h("div", { class: "tbl tall" }, h("table", {}, h("thead", {}, h("tr", {}, ["Time", "Query", "SQL", "Status", "Rows", "Duration", ""].map(c => h("th", {}, c)))), h("tbody", {}, rows)))
      : h("p", { class: "hint" }, "You have not run any queries yet.")),
    h("div", { class: "dlg-f" }, h("span", { class: "grow" }, "Your last 200 runs"), h("button", { onclick: () => close() }, "Close")), { wide: true });
}

// ------------------------------------------------------------------ explorer: Workspace (query của tôi) | Catalog

let exMode = "ws", trash = null, catalog = null;
const expanded = { home: true, fav: true, trash: false };
const colCache = new Map();
function showEditor() { if (/^#\/(admin|apis|catalog|my-apis|my-exports)/.test(location.hash)) location.hash = "#/"; }
async function renderTree() {
  const el = $("#tree"), q = $("#ex-q").value.trim().toLowerCase();
  const match = (s) => !q || s.toLowerCase().includes(q);
  if (exMode === "cat") return renderCatalog(el, match);
  const leaf = (x, actions) => h("div", { class: "node leaf" + (cur?.id === x.id ? " on" : ""), title: `${x.name} · updated ${fmtT(x.updated_at)}`,
      onclick: () => openQuery(x) }, icon("file-code"), h("span", { class: "label" }, x.name), actions);
  const group = (key, ico, cls, label, items, render) => {
    const head = h("div", { class: "node", "aria-expanded": String(expanded[key]), onclick: () => { expanded[key] = !expanded[key]; renderTree(); } },
      icon(expanded[key] || q ? "chevron-down" : "chevron-right"), icon(ico), h("span", { class: "label" }, label), items ? h("span", { class: "count" }, items.length) : "");
    head.children[1].classList.add(cls);
    return [head, (expanded[key] || q) && items ? h("div", { class: "kids" }, items.length ? items.map(render) : h("div", { class: "muted" }, q ? "No matches" : "Empty")) : ""];
  };
  const mine = [...saved.values()].filter(x => match(x.name) || match(x.sql));
  const favs = mine.filter(x => x.favorite);
  if (expanded.trash && !trash) safely(async () => { trash = (await ssa("GET", "/queries/trash")).items; renderTree(); })();
  const star = (x) => h("button", { class: "icon-btn act" + (x.favorite ? " fav" : ""), "aria-label": x.favorite ? "Remove from Favorites" : "Add to Favorites",
    title: x.favorite ? "Remove from Favorites" : "Add to Favorites", onclick: (e) => { e.stopPropagation(); safely(toggleFavorite)(x); } }, icon("star"));
  el.replaceChildren(
    ...group("home", "home", "ico-red", "My queries", mine, x => leaf(x, star(x))),
    h("div", { class: "tree-sep" }), h("div", { class: "tree-h" }, "Shortcuts"),
    ...group("fav", "star", "ico-gold", "Favorites", favs, x => leaf(x, star(x))),
    ...group("trash", "trash", "ico-mute", "Trash", trash && trash.filter(x => match(x.name)), x => h("div", { class: "node leaf deleted", title: `Deleted ${fmtT(x.deleted_at)}` },
      icon("file"), h("span", { class: "label" }, x.name),
      h("button", { class: "ghost sm", onclick: safely(async (e) => {
        e.stopPropagation();
        const r = await ssa("POST", `/queries/${x.id}/restore`);
        saved = new Map([[r.id, r], ...saved]); trash = null; renderTree(); toast(`Restored "${r.name}"`);
      }) }, "Restore"))));
}
async function renderCatalog(el, match) {
  if (!catalog) {
    el.replaceChildren(h("div", { class: "muted" }, "Loading tables you can read…"));
    try { catalog = (await ssa("GET", "/catalog")).schemas; }
    catch (e) { return el.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    if (exMode !== "cat") return;
  }
  const insert = (text) => { const ta = $("#sql"); ta.focus(); ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, "end"); syncEditor(); renderTabsLater(); };
  el.replaceChildren(...catalog.filter(s => !s.error).flatMap(s => {
    const tables = s.tables.filter(t => match(t) || match(`${s.schema}.${t}`));
    if (!tables.length && !match(s.schema)) return [];
    const key = "s:" + s.schema, shown = expanded[key] ?? true;
    return [h("div", { class: "node", onclick: () => { expanded[key] = !shown; renderTree(); } }, icon(shown ? "chevron-down" : "chevron-right"), icon("db"),
        h("span", { class: "label" }, s.schema), h("span", { class: "count" }, s.tables.length)),
      shown ? h("div", { class: "kids" }, !tables.length ? h("div", { class: "muted" }, "No tables") :
        tables.map(t => {
          const full = `${s.schema}.${t}`, tk = "t:" + full, cols = colCache.get(full);
          return [h("div", { class: "node leaf", title: "Double-click to insert", onclick: () => {
              expanded[tk] = !expanded[tk];
              if (expanded[tk] && !cols) safely(async () => { colCache.set(full, (await ssa("GET", `/catalog/columns?table=${encodeURIComponent(full)}`)).columns); renderTree(); })();
              renderTree();
            }, ondblclick: () => insert(full) }, icon("table"), h("span", { class: "label" }, t)),
            expanded[tk] ? h("div", { class: "kids" }, cols ? cols.map(c => h("div", { class: "node leaf col", title: "Double-click to insert", ondblclick: () => insert(c.name) },
              h("span", { class: "label" }, c.name), h("span", { class: "col-type" }, c.type))) : h("div", { class: "muted" }, "Loading…")) : ""];
        })) : ""];
  }));
  if (!el.childElementCount) el.append(h("div", { class: "muted" }, "No matches"));
}
function setExplorer(mode) {
  exMode = mode;
  $("#ex-ws").classList.toggle("on", mode === "ws"); $("#ex-cat").classList.toggle("on", mode === "cat");
  $("#ex-q").placeholder = mode === "ws" ? "Search workspace..." : "Search tables...";
  $(".explorer").classList.remove("mini");
  renderTree();
}

const KW = new Set(("SELECT FROM WHERE AND OR NOT IN IS NULL AS CASE WHEN THEN ELSE END WITH GROUP BY ORDER HAVING LIMIT OFFSET JOIN LEFT RIGHT " +
  "INNER OUTER FULL CROSS ON USING UNION ALL DISTINCT BETWEEN LIKE ILIKE EXISTS ASC DESC OVER PARTITION ROWS RANGE GROUPING SETS ROLLUP CUBE " +
  "INSERT INTO VALUES UPDATE SET DELETE CREATE TABLE VIEW DROP ALTER TRUE FALSE INTERVAL CAST FOR").split(" "));
const KW_NOT_FN = new Set(["IN", "AS", "AND", "OR", "NOT", "EXISTS", "OVER", "ON", "VALUES", "SETS", "USING", "INTO", "FROM", "WHERE", "SELECT", "WHEN", "THEN"]);
const esc = (s) => s.replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
function highlight(sql) {
  const re = /(--[^\n]*|\/\*[\s\S]*?\*\/)|('(?:[^']|'')*'?)|(\b\d+(?:\.\d+)?\b)|([A-Za-z_][A-Za-z0-9_]*)/g;
  let out = "", last = 0, m;
  while ((m = re.exec(sql))) {
    out += esc(sql.slice(last, m.index)); last = re.lastIndex;
    const [t, com, str, num, word] = m;
    let cls = com ? "c" : str ? "s" : num ? "n" : "";
    if (word) {
      const up = word.toUpperCase(), isCall = /^\s*\(/.test(sql.slice(last));
      cls = isCall && !KW_NOT_FN.has(up) ? "f" : KW.has(up) ? "k" : "";
    }
    out += cls ? `<span class="${cls}">${esc(t)}</span>` : esc(t);
  }
  return out + esc(sql.slice(last)) + "\n";
}
const LH = 21, PAD = 12;
function syncEditor() {
  const ta = $("#sql"), v = ta.value;
  $("#hl").innerHTML = highlight(v);   // nội dung đã escape
  const n = v.split("\n").length, before = v.slice(0, ta.selectionStart).split("\n");
  const line = before.length, col = before[before.length - 1].length + 1;
  const g = $("#gutter");
  if (g.childElementCount !== n) g.replaceChildren(...Array.from({ length: n }, (_, i) => h("div", {}, i + 1)));
  [...g.children].forEach((d, i) => d.classList.toggle("on", i === line - 1));
  $("#pos").textContent = `Line ${line}, column ${col}`;
  const kind = (v.match(/^\s*(?:--[^\n]*\n\s*)*([A-Za-z]+)/) || [])[1]?.toUpperCase();
  $("#kind").textContent = (kind ? (["SELECT", "WITH", "SHOW", "DESC", "DESCRIBE", "EXPLAIN"].includes(kind) ? `Read-only · ${kind}` : kind) : "")
    + (v !== cur.sql ? " · Unsaved" : "");
  syncScroll(line);
}
function syncScroll(line) {
  const ta = $("#sql");
  $("#hl").style.transform = `translate(${-ta.scrollLeft}px, ${-ta.scrollTop}px)`;
  $("#gutter").scrollTop = ta.scrollTop;
  if (line === undefined) line = ta.value.slice(0, ta.selectionStart).split("\n").length;
  $("#curline").style.top = `${PAD + (line - 1) * LH - ta.scrollTop}px`;
}
function loadEditor() { const ta = $("#sql"); ta.value = cur.draft ?? cur.sql; ta.scrollTop = ta.scrollLeft = 0; ta.setSelectionRange(0, 0); syncEditor(); }
let usesSeq = 0;
async function refreshUses() {
  const el = $("#uses"), seq = ++usesSeq;
  if (cur.id == null) { el.textContent = "Not saved"; return; }
  el.textContent = "0 dashboards use this query";
  try {
    const r = await api("POST", "/sources/lookup", { system: "ssa", ref: ref(cur), sql: cur.sql });
    if (seq !== usesSeq) return;
    const items = r.items;
    el.replaceChildren("0 dashboards", items.length ? " · " : "", items.length ? h("a", { title: items.map(i => i.path).join(", "), onclick: () => openShare() }, `${items.length} API${items.length > 1 ? "s use" : " uses"} this query`) : "",
      items.some(i => i.sql_changed) ? h("span", { class: "changed" }, " · query changed since last share") : "");
  } catch { /* người không có quyền api.read: giữ dòng mặc định */ }
}

// ------------------------------------------------------------------ hộp thoại

const STEPS = ["Data and parameters", "API details", "Test", "Publish"];
// Vòng đời đặt trên trang API: bản mới giữ nguyên (DAPI tự chép từ bản đang chạy)
function runtimeNote(pub) {
  return pub.stability === "deprecated" ? `\nThe API stays deprecated${pub.sunset ? ` until ${pub.sunset}` : ""}. Change this on the API page.` : "";
}
function slug(s) { return s.normalize("NFD").replace(/[̀-ͯ]/g, "").replace(/đ/gi, "d").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").replace(/^(\d)/, "q_$1") || "query"; }
const TYPE_LABEL = (p) => p.format === "yyyymmdd" ? "date · yyyymmdd" : ({ date: "date", datetime: "datetime", int: "integer", float: "decimal", str: "string" }[p.type] || p.type);

async function openShare() {
  keepDraft();
  if (cur.id == null) { toast("Save the query before sharing it"); return saveAs(true); }
  if (isDirty(cur)) await saveCurrent();   // chia sẻ đúng bản đã lưu
  const w = { q: cur, step: 0, picks: {}, info: {} };
  const root = $("#modal-root");
  const body = h("div", { class: "dlg-b" }), foot = h("div", { class: "dlg-f" }), stepsEl = h("div", { class: "steps" });
  const close = () => { root.replaceChildren(); refreshUses(); };
  root.replaceChildren(h("div", { class: "back" }, h("div", { class: "dlg", role: "dialog", "aria-modal": "true" },
    h("div", { class: "dlg-h" }, h("h2", {}, `Share "${cur.name}" as API`), stepsEl), body, foot)));
  const setStep = (i) => { w.step = i; stepsEl.replaceChildren(...STEPS.map((s, j) => h("div", { class: "step" + (j === i ? " on" : j < i ? " done" : "") }, `${j + 1}. ${s}`))); };
  const busy = (msg) => body.replaceChildren(h("p", { class: "hint" }, msg));
  const footer = (...btns) => foot.replaceChildren(h("span", { class: "grow" }), h("button", { onclick: close }, "Close"), ...btns);
  const guard = (fn) => async (ev) => { const b = ev?.target; if (b) b.disabled = true; try { await fn(); } catch (e) { body.prepend(h("div", { class: "callout bad" }, "✕ ", errText(e))); } finally { if (b) b.disabled = false; } };

  // ---- Bước 1: dữ liệu + tham số
  async function step1() {
    setStep(0); busy("Analyzing SQL…"); footer();
    const [look, an] = await Promise.all([api("POST", "/sources/lookup", { system: "ssa", ref: ref(cur), sql: cur.sql }), api("POST", "/analyze", { sql: cur.sql })]);
    w.existing = look.items; w.an = an;
    w.mode = w.mode || (look.items.length ? "update" : "new"); w.target = w.target || look.items[0]?.name;
    const parts = [];
    if (look.items.length) {
      const sel = h("select", { onchange: (e) => { const v = e.target.value; w.mode = v === "__new" ? "new" : "update"; w.target = v === "__new" ? null : v; } },
        look.items.map(i => h("option", { value: i.name, selected: i.name === w.target }, `Update ${i.name} · ${i.path} · v${i.published_version ?? "–"}`)), h("option", { value: "__new", selected: w.mode === "new" }, "Create a new API"));
      parts.push(h("div", { class: "callout info" }, `This query is already shared as ${look.items.length} API${look.items.length > 1 ? "s" : ""}. `,
        look.items.some(i => i.sql_changed) ? "The SQL has changed since then. " : "The SQL is unchanged. ", h("div", { class: "row" }, sel)));
    }
    if (!an.ok) {
      body.replaceChildren(...parts, h("div", { class: "callout bad" }, "✕ The SQL failed with your permissions: ", an.error));
      return footer();
    }
    if (an.objects_error) parts.push(h("div", { class: "callout bad" }, "✕ ", an.objects_error));
    parts.push(h("div", { class: "callout good" }, `✓ SQL is valid · ${an.columns.length} columns`),
      h("div", {}, "Reads ", (an.objects || []).map(o => h("code", {}, o))));
    parts.push(h("h3", {}, "Parameters"));
    if (!an.suggestions.length) parts.push(h("p", { class: "hint" }, "No literals found in WHERE. The API will take no parameters."));
    else {
      parts.push(h("p", { class: "hint" }, "Selected literals become API parameters. Current values are used for the test run."));
      parts.push(h("div", { class: "tbl" }, h("table", {}, h("tr", {}, h("th", {}, ""), h("th", {}, "Condition"), h("th", {}, "Parameter"), h("th", {}, "Type"), h("th", {}, "Test value")),
        an.suggestions.map(s => {
          const p = w.picks[s.id] ||= { on: true, name: s.name };
          return h("tr", {}, h("td", {}, h("input", { type: "checkbox", checked: p.on, onchange: (e) => p.on = e.target.checked })),
            h("td", {}, h("code", {}, `${s.column} ${{ gte: ">=", gt: ">", lte: "<=", lt: "<", eq: "=", neq: "<>", between: "BETWEEN" }[s.op] || s.op} ${s.text}`)),
            h("td", {}, h("input", { value: p.name, size: 16, oninput: (e) => p.name = e.target.value.trim() })),
            h("td", {}, TYPE_LABEL(s)), h("td", {}, String(s.sample)));
        }))));
    }
    if (an.params.length) parts.push(h("p", { class: "hint" }, "Existing parameters: ", an.params.map(p => h("code", {}, ":" + p.name))));
    body.replaceChildren(...parts);
    footer(h("button", { class: "primary", onclick: guard(toStep2) }, "Next"));
  }
  async function toStep2() {
    const picks = w.an.suggestions.filter(s => w.picks[s.id]?.on).map(s => ({ id: s.id, name: w.picks[s.id].name }));
    let sql = cur.sql, params = {}, test = {}, dateRange = null;
    if (picks.length) {
      const r = await api("POST", "/parameterize", { sql: cur.sql, picks });
      ({ sql, params, test_params: test, date_range: dateRange } = r);
    }
    for (const p of w.an.params) params[p.name] ||= { type: p.type, required: true };
    const types = Object.fromEntries(Object.entries(params).map(([n, p]) => [n, p.format ? `${p.type}:${p.format}` : p.type]));
    const an2 = await api("POST", "/analyze", { sql, param_types: types });
    if (!an2.ok) throw new ApiError(400, "The parameterized SQL failed: " + an2.error);
    Object.assign(w, { sql, params, test, dateRange, response: Object.fromEntries(an2.columns.map(c => [c.name, c.type])),
      suggestedKey: an2.suggested_key || [] });
    await step2();
  }

  // ---- Bước 2: thông tin
  async function step2() {
    setStep(1); busy("Loading…");
    const [g, cur_] = await Promise.all([api("GET", "/me/groups"), w.mode === "update" ? api("GET", `/apis/${w.target}`) : null]);
    const pub = cur_?.published?.spec || {};
    w.users = (cur_?.users || []).map(u => u.username);           // người dùng đã được duyệt gọi API này
    w.visible ??= cur_ ? cur_.api.visible !== false : true;      // hiện trong danh mục API
    const i = w.info = Object.keys(w.info).length ? w.info : {
      name: w.mode === "update" ? w.target : slug(cur.name), summary: pub.summary || cur.name, description: pub.description || "",
      owner_group: cur_?.api?.owner_group || g.groups[0] || "", pii: (pub.tags || []).includes("PII.Sensitive"),
      max_days: pub.max_date_range_days || 62, cache: pub.cache_ttl_sec ?? 300, max_limit: pub.max_limit || 5000,
      timeout: pub.timeout_sec ?? ME.share_defaults?.timeout_sec ?? 60,
      // Khóa phân trang (bắt buộc): bản đang chạy giữ nguyên; API mới lấy đề xuất của server (cột id, các cột
      // GROUP BY, câu một dòng), người đăng sửa được
      pag_keys: pub.pagination ? [].concat(pub.pagination.key) : [...(w.suggestedKey || [])],
    };
    i.pag_keys = i.pag_keys.filter(c => c in w.response);   // SQL đổi cột thì bỏ khóa không còn
    i.path ||= pub.path || `/v1/ssa/${i.name.replace(/_/g, "-")}`;
    const inp = (k, attrs = {}) => h("input", { value: i[k], oninput: (e) => i[k] = attrs.type === "number" ? Number(e.target.value) : e.target.value, ...attrs });
    body.replaceChildren(
      w.mode === "update" ? h("div", { class: "callout info" }, `Updating ${w.target}. The new version replaces the live one.`,
        runtimeNote(pub)) : "",
      h("div", { class: "grid" },
        h("label", { class: "field" }, h("span", {}, "API name"), inp("name", { disabled: w.mode === "update", pattern: "[a-z][a-z0-9_]*" })),
        h("label", { class: "field" }, h("span", {}, "Path"), inp("path")),
        h("label", { class: "field full" }, h("span", {}, "Summary"), inp("summary")),
        h("label", { class: "field full" }, h("span", {}, "Description"), h("textarea", { rows: 3, oninput: (e) => i.description = e.target.value }, i.description),
          h("span", { class: "hint" }, `Shown in the API catalog. Say what the data is, how it is filtered and what one row means (at least ${MIN_DESC} characters). Users never see the SQL.`)),
        h("label", { class: "field" }, h("span", {}, "Sensitive data"), h("span", { class: "row" }, h("input", { type: "checkbox", checked: i.pii, onchange: (e) => i.pii = e.target.checked }), "Contains PII")),
        w.dateRange ? h("label", { class: "field" }, h("span", {}, `Max date range in days · ${w.dateRange.join(" → ")}`), inp("max_days", { type: "number", min: 1 })) : "",
        h("label", { class: "field" }, h("span", {}, "Cache TTL, seconds"), inp("cache", { type: "number", min: 0 })),
        h("label", { class: "field" }, h("span", {}, "Max rows per call"), inp("max_limit", { type: "number", min: 1 })),
        h("label", { class: "field" }, h("span", {}, "Timeout, seconds"), inp("timeout", { type: "number", min: 2, max: 300 }),
          h("span", { class: "hint" }, "Each call runs as the calling user, with that user's own data access.")),
        pagField()));
    footer(h("button", { onclick: guard(step1) }, "Back"), h("button", { class: "primary", onclick: guard(step3) }, "Next"));
  }
  // Phân trang: Data API tự bọc SQL theo các cột khóa (không phải sửa SQL). Thứ tự khóa = thứ tự cột trong SQL.
  function pagField() {
    const i = w.info, manual = /(^|[^:\w]):_after\b/.test(w.sql);
    const hint = h("span", { class: "hint" });
    const draw = () => hint.replaceChildren(i.pag_keys.length
      ? `Callers read every row page by page with next_cursor, ordered by ${i.pag_keys.join(", ")}. The combination must be unique and never NULL, for example an ID or the GROUP BY columns.`
      : `Required. Every API returns its rows page by page: pick the column(s) that identify a row, unique and never NULL (an ID, or the GROUP BY columns).`);
    const toggle = (c, on) => {
      const set = new Set(i.pag_keys); on ? set.add(c) : set.delete(c);
      i.pag_keys = Object.keys(w.response).filter(x => set.has(x)); draw();
    };
    draw();
    return h("div", { class: "field full" }, h("span", {}, manual ? "Pagination key · the SQL filters on :_after, pick one column" : "Pagination key"),
      h("div", { class: "row wrap" }, Object.keys(w.response).map(c => h("label", { class: "row" },
        h("input", { type: "checkbox", checked: i.pag_keys.includes(c), onchange: (e) => toggle(c, e.target.checked) }), h("code", {}, c)))),
      hint);
  }
  // Giống catalog.catalog_problem ở server: API hiện trong danh mục cần tiêu đề (khác tên) + mô tả đủ dài
  function catalogProblem() {
    const i = w.info, norm = (x) => String(x || "").toLowerCase().replace(/[\s_\-]+/g, "");
    const sum = (i.summary || "").trim(), desc = (i.description || "").trim(), probs = [];
    if (sum.length < 5 || norm(sum) === norm(i.name)) probs.push("a summary (title) that is not just the API name");
    if (desc.length < MIN_DESC || [norm(i.name), norm(sum)].includes(norm(desc))) probs.push(`a description of at least ${MIN_DESC} characters`);
    return probs.length ? `To show this API in the catalog, go back to step 2 (Details) and add ${probs.join(" and ")}. Or untick "Show in the API catalog".` : null;
  }
  function spec() {
    const i = w.info;
    const s = { name: i.name, path: i.path, group: "ssa", owner: i.owner_group, summary: i.summary, description: i.description || undefined,
      tags: i.pii ? ["PII.Sensitive"] : [], cache_ttl_sec: Number(i.cache) || 0, default_limit: Math.min(1000, Number(i.max_limit)), max_limit: Number(i.max_limit),
      params: w.params, response: w.response, sql: w.sql, timeout_sec: Number(i.timeout) || 60 };
    if (w.dateRange) { s.date_range = w.dateRange; s.max_date_range_days = Number(i.max_days); }
    if (i.pag_keys?.length) s.pagination = { key: i.pag_keys.length === 1 ? i.pag_keys[0] : i.pag_keys };
    return s;
  }

  // ---- Bước 3: chạy thử
  async function step3() {
    if (!/^[a-z][a-z0-9_]*$/.test(w.info.name)) throw new ApiError(400, "API name may contain only lowercase letters, digits and underscores");
    if (!w.info.pag_keys?.length) throw new ApiError(400, "Pick a pagination key: the column(s) that identify a row, unique and never NULL (an ID, or the GROUP BY columns)");
    setStep(2);
    const out = h("div", {});
    const testInputs = Object.entries(w.params).map(([n, p]) => h("label", { class: "field" }, h("span", {}, `${n} · ${TYPE_LABEL(p)}`),
      h("input", { value: w.test[n] ?? "", type: p.type === "date" ? "date" : "text", oninput: (e) => w.test[n] = e.target.value })));
    let sqlHtml = w.sql.replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
    for (const n of Object.keys(w.params)) sqlHtml = sqlHtml.replaceAll(":" + n, `<mark>:${n}</mark>`);
    const pre = h("pre", { class: "sql" }); pre.innerHTML = sqlHtml;
    body.replaceChildren(h("h3", {}, "SQL"), pre, testInputs.length ? h("div", { class: "grid" }, testInputs) : "", out);
    const run = async (cursor = null, page = 1) => {
      out.replaceChildren(h("p", { class: "hint" }, "Running…"));
      const s = spec();
      const r = await api("POST", "/preview", { spec: s, params: { ...w.test, limit: s.default_limit, ...(cursor ? { cursor } : {}) } });
      const b = r.body || {};
      if (r.status !== 200) { w.tested = false; const e = b.error || {}; out.replaceChildren(h("div", { class: "callout bad" }, `✕ HTTP ${r.status} ${e.code || ""}: ${e.message || ""}`, e.cause ? h("div", { class: "hint" }, e.cause) : "", e.details ? h("pre", { class: "sql" }, JSON.stringify(e.details, null, 2)) : "")); return; }
      w.tested = true;
      const cols = Object.keys(w.response), keys = w.info.pag_keys || [];
      // Khóa phải duy nhất và không NULL: kiểm trên trang vừa chạy (không chứng minh được cho cả bảng, nhưng bắt lỗi chọn sai)
      const tuples = b.items.map(row => JSON.stringify(keys.map(k => row[k] ?? null)));
      const nulls = keys.length ? b.items.filter(row => keys.some(k => row[k] == null)).length : 0;
      const dups = tuples.length - new Set(tuples).size;
      const pageNote = ` · page ${page}` + (b.has_more ? ", more pages available" : ", last page");
      out.replaceChildren(h("div", { class: "callout good" }, `✓ ${b.items.length} rows · ${r.ms} ms${pageNote}`,
          b.next_cursor ? h("button", { class: "link", style: "margin-left: 12px", onclick: guard(() => run(b.next_cursor, page + 1)) }, "Next page") : "",
          page > 1 ? h("button", { class: "link", style: "margin-left: 12px", onclick: guard(() => run()) }, "First page") : ""),
        keys.length && dups ? h("div", { class: "callout warn" }, `⚠ ${dups} row${dups > 1 ? "s" : ""} on this page repeat the pagination key ${keys.join(", ")}. Callers would miss rows between pages: add columns to the key.`) : "",
        nulls ? h("div", { class: "callout warn" }, `⚠ ${nulls} row${nulls > 1 ? "s" : ""} on this page have a NULL pagination key. Paging stops with an error when a page ends on such a row: pick columns that are never NULL.`) : "",
        h("div", { class: "tbl" }, h("table", {}, h("tr", {}, cols.map(c => h("th", {}, c))), b.items.slice(0, 200).map(row => h("tr", {}, cols.map(c => h("td", {}, row[c] ?? "null")))))));
    };
    footer(h("button", { onclick: guard(step2) }, "Back"), h("button", { onclick: guard(run) }, "Run again"), h("button", { class: "primary", onclick: guard(async () => { if (!w.tested) await run(); if (w.tested) await step4(); }) }, "Next"));
    await run();
  }

  // ---- Bước 4: đăng
  async function step4() {
    setStep(3);
    const note = h("textarea", { rows: 2, placeholder: "Version note" });
    const s = spec();
    body.replaceChildren(h("div", { class: "grid" },
      h("div", {}, h("b", {}, s.path), h("div", { class: "hint" }, `${Object.keys(s.params).length} parameters · ${Object.keys(s.response).length} columns · owner ${s.owner}`))),
      h("label", { class: "field" }, h("span", {}, "Note"), note),
      h("label", { class: "row" }, h("input", { type: "checkbox", checked: w.visible, onchange: (e) => w.visible = e.target.checked }),
        h("span", {}, h("b", {}, "Show in the API catalog"), h("div", { class: "hint" },
          "Every SSA user sees the API's request, response and the tables it reads (descriptions and structure, never data), and can file a request to use it. Nobody can call it until an admin approves their request."))),
      w.users.length ? h("p", { class: "hint" }, `${w.users.length} user${w.users.length > 1 ? "s" : ""} already approved to call this API: ${w.users.join(", ")}.`) : null);
    const publish = async (ack = false) => {
      const prob = w.visible ? catalogProblem() : null;
      if (prob) throw new ApiError(400, prob);
      await api("PUT", `/apis/${s.name}/draft`, { spec: s, note: note.value, test_params: w.test, source: { system: "ssa", ref: ref(cur), url: `${location.origin}/portal/ssa#${ref(cur)}`, sql: cur.sql } });
      let r;
      try { r = await api("POST", `/apis/${s.name}/publish`, { note: note.value, owner_group: s.owner, ack_breaking: ack }); }
      catch (e) {
        if (e.status === 409 && e.detail?.code === "BREAKING_CHANGE") {
          const ok = h("input", { type: "checkbox" });
          body.replaceChildren(h("div", { class: "callout warn" }, "⚠ Breaking changes:", h("ul", {}, e.detail.changes.map(c => h("li", {}, c)))),
            h("label", { class: "row" }, ok, "I have notified the users calling this API"));
          return footer(h("button", { class: "primary", onclick: guard(async () => { if (!ok.checked) throw new ApiError(400, "Confirmation required"); await publish(true); }) }, "Publish anyway"));
        }
        throw e;
      }
      if (!r.ok) { body.prepend(h("div", { class: "callout bad" }, `✕ Publish failed at ${r.stage}: ${r.error}`)); return; }
      let visErr = null;
      try { await api("POST", `/apis/${s.name}/visibility`, { visible: w.visible }); } catch (e) { visErr = errText(e); }
      done(r, visErr);
    };
    footer(h("button", { onclick: guard(step3) }, "Back"), h("button", { class: "primary", onclick: guard(() => publish(false)) }, w.mode === "update" ? "Publish new version" : "Publish"));
  }
  // Đăng xong: sang trang quản lý API (ví dụ gọi, người dùng được duyệt, phiên bản, runtime limits)
  function done(r, visErr) {
    const s = spec();
    justPublished = { name: s.name, version: r.version, visErr };
    close();
    toast(`Published ${s.name} v${r.version}` + (w.visible ? " · in the API catalog" : " · hidden from the catalog"));
    location.hash = `#/apis/${s.name}`;
  }

  try { await step1(); } catch (e) { body.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); footer(); }
}

// ------------------------------------------------------------------ khởi động

async function init() {   // chạy sau khi mọi script (kể cả ssa-admin.js) đã nạp
  fillIcons();
  ME = await api("GET", "/me");
  const initials = ME.username.replace(/[^a-z0-9]/gi, "").slice(0, 2).toUpperCase();
  $("#top-av").textContent = $("#foot-av").textContent = initials;
  $("#top-name").textContent = $("#foot-name").textContent = ME.username.toUpperCase();
  $("#foot-sub").textContent = `${ME.username} · ${isAdmin() ? "ADMIN" : "USER"}`;
  $("#foot-sub").title = (ME.groups || []).join(", ");
  $("#nav-requests").hidden = !can("request.review");
  $("#nav-api-access").hidden = !can("grant.manage");
  $("#nav-apis").hidden = !can("api.read");
  $("#nav-exports").hidden = !(ME.export_enabled && can("client.self"));
  $("#logout").addEventListener("click", async () => {
    const r = await fetch("/portal/auth/logout", { method: "POST", headers: { "X-CSRF-Token": ME.csrf }, credentials: "same-origin" });
    location.href = r.ok ? (await r.json()).redirect : "/portal/ssa";
  });

  // editor
  const ta = $("#sql");
  ta.addEventListener("input", () => { syncEditor(); renderTabsLater(); });
  ["keyup", "click", "select"].forEach(ev => ta.addEventListener(ev, () => syncEditor()));
  ta.addEventListener("scroll", () => syncScroll());
  ta.addEventListener("keydown", (e) => {
    const mod = e.ctrlKey || e.metaKey;
    if (e.key === "Tab") { e.preventDefault(); ta.setRangeText("    ", ta.selectionStart, ta.selectionEnd, "end"); syncEditor(); }
    else if (mod && e.key === "Enter") { e.preventDefault(); runSql(e.shiftKey ? "all" : "auto"); }
    else if (mod && e.shiftKey && e.key.toLowerCase() === "f") { e.preventDefault(); safely(formatSql)(); }
  });
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && !$("#editor-view").hidden && !$("#modal-root").childElementCount) { e.preventDefault(); safely(saveCurrent)(); }
  });
  $("#run").addEventListener("click", () => runSql());
  $("#save").addEventListener("click", safely(saveCurrent));
  $("#save-as").addEventListener("click", () => saveAs(false));
  $("#format").addEventListener("click", safely(formatSql));
  $("#history").addEventListener("click", safely(showHistory));
  $("#export").addEventListener("click", exportCsv);
  $("#add-tab").addEventListener("click", newTab);

  // menu
  const menu = $("#menu"), runMenu = $("#run-menu");
  const item = (ico, label, fn, extra) => h("button", { role: "menuitem", onclick: () => { menu.hidden = runMenu.hidden = true; fn(); } }, ico ? icon(ico) : "", label, extra || "");
  runMenu.replaceChildren(
    item("play", "Run current statement", () => runSql("auto"), h("kbd", { class: "k" }, "Ctrl ↵")),
    item("play", "Run all", () => runSql("all"), h("kbd", { class: "k" }, "Ctrl ⇧ ↵")));
  const buildMenu = () => {
    const q = cur.id != null ? saved.get(cur.id) : null;
    menu.replaceChildren(
      can("api.edit") ? item("share", "Share as API", safely(openShare), h("span", { class: "new" }, "New")) : "",
      can("api.edit") ? h("div", { class: "sep" }) : "",
      item(null, "Rename", () => renameQuery(cur)),
      item(null, "Duplicate", () => saveAs(false)),
      q ? item("star", q.favorite ? "Remove from Favorites" : "Add to Favorites", safely(() => toggleFavorite(q))) : "",
      q ? item("trash", "Move to Trash", safely(() => trashQuery(q.id))) : "");
  };
  $("#more").addEventListener("click", (e) => { e.stopPropagation(); runMenu.hidden = true; if (menu.hidden) buildMenu(); menu.hidden = !menu.hidden; });
  $("#run-caret").addEventListener("click", (e) => { e.stopPropagation(); menu.hidden = true; runMenu.hidden = !runMenu.hidden; });
  document.addEventListener("click", () => { menu.hidden = runMenu.hidden = true; });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") menu.hidden = runMenu.hidden = true; });

  // explorer + điều hướng bên trái
  $("#ex-ws").addEventListener("click", () => setExplorer("ws"));
  $("#ex-cat").addEventListener("click", () => setExplorer("cat"));
  $("#ex-refresh").addEventListener("click", safely(async () => {
    if (exMode === "cat") { catalog = null; colCache.clear(); }
    else { await loadSaved(); trash = null; }
    renderTree();
  }));
  $("#ex-collapse").addEventListener("click", () => $(".explorer").classList.toggle("mini"));
  let qTimer;
  $("#ex-q").addEventListener("input", () => { clearTimeout(qTimer); qTimer = setTimeout(renderTree, 150); });
  document.querySelectorAll(".side-nav [data-act]").forEach(a => a.addEventListener("click", () => {
    showEditor();
    const act = a.dataset.act;
    if (act === "catalog") setExplorer("cat");
    else if (act === "queries") { expanded.home = true; setExplorer("ws"); $("#ex-q").focus(); }
    else if (act === "history") safely(showHistory)();
  }));

  await loadSaved();
  restoreTabs();
  openFromHash(true);
  loadEditor(); renderTabs(); renderResult(); refreshUses(); renderTree(); persistTabs();
  window.addEventListener("hashchange", openFromHash);
  window.addEventListener("beforeunload", () => { keepDraft(); persistTabs(); });
  route();
}
// #query:<id>: liên kết nguồn mà DAPI lưu cho API (mở đúng query trong editor).
function openFromHash(initial) {
  const m = location.hash.match(/^#query:(\d+)$/);
  if (!m) return;
  const q = saved.get(Number(m[1]));
  history.replaceState(null, "", "#/");
  if (!q) return toast(`Query ${m[1]} is not in your workspace`, "bad");
  if (initial === true) cur = tabs.find(t => t.id === q.id) || tabs[tabs.push(tabFrom(q)) - 1];   // editor chưa nạp: không keepDraft
  else openQuery(q);
}
document.addEventListener("DOMContentLoaded", init);
