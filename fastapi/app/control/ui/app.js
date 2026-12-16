/* Data API Platform — portal quản trị. JS thuần, không build, không CDN (chạy được trong mạng nội bộ).
   Mọi nội dung động được dựng bằng h() (textContent), không dùng innerHTML với dữ liệu -> không XSS. */
"use strict";

// ------------------------------------------------------------------ tiện ích

const $ = (sel, root = document) => root.querySelector(sel);
let ME = null;

function h(tag, attrs, ...children) {
  const el = tag === "svg" || attrs?.svg ? document.createElementNS("http://www.w3.org/2000/svg", tag) : document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false || k === "svg") continue;
    if (k === "class") el.setAttribute("class", v);
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value" && "value" in el) el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
const s = (tag, attrs, ...children) => h(tag, { ...attrs, svg: true }, ...children);

function fmtNum(n) {
  if (n === null || n === undefined) return "—";
  n = Number(n);
  if (Math.abs(n) >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, "") + "M";
  if (Math.abs(n) >= 1e4) return (n / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
  return n.toLocaleString("en-GB");
}
function fmtMs(n) { return n === null || n === undefined ? "—" : `${Math.round(n)} ms`; }
function fmtTime(t) {
  if (!t) return "—";
  const d = new Date(t);
  return d.toLocaleString("en-GB", { hour12: false, day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
}
function ago(t) {
  if (!t) return "never";
  const sec = (Date.now() - new Date(t).getTime()) / 1000;
  if (sec < 60) return "just now";
  if (sec < 3600) return `${Math.floor(sec / 60)} min ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} h ago`;
  return `${Math.floor(sec / 86400)} d ago`;
}
const can = (p) => ME && ME.permissions.includes(p);

class ApiError extends Error {
  constructor(status, detail) { super(typeof detail === "string" ? detail : JSON.stringify(detail)); this.status = status; this.detail = detail; }
}

async function api(method, path, body) {
  const opts = { method, headers: { Accept: "application/json" }, credentials: "same-origin" };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  if (method !== "GET" && ME) opts.headers["X-CSRF-Token"] = ME.csrf;
  const r = await fetch("/portal/api" + path, opts);
  if (r.status === 401) {
    location.href = "/portal/auth/login?next=" + encodeURIComponent("/portal/" + location.hash);
    throw new ApiError(401, "Not signed in");
  }
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : await r.text();
  if (!r.ok) throw new ApiError(r.status, data?.detail ?? data);
  return data;
}

function toast(msg, kind = "") {
  const t = h("div", { class: `toast ${kind}` }, msg);
  $("#toast-root").append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 9000 : 4500);
}
function errMsg(e) { return e instanceof ApiError ? (typeof e.detail === "string" ? e.detail : e.message) : String(e); }
const FAILED = Symbol("failed");
async function guarded(btn, fn) {
  if (btn) btn.disabled = true;
  try { return await fn(); } catch (e) { toast(errMsg(e), "bad"); return FAILED; } finally { if (btn) btn.disabled = false; }
}

function modal(title, body, buttons) {
  const root = $("#modal-root");
  const close = () => root.replaceChildren();
  const foot = h("div", { class: "foot" });
  for (const b of buttons) {
    foot.append(h("button", { class: b.class || "", onclick: async (ev) => { if (b.onclick) { const keep = await b.onclick(ev, close); if (keep === true) return; } close(); } }, b.label));
  }
  root.replaceChildren(h("div", { class: "modal-back", onclick: (ev) => { if (ev.target === ev.currentTarget && !buttons.some(b => b.sticky)) close(); } },
    h("div", { class: "modal", role: "dialog", "aria-modal": "true" }, h("h2", {}, title), body, foot)));
  return close;
}
function promptModal(title, fields, onOk, okLabel = "Confirm", okClass = "primary") {
  const inputs = {};
  const body = h("div", {}, fields.map(f => h("label", { class: "field" }, h("span", {}, f.label),
    inputs[f.name] = f.type === "textarea" ? h("textarea", { rows: 3, placeholder: f.placeholder || "" }) :
      f.type === "select" ? h("select", {}, f.options.map(o => h("option", { value: o[0] }, o[1]))) :
        h("input", { type: f.type || "text", placeholder: f.placeholder || "", value: f.value ?? "" }),
    f.help ? h("div", { class: "muted small" }, f.help) : null)));
  modal(title, body, [{ label: "Cancel" }, {
    label: okLabel, class: okClass, onclick: async (ev) => {
      const vals = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]));
      const ok = await guarded(ev.target, () => onOk(vals));
      return ok === FAILED || ok === false ? true : undefined;  // lỗi thì giữ modal để sửa
    }
  }]);
  Object.values(inputs)[0]?.focus();
}

function badge(text, kind, icon) { return h("span", { class: `badge b-${kind}` }, icon ? icon + " " : "", text); }
const STATE = {
  draft: ["Draft", "mute", "✎"], in_review: ["In review", "info", "⧗"], rejected: ["Rejected", "bad", "✕"],
  published: ["Published", "good", "✓"], superseded: ["Superseded", "mute", "↺"], failed: ["Failed", "bad", "!"],
  retired: ["Retired", "mute", "⊘"], active: ["Active", "good", "✓"], suspended: ["Suspended", "bad", "⏸"],
  expiring: ["Expiring", "warn", "⧗"], revoked: ["Revoked", "mute", "⊘"],
};
function stateBadge(st) { const [t, k, i] = STATE[st] || [st, "mute", ""]; return badge(t, k, i); }
function healthBadge(hv, detail) {
  if (!hv) return badge("Not checked", "mute", "?");
  if (hv === "ok") return badge("Healthy", "good", "✓");
  if (hv === "unknown") return h("span", { title: detail || "" }, badge("Unknown", "warn", "?"));
  return h("span", { title: detail || "" }, badge("Failing", "bad", "✕"));
}
function stabilityBadge(spec) {
  const st = spec?.stability || "stable";
  if (st === "deprecated") return badge("Deprecated" + (spec.sunset ? ` · sunset ${spec.sunset}` : ""), "warn", "⚠");
  if (st === "experimental") return badge("Experimental", "info", "β");
  return null;
}
function statusCodeBadge(st, code) {
  const kind = st < 400 ? "good" : st === 429 ? "warn" : "bad";
  return badge(`${st}${code ? " " + code : ""}`, kind, st < 400 ? "✓" : st === 429 ? "⏸" : "✕");
}

function download(filename, text, type = "text/plain") {
  const url = URL.createObjectURL(new Blob([text], { type: type + ";charset=utf-8" }));
  const a = h("a", { href: url, download: filename });
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function table(cols, rows, opts = {}) {
  if (!rows.length) return h("div", { class: "empty" }, opts.empty || "No data");
  return h("div", { class: "table-wrap" + (opts.tall ? " tall" : "") }, h("table", {},
    h("thead", {}, h("tr", {}, cols.map(c => h("th", { class: c.num ? "num" : "" }, c.label)))),
    h("tbody", {}, rows.map(r => h("tr", { class: opts.onclick ? "click" : "", onclick: opts.onclick ? () => opts.onclick(r) : null },
      cols.map(c => h("td", { class: (c.num ? "num " : "") + (c.cls || "") }, c.render ? c.render(r) : (r[c.key] ?? "—"))))))));
}
function tile(label, value, note) { return h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note ? h("div", { class: "note" }, note) : null); }
function pageHead(title, sub, ...actions) { return h("div", { class: "page-head" }, h("div", {}, h("h1", {}, title), sub ? h("div", { class: "sub" }, sub) : null), h("div", { class: "actions" }, actions)); }

// ------------------------------------------------------------------ biểu đồ lưu lượng (cột chồng theo trạng thái)

const SERIES = [
  { key: "ok", label: "Success", icon: "✓", color: "#0aac23", sw: "sw-good" },
  { key: "throttled", label: "Throttled", icon: "⏸", color: "#fbb315", sw: "sw-warn" },
  { key: "errors", label: "Errors", icon: "✕", color: "#dc3c3d", sw: "sw-bad" },
];

function niceMax(v) {
  if (v <= 4) return 4;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= v) return m * p;
  return 10 * p;
}
function topRounded(x, y, w, hh, r) {
  r = Math.min(r, w / 2, hh);
  return `M${x},${y + hh} V${y + r} Q${x},${y} ${x + r},${y} H${x + w - r} Q${x + w},${y} ${x + w},${y + r} V${y + hh} Z`;
}

function trafficChart(series, hours, bucketMin) {
  // điền đủ các mốc thời gian (mốc không có request = 0)
  const step = bucketMin * 60000;
  const end = Math.floor(Date.now() / step) * step;
  const start = end - Math.ceil(hours * 60 / bucketMin - 1) * step;
  const byT = new Map(series.map(p => [new Date(p.t).getTime(), p]));
  const pts = [];
  for (let t = start; t <= end; t += step) {
    const p = byT.get(t) || {};
    pts.push({ t, ok: +p.ok || 0, throttled: +p.throttled || 0, errors: +p.errors || 0 });
  }
  const wrap = h("div", { class: "chart-wrap" });
  const legend = h("div", { class: "legend" }, SERIES.map(sr => h("span", { class: "key" }, h("span", { class: `swatch ${sr.sw}` }), `${sr.icon} ${sr.label}`)));
  const tableBtn = h("button", { class: "link small" }, "Show table");
  const tableView = h("div", { class: "hidden" }, table(
    [{ label: "Time", render: r => fmtTime(r.t) }, ...SERIES.map(sr => ({ label: sr.label, num: true, render: r => fmtNum(r[sr.key]) }))],
    pts.filter(p => p.ok + p.throttled + p.errors > 0).reverse(), { tall: true, empty: "No requests in this period" }));
  tableBtn.onclick = () => { const on = tableView.classList.toggle("hidden"); tableBtn.textContent = on ? "Show table" : "Hide table"; };
  wrap.append(h("div", { class: "inline", style: null }, legend, h("span", { class: "muted small" }, " "), tableBtn));

  const W = 900, H = 190, L = 44, R = 8, T = 8, B = 24;
  const pw = W - L - R, ph = H - T - B;
  const max = niceMax(Math.max(1, ...pts.map(p => p.ok + p.throttled + p.errors)));
  const n = pts.length, gap = n > 120 ? 1 : 2;
  const bw = Math.max(1, (pw - gap * (n - 1)) / n);
  const svg = s("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Traffic over time" });
  for (let i = 0; i <= 4; i++) {
    const v = (max / 4) * i, y = T + ph - (v / max) * ph;
    svg.append(s("line", { x1: L, x2: W - R, y1: y, y2: y, stroke: i === 0 ? "#c2c2c2" : "#e7e7e7", "stroke-width": 1 }));
    svg.append(s("text", { x: L - 6, y: y + 4, "text-anchor": "end" }, fmtNum(v)));
  }
  const tip = $("#tooltip");
  const labelEvery = Math.max(1, Math.ceil(n / 8));
  pts.forEach((p, i) => {
    const x = L + i * (bw + gap);
    let y0 = T + ph;
    const total = p.ok + p.throttled + p.errors;
    const segs = SERIES.filter(sr => p[sr.key] > 0);
    segs.forEach((sr, j) => {
      const hh = (p[sr.key] / max) * ph;
      const top = j === segs.length - 1;
      const drawH = Math.max(top ? 1 : 0, hh - (j > 0 ? 2 : 0)); // khe 2px (màu nền) giữa các đoạn
      const y = y0 - hh;
      svg.append(top ? s("path", { d: topRounded(x, y, bw, drawH, bw >= 8 ? 4 : 1), fill: sr.color })
        : s("rect", { x, y, width: bw, height: drawH, fill: sr.color }));
      y0 -= hh;
    });
    if (i % labelEvery === 0) {
      const d = new Date(p.t);
      const lab = hours > 24 ? `${d.getDate()}/${d.getMonth() + 1} ${String(d.getHours()).padStart(2, "0")}h` : `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
      svg.append(s("text", { x: x + bw / 2, y: H - 6, "text-anchor": "middle" }, lab));
    }
    const hit = s("rect", { x: x - gap / 2, y: T, width: bw + gap, height: ph, fill: "transparent" });
    hit.addEventListener("mousemove", (ev) => {
      tip.replaceChildren(h("div", { class: "tt-title" }, fmtTime(p.t) + (bucketMin >= 60 ? " · 1 h" : ` · ${bucketMin} min`)),
        SERIES.map(sr => h("div", { class: "tt-row" }, h("span", {}, h("span", { class: `swatch ${sr.sw}` }), `${sr.icon} ${sr.label}`), h("b", {}, fmtNum(p[sr.key])))),
        h("div", { class: "tt-row" }, h("span", {}, "Total"), h("b", {}, fmtNum(total))));
      tip.hidden = false;
      const x2 = Math.min(ev.clientX + 14, window.innerWidth - 200);
      tip.style.left = x2 + "px"; tip.style.top = (ev.clientY + 14) + "px";
    });
    hit.addEventListener("mouseleave", () => { tip.hidden = true; });
    svg.append(hit);
  });
  wrap.append(svg, tableView);
  return wrap;
}

// ------------------------------------------------------------------ khung + điều hướng

// biểu tượng nét (kiểu lucide, stroke 2) — vẽ bằng SVG, không dùng emoji/font icon
const ICONS = {
  db: [["ellipse", { cx: 12, cy: 5, rx: 9, ry: 3 }], ["path", { d: "M3 5v14a9 3 0 0 0 18 0V5" }], ["path", { d: "M3 12a9 3 0 0 0 18 0" }]],
  home: [["rect", { x: 3, y: 3, width: 7, height: 9, rx: 1 }], ["rect", { x: 14, y: 3, width: 7, height: 5, rx: 1 }], ["rect", { x: 14, y: 12, width: 7, height: 9, rx: 1 }], ["rect", { x: 3, y: 16, width: 7, height: 5, rx: 1 }]],
  code: [["path", { d: "M16 18l6-6-6-6" }], ["path", { d: "M8 6l-6 6 6 6" }]],
  network: [["rect", { x: 16, y: 16, width: 6, height: 6, rx: 1 }], ["rect", { x: 2, y: 16, width: 6, height: 6, rx: 1 }], ["rect", { x: 9, y: 2, width: 6, height: 6, rx: 1 }], ["path", { d: "M5 16v-3a1 1 0 0 1 1-1h12a1 1 0 0 1 1 1v3" }], ["path", { d: "M12 12V8" }]],
  chart: [["path", { d: "M3 3v18h18" }], ["path", { d: "M18 17V9" }], ["path", { d: "M13 17V5" }], ["path", { d: "M8 17v-3" }]],
  history: [["path", { d: "M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" }], ["path", { d: "M3 3v5h5" }], ["path", { d: "M12 7v5l4 2" }]],
  logout: [["path", { d: "M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" }], ["path", { d: "m16 17 5-5-5-5" }], ["path", { d: "M21 12H9" }]],
};
function icon(name) {
  return s("svg", { viewBox: "0 0 24 24", fill: "none", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" },
    (ICONS[name] || []).map(([tag, a]) => s(tag, a)));
}

function renderNav() {
  const groups = [
    ["Data APIs", [
      ["#/", "Overview", "api.read", "home"],
      ["#/apis", "APIs", "api.read", "code"],
    ]],
    ["Access", [
      ["#/systems", "Client systems", "system.read", "network"],
      ["#/usage", "Usage", "usage.read", "chart"],
    ]],
    ["Administration", [
      ["#/audit", "Audit log", "audit.read", "history"],
    ]],
  ];
  const cur = location.hash || "#/";
  const isOn = (href) => href === "#/" ? cur === "#/" : cur === href || cur.startsWith(href + "/");
  const out = [];
  for (const [title, items] of groups) {
    const vis = items.filter(i => can(i[2]));
    if (!vis.length) continue;
    out.push(h("div", { class: "nav-group" }, title));
    for (const [href, label, , ic, countId] of vis) {
      out.push(h("a", { href, class: "nav-item" + (isOn(href) ? " active" : ""), "aria-current": isOn(href) ? "page" : null },
        icon(ic), h("span", { class: "label" }, label), countId ? h("span", { id: "nav-" + countId }) : null));
    }
  }
  $("#nav").replaceChildren(...out);
}
function renderUser() {
  const roleName = { admin: "Administrator", engineer: "Data Engineer" };
  const name = ME.name || ME.username;
  const initials = name.split(/\s+/).filter(Boolean).slice(-2).map(w => w[0]).join("").toUpperCase();
  $("#brand").replaceChildren(h("span", { class: "logo" }, icon("db")), h("span", {}, "Data API Platform", h("span", { class: "sub" }, "Admin portal")));
  $("#userbox").replaceChildren(h("div", { class: "user" },
    h("span", { class: "avatar", "aria-hidden": "true" }, initials),
    h("span", { class: "who" }, h("span", { class: "name", title: ME.username }, name), h("span", { class: "role" }, ME.roles.map(r => roleName[r] || r).join(" · "))),
    h("button", {
      class: "icon-btn", title: "Sign out", "aria-label": "Sign out",
      onclick: async () => { const r = await fetch("/portal/auth/logout", { method: "POST", headers: { "X-CSRF-Token": ME.csrf }, credentials: "same-origin" }); location.href = r.ok ? (await r.json()).redirect : "/portal/"; }
    }, icon("logout"))));
  renderStatus();
}
async function renderStatus() {
  const box = $("#statusbox");
  const chip = (cls, text) => box.replaceChildren(h("div", { class: "status-chip", role: "status" }, h("span", { class: "dot " + cls }), h("span", {}, text)));
  if (!can("api.read")) return;
  chip("", "Checking runtime…");
  try {
    const rt = await api("GET", "/runtime");
    if (!rt.reachable) return chip("bad", "Data API unreachable");
    const errs = rt.workers.filter(w => w.last_error).length;
    const fps = new Set(rt.workers.map(w => w.fingerprint)).size;
    if (errs) chip("warn", `${errs} worker${errs > 1 ? "s" : ""} failed to load APIs`);
    else if (fps > 1) chip("warn", "Workers out of sync");
    else chip("good", `Data API online · ${rt.workers[0]?.apis ?? 0} APIs`);
  } catch { chip("bad", "Status unavailable"); }
}

const routes = [
  [/^#?\/?$/, pageOverview],
  [/^#\/apis$/, pageApis],
  [/^#\/apis\/new$/, () => pageEditor(null)],
  [/^#\/apis\/([a-z][a-z0-9_]*)\/edit$/, (m) => pageEditor(m[1])],
  [/^#\/apis\/([a-z][a-z0-9_]*)$/, (m) => pageApi(m[1])],
  [/^#\/systems$/, pageSystems],
  [/^#\/systems\/new$/, pageSystemNew],
  [/^#\/systems\/([a-z][a-z0-9-]*)$/, (m) => pageSystem(m[1])],
  [/^#\/usage$/, pageUsage],
  [/^#\/audit$/, pageAudit],
];

async function route() {
  renderNav();
  $("#tooltip").hidden = true;
  const main = $("#main");
  const hash = location.hash || "#/";
  for (const [re, fn] of routes) {
    const m = hash.match(re);
    if (m) {
      main.replaceChildren(h("p", { class: "muted" }, "Loading…"));
      try { const view = await fn(m); if (view) main.replaceChildren(view); }
      catch (e) { main.replaceChildren(h("div", { class: "callout bad" }, errMsg(e))); }
      window.scrollTo(0, 0);
      return;
    }
  }
  main.replaceChildren(h("div", { class: "empty" }, "Page not found"));
}

// ------------------------------------------------------------------ Tổng quan

async function pageOverview() {
  const [ov, us] = await Promise.all([api("GET", "/overview"), can("usage.read") ? api("GET", "/usage/summary?hours=24") : null]);
  const c = ov.counts, t = us?.totals || {};
  const view = h("div", {}, pageHead("Overview"));
  view.append(h("div", { class: "tiles" },
    tile("Published APIs", fmtNum(c.published), c.unhealthy ? `${c.unhealthy} failing` : "All healthy"),
    tile("Drafts", fmtNum(c.drafts), "Not yet published"),
    tile("Active systems", fmtNum(c.systems_active), c.systems_suspended ? `${c.systems_suspended} suspended` : "None suspended"),
    tile("Requests · 24h", fmtNum(t.calls), `${fmtNum(t.ok)} succeeded`),
    tile("Throttled · 24h", fmtNum(t.throttled), `${fmtNum(t.denied)} denied`),
    tile("Latency p95", fmtMs(t.p95), `p50 ${fmtMs(t.p50)}`)));
  const alerts = h("div", { class: "card" }, h("h2", {}, "Alerts"));
  if (!ov.alerts.length) alerts.append(h("div", { class: "callout good" }, "✓ No alerts"));
  for (const a of ov.alerts) alerts.append(h("div", { class: `callout ${a.level === "error" ? "bad" : "warn"}` }, a.level === "error" ? "✕ " : "⚠ ", h("a", { href: a.link }, a.text)));
  view.append(alerts);
  if (us) {
    view.append(h("div", { class: "card" }, h("h2", {}, "Traffic · last 24 hours"), trafficChart(us.series, 24, us.bucket_min)));
    view.append(h("div", { class: "card" }, h("h2", {}, "Top systems"), table([
      { label: "System", render: r => r.system_code ? h("a", { href: `#/systems/${r.system_code}` }, r.system_code) : h("span", { class: "muted" }, "Unidentified") },
      { label: "Requests", num: true, render: r => fmtNum(r.calls) },
      { label: "Throttled", num: true, render: r => fmtNum(r.throttled) },
      { label: "Errors", num: true, render: r => fmtNum(r.errors) },
      { label: "p95", num: true, render: r => fmtMs(r.p95) },
      { label: "Last call", render: r => ago(r.last) },
    ], us.by_system.slice(0, 10))));
  }
  return view;
}

// ------------------------------------------------------------------ API: danh sách + chi tiết

async function pageApis() {
  const d = await api("GET", "/apis");
  return h("div", {},
    pageHead("APIs", null,
      can("api.edit") ? h("button", { class: "primary", onclick: () => location.hash = "#/apis/new" }, "+ New API") : null),
    h("div", { class: "card" }, table([
      { label: "Name", render: r => h("a", { href: `#/apis/${r.name}` }, r.name) },
      { label: "Path", render: r => h("code", {}, r.path) },
      { label: "Status", render: r => h("span", { class: "inline" }, stateBadge(r.status), r.open_state ? stateBadge(r.open_state) : null) },
      { label: "Live version", render: r => r.published_version ? `v${r.published_version}` : "—" },
      { label: "Health", render: r => r.status === "published" ? healthBadge(r.health, r.health_detail) : "—" },
      { label: "Systems", num: true, render: r => fmtNum(r.systems) },
      { label: "Requests 24h", num: true, render: r => fmtNum(r.calls_24h) },
      { label: "Group · Owner", render: r => h("span", { class: "muted" }, `${r.grp || "—"} · ${r.owner_group || r.owner || "—"}`) },
    ], d.items, { onclick: r => location.hash = `#/apis/${r.name}`, empty: "No APIs yet" })));
}

async function pageApi(name) {
  const d = await api("GET", `/apis/${name}`);
  const a = d.api, pub = d.published, open = d.open;
  const spec = (pub || open || {}).spec || {};
  const view = h("div", {});
  const acts = [];
  if (can("api.edit")) acts.push(h("button", { class: open ? "" : "primary", onclick: () => location.hash = `#/apis/${name}/edit` }, open ? "Continue editing" : "Edit"));
  if (can("api.edit") && open) acts.push(h("button", { class: "primary", onclick: (ev) => guarded(ev.target, async () => {
    const r = await publishDraft(name, "");
    if (r && !r.ok) toast(`Publish failed at ${r.stage}: ${r.error}`, "bad");
    if (r) route();
  }) }, `Publish v${open.version}`));
  if (a.status === "published") acts.push(h("button", { onclick: (ev) => guarded(ev.target, async () => { const r = await api("POST", `/apis/${name}/health`); toast(r.health === "ok" ? "✓ Healthy" : `Health check: ${r.health} ${r.detail || ""}`, r.health === "ok" ? "good" : "bad"); route(); }) }, "Run health check"));
  if (a.status === "published" && can("api.publish")) {
    if ((pub?.spec?.stability || "stable") === "deprecated")
      acts.push(h("button", { onclick: () => promptModal("Remove deprecation", [{ name: "note", label: "Note", type: "textarea" }], async (v) => { const r = await api("POST", `/apis/${name}/deprecate`, { undo: true, note: v.note }); if (!r.ok) throw new ApiError(400, r.error); toast("Deprecation removed", "good"); route(); }) }, "Remove deprecation"));
    else acts.push(h("button", { onclick: () => promptModal("Deprecate API", [
      { name: "sunset", label: "Sunset date", type: "date", help: "Responses will include Deprecation and Sunset headers." },
      { name: "note", label: "Reason or replacement API", type: "textarea" }],
      async (v) => { const r = await api("POST", `/apis/${name}/deprecate`, { sunset: v.sunset || null, note: v.note }); if (!r.ok) throw new ApiError(400, r.error); toast("API deprecated", "good"); route(); }) }, "Deprecate"));
    acts.push(h("button", { class: "danger", onclick: () => promptModal(`Retire ${name}`, [
      { name: "confirm", label: `Type "${name}" to confirm`, help: "The API will return 404 immediately." + (d.systems.length ? ` Access will be removed from ${d.systems.map(x => x.code).join(", ")}.` : "") },
      { name: "note", label: "Reason", type: "textarea" }],
      async (v) => { const r = await api("POST", `/apis/${name}/retire`, v); if (!r.ok) throw new ApiError(400, r.error); toast("API retired", "good"); route(); }, "Retire", "danger") }, "Retire"));
  }
  view.append(pageHead(name, h("span", { class: "inline" }, h("code", {}, a.path), stateBadge(a.status), pub ? stabilityBadge(pub.spec) : null, a.status === "published" ? healthBadge(a.health, a.health_detail) : null), ...acts));
  if (a.health === "error") view.append(h("div", { class: "callout bad" }, "✕ Health check failed at ", fmtTime(a.health_at), ": ", a.health_detail));
  if (a.status === "published") view.append(ownerCard(name, a, d.access));

  if (open) {
    const card = h("div", { class: "card" }, h("h2", {}, `Unpublished version v${open.version} `, stateBadge(open.state)),
      h("div", { class: "muted" }, `Edited by ${open.author} · ${fmtTime(open.updated_at)}`));
    if (open.check_result && !open.check_result.ok) card.append(h("div", { class: "callout bad" }, `✕ Check failed at ${open.check_result.stage}: ${open.check_result.error}`));
    if (d.breaking.length) card.append(h("div", { class: "callout warn" }, "⚠ Breaking changes:", h("ul", {}, d.breaking.map(b => h("li", {}, b)))));
    view.append(card);
  }
  const tabs = ["Definition", "Versions", "Systems", "Usage"];
  const body = h("div", {});
  const tabBar = h("div", { class: "tabs" });
  const show = async (i) => {
    [...tabBar.children].forEach((b, j) => b.classList.toggle("on", i === j));
    body.replaceChildren(h("p", { class: "muted" }, "Loading…"));
    if (i === 0) body.replaceChildren(specView(spec), h("h3", {}, "YAML"), h("pre", {}, (pub || open)?.yaml || ""));
    if (i === 1) body.replaceChildren(versionsView(name, d.versions));
    if (i === 2) body.replaceChildren(table([
      { label: "System", render: r => h("a", { href: `#/systems/${r.code}` }, r.code) }, { label: "Name", key: "name" },
      { label: "Status", render: r => stateBadge(r.status) }, { label: "Granted by", render: r => `${r.granted_by}, ${fmtTime(r.granted_at)}` },
      { label: "Last call", render: r => ago(r.last_call) }], d.systems, { empty: "Not granted to any system" }));
    if (i === 3) { const us = await api("GET", `/usage/summary?hours=24&api=${name}`); body.replaceChildren(usageBlock(us, 24)); }
  };
  tabs.forEach((t, i) => tabBar.append(h("button", { onclick: () => show(i) }, t)));
  view.append(h("div", { class: "card" }, tabBar, body));
  show(0);
  return view;
}

const OWNER = { ok: ["Has access", "good", "✓"], lost: ["Access lost", "bad", "✕"], unassigned: ["No owner group", "warn", "⚠"] };
function ownerCard(name, a, acc) {
  const [t, k, i] = OWNER[a.owner_access] || ["Not checked", "mute", ""];
  const card = h("div", { class: "card" }, h("h2", {}, "Ownership and data access"),
    h("div", { class: "inline" }, "Owner group ", h("b", {}, a.owner_group || "—"), badge(t, k, i),
      a.owner_access_at ? h("span", { class: "muted small" }, `checked ${ago(a.owner_access_at)}`) : null,
      can("api.edit") ? h("button", { class: "small", onclick: async () => {
        const g = await api("GET", "/me/groups");
        promptModal("Transfer ownership", [
          { name: "group", label: "New owner group", type: "select", options: g.groups.filter(x => x !== a.owner_group).map(x => [x, x]),
            help: "The group must be able to read every table in the SQL. Only groups you belong to are listed." },
          { name: "note", label: "Reason", type: "textarea" }],
          async (v) => { if (!v.group) throw new ApiError(400, "You are not a member of any other group"); await api("POST", `/apis/${name}/owner`, v); toast(`Ownership transferred to ${v.group}`, "good"); route(); });
      } }, "Transfer ownership") : null));
  if (a.owner_access === "lost") card.append(h("div", { class: "callout warn" }, "⚠ Group ", a.owner_group, " can no longer read this API's data: ", a.owner_access_detail, ". The API keeps serving. Transfer ownership to a group that still has access."));
  const users = Object.entries(acc.db_users || {});
  card.append(h("p", { class: "muted small" }, "System users: ",
    users.length ? users.map(([c, u]) => h("span", {}, h("a", { href: `#/systems/${c}` }, c), " → ", h("code", {}, u), " ")) : "none"),
    table([{ label: "Object", render: r => h("code", {}, r.obj) }, { label: "Type", key: "kind" },
      { label: "Granted by", render: r => `${r.granted_by}, ${fmtTime(r.granted_at)}` }], acc.objects, { empty: "No objects" }));
  return card;
}

function specView(sp) {
  if (!sp || !sp.name) return h("div", { class: "empty" }, "No definition");
  const params = Object.entries(sp.params || {});
  return h("div", {},
    h("dl", { class: "kv" },
      h("dt", {}, "Description"), h("dd", {}, sp.summary || "—", sp.description ? h("div", { class: "muted" }, sp.description) : null),
      h("dt", {}, "Group · Owner"), h("dd", {}, `${sp.group || "—"} / ${sp.owner || "—"}`),
      h("dt", {}, "Limits"), h("dd", {}, `Timeout ${sp.timeout_sec ?? 60}s · default limit ${sp.default_limit ?? 100} · max limit ${sp.max_limit ?? 1000}` +
        (sp.max_date_range_days ? ` · date range ≤ ${sp.max_date_range_days} days` : "") + (sp.cache_ttl_sec ? ` · cache ${sp.cache_ttl_sec}s` : " · no cache") +
        (sp.pagination ? ` · keyset on ${sp.pagination.key}` : "")),
      h("dt", {}, "Resources"), h("dd", {}, resourcesText(sp.resources))),
    h("h3", {}, "Parameters"), table([{ label: "Name", render: r => h("code", {}, r[0]) }, { label: "Type", render: r => r[1].type },
      { label: "Required", render: r => r[1].required ? "Yes" : "" }, { label: "Constraints", render: r => [r[1].ge != null ? `≥ ${r[1].ge}` : "", r[1].le != null ? `≤ ${r[1].le}` : "", r[1].max_length ? `length ≤ ${r[1].max_length}` : ""].filter(Boolean).join(", ") },
      { label: "Description", render: r => r[1].description || "" }], params, { empty: "No parameters" }),
    h("h3", {}, "Response columns"), table([{ label: "Column", render: r => h("code", {}, r[0]) }, { label: "Type", render: r => r[1] }], Object.entries(sp.response || {})),
    h("h3", {}, "SQL"), h("pre", {}, sp.sql || ""));
}

function resourcesText(r) {
  r = r || {};
  const parts = [r.max_concurrency ? `${r.max_concurrency} concurrent requests` : "",
    r.dop ? `DOP ${r.dop}` : "", r.mem_mb ? `${r.mem_mb} MB per query` : ""].filter(Boolean);
  return parts.length ? parts.join(" · ") : "Resource group defaults";
}

function versionsView(name, versions) {
  const SRC = { portal: "Portal", file: "Git", rollback: "Rollback", lifecycle: "Lifecycle" };
  const wrap = h("div", {});
  const diffBox = h("div", {});
  wrap.append(table([
    { label: "Version", render: r => `v${r.version}` }, { label: "Status", render: r => stateBadge(r.state) },
    { label: "Source", render: r => SRC[r.source] || r.source }, { label: "Author", key: "author" },
    { label: "Published by", render: r => r.published_at ? (r.reviewer || "—") : "—" },
    { label: "Published at", render: r => fmtTime(r.published_at) }, { label: "Note", render: r => h("span", { class: "small" }, r.note || "") },
    {
      label: "", render: r => h("span", { class: "inline" },
        h("button", { class: "link small", onclick: async () => { const v = await api("GET", `/apis/${name}/versions/${r.version}`); modal(`${name} v${r.version}`, h("pre", {}, v.yaml || JSON.stringify(v.spec, null, 2)), [{ label: "Close" }]); } }, "YAML"),
        versions.find(x => x.version < r.version) ? h("button", { class: "link small", onclick: async () => { const prev = versions.find(x => x.version < r.version); const df = await api("GET", `/apis/${name}/diff?a=${prev.version}&b=${r.version}`); diffBox.replaceChildren(h("h3", {}, `v${prev.version} → v${r.version}`), diffView(df.diff)); } }, "Diff") : null,
        r.state === "superseded" && can("api.publish") ? h("button", { class: "link small", onclick: () => promptModal(`Roll back to v${r.version}`, [{ name: "note", label: "Reason", type: "textarea" }], async (v) => { const res = await api("POST", `/apis/${name}/rollback`, { version: r.version, note: v.note }); if (!res.ok) throw new ApiError(400, res.error); toast(`Rolled back to v${r.version}`, "good"); route(); }) }, "Roll back") : null)
    }], versions), diffBox);
  return wrap;
}
function diffView(text) {
  if (!text) return h("div", { class: "callout info" }, "No differences");
  return h("pre", { class: "diff" }, text.split("\n").map(l => h("span", { class: l.startsWith("@@") ? "hunk" : l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : "" }, l + "\n")));
}

// ------------------------------------------------------------------ Trình soạn API

const TYPES = ["str", "int", "float", "decimal", "bool", "date", "datetime"];

async function pageEditor(name) {
  let base = {}, testParams = {}, isNew = !name, readOnly = false, openState = null, ownerGroup = null;
  if (name) {
    const d = await api("GET", `/apis/${name}`);
    ownerGroup = d.api.owner_group;
    const src = d.open || d.published;
    base = structuredClone(src?.spec || {});
    testParams = src?.test_params || {};
    openState = d.open?.state;
  }
  const st = {
    sql: base.sql || "SELECT call_date, province, total_calls\nFROM iceberg_catalog.telecom.cdr_daily\nWHERE call_date BETWEEN :from_date AND :to_date\n  AND (:province IS NULL OR province = :province)\nORDER BY call_date, province",
    params: base.params || {}, response: base.response || {}, analyzed: !!name, usesKeyset: !!base.pagination,
  };
  const f = {}; // ô nhập
  const view = h("div", {}, pageHead(isNew ? "New API" : `Edit ${name}`));

  // 1. SQL + danh mục bảng
  f.sql = h("textarea", { class: "sql", spellcheck: "false", value: st.sql });
  const analyzeMsg = h("div", {});
  const catalogBox = h("div", { class: "catalog" }, h("div", { class: "empty small" }, "Loading catalog…"));
  const insertAtCursor = (text) => { const ta = f.sql; const [a, b] = [ta.selectionStart, ta.selectionEnd]; ta.setRangeText(text, a, b, "end"); ta.focus(); };
  api("GET", "/catalog").then(c => {
    catalogBox.replaceChildren(...c.schemas.map(sc => h("div", {}, h("div", { class: "schema" }, sc.schema, sc.error ? h("span", { class: "muted small", title: sc.error }, " · error") : null),
      sc.tables.map(t => {
        const cols = h("div", {});
        const fq = sc.schema.includes(".") ? `${sc.schema}.${t}` : `${sc.schema}.${t}`;
        return h("div", {}, h("div", { class: "tbl", title: "Click to show columns, double-click to insert", ondblclick: () => insertAtCursor(fq), onclick: async () => {
          if (cols.childElementCount) { cols.replaceChildren(); return; }
          try { const r = await api("GET", `/catalog/columns?table=${encodeURIComponent(fq)}`); cols.replaceChildren(...r.columns.map(cc => h("div", { class: "col", title: "Click to insert", onclick: () => insertAtCursor(cc.name) }, h("span", {}, cc.name), h("span", { class: "muted" }, cc.type.toLowerCase())))); }
          catch (e) { cols.replaceChildren(h("div", { class: "col" }, errMsg(e))); }
        } }, t), cols);
      }))));
  }).catch(e => catalogBox.replaceChildren(h("div", { class: "empty small" }, errMsg(e))));
  const analyzeBtn = h("button", { class: "primary", disabled: readOnly, onclick: (ev) => guarded(ev.target, analyze) }, "Analyze SQL");
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "1"), "SQL"),
    h("div", { class: "editor-grid" },
      h("div", {}, f.sql, h("div", { class: "muted small" }, "Use :name for parameters and omit a trailing LIMIT. Keyset pagination filters on :_after. For time travel, add {snapshot_clause} after an Iceberg table name."),
        h("div", { class: "actions" }, analyzeBtn), analyzeMsg),
      h("div", {}, h("div", { class: "muted small" }, "Catalog"), catalogBox))));

  // 2. Tham số + cột
  const paramsBox = h("div", {}), respBox = h("div", {}), pagBox = h("div", {});
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "2"), "Parameters and columns"),
    h("h3", {}, "Parameters"), paramsBox, h("h3", {}, "Response columns"), respBox, pagBox));

  function renderParams() {
    const rows = Object.entries(st.params);
    if (!rows.length) { paramsBox.replaceChildren(h("div", { class: "empty small" }, st.analyzed ? "No parameters" : "Analyze the SQL first")); return; }
    paramsBox.replaceChildren(h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, ["Name", "Type", "Required", "Default", "Min", "Max", "Max length", "Description"].map(x => h("th", {}, x)))),
      h("tbody", {}, rows.map(([n, p]) => h("tr", {},
        h("td", {}, h("code", {}, n)),
        h("td", {}, h("select", { disabled: readOnly, onchange: e => { p.type = e.target.value; renderTest(); } }, TYPES.map(t => h("option", { value: t, selected: p.type === t ? "selected" : null }, t)))),
        h("td", {}, h("input", { type: "checkbox", disabled: readOnly, checked: !!p.required, onchange: e => p.required = e.target.checked })),
        h("td", {}, h("input", { disabled: readOnly, value: p.default ?? "", oninput: e => p.default = e.target.value })),
        h("td", {}, h("input", { disabled: readOnly, value: p.ge ?? "", oninput: e => p.ge = e.target.value })),
        h("td", {}, h("input", { disabled: readOnly, value: p.le ?? "", oninput: e => p.le = e.target.value })),
        h("td", {}, h("input", { disabled: readOnly, value: p.max_length ?? "", oninput: e => p.max_length = e.target.value })),
        h("td", {}, h("input", { disabled: readOnly, value: p.description ?? "", oninput: e => p.description = e.target.value }))))))));
  }
  function renderResp() {
    const rows = Object.entries(st.response);
    respBox.replaceChildren(rows.length ? h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Column"), h("th", {}, "Type"), h("th", {}, ""))),
      h("tbody", {}, rows.map(([c, t]) => h("tr", {}, h("td", {}, h("code", {}, c)),
        h("td", {}, h("select", { disabled: readOnly, onchange: e => st.response[c] = e.target.value }, TYPES.map(x => h("option", { value: x, selected: t === x ? "selected" : null }, x)))),
        h("td", {}, h("button", { class: "link small", disabled: readOnly, onclick: () => { delete st.response[c]; renderResp(); renderMeta(); } }, "Remove"))))))) : h("div", { class: "empty small" }, "Analyze the SQL first"));
    pagBox.replaceChildren(st.usesKeyset ? h("div", { class: "form-grid" },
      h("label", { class: "field" }, h("span", {}, "Pagination key"), f.pagKey = h("select", { disabled: readOnly }, Object.keys(st.response).map(c => h("option", { value: c, selected: base.pagination?.key === c ? "selected" : null }, c)))),
      h("label", { class: "field" }, h("span", {}, "Initial :_after value"), f.pagInit = h("input", { disabled: readOnly, value: base.pagination?.initial ?? 0 }))) : "");
  }

  // 3. Thông tin + giới hạn
  const metaBox = h("div", {});
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "3"), "Details and limits"), metaBox));
  function inp(key, label, val, opts = {}) {
    f[key] = h("input", { value: val ?? "", disabled: readOnly || opts.disabled, type: opts.type || "text", placeholder: opts.placeholder || "" });
    return h("label", { class: "field" + (opts.wide ? " wide" : "") }, h("span", {}, label), f[key], opts.help ? h("div", { class: "muted small" }, opts.help) : null);
  }
  function renderMeta() {
    const dateParams = Object.entries(st.params).filter(([, p]) => ["date", "datetime"].includes(p.type)).map(([n]) => n);
    const dr = base.date_range || [];
    const keep = (k, d) => f[k] ? f[k].value : d;
    metaBox.replaceChildren(h("div", { class: "form-grid" },
      inp("name", "API name", keep("name", base.name || name || ""), { disabled: !isNew, placeholder: "kpi_daily_by_province" }),
      inp("path", "Path", keep("path", base.path || ""), { placeholder: "/v1/kpi/..." }),
      inp("group", "OpenAPI tag", keep("group", base.group || "")),
      inp("owner", "Owner", keep("owner", base.owner || "")),
      inp("summary", "Summary", keep("summary", base.summary || ""), { wide: true }),
      inp("description", "Description", keep("description", base.description || ""), { wide: true }),
      inp("tags", "Classification tags", keep("tags", (base.tags || []).join(", ")), { placeholder: "PII.None" }),
      inp("timeout_sec", "Timeout, seconds", keep("timeout_sec", base.timeout_sec ?? 60), { type: "number" }),
      inp("default_limit", "Default row limit", keep("default_limit", base.default_limit ?? 100), { type: "number" }),
      inp("max_limit", "Max row limit", keep("max_limit", base.max_limit ?? 1000), { type: "number" }),
      inp("cache_ttl_sec", "Cache TTL, seconds", keep("cache_ttl_sec", base.cache_ttl_sec ?? 0), { type: "number" }),
      inp("res_max_concurrency", "Max concurrent requests", keep("res_max_concurrency", base.resources?.max_concurrency ?? ""),
        { type: "number", placeholder: "Unlimited", help: "Shared by all systems. Excess requests get 503 API_BUSY." }),
      inp("res_dop", "Pipeline DOP", keep("res_dop", base.resources?.dop ?? ""),
        { type: "number", placeholder: "Auto", help: "Threads per query on each BE." }),
      inp("res_mem_mb", "Memory per query, MB", keep("res_mem_mb", base.resources?.mem_mb ?? ""),
        { type: "number", placeholder: "Unlimited", help: "Queries over the limit fail with 422." }),
      dateParams.length >= 2 ? h("label", { class: "field" }, h("span", {}, "Date range parameters"), h("div", { class: "inline" },
        f.drFrom = h("select", { disabled: readOnly }, h("option", { value: "" }, "—"), dateParams.map(n => h("option", { value: n, selected: (f.drFrom?.value ?? dr[0]) === n ? "selected" : null }, n))),
        f.drTo = h("select", { disabled: readOnly }, h("option", { value: "" }, "—"), dateParams.map(n => h("option", { value: n, selected: (f.drTo?.value ?? dr[1]) === n ? "selected" : null }, n))))) : (f.drFrom = f.drTo = null),
      dateParams.length >= 2 ? inp("max_date_range_days", "Max date range, days", keep("max_date_range_days", base.max_date_range_days ?? ""), { type: "number" }) : (f.max_date_range_days = null)));
  }

  // 4. Chạy thử
  const testBox = h("div", {}), testOut = h("div", {});
  const runBtn = h("button", { class: "primary", onclick: (ev) => guarded(ev.target, runTest) }, "Test");
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "4"), "Test"),
    h("div", { class: "muted small" }, "These parameters are saved as the test case for publishing and health checks."),
    testBox, h("div", { class: "actions" }, runBtn), testOut));
  f.test = {};
  function renderTest() {
    const rows = Object.entries(st.params);
    testBox.replaceChildren(h("div", { class: "form-grid" }, rows.map(([n, p]) => {
      const old = f.test[n]?.value ?? testParams[n] ?? "";
      f.test[n] = h("input", { type: p.type === "date" ? "date" : p.type === "datetime" ? "datetime-local" : "text", value: old });
      return h("label", { class: "field" }, h("span", {}, `${n} · ${p.type}${p.required ? " · required" : ""}`), f.test[n]);
    }), h("label", { class: "field" }, h("span", {}, "limit"), f.testLimit = h("input", { type: "number", value: f.testLimit?.value || 20 }))));
  }
  function collectTest() {
    const o = {};
    for (const [n, el] of Object.entries(f.test)) if (st.params[n] && el.value !== "") o[n] = el.value;
    return o;
  }

  function collect() {
    st.sql = f.sql.value;
    const spec = {
      name: f.name.value.trim(), path: f.path.value.trim(), group: f.group.value.trim(), owner: f.owner.value.trim(),
      summary: f.summary.value.trim(), description: f.description.value.trim(),
      tags: f.tags.value.split(",").map(x => x.trim()).filter(Boolean),
      timeout_sec: f.timeout_sec.value, default_limit: f.default_limit.value, max_limit: f.max_limit.value,
      cache_ttl_sec: f.cache_ttl_sec.value, params: st.params, response: st.response, sql: st.sql,
      resources: { max_concurrency: f.res_max_concurrency.value, dop: f.res_dop.value, mem_mb: f.res_mem_mb.value },
    };
    if (base.stability && base.stability !== "stable") spec.stability = base.stability;
    if (base.sunset) spec.sunset = base.sunset;
    if (f.drFrom && f.drFrom.value && f.drTo.value) { spec.date_range = [f.drFrom.value, f.drTo.value]; spec.max_date_range_days = f.max_date_range_days.value; }
    if (st.usesKeyset && f.pagKey) spec.pagination = { key: f.pagKey.value, initial: f.pagInit.value };
    return spec;
  }

  async function analyze() {
    const r = await api("POST", "/analyze", { sql: f.sql.value, param_types: Object.fromEntries(Object.entries(st.params).map(([n, p]) => [n, p.type])) });
    if (!r.ok) { analyzeMsg.replaceChildren(h("div", { class: "callout bad" }, "✕ ", r.error)); return; }
    const params = {};
    for (const p of r.params) params[p.name] = st.params[p.name] || { type: p.type, required: ["date", "datetime"].includes(p.type) };
    st.params = params;
    st.response = Object.fromEntries(r.columns.map(c => [c.name, c.type]));
    st.usesKeyset = r.uses_keyset; st.analyzed = true;
    analyzeMsg.replaceChildren(h("div", { class: "callout good" }, `✓ SQL is valid: ${r.params.length} parameters, ${r.columns.length} columns` + (r.uses_keyset ? ", keyset pagination" : "") + (r.uses_snapshot ? ", time travel" : "")));
    if (r.objects) analyzeMsg.append(h("div", { class: "muted small" }, "Reads ", r.objects.map(o => h("code", {}, o + " "))));
    if (r.objects_error) analyzeMsg.append(h("div", { class: "callout warn" }, "⚠ ", r.objects_error));
    if (r.uses_snapshot && !st.params.snapshot_id) st.params.snapshot_id = { type: "int", ge: 1, description: "Iceberg snapshot ID. Defaults to the latest snapshot." };
    renderParams(); renderResp(); renderMeta(); renderTest();
  }
  async function runTest() {
    const r = await api("POST", "/preview", { spec: collect(), params: { ...collectTest(), limit: f.testLimit.value } });
    const b = r.body || {};
    if (r.status !== 200) {
      const e = b.error || {};
      testOut.replaceChildren(h("div", { class: "callout bad" }, `✕ HTTP ${r.status} ${e.code || ""}: ${e.message || ""}`, e.cause ? h("div", { class: "mono small" }, e.cause) : null,
        e.details ? h("pre", {}, JSON.stringify(e.details, null, 2)) : null));
      return;
    }
    testParams = collectTest();
    const cols = Object.keys(st.response);
    testOut.replaceChildren(h("div", { class: "callout good" }, `✓ HTTP 200 · ${r.ms} ms · ${b.items.length} rows` + (b.has_more ? " · more pages available" : "")),
      table(cols.map(c => ({ label: c, render: row => row[c] === null ? h("span", { class: "muted" }, "null") : String(row[c]) })), b.items, { tall: true, empty: "No rows returned" }));
  }

  // thanh thao tác
  const checkOut = h("div", {});
  const saveBtn = h("button", { disabled: readOnly, onclick: (ev) => guarded(ev.target, save) }, "Save draft");
  const checkBtn = h("button", { disabled: readOnly, onclick: (ev) => guarded(ev.target, check) }, "Validate");
  const publishBtn = h("button", { class: "primary", disabled: readOnly, onclick: (ev) => guarded(ev.target, publish) }, "Publish");
  const note = h("textarea", { rows: 2, placeholder: "Version note", disabled: readOnly });
  const ownerSel = h("select", { disabled: readOnly }, h("option", { value: "" }, ownerGroup ? `Keep ${ownerGroup}` : "Select automatically"));
  api("GET", "/me/groups").then(g => g.groups.filter(x => x !== ownerGroup).forEach(x => ownerSel.append(h("option", { value: x }, x)))).catch(() => {});
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "5"), "Publish"),
    h("label", { class: "field" }, h("span", {}, "Owner group"), ownerSel,
      h("div", { class: "muted small" }, "Must be able to read every table in the SQL.")),
    note, h("div", { class: "actions", style: null }, saveBtn, checkBtn, publishBtn), checkOut));

  async function save() {
    const spec = collect();
    if (!spec.name) throw new ApiError(400, "API name is required");
    const r = await api("PUT", `/apis/${spec.name}/draft`, { spec, note: note.value, test_params: testParams });
    toast(`Draft v${r.version} saved`, "good");
    if (isNew) { history.replaceState(null, "", `#/apis/${spec.name}/edit`); isNew = false; name = spec.name; f.name.disabled = true; }
    return spec;
  }
  function showCheck(r) {
    if (r.ok) checkOut.replaceChildren(h("div", { class: "callout good" }, "✓ Validation passed" + (r.sample ? `, test returned ${r.sample.rows} rows` : "")),
      r.objects ? h("div", { class: "muted small" }, "Reads ", r.objects.map(o => h("code", {}, o + " "))) : null,
      h("details", {}, h("summary", {}, "YAML"), h("pre", {}, r.yaml || "")));
    else checkOut.replaceChildren(h("div", { class: "callout bad" }, `✕ Failed at ${r.stage}: ${r.error}`));
  }
  async function check() { showCheck(await api("POST", "/check", { spec: collect(), test_params: testParams })); }
  async function publish() {
    const spec = await save();
    const r = await publishDraft(spec.name, note.value, ownerSel.value);
    if (!r) return;                       // huỷ ở bước xác nhận thay đổi làm vỡ
    if (!r.ok) { showCheck(r); return; }
    location.hash = `#/apis/${spec.name}`;
  }

  renderParams(); renderResp(); renderMeta(); renderTest();
  return view;
}

// ------------------------------------------------------------------ Đăng

// Đăng bản nháp đã lưu. Bản làm vỡ bên đang gọi -> hỏi xác nhận rồi gửi lại với ack_breaking.
// Trả kết quả của server ({ok, version} hoặc {ok:false, stage, error}), hoặc null nếu người dùng huỷ.
async function publishDraft(name, note, ownerGroup) {
  const go = (ack) => api("POST", `/apis/${name}/publish`, { note, ack_breaking: ack, owner_group: ownerGroup || null });
  let r;
  try { r = await go(false); }
  catch (e) {
    if (!(e instanceof ApiError && e.status === 409 && e.detail?.code === "BREAKING_CHANGE")) throw e;
    const d = await api("GET", `/apis/${name}`);
    if (!await confirmBreaking(e.detail.changes, d.systems)) return null;
    r = await go(true);
  }
  if (r.ok) toast(`✓ Published ${name} v${r.version}`, "good");
  return r;
}
function confirmBreaking(changes, systems) {
  return new Promise(resolve => {
    const ack = h("input", { type: "checkbox" });
    modal("Breaking change", h("div", {},
      h("div", { class: "callout warn" }, "⚠ Changes:", h("ul", {}, changes.map(c => h("li", {}, c)))),
      h("p", { class: "muted" }, `Affected systems: ${systems.map(x => x.code).join(", ") || "none"}`),
      h("label", { class: "check" }, ack, "I have notified the affected systems")),
      [{ label: "Cancel", sticky: true, onclick: () => resolve(false) },
       { label: "Publish anyway", class: "danger", onclick: () => { if (!ack.checked) { toast("Confirm before publishing", "bad"); return true; } resolve(true); } }]);
  });
}

// ------------------------------------------------------------------ Hệ thống kết nối

const PLANS = [
  { id: "low", name: "Low", rate_per_min: 60, burst: 10, concurrency: 2, desc: "Scheduled reports" },
  { id: "mid", name: "Medium", rate_per_min: 300, burst: 30, concurrency: 5, desc: "Internal applications" },
  { id: "high", name: "High", rate_per_min: 1200, burst: 100, concurrency: 20, desc: "High-volume integrations" },
  { id: "custom", name: "Custom", desc: "Set limits manually" },
];

async function pageSystems() {
  const d = await api("GET", "/systems");
  return h("div", {}, pageHead("Client systems", null,
    can("system.manage") ? h("button", { class: "primary", onclick: () => location.hash = "#/systems/new" }, "+ New system") : null),
    h("div", { class: "card" }, table([
      { label: "Code", render: r => h("a", { href: `#/systems/${r.code}` }, r.code) }, { label: "Name", key: "name" },
      { label: "Status", render: r => stateBadge(r.status) }, { label: "API", num: true, render: r => fmtNum(r.api_count) },
      { label: "Limits", render: r => `${r.rate_per_min}/min · ${r.concurrency} concurrent` + (r.daily_quota ? ` · ${fmtNum(r.daily_quota)}/day` : "") },
      { label: "Credentials", num: true, render: r => fmtNum(r.cred_active) },
      { label: "Requests 24h", num: true, render: r => fmtNum(r.calls_24h) }, { label: "429 24h", num: true, render: r => fmtNum(r.throttled_24h) },
      { label: "Last call", render: r => ago(r.last_call) },
    ], d.items, { onclick: r => location.hash = `#/systems/${r.code}`, empty: "No systems yet" })));
}

function planPicker(initial) {
  const st = { plan: { ...initial } };
  const match = PLANS.find(p => p.rate_per_min === initial.rate_per_min && p.burst === initial.burst && p.concurrency === initial.concurrency);
  let sel = match ? match.id : "custom";
  const f = {};
  const custom = h("div", { class: "form-grid" },
    h("label", { class: "field" }, h("span", {}, "Requests per minute"), f.rate = h("input", { type: "number", value: initial.rate_per_min })),
    h("label", { class: "field" }, h("span", {}, "Burst"), f.burst = h("input", { type: "number", value: initial.burst })),
    h("label", { class: "field" }, h("span", {}, "Concurrent requests"), f.conc = h("input", { type: "number", value: initial.concurrency })),
    h("label", { class: "field" }, h("span", {}, "Daily quota"), f.quota = h("input", { type: "number", value: initial.daily_quota ?? "" })));
  const cards = h("div", { class: "plans" });
  const renderCards = () => cards.replaceChildren(...PLANS.map(p => h("div", { class: "plan" + (sel === p.id ? " on" : ""), onclick: () => {
    sel = p.id; if (p.id !== "custom") { f.rate.value = p.rate_per_min; f.burst.value = p.burst; f.conc.value = p.concurrency; }
    renderCards();
  } }, h("div", { class: "name" }, (sel === p.id ? "● " : "○ ") + p.name), h("div", { class: "desc" }, p.id === "custom" ? p.desc : `${p.rate_per_min}/min, burst ${p.burst}, ${p.concurrency} concurrent`), h("div", { class: "desc" }, p.id !== "custom" ? p.desc : ""))));
  renderCards();
  return { el: h("div", {}, cards, custom), get: () => ({ rate_per_min: +f.rate.value, burst: +f.burst.value, concurrency: +f.conc.value, daily_quota: f.quota.value ? +f.quota.value : null }) };
}

function handoverModal(title, res, systemCode) {
  let done = false;
  const okBtn = { label: "Done", class: "primary", sticky: true, onclick: () => { if (!done && !confirmBox.checked) { toast("Copy or download the secret before closing. It cannot be shown again.", "bad"); return true; } } };
  const confirmBox = h("input", { type: "checkbox" });
  modal(title, h("div", {},
    h("div", { class: "callout warn" }, "⚠ The client secret is shown only once."),
    h("dl", { class: "kv" }, h("dt", {}, "client_id"), h("dd", {}, h("code", {}, res.client_id)), h("dt", {}, "client_secret"), h("dd", {}, h("div", { class: "secret-box" }, res.client_secret))),
    h("div", { class: "actions" },
      h("button", { onclick: async () => { await navigator.clipboard.writeText(res.handover); done = true; toast("Copied", "good"); } }, "Copy credentials"),
      h("button", { onclick: () => { download(`${systemCode}-credentials.txt`, res.handover); done = true; } }, "Download .txt"),
      h("button", { onclick: async () => { const sp = await api("GET", `/systems/${systemCode}/openapi`); download(`${systemCode}-openapi.json`, JSON.stringify(sp, null, 2), "application/json"); } }, "Download OpenAPI")),
    h("details", {}, h("summary", {}, "Preview"), h("pre", {}, res.handover)),
    h("label", { class: "check" }, confirmBox, "I have stored the secret securely")), [okBtn]);
}

async function pageSystemNew() {
  const apis = (await api("GET", "/apis")).items.filter(a => a.status === "published");
  let step = 0;
  const f = {};
  const info = h("div", { class: "form-grid" },
    h("label", { class: "field" }, h("span", {}, "System code"), f.code = h("input", { placeholder: "report-x" })),
    h("label", { class: "field" }, h("span", {}, "Name"), f.name = h("input", { placeholder: "Reporting System X" })),
    h("label", { class: "field" }, h("span", {}, "Contact"), f.contact = h("input", {})),
    h("label", { class: "field" }, h("span", {}, "Contact email"), f.email = h("input", { type: "email" })),
    h("label", { class: "field wide" }, h("span", {}, "Allowed IPs and CIDR ranges"), f.ips = h("textarea", { rows: 3, placeholder: "10.20.0.0/16\n172.16.5.10" }), h("div", { class: "muted small" }, "One per line. Leave empty to allow any source.")),
    h("label", { class: "field wide" }, h("span", {}, "Note"), f.note = h("textarea", { rows: 2 })));
  const apiBox = h("div", {}, apis.length ? apis.map(a => h("label", { class: "check", style: null }, f["api_" + a.name] = h("input", { type: "checkbox" }), h("code", {}, a.path), h("span", { class: "muted" }, ` ${a.name} — ${a.summary || ""}`), h("br", {}))) : h("div", { class: "empty" }, "No published APIs"));
  const plan = planPicker({ rate_per_min: 60, burst: 10, concurrency: 2, daily_quota: null });
  const reviewBox = h("div", {});
  const panes = [info, apiBox, plan.el, reviewBox];
  const names = ["1. Details", "2. APIs", "3. Limits", "4. Review"];
  const stepsEl = h("div", { class: "steps" });
  const pane = h("div", {});
  const backBtn = h("button", { onclick: () => go(step - 1) }, "Back");
  const nextBtn = h("button", { class: "primary", onclick: (ev) => step < 3 ? go(step + 1) : guarded(ev.target, create) }, "Next");
  function body() {
    return { code: f.code.value.trim(), name: f.name.value.trim(), contact: f.contact.value.trim(), email: f.email.value.trim(), note: f.note.value,
      ip_allow: f.ips.value.split(/\s+/).filter(Boolean), apis: apis.filter(a => f["api_" + a.name].checked).map(a => a.name), plan: plan.get() };
  }
  function go(i) {
    if (i === 1 && step === 0 && (!/^[a-z][a-z0-9-]{2,30}$/.test(f.code.value.trim()) || !f.name.value.trim())) { toast("Code must be 3–31 lowercase letters, digits or hyphens and start with a letter. Name is required.", "bad"); return; }
    step = Math.max(0, i);
    stepsEl.replaceChildren(...names.map((n, j) => h("span", { class: "step" + (j === step ? " on" : j < step ? " done" : "") }, n)));
    if (step === 3) {
      const b = body();
      reviewBox.replaceChildren(h("dl", { class: "kv" },
        h("dt", {}, "System"), h("dd", {}, `${b.name} · ${b.code}`), h("dt", {}, "Contact"), h("dd", {}, `${b.contact || "—"} ${b.email ? "<" + b.email + ">" : ""}`),
        h("dt", {}, "Allowed IPs"), h("dd", {}, b.ip_allow.join(", ") || "Any"),
        h("dt", {}, "API"), h("dd", {}, b.apis.length ? b.apis.join(", ") : h("span", { class: "muted" }, "None")),
        h("dt", {}, "Limits"), h("dd", {}, `${b.plan.rate_per_min}/min, burst ${b.plan.burst}, ${b.plan.concurrency} concurrent` + (b.plan.daily_quota ? `, ${b.plan.daily_quota}/day` : ""))),
        h("div", { class: "callout info" }, `Creates client ${"sys-" + b.code + "-1"}. The secret is shown once.`));
    }
    pane.replaceChildren(panes[step]);
    backBtn.disabled = step === 0;
    nextBtn.textContent = step === 3 ? "Create" : "Next";
  }
  async function create() {
    const b = body();
    const res = await api("POST", "/systems", b);
    handoverModal(`${b.code} created`, res, b.code);
    location.hash = `#/systems/${b.code}`;
  }
  const view = h("div", {}, pageHead("New system"), h("div", { class: "card" }, stepsEl, pane, h("div", { class: "actions" }, backBtn, nextBtn)));
  go(0);
  return view;
}

async function pageSystem(code) {
  const d = await api("GET", `/systems/${code}`);
  const sy = d.system, admin = can("system.manage");
  const reasonAct = (title, path, okLabel, okClass, help) => promptModal(title, [{ name: "reason", label: "Reason", type: "textarea", help }],
    async (v) => { await api("POST", `/systems/${code}${path}`, { reason: v.reason }); toast("Done", "good"); route(); }, okLabel, okClass);
  const acts = admin ? [
    sy.status === "active" ? h("button", { class: "danger", onclick: () => reasonAct(`Suspend ${code}`, "/suspend", "Suspend", "danger", "All requests from this system will be rejected with 403.") }, "Suspend")
      : h("button", { onclick: () => reasonAct(`Resume ${code}`, "/resume", "Resume", "primary") }, "Resume"),
    h("button", { onclick: () => reasonAct("Revoke active tokens", "/revoke-tokens", "Revoke", "danger", "Tokens issued before now will be rejected with 401. The system can still request new tokens.") }, "Revoke tokens"),
    h("button", { class: "primary", onclick: () => promptModal("Rotate credential", [{ name: "grace", label: "Keep the current credential valid for", type: "select", options: [["7", "7 days"], ["1", "1 day"], ["30", "30 days"], ["0", "Revoke immediately"]] }],
      async (v) => { const res = await api("POST", `/systems/${code}/credentials`, { grace_days: +v.grace }); handoverModal(`New credential for ${code}`, res, code); setTimeout(route, 50); }) }, "Rotate credential"),
  ] : [];
  const view = h("div", {}, pageHead(`${sy.name}`, h("span", { class: "inline" }, h("code", {}, sy.code), stateBadge(sy.status)), ...acts,
    h("button", { onclick: async () => { const sp = await api("GET", `/systems/${code}/openapi`); download(`${code}-openapi.json`, JSON.stringify(sp, null, 2), "application/json"); } }, "Download OpenAPI")));

  // thông tin + hạn mức
  const f = {};
  const plan = planPicker(sy);
  const infoCard = h("div", { class: "card" }, h("h2", {}, "Details and limits"), h("div", { class: "form-grid" },
    h("label", { class: "field" }, h("span", {}, "Name"), f.name = h("input", { value: sy.name, disabled: !admin })),
    h("label", { class: "field" }, h("span", {}, "Contact"), f.contact = h("input", { value: sy.contact || "", disabled: !admin })),
    h("label", { class: "field" }, h("span", {}, "Email"), f.email = h("input", { value: sy.email || "", disabled: !admin })),
    h("label", { class: "field wide" }, h("span", {}, "Allowed IPs and CIDR ranges"), f.ips = h("textarea", { rows: 2, disabled: !admin, value: (sy.ip_allow || []).join("\n") })),
    h("label", { class: "field wide" }, h("span", {}, "Note"), f.note = h("textarea", { rows: 2, disabled: !admin, value: sy.note || "" }))),
    admin ? plan.el : h("div", { class: "muted" }, `${sy.rate_per_min}/min, burst ${sy.burst}, ${sy.concurrency} concurrent` + (sy.daily_quota ? `, ${sy.daily_quota}/day` : "")),
    admin ? h("div", { class: "actions" }, h("button", { class: "primary", onclick: (ev) => guarded(ev.target, async () => {
      const r = await api("PATCH", `/systems/${code}`, { name: f.name.value, contact: f.contact.value, email: f.email.value, note: f.note.value, ip_allow: f.ips.value.split(/\s+/).filter(Boolean), plan: plan.get() });
      toast(Object.keys(r.changed).length ? `Saved: ${Object.keys(r.changed).join(", ")}` : "No changes", "good"); route();
    }) }, "Save")) : null);

  // API được cấp
  const all = (await api("GET", "/apis")).items.filter(a => a.status === "published");
  const granted = new Set(d.apis.map(a => a.name));
  const boxes = {};
  const apiCard = h("div", { class: "card" }, h("h2", {}, "Granted APIs"),
    all.length ? all.map(a => h("div", {}, h("label", { class: "check" }, boxes[a.name] = h("input", { type: "checkbox", checked: granted.has(a.name), disabled: !admin }), h("code", {}, a.path), h("span", { class: "muted" }, ` ${a.name}`)))) : h("div", { class: "empty" }, "No published APIs"),
    admin ? h("div", { class: "actions" }, h("button", { class: "primary", onclick: (ev) => guarded(ev.target, async () => {
      const r = await api("PUT", `/systems/${code}/apis`, { apis: Object.entries(boxes).filter(([, el]) => el.checked).map(([n]) => n) });
      toast(`${r.added.length} added, ${r.removed.length} removed` + (r.db_error ? `. ${r.db_error}` : ""), r.db_error ? "bad" : "good"); route();
    }) }, "Save")) : null);

  const credCard = h("div", { class: "card" }, h("h2", {}, "Credential"), table([
    { label: "client_id", render: r => h("code", {}, r.client_id) }, { label: "Status", render: r => stateBadge(r.status) },
    { label: "Created", render: r => `${r.created_by}, ${fmtTime(r.created_at)}` },
    { label: "Expires", render: r => r.status === "revoked" ? `Revoked ${fmtTime(r.revoked_at)} by ${r.revoked_by}` : fmtTime(r.expires_at) },
    { label: "Last used", render: r => ago(r.last_used_at) },
    { label: "", render: r => admin && r.status !== "revoked" ? h("button", { class: "danger small", onclick: () => promptModal(`Revoke ${r.client_id}`, [{ name: "reason", label: "Reason", type: "textarea", help: "Existing tokens are rejected immediately and no new tokens can be issued." }],
      async (v) => { await api("POST", `/systems/${code}/credentials/${r.client_id}/revoke`, { reason: v.reason }); toast("Credential revoked", "good"); route(); }, "Revoke", "danger") }, "Revoke") : "" },
  ], d.credentials));

  const usageCard = h("div", { class: "card" }, h("h2", {}, "Usage · last 24 hours"), h("p", { class: "muted" }, "Loading…"));
  api("GET", `/usage/summary?hours=24&system=${code}`).then(us => usageCard.replaceChildren(h("h2", {}, "Usage · last 24 hours"), usageBlock(us, 24))).catch(() => { });
  const dbCard = h("div", { class: "card" }, h("h2", {}, "Data access"),
    h("p", { class: "muted small" }, "StarRocks user ", h("code", {}, d.db_user),
      d.access_backend === "ranger" ? " · access managed by Apache Ranger" : " · access managed by StarRocks grants"),
    table([{ label: "Object", render: r => h("code", {}, r.obj) }, { label: "Type", key: "kind" },
      ...(d.access_backend === "ranger" ? [{ label: "Ranger policy", render: r => h("code", {}, r.policy) }] : []),
      { label: "Granted at", render: r => fmtTime(r.granted_at) }],
      d.db_access, { empty: "No access granted" }));
  view.append(infoCard, apiCard, dbCard, credCard, usageCard);
  return view;
}

// ------------------------------------------------------------------ Sử dụng

function usageBlock(us, hours) {
  const t = us.totals;
  return h("div", {},
    h("div", { class: "tiles" }, tile("Requests", fmtNum(t.calls)), tile("Success", fmtNum(t.ok), t.calls ? `${Math.round(100 * t.ok / t.calls)}%` : ""),
      tile("Throttled", fmtNum(t.throttled)), tile("Denied", fmtNum(t.denied)),
      tile("Server errors", fmtNum(t.server_errors)), tile("p95", fmtMs(t.p95), `p50 ${fmtMs(t.p50)} · ${fmtNum(t.cache_hits)} cache hits`)),
    trafficChart(us.series, hours, us.bucket_min),
    h("div", { class: "grid grid-2" },
      h("div", {}, h("h3", {}, "By API"), table([{ label: "API", render: r => r.api_name ? h("a", { href: `#/apis/${r.api_name}` }, r.api_name) : "—" },
        { label: "Requests", num: true, render: r => fmtNum(r.calls) }, { label: "4xx", num: true, render: r => fmtNum(r.client_errors) },
        { label: "5xx", num: true, render: r => fmtNum(r.server_errors) }, { label: "p95", num: true, render: r => fmtMs(r.p95) }], us.by_api)),
      h("div", {}, h("h3", {}, "By status"), table([{ label: "Status", render: r => statusCodeBadge(r.status, r.code) }, { label: "Count", num: true, render: r => fmtNum(r.n) }], us.by_code, { empty: "No errors" }))),
    h("h3", {}, "By source IP"), table([{ label: "IP", render: r => h("code", {}, r.ip || "—") }, { label: "Requests", num: true, render: r => fmtNum(r.calls) },
      { label: "Denied", num: true, render: r => fmtNum(r.denied) }, { label: "System", render: r => (r.systems || []).join(", ") || "—" }], us.by_ip));
}

async function pageUsage() {
  const sel = { hours: 24, system: "", api: "", errors: false };
  const [systems, apis] = await Promise.all([api("GET", "/systems").catch(() => ({ items: [] })), api("GET", "/apis")]);
  const body = h("div", {}), events = h("div", {});
  const hoursSel = h("div", { class: "tabs", role: "group", "aria-label": "Time range" });
  const RANGES = [[1, "1h"], [6, "6h"], [24, "24h"], [168, "7d"]];
  const renderRanges = () => hoursSel.replaceChildren(...RANGES.map(([v, l]) => h("button", { class: sel.hours === v ? "on" : "", "aria-pressed": String(sel.hours === v),
    onclick: () => { sel.hours = v; renderRanges(); load(); } }, l)));
  renderRanges();
  const sysSel = h("select", { onchange: e => { sel.system = e.target.value; load(); } }, h("option", { value: "" }, "All systems"), systems.items.map(x => h("option", { value: x.code }, x.code)));
  const apiSel = h("select", { onchange: e => { sel.api = e.target.value; load(); } }, h("option", { value: "" }, "All APIs"), apis.items.map(x => h("option", { value: x.name }, x.name)));
  const errBox = h("input", { type: "checkbox", onchange: e => { sel.errors = e.target.checked; load(); } });
  async function load() {
    const q = `hours=${sel.hours}&system=${encodeURIComponent(sel.system)}&api=${encodeURIComponent(sel.api)}`;
    const [us, ev] = await Promise.all([api("GET", `/usage/summary?${q}`), api("GET", `/usage/events?limit=100&system=${encodeURIComponent(sel.system)}&api=${encodeURIComponent(sel.api)}&errors_only=${sel.errors}`)]);
    body.replaceChildren(usageBlock(us, sel.hours));
    events.replaceChildren(table([{ label: "Time", render: r => fmtTime(r.ts) + ":" + String(new Date(r.ts).getSeconds()).padStart(2, "0") },
      { label: "System", render: r => r.system_code || h("span", { class: "muted" }, "—") }, { label: "API", render: r => r.api_name || "—" },
      { label: "Status", render: r => statusCodeBadge(r.status, r.code) }, { label: "ms", num: true, render: r => Math.round(r.ms) },
      { label: "Cache", render: r => r.cache || "" }, { label: "IP", render: r => h("code", {}, r.ip || "") },
      { label: "Request id", render: r => h("code", { class: "small" }, (r.request_id || "").slice(0, 8)) }], ev.items, { tall: true, empty: "No requests" }));
  }
  await load();
  return h("div", {}, pageHead("Usage"),
    h("div", { class: "card" }, h("div", { class: "toolbar" }, hoursSel, sysSel, apiSel), body),
    h("div", { class: "card" }, h("div", { class: "page-head" }, h("h2", {}, "Recent requests"), h("label", { class: "check" }, errBox, "Errors only")), events));
}

// ------------------------------------------------------------------ Nhật ký

async function pageAudit() {
  const f = {};
  const out = h("div", {});
  async function load() {
    const q = new URLSearchParams({ action: f.action.value, actor: f.actor.value, target: f.target.value, limit: 300 });
    const d = await api("GET", `/audit?${q}`);
    out.replaceChildren(table([{ label: "Time", render: r => fmtTime(r.ts) },
      { label: "Actor", render: r => h("span", { title: (r.roles || []).join(", ") }, r.actor) },
      { label: "Action", render: r => h("code", {}, r.action) },
      { label: "Target", render: r => h("span", {}, r.target_id || "—", r.target_type ? h("span", { class: "muted small" }, " " + r.target_type) : null) },
      { label: "Details", render: r => Object.keys(r.detail || {}).length ? h("details", {}, h("summary", {}, "View"), h("pre", {}, JSON.stringify(r.detail, null, 2))) : "" },
      { label: "IP", render: r => h("code", {}, r.ip || "") }], d.items, { tall: true, empty: "No matching entries" }));
  }
  let timer;
  const reload = () => { clearTimeout(timer); timer = setTimeout(() => guarded(null, load), 300); };
  f.action = h("select", { "aria-label": "Action", onchange: reload },
    [["", "All actions"], ["api.", "APIs"], ["system.", "Systems"], ["auth.", "Sign-ins"]].map(([v, l]) => h("option", { value: v }, l)));
  f.actor = h("input", { type: "search", placeholder: "Actor", "aria-label": "Actor", oninput: reload });
  f.target = h("input", { type: "search", placeholder: "API or system", "aria-label": "Target", oninput: reload });
  const view = h("div", {}, pageHead("Audit log"),
    h("div", { class: "card" }, h("div", { class: "toolbar" }, f.action, f.actor, f.target), out));
  await load();
  return view;
}

// ------------------------------------------------------------------ khởi động

(async function init() {
  try { ME = await api("GET", "/me"); }
  catch (e) { if (e.status !== 401) $("#main").replaceChildren(h("div", { class: "callout bad" }, errMsg(e))); return; }
  renderUser();
  window.addEventListener("hashchange", route);
  route();
})();
