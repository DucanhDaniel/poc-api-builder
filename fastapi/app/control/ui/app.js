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
  return n.toLocaleString("vi-VN");
}
function fmtMs(n) { return n === null || n === undefined ? "—" : `${Math.round(n)} ms`; }
function fmtTime(t) {
  if (!t) return "—";
  const d = new Date(t);
  return d.toLocaleString("vi-VN", { hour12: false, day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
}
function ago(t) {
  if (!t) return "chưa có";
  const sec = (Date.now() - new Date(t).getTime()) / 1000;
  if (sec < 60) return "vừa xong";
  if (sec < 3600) return `${Math.floor(sec / 60)} phút trước`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} giờ trước`;
  return `${Math.floor(sec / 86400)} ngày trước`;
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
    throw new ApiError(401, "Chưa đăng nhập");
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
function promptModal(title, fields, onOk, okLabel = "Xác nhận", okClass = "primary") {
  const inputs = {};
  const body = h("div", {}, fields.map(f => h("label", { class: "field" }, h("span", {}, f.label),
    inputs[f.name] = f.type === "textarea" ? h("textarea", { rows: 3, placeholder: f.placeholder || "" }) :
      f.type === "select" ? h("select", {}, f.options.map(o => h("option", { value: o[0] }, o[1]))) :
        h("input", { type: f.type || "text", placeholder: f.placeholder || "", value: f.value ?? "" }),
    f.help ? h("div", { class: "muted small" }, f.help) : null)));
  modal(title, body, [{ label: "Huỷ" }, {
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
  draft: ["Nháp", "mute", "✎"], in_review: ["Chờ duyệt", "info", "⧗"], rejected: ["Bị từ chối", "bad", "✕"],
  published: ["Đã đăng", "good", "✓"], superseded: ["Bản cũ", "mute", "↺"], failed: ["Không đăng được", "bad", "!"],
  retired: ["Đã gỡ", "mute", "⊘"], active: ["Hoạt động", "good", "✓"], suspended: ["Tạm khóa", "bad", "⏸"],
  expiring: ["Sắp hết hạn", "warn", "⧗"], revoked: ["Đã thu hồi", "mute", "⊘"],
};
function stateBadge(st) { const [t, k, i] = STATE[st] || [st, "mute", ""]; return badge(t, k, i); }
function healthBadge(hv, detail) {
  if (!hv) return badge("Chưa kiểm", "mute", "?");
  if (hv === "ok") return badge("Chạy tốt", "good", "✓");
  if (hv === "unknown") return h("span", { title: detail || "" }, badge("Không rõ", "warn", "?"));
  return h("span", { title: detail || "" }, badge("Lỗi", "bad", "✕"));
}
function stabilityBadge(spec) {
  const st = spec?.stability || "stable";
  if (st === "deprecated") return badge("Ngừng hỗ trợ" + (spec.sunset ? ` · gỡ ${spec.sunset}` : ""), "warn", "⚠");
  if (st === "experimental") return badge("Thử nghiệm", "info", "β");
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
  if (!rows.length) return h("div", { class: "empty" }, opts.empty || "Chưa có dữ liệu");
  return h("div", { class: "table-wrap" + (opts.tall ? " tall" : "") }, h("table", {},
    h("thead", {}, h("tr", {}, cols.map(c => h("th", { class: c.num ? "num" : "" }, c.label)))),
    h("tbody", {}, rows.map(r => h("tr", { class: opts.onclick ? "click" : "", onclick: opts.onclick ? () => opts.onclick(r) : null },
      cols.map(c => h("td", { class: (c.num ? "num " : "") + (c.cls || "") }, c.render ? c.render(r) : (r[c.key] ?? "—"))))))));
}
function tile(label, value, note) { return h("div", { class: "tile" }, h("div", { class: "label" }, label), h("div", { class: "value" }, value), note ? h("div", { class: "note" }, note) : null); }
function pageHead(title, sub, ...actions) { return h("div", { class: "page-head" }, h("div", {}, h("h1", {}, title), sub ? h("div", { class: "sub" }, sub) : null), h("div", { class: "actions" }, actions)); }

// ------------------------------------------------------------------ biểu đồ lưu lượng (cột chồng theo trạng thái)

const SERIES = [
  { key: "ok", label: "Thành công", icon: "✓", color: "#0aac23", sw: "sw-good" },
  { key: "throttled", label: "Bị giới hạn (429)", icon: "⏸", color: "#fbb315", sw: "sw-warn" },
  { key: "errors", label: "Lỗi", icon: "✕", color: "#dc3c3d", sw: "sw-bad" },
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
  const tableBtn = h("button", { class: "link small" }, "Xem dạng bảng");
  const tableView = h("div", { class: "hidden" }, table(
    [{ label: "Thời điểm", render: r => fmtTime(r.t) }, ...SERIES.map(sr => ({ label: sr.label, num: true, render: r => fmtNum(r[sr.key]) }))],
    pts.filter(p => p.ok + p.throttled + p.errors > 0).reverse(), { tall: true, empty: "Không có request trong khoảng này" }));
  tableBtn.onclick = () => { const on = tableView.classList.toggle("hidden"); tableBtn.textContent = on ? "Xem dạng bảng" : "Ẩn bảng"; };
  wrap.append(h("div", { class: "inline", style: null }, legend, h("span", { class: "muted small" }, " "), tableBtn));

  const W = 900, H = 190, L = 44, R = 8, T = 8, B = 24;
  const pw = W - L - R, ph = H - T - B;
  const max = niceMax(Math.max(1, ...pts.map(p => p.ok + p.throttled + p.errors)));
  const n = pts.length, gap = n > 120 ? 1 : 2;
  const bw = Math.max(1, (pw - gap * (n - 1)) / n);
  const svg = s("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Lưu lượng theo thời gian" });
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
      tip.replaceChildren(h("div", { class: "tt-title" }, fmtTime(p.t) + (bucketMin >= 60 ? " (1 giờ)" : ` (${bucketMin} phút)`)),
        SERIES.map(sr => h("div", { class: "tt-row" }, h("span", {}, h("span", { class: `swatch ${sr.sw}` }), `${sr.icon} ${sr.label}`), h("b", {}, fmtNum(p[sr.key])))),
        h("div", { class: "tt-row" }, h("span", {}, "Tổng"), h("b", {}, fmtNum(total))));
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
    ["API dữ liệu", [
      ["#/", "Tổng quan", "api.read", "home"],
      ["#/apis", "API", "api.read", "code"],
    ]],
    ["Kết nối", [
      ["#/systems", "Hệ thống kết nối", "system.read", "network"],
      ["#/usage", "Sử dụng", "usage.read", "chart"],
    ]],
    ["Quản trị", [
      ["#/audit", "Nhật ký thao tác", "audit.read", "history"],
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
  const roleName = { admin: "Quản trị", engineer: "Data Engineer" };
  const name = ME.name || ME.username;
  const initials = name.split(/\s+/).filter(Boolean).slice(-2).map(w => w[0]).join("").toUpperCase();
  $("#brand").replaceChildren(h("span", { class: "logo" }, icon("db")), h("span", {}, "Data API Platform", h("span", { class: "sub" }, "Cổng quản trị")));
  $("#userbox").replaceChildren(h("div", { class: "user" },
    h("span", { class: "avatar", "aria-hidden": "true" }, initials),
    h("span", { class: "who" }, h("span", { class: "name", title: ME.username }, name), h("span", { class: "role" }, ME.roles.map(r => roleName[r] || r).join(" · "))),
    h("button", {
      class: "icon-btn", title: "Đăng xuất", "aria-label": "Đăng xuất",
      onclick: async () => { const r = await fetch("/portal/auth/logout", { method: "POST", headers: { "X-CSRF-Token": ME.csrf }, credentials: "same-origin" }); location.href = r.ok ? (await r.json()).redirect : "/portal/"; }
    }, icon("logout"))));
  renderStatus();
}
async function renderStatus() {
  const box = $("#statusbox");
  const chip = (cls, text) => box.replaceChildren(h("div", { class: "status-chip", role: "status" }, h("span", { class: "dot " + cls }), h("span", {}, text)));
  if (!can("api.read")) return;
  chip("", "Đang kiểm tra runtime…");
  try {
    const rt = await api("GET", "/runtime");
    if (!rt.reachable) return chip("bad", "Data API không phản hồi");
    const errs = rt.workers.filter(w => w.last_error).length;
    const fps = new Set(rt.workers.map(w => w.fingerprint)).size;
    if (errs) chip("warn", `${errs} worker báo lỗi nạp API`);
    else if (fps > 1) chip("warn", "Các worker đang lệch cấu hình");
    else chip("good", `Data API hoạt động · ${rt.workers[0]?.apis ?? 0} API`);
  } catch { chip("bad", "Không lấy được trạng thái"); }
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
      main.replaceChildren(h("p", { class: "muted" }, "Đang tải…"));
      try { const view = await fn(m); if (view) main.replaceChildren(view); }
      catch (e) { main.replaceChildren(h("div", { class: "callout bad" }, errMsg(e))); }
      window.scrollTo(0, 0);
      return;
    }
  }
  main.replaceChildren(h("div", { class: "empty" }, "Không có trang này"));
}

// ------------------------------------------------------------------ Tổng quan

async function pageOverview() {
  const [ov, us] = await Promise.all([api("GET", "/overview"), can("usage.read") ? api("GET", "/usage/summary?hours=24") : null]);
  const c = ov.counts, t = us?.totals || {};
  const view = h("div", {}, pageHead("Tổng quan", "Tình trạng API, hệ thống kết nối và lưu lượng 24 giờ qua"));
  view.append(h("div", { class: "tiles" },
    tile("API đang chạy", fmtNum(c.published), c.unhealthy ? `${c.unhealthy} lỗi khi kiểm` : "tất cả chạy tốt"),
    tile("API đang soạn", fmtNum(c.drafts), "chưa đăng lần nào"),
    tile("Hệ thống kết nối", fmtNum(c.systems_active), c.systems_suspended ? `${c.systems_suspended} đang tạm khóa` : "không có hệ thống bị khóa"),
    tile("Request 24h", fmtNum(t.calls), `${fmtNum(t.ok)} thành công`),
    tile("Bị giới hạn 24h", fmtNum(t.throttled), `${fmtNum(t.denied)} bị từ chối quyền`),
    tile("p95 độ trễ", fmtMs(t.p95), `p50 ${fmtMs(t.p50)}`)));
  const alerts = h("div", { class: "card" }, h("h2", {}, "Cần chú ý"));
  if (!ov.alerts.length) alerts.append(h("div", { class: "callout good" }, "✓ Không có cảnh báo"));
  for (const a of ov.alerts) alerts.append(h("div", { class: `callout ${a.level === "error" ? "bad" : "warn"}` }, a.level === "error" ? "✕ " : "⚠ ", h("a", { href: a.link }, a.text)));
  view.append(alerts);
  if (us) {
    view.append(h("div", { class: "card" }, h("h2", {}, "Lưu lượng 24 giờ"), trafficChart(us.series, 24, us.bucket_min)));
    view.append(h("div", { class: "card" }, h("h2", {}, "Hệ thống gọi nhiều nhất"), table([
      { label: "Hệ thống", render: r => r.system_code ? h("a", { href: `#/systems/${r.system_code}` }, r.system_code) : h("span", { class: "muted" }, "(chưa xác định)") },
      { label: "Request", num: true, render: r => fmtNum(r.calls) },
      { label: "Bị giới hạn", num: true, render: r => fmtNum(r.throttled) },
      { label: "Lỗi", num: true, render: r => fmtNum(r.errors) },
      { label: "p95", num: true, render: r => fmtMs(r.p95) },
      { label: "Gần nhất", render: r => ago(r.last) },
    ], us.by_system.slice(0, 10))));
  }
  return view;
}

// ------------------------------------------------------------------ API: danh sách + chi tiết

async function pageApis() {
  const d = await api("GET", "/apis");
  return h("div", {},
    pageHead("API", "Mỗi API là một câu SQL đã được kiểm và chạy thử, chạy trên StarRocks qua Data API",
      can("api.edit") ? h("button", { class: "primary", onclick: () => location.hash = "#/apis/new" }, "+ Tạo API") : null),
    h("div", { class: "card" }, table([
      { label: "Tên", render: r => h("a", { href: `#/apis/${r.name}` }, r.name) },
      { label: "Path", render: r => h("code", {}, r.path) },
      { label: "Trạng thái", render: r => h("span", { class: "inline" }, stateBadge(r.status), r.open_state ? stateBadge(r.open_state) : null) },
      { label: "Bản đang chạy", render: r => r.published_version ? `v${r.published_version}` : "—" },
      { label: "Sức khỏe", render: r => r.status === "published" ? healthBadge(r.health, r.health_detail) : "—" },
      { label: "Hệ thống", num: true, render: r => fmtNum(r.systems) },
      { label: "Request 24h", num: true, render: r => fmtNum(r.calls_24h) },
      { label: "Nhóm / chủ", render: r => h("span", { class: "muted" }, `${r.grp || "—"} · ${r.owner || "—"}`) },
    ], d.items, { onclick: r => location.hash = `#/apis/${r.name}`, empty: "Chưa có API nào" })));
}

async function pageApi(name) {
  const d = await api("GET", `/apis/${name}`);
  const a = d.api, pub = d.published, open = d.open;
  const spec = (pub || open || {}).spec || {};
  const view = h("div", {});
  const acts = [];
  if (can("api.edit")) acts.push(h("button", { class: open ? "" : "primary", onclick: () => location.hash = `#/apis/${name}/edit` }, open ? "Tiếp tục soạn" : "Sửa (tạo bản mới)"));
  if (can("api.edit") && open) acts.push(h("button", { class: "primary", onclick: (ev) => guarded(ev.target, async () => {
    const r = await publishDraft(name, "");
    if (r && !r.ok) toast(`Không đăng được (${r.stage}): ${r.error}`, "bad");
    if (r) route();
  }) }, `Đăng v${open.version}`));
  if (a.status === "published") acts.push(h("button", { onclick: (ev) => guarded(ev.target, async () => { const r = await api("POST", `/apis/${name}/health`); toast(r.health === "ok" ? "✓ Chạy tốt" : `Kết quả: ${r.health} ${r.detail || ""}`, r.health === "ok" ? "good" : "bad"); route(); }) }, "Kiểm sức khỏe"));
  if (a.status === "published" && can("api.publish")) {
    if ((pub?.spec?.stability || "stable") === "deprecated")
      acts.push(h("button", { onclick: () => promptModal("Bỏ đánh dấu ngừng hỗ trợ", [{ name: "note", label: "Ghi chú", type: "textarea" }], async (v) => { const r = await api("POST", `/apis/${name}/deprecate`, { undo: true, note: v.note }); if (!r.ok) throw new ApiError(400, r.error); toast("Đã bỏ đánh dấu", "good"); route(); }) }, "Bỏ ngừng hỗ trợ"));
    else acts.push(h("button", { onclick: () => promptModal("Đánh dấu ngừng hỗ trợ", [
      { name: "sunset", label: "Ngày dự kiến gỡ (Sunset)", type: "date", help: "Data API gửi header Deprecation + Sunset trong mọi phản hồi để bên gọi kịp chuyển." },
      { name: "note", label: "Lý do / API thay thế", type: "textarea" }],
      async (v) => { const r = await api("POST", `/apis/${name}/deprecate`, { sunset: v.sunset || null, note: v.note }); if (!r.ok) throw new ApiError(400, r.error); toast("Đã đánh dấu ngừng hỗ trợ", "good"); route(); }) }, "Ngừng hỗ trợ"));
    acts.push(h("button", { class: "danger", onclick: () => promptModal(`Gỡ API ${name}`, [
      { name: "confirm", label: `Gõ "${name}" để xác nhận`, help: `API trả 404 ngay sau khi gỡ. ${d.systems.length} hệ thống đang được cấp sẽ bị rút quyền: ${d.systems.map(x => x.code).join(", ") || "không có"}.` },
      { name: "note", label: "Lý do", type: "textarea" }],
      async (v) => { const r = await api("POST", `/apis/${name}/retire`, v); if (!r.ok) throw new ApiError(400, r.error); toast("Đã gỡ API", "good"); route(); }, "Gỡ API", "danger") }, "Gỡ"));
  }
  view.append(pageHead(name, h("span", { class: "inline" }, h("code", {}, a.path), stateBadge(a.status), pub ? stabilityBadge(pub.spec) : null, a.status === "published" ? healthBadge(a.health, a.health_detail) : null), ...acts));
  if (a.health === "error") view.append(h("div", { class: "callout bad" }, "✕ Lần kiểm gần nhất (", fmtTime(a.health_at), "): ", a.health_detail));

  if (open) {
    const card = h("div", { class: "card" }, h("h2", {}, `Bản đang mở: v${open.version} `, stateBadge(open.state)),
      h("div", { class: "muted" }, `Soạn bởi ${open.author}, cập nhật ${fmtTime(open.updated_at)}`));
    if (open.check_result && !open.check_result.ok) card.append(h("div", { class: "callout bad" }, `✕ Kiểm lỗi (${open.check_result.stage}): ${open.check_result.error}`));
    if (d.breaking.length) card.append(h("div", { class: "callout warn" }, "⚠ Thay đổi làm vỡ bên đang gọi:", h("ul", {}, d.breaking.map(b => h("li", {}, b)))));
    view.append(card);
  }
  const tabs = ["Định nghĩa", "Phiên bản", "Hệ thống được cấp", "Sử dụng"];
  const body = h("div", {});
  const tabBar = h("div", { class: "tabs" });
  const show = async (i) => {
    [...tabBar.children].forEach((b, j) => b.classList.toggle("on", i === j));
    body.replaceChildren(h("p", { class: "muted" }, "Đang tải…"));
    if (i === 0) body.replaceChildren(specView(spec), h("h3", {}, "YAML Data API đang chạy"), h("pre", {}, (pub || open)?.yaml || ""));
    if (i === 1) body.replaceChildren(versionsView(name, d.versions));
    if (i === 2) body.replaceChildren(table([
      { label: "Hệ thống", render: r => h("a", { href: `#/systems/${r.code}` }, r.code) }, { label: "Tên", key: "name" },
      { label: "Trạng thái", render: r => stateBadge(r.status) }, { label: "Cấp bởi", render: r => `${r.granted_by}, ${fmtTime(r.granted_at)}` },
      { label: "Gọi gần nhất", render: r => ago(r.last_call) }], d.systems, { empty: "Chưa cấp cho hệ thống nào" }));
    if (i === 3) { const us = await api("GET", `/usage/summary?hours=24&api=${name}`); body.replaceChildren(usageBlock(us, 24)); }
  };
  tabs.forEach((t, i) => tabBar.append(h("button", { onclick: () => show(i) }, t)));
  view.append(h("div", { class: "card" }, tabBar, body));
  show(0);
  return view;
}

function specView(sp) {
  if (!sp || !sp.name) return h("div", { class: "empty" }, "Chưa có định nghĩa");
  const params = Object.entries(sp.params || {});
  return h("div", {},
    h("dl", { class: "kv" },
      h("dt", {}, "Mô tả"), h("dd", {}, sp.summary || "—", sp.description ? h("div", { class: "muted" }, sp.description) : null),
      h("dt", {}, "Nhóm / chủ sở hữu"), h("dd", {}, `${sp.group || "—"} / ${sp.owner || "—"}`),
      h("dt", {}, "Giới hạn"), h("dd", {}, `timeout ${sp.timeout_sec ?? 60}s · limit mặc định ${sp.default_limit ?? 100}, tối đa ${sp.max_limit ?? 1000}` +
        (sp.max_date_range_days ? ` · khoảng ngày ≤ ${sp.max_date_range_days}` : "") + (sp.cache_ttl_sec ? ` · cache ${sp.cache_ttl_sec}s` : " · không cache") +
        (sp.pagination ? ` · keyset theo ${sp.pagination.key}` : ""))),
    h("h3", {}, "Tham số"), table([{ label: "Tên", render: r => h("code", {}, r[0]) }, { label: "Kiểu", render: r => r[1].type },
      { label: "Bắt buộc", render: r => r[1].required ? "có" : "" }, { label: "Ràng buộc", render: r => [r[1].ge != null ? `≥ ${r[1].ge}` : "", r[1].le != null ? `≤ ${r[1].le}` : "", r[1].max_length ? `dài ≤ ${r[1].max_length}` : ""].filter(Boolean).join(", ") },
      { label: "Mô tả", render: r => r[1].description || "" }], params, { empty: "Không có tham số" }),
    h("h3", {}, "Cột trả về"), table([{ label: "Cột", render: r => h("code", {}, r[0]) }, { label: "Kiểu", render: r => r[1] }], Object.entries(sp.response || {})),
    h("h3", {}, "SQL"), h("pre", {}, sp.sql || ""));
}

function versionsView(name, versions) {
  const SRC = { portal: "portal", file: "file (Git)", rollback: "quay về", lifecycle: "vòng đời" };
  const wrap = h("div", {});
  const diffBox = h("div", {});
  wrap.append(table([
    { label: "Bản", render: r => `v${r.version}` }, { label: "Trạng thái", render: r => stateBadge(r.state) },
    { label: "Nguồn", render: r => SRC[r.source] || r.source }, { label: "Soạn", key: "author" },
    { label: "Người đăng", render: r => r.published_at ? (r.reviewer || "—") : "—" },
    { label: "Đăng lúc", render: r => fmtTime(r.published_at) }, { label: "Ghi chú", render: r => h("span", { class: "small" }, r.note || "") },
    {
      label: "", render: r => h("span", { class: "inline" },
        h("button", { class: "link small", onclick: async () => { const v = await api("GET", `/apis/${name}/versions/${r.version}`); modal(`${name} v${r.version}`, h("pre", {}, v.yaml || JSON.stringify(v.spec, null, 2)), [{ label: "Đóng" }]); } }, "YAML"),
        versions.find(x => x.version < r.version) ? h("button", { class: "link small", onclick: async () => { const prev = versions.find(x => x.version < r.version); const df = await api("GET", `/apis/${name}/diff?a=${prev.version}&b=${r.version}`); diffBox.replaceChildren(h("h3", {}, `So v${prev.version} → v${r.version}`), diffView(df.diff)); } }, "So với bản trước") : null,
        r.state === "superseded" && can("api.publish") ? h("button", { class: "link small", onclick: () => promptModal(`Quay về v${r.version}`, [{ name: "note", label: "Lý do", type: "textarea" }], async (v) => { const res = await api("POST", `/apis/${name}/rollback`, { version: r.version, note: v.note }); if (!res.ok) throw new ApiError(400, res.error); toast(`Đã đăng lại nội dung v${r.version}`, "good"); route(); }) }, "Quay về") : null)
    }], versions), diffBox);
  return wrap;
}
function diffView(text) {
  if (!text) return h("div", { class: "callout info" }, "Hai bản giống nhau");
  return h("pre", { class: "diff" }, text.split("\n").map(l => h("span", { class: l.startsWith("@@") ? "hunk" : l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : "" }, l + "\n")));
}

// ------------------------------------------------------------------ Trình soạn API

const TYPES = ["str", "int", "float", "decimal", "bool", "date", "datetime"];

async function pageEditor(name) {
  let base = {}, testParams = {}, isNew = !name, readOnly = false, openState = null;
  if (name) {
    const d = await api("GET", `/apis/${name}`);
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
  const view = h("div", {}, pageHead(isNew ? "Tạo API mới" : `Sửa ${name}`,
    "Soạn SQL → kiểm tham số và cột → chạy thử → đăng. API lên sóng ngay khi mọi worker của Data API đã nạp xong."));

  // 1. SQL + danh mục bảng
  f.sql = h("textarea", { class: "sql", spellcheck: "false", value: st.sql });
  const analyzeMsg = h("div", {});
  const catalogBox = h("div", { class: "catalog" }, h("div", { class: "empty small" }, "Đang tải danh mục…"));
  const insertAtCursor = (text) => { const ta = f.sql; const [a, b] = [ta.selectionStart, ta.selectionEnd]; ta.setRangeText(text, a, b, "end"); ta.focus(); };
  api("GET", "/catalog").then(c => {
    catalogBox.replaceChildren(...c.schemas.map(sc => h("div", {}, h("div", { class: "schema" }, sc.schema, sc.error ? h("span", { class: "muted small", title: sc.error }, " (lỗi)") : null),
      sc.tables.map(t => {
        const cols = h("div", {});
        const fq = sc.schema.includes(".") ? `${sc.schema}.${t}` : `${sc.schema}.${t}`;
        return h("div", {}, h("div", { class: "tbl", title: "Bấm để xem cột, bấm đúp để chèn tên bảng", ondblclick: () => insertAtCursor(fq), onclick: async () => {
          if (cols.childElementCount) { cols.replaceChildren(); return; }
          try { const r = await api("GET", `/catalog/columns?table=${encodeURIComponent(fq)}`); cols.replaceChildren(...r.columns.map(cc => h("div", { class: "col", title: "Bấm để chèn tên cột", onclick: () => insertAtCursor(cc.name) }, h("span", {}, cc.name), h("span", { class: "muted" }, cc.type.toLowerCase())))); }
          catch (e) { cols.replaceChildren(h("div", { class: "col" }, errMsg(e))); }
        } }, t), cols);
      }))));
  }).catch(e => catalogBox.replaceChildren(h("div", { class: "empty small" }, errMsg(e))));
  const analyzeBtn = h("button", { class: "primary", disabled: readOnly, onclick: (ev) => guarded(ev.target, analyze) }, "Phân tích SQL");
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "1"), "Câu SQL"),
    h("div", { class: "editor-grid" },
      h("div", {}, f.sql, h("div", { class: "muted small" }, "Tham số viết dạng :ten. Không viết LIMIT cuối câu (framework tự thêm). Phân trang keyset: lọc bằng :_after. Time travel: chèn {snapshot_clause} sau tên bảng Iceberg."),
        h("div", { class: "actions" }, analyzeBtn), analyzeMsg),
      h("div", {}, h("div", { class: "muted small" }, "Bảng/view đọc được (bấm để xem cột)"), catalogBox))));

  // 2. Tham số + cột
  const paramsBox = h("div", {}), respBox = h("div", {}), pagBox = h("div", {});
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "2"), "Tham số và cột trả về (suy từ SQL)"),
    h("h3", {}, "Tham số"), paramsBox, h("h3", {}, "Cột trả về"), respBox, pagBox));

  function renderParams() {
    const rows = Object.entries(st.params);
    if (!rows.length) { paramsBox.replaceChildren(h("div", { class: "empty small" }, st.analyzed ? "SQL không có tham số" : "Bấm Phân tích SQL")); return; }
    paramsBox.replaceChildren(h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, ["Tên", "Kiểu", "Bắt buộc", "Mặc định", "≥", "≤", "Dài tối đa", "Mô tả"].map(x => h("th", {}, x)))),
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
    respBox.replaceChildren(rows.length ? h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Cột"), h("th", {}, "Kiểu (suy từ StarRocks, sửa được)"), h("th", {}, "Trả về"))),
      h("tbody", {}, rows.map(([c, t]) => h("tr", {}, h("td", {}, h("code", {}, c)),
        h("td", {}, h("select", { disabled: readOnly, onchange: e => st.response[c] = e.target.value }, TYPES.map(x => h("option", { value: x, selected: t === x ? "selected" : null }, x)))),
        h("td", {}, h("button", { class: "link small", disabled: readOnly, onclick: () => { delete st.response[c]; renderResp(); renderMeta(); } }, "bỏ cột"))))))) : h("div", { class: "empty small" }, "Bấm Phân tích SQL"));
    pagBox.replaceChildren(st.usesKeyset ? h("div", { class: "form-grid" },
      h("label", { class: "field" }, h("span", {}, "Cột khóa phân trang (tăng dần, duy nhất)"), f.pagKey = h("select", { disabled: readOnly }, Object.keys(st.response).map(c => h("option", { value: c, selected: base.pagination?.key === c ? "selected" : null }, c)))),
      h("label", { class: "field" }, h("span", {}, "Giá trị :_after trang đầu"), f.pagInit = h("input", { disabled: readOnly, value: base.pagination?.initial ?? 0 }))) : "");
  }

  // 3. Thông tin + giới hạn
  const metaBox = h("div", {});
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "3"), "Thông tin và giới hạn"), metaBox));
  function inp(key, label, val, opts = {}) {
    f[key] = h("input", { value: val ?? "", disabled: readOnly || opts.disabled, type: opts.type || "text", placeholder: opts.placeholder || "" });
    return h("label", { class: "field" + (opts.wide ? " wide" : "") }, h("span", {}, label), f[key], opts.help ? h("div", { class: "muted small" }, opts.help) : null);
  }
  function renderMeta() {
    const dateParams = Object.entries(st.params).filter(([, p]) => ["date", "datetime"].includes(p.type)).map(([n]) => n);
    const dr = base.date_range || [];
    const keep = (k, d) => f[k] ? f[k].value : d;
    metaBox.replaceChildren(h("div", { class: "form-grid" },
      inp("name", "Tên API (không đổi sau khi tạo)", keep("name", base.name || name || ""), { disabled: !isNew, placeholder: "vd: kpi_daily_by_province" }),
      inp("path", "Path", keep("path", base.path || ""), { placeholder: "/v1/kpi/..." }),
      inp("group", "Nhóm (tag OpenAPI)", keep("group", base.group || "")),
      inp("owner", "Nhóm sở hữu", keep("owner", base.owner || "")),
      inp("summary", "Mô tả ngắn", keep("summary", base.summary || ""), { wide: true }),
      inp("description", "Mô tả chi tiết", keep("description", base.description || ""), { wide: true }),
      inp("tags", "Phân loại dữ liệu (cách nhau dấu phẩy)", keep("tags", (base.tags || []).join(", ")), { placeholder: "PII.None" }),
      inp("timeout_sec", "Timeout (giây)", keep("timeout_sec", base.timeout_sec ?? 60), { type: "number" }),
      inp("default_limit", "Số dòng mặc định", keep("default_limit", base.default_limit ?? 100), { type: "number" }),
      inp("max_limit", "Số dòng tối đa", keep("max_limit", base.max_limit ?? 1000), { type: "number" }),
      inp("cache_ttl_sec", "Cache (giây, 0 = tắt)", keep("cache_ttl_sec", base.cache_ttl_sec ?? 0), { type: "number" }),
      dateParams.length >= 2 ? h("label", { class: "field" }, h("span", {}, "Khoảng ngày: từ / đến"), h("div", { class: "inline" },
        f.drFrom = h("select", { disabled: readOnly }, h("option", { value: "" }, "—"), dateParams.map(n => h("option", { value: n, selected: (f.drFrom?.value ?? dr[0]) === n ? "selected" : null }, n))),
        f.drTo = h("select", { disabled: readOnly }, h("option", { value: "" }, "—"), dateParams.map(n => h("option", { value: n, selected: (f.drTo?.value ?? dr[1]) === n ? "selected" : null }, n))))) : (f.drFrom = f.drTo = null),
      dateParams.length >= 2 ? inp("max_date_range_days", "Khoảng ngày tối đa", keep("max_date_range_days", base.max_date_range_days ?? ""), { type: "number" }) : (f.max_date_range_days = null)));
  }

  // 4. Chạy thử
  const testBox = h("div", {}), testOut = h("div", {});
  const runBtn = h("button", { class: "primary", onclick: (ev) => guarded(ev.target, runTest) }, "Chạy thử");
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "4"), "Chạy thử"),
    h("div", { class: "muted small" }, "Chạy đúng đường xử lý của Data API (kiểm tham số, khoảng ngày, LIMIT, khớp schema), không cache. Tham số của lần chạy được lưu làm test mẫu: chạy lại trước khi đăng và mỗi lần kiểm sức khỏe."),
    testBox, h("div", { class: "actions" }, runBtn), testOut));
  f.test = {};
  function renderTest() {
    const rows = Object.entries(st.params);
    testBox.replaceChildren(h("div", { class: "form-grid" }, rows.map(([n, p]) => {
      const old = f.test[n]?.value ?? testParams[n] ?? "";
      f.test[n] = h("input", { type: p.type === "date" ? "date" : p.type === "datetime" ? "datetime-local" : "text", value: old });
      return h("label", { class: "field" }, h("span", {}, `${n} (${p.type}${p.required ? ", bắt buộc" : ""})`), f.test[n]);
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
    analyzeMsg.replaceChildren(h("div", { class: "callout good" }, `✓ SQL chạy được. ${r.params.length} tham số, ${r.columns.length} cột trả về` + (r.uses_keyset ? ", có phân trang keyset" : "") + (r.uses_snapshot ? ", có time travel (cần khai báo tham số snapshot_id kiểu int)" : "") + "."));
    if (r.uses_snapshot && !st.params.snapshot_id) st.params.snapshot_id = { type: "int", ge: 1, description: "Snapshot Iceberg (time travel), bỏ trống = mới nhất" };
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
    testOut.replaceChildren(h("div", { class: "callout good" }, `✓ HTTP 200 trong ${r.ms} ms, ${b.items.length} dòng` + (b.has_more ? ", còn trang sau" : "") + ". Tham số này sẽ được lưu làm test mẫu."),
      table(cols.map(c => ({ label: c, render: row => row[c] === null ? h("span", { class: "muted" }, "null") : String(row[c]) })), b.items, { tall: true, empty: "Không có dòng nào (vẫn hợp lệ)" }));
  }

  // thanh thao tác
  const checkOut = h("div", {});
  const saveBtn = h("button", { disabled: readOnly, onclick: (ev) => guarded(ev.target, save) }, "Lưu nháp");
  const checkBtn = h("button", { disabled: readOnly, onclick: (ev) => guarded(ev.target, check) }, "Kiểm tra đầy đủ");
  const publishBtn = h("button", { class: "primary", disabled: readOnly, onclick: (ev) => guarded(ev.target, publish) }, "Lưu và đăng");
  const note = h("textarea", { rows: 2, placeholder: "Ghi chú phiên bản: thay đổi gì, vì sao (ghi vào lịch sử và file YAML)", disabled: readOnly });
  view.append(h("div", { class: "card" }, h("h2", {}, h("span", { class: "section-num" }, "5"), "Lưu và đăng"),
    h("p", { class: "muted small" }, "Đăng sẽ kiểm lại toàn bộ và chạy thử với tham số mẫu ở mục 4. Lỗi thì không có gì thay đổi trên Data API."),
    note, h("div", { class: "actions", style: null }, saveBtn, checkBtn, publishBtn), checkOut));

  async function save() {
    const spec = collect();
    if (!spec.name) throw new ApiError(400, "Nhập tên API ở mục 3");
    const r = await api("PUT", `/apis/${spec.name}/draft`, { spec, note: note.value, test_params: testParams });
    toast(`Đã lưu nháp v${r.version}`, "good");
    if (isNew) { history.replaceState(null, "", `#/apis/${spec.name}/edit`); isNew = false; name = spec.name; f.name.disabled = true; }
    return spec;
  }
  function showCheck(r) {
    if (r.ok) checkOut.replaceChildren(h("div", { class: "callout good" }, `✓ Hợp lệ: cấu trúc, path, SQL trên StarRocks` + (r.sample ? `, test mẫu ${r.sample.rows} dòng` : "") + "."), h("details", {}, h("summary", {}, "YAML sẽ đăng"), h("pre", {}, r.yaml || "")));
    else checkOut.replaceChildren(h("div", { class: "callout bad" }, `✕ Lỗi ở bước ${r.stage}: ${r.error}`));
  }
  async function check() { showCheck(await api("POST", "/check", { spec: collect(), test_params: testParams })); }
  async function publish() {
    const spec = await save();
    const r = await publishDraft(spec.name, note.value);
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
async function publishDraft(name, note) {
  const go = (ack) => api("POST", `/apis/${name}/publish`, { note, ack_breaking: ack });
  let r;
  try { r = await go(false); }
  catch (e) {
    if (!(e instanceof ApiError && e.status === 409 && e.detail?.code === "BREAKING_CHANGE")) throw e;
    const d = await api("GET", `/apis/${name}`);
    if (!await confirmBreaking(e.detail.changes, d.systems)) return null;
    r = await go(true);
  }
  if (r.ok) toast(`✓ Đã đăng ${name} v${r.version}: Data API đã nạp xong`, "good");
  return r;
}
function confirmBreaking(changes, systems) {
  return new Promise(resolve => {
    const ack = h("input", { type: "checkbox" });
    modal("Bản mới làm vỡ bên đang gọi", h("div", {},
      h("div", { class: "callout warn" }, "⚠ Thay đổi:", h("ul", {}, changes.map(c => h("li", {}, c)))),
      h("p", { class: "muted" }, `Hệ thống đang được cấp API này: ${systems.map(x => x.code).join(", ") || "không có"}`),
      h("label", { class: "check" }, ack, "Tôi đã báo các hệ thống trên và chấp nhận thay đổi")),
      [{ label: "Huỷ", sticky: true, onclick: () => resolve(false) },
       { label: "Vẫn đăng", class: "danger", onclick: () => { if (!ack.checked) { toast("Tick ô xác nhận trước khi đăng", "bad"); return true; } resolve(true); } }]);
  });
}

// ------------------------------------------------------------------ Hệ thống kết nối

const PLANS = [
  { id: "low", name: "Thấp", rate_per_min: 60, burst: 10, concurrency: 2, desc: "Báo cáo định kỳ, gọi thưa" },
  { id: "mid", name: "Vừa", rate_per_min: 300, burst: 30, concurrency: 5, desc: "Ứng dụng nội bộ" },
  { id: "high", name: "Cao", rate_per_min: 1200, burst: 100, concurrency: 20, desc: "Hệ thống tích hợp lớn" },
  { id: "custom", name: "Tùy chỉnh", desc: "Tự nhập" },
];

async function pageSystems() {
  const d = await api("GET", "/systems");
  return h("div", {}, pageHead("Hệ thống kết nối", "Bên ngoài gọi Data API bằng OAuth2 client_credentials; hạn mức tính theo hệ thống",
    can("system.manage") ? h("button", { class: "primary", onclick: () => location.hash = "#/systems/new" }, "+ Cấp API cho hệ thống mới") : null),
    h("div", { class: "card" }, table([
      { label: "Mã", render: r => h("a", { href: `#/systems/${r.code}` }, r.code) }, { label: "Tên", key: "name" },
      { label: "Trạng thái", render: r => stateBadge(r.status) }, { label: "API", num: true, render: r => fmtNum(r.api_count) },
      { label: "Hạn mức", render: r => `${r.rate_per_min}/phút · ${r.concurrency} đồng thời` + (r.daily_quota ? ` · ${fmtNum(r.daily_quota)}/ngày` : "") },
      { label: "Credential", num: true, render: r => fmtNum(r.cred_active) },
      { label: "Request 24h", num: true, render: r => fmtNum(r.calls_24h) }, { label: "429 24h", num: true, render: r => fmtNum(r.throttled_24h) },
      { label: "Gọi gần nhất", render: r => ago(r.last_call) },
    ], d.items, { onclick: r => location.hash = `#/systems/${r.code}`, empty: "Chưa có hệ thống nào" })));
}

function planPicker(initial) {
  const st = { plan: { ...initial } };
  const match = PLANS.find(p => p.rate_per_min === initial.rate_per_min && p.burst === initial.burst && p.concurrency === initial.concurrency);
  let sel = match ? match.id : "custom";
  const f = {};
  const custom = h("div", { class: "form-grid" },
    h("label", { class: "field" }, h("span", {}, "Request / phút"), f.rate = h("input", { type: "number", value: initial.rate_per_min })),
    h("label", { class: "field" }, h("span", {}, "Burst (gọi dồn tối đa)"), f.burst = h("input", { type: "number", value: initial.burst })),
    h("label", { class: "field" }, h("span", {}, "Request đồng thời"), f.conc = h("input", { type: "number", value: initial.concurrency })),
    h("label", { class: "field" }, h("span", {}, "Quota / ngày (trống = không giới hạn)"), f.quota = h("input", { type: "number", value: initial.daily_quota ?? "" })));
  const cards = h("div", { class: "plans" });
  const renderCards = () => cards.replaceChildren(...PLANS.map(p => h("div", { class: "plan" + (sel === p.id ? " on" : ""), onclick: () => {
    sel = p.id; if (p.id !== "custom") { f.rate.value = p.rate_per_min; f.burst.value = p.burst; f.conc.value = p.concurrency; }
    renderCards();
  } }, h("div", { class: "name" }, (sel === p.id ? "● " : "○ ") + p.name), h("div", { class: "desc" }, p.id === "custom" ? p.desc : `${p.rate_per_min}/phút, burst ${p.burst}, ${p.concurrency} đồng thời`), h("div", { class: "desc" }, p.id !== "custom" ? p.desc : ""))));
  renderCards();
  return { el: h("div", {}, cards, custom), get: () => ({ rate_per_min: +f.rate.value, burst: +f.burst.value, concurrency: +f.conc.value, daily_quota: f.quota.value ? +f.quota.value : null }) };
}

function handoverModal(title, res, systemCode) {
  let done = false;
  const okBtn = { label: "Xong", class: "primary", sticky: true, onclick: () => { if (!done && !confirmBox.checked) { toast("Copy, tải file hoặc tick xác nhận trước khi đóng: secret không xem lại được", "bad"); return true; } } };
  const confirmBox = h("input", { type: "checkbox" });
  modal(title, h("div", {},
    h("div", { class: "callout warn" }, "⚠ Secret chỉ hiện MỘT lần ở đây. Portal không lưu và không xem lại được."),
    h("dl", { class: "kv" }, h("dt", {}, "client_id"), h("dd", {}, h("code", {}, res.client_id)), h("dt", {}, "client_secret"), h("dd", {}, h("div", { class: "secret-box" }, res.client_secret))),
    h("div", { class: "actions" },
      h("button", { onclick: async () => { await navigator.clipboard.writeText(res.handover); done = true; toast("Đã copy nội dung bàn giao", "good"); } }, "Copy nội dung bàn giao"),
      h("button", { onclick: () => { download(`ban-giao-${systemCode}.txt`, res.handover); done = true; } }, "Tải file bàn giao .txt"),
      h("button", { onclick: async () => { const sp = await api("GET", `/systems/${systemCode}/openapi`); download(`${systemCode}-openapi.json`, JSON.stringify(sp, null, 2), "application/json"); } }, "Tải OpenAPI")),
    h("details", {}, h("summary", {}, "Xem nội dung bàn giao"), h("pre", {}, res.handover)),
    h("label", { class: "check" }, confirmBox, "Tôi đã lưu secret ở nơi an toàn")), [okBtn]);
}

async function pageSystemNew() {
  const apis = (await api("GET", "/apis")).items.filter(a => a.status === "published");
  let step = 0;
  const f = {};
  const info = h("div", { class: "form-grid" },
    h("label", { class: "field" }, h("span", {}, "Mã hệ thống (dùng làm tên credential)"), f.code = h("input", { placeholder: "bao-cao-x" })),
    h("label", { class: "field" }, h("span", {}, "Tên hệ thống"), f.name = h("input", { placeholder: "Hệ thống Báo cáo X" })),
    h("label", { class: "field" }, h("span", {}, "Đầu mối"), f.contact = h("input", {})),
    h("label", { class: "field" }, h("span", {}, "Email đầu mối"), f.email = h("input", { type: "email" })),
    h("label", { class: "field wide" }, h("span", {}, "IP/dải IP được phép gọi (mỗi dòng một giá trị, trống = không giới hạn)"), f.ips = h("textarea", { rows: 3, placeholder: "10.20.0.0/16\n172.16.5.10" }), h("div", { class: "muted small" }, "Data API kiểm IP này ở mọi request (Fusio chỉ ghi nhận).")),
    h("label", { class: "field wide" }, h("span", {}, "Ghi chú"), f.note = h("textarea", { rows: 2 })));
  const apiBox = h("div", {}, apis.length ? apis.map(a => h("label", { class: "check", style: null }, f["api_" + a.name] = h("input", { type: "checkbox" }), h("code", {}, a.path), h("span", { class: "muted" }, ` ${a.name} — ${a.summary || ""}`), h("br", {}))) : h("div", { class: "empty" }, "Chưa có API nào đã đăng"));
  const plan = planPicker({ rate_per_min: 60, burst: 10, concurrency: 2, daily_quota: null });
  const reviewBox = h("div", {});
  const panes = [info, apiBox, plan.el, reviewBox];
  const names = ["1. Thông tin", "2. Chọn API", "3. Hạn mức", "4. Xem lại"];
  const stepsEl = h("div", { class: "steps" });
  const pane = h("div", {});
  const backBtn = h("button", { onclick: () => go(step - 1) }, "Quay lại");
  const nextBtn = h("button", { class: "primary", onclick: (ev) => step < 3 ? go(step + 1) : guarded(ev.target, create) }, "Tiếp");
  function body() {
    return { code: f.code.value.trim(), name: f.name.value.trim(), contact: f.contact.value.trim(), email: f.email.value.trim(), note: f.note.value,
      ip_allow: f.ips.value.split(/\s+/).filter(Boolean), apis: apis.filter(a => f["api_" + a.name].checked).map(a => a.name), plan: plan.get() };
  }
  function go(i) {
    if (i === 1 && step === 0 && (!/^[a-z][a-z0-9-]{2,30}$/.test(f.code.value.trim()) || !f.name.value.trim())) { toast("Mã: 3-31 ký tự chữ thường/số/'-', bắt đầu bằng chữ; tên không được trống", "bad"); return; }
    step = Math.max(0, i);
    stepsEl.replaceChildren(...names.map((n, j) => h("span", { class: "step" + (j === step ? " on" : j < step ? " done" : "") }, n)));
    if (step === 3) {
      const b = body();
      reviewBox.replaceChildren(h("dl", { class: "kv" },
        h("dt", {}, "Hệ thống"), h("dd", {}, `${b.name} (${b.code})`), h("dt", {}, "Đầu mối"), h("dd", {}, `${b.contact || "—"} ${b.email ? "<" + b.email + ">" : ""}`),
        h("dt", {}, "IP được phép"), h("dd", {}, b.ip_allow.join(", ") || "không giới hạn"),
        h("dt", {}, "API"), h("dd", {}, b.apis.length ? b.apis.join(", ") : h("span", { class: "muted" }, "chưa chọn (cấp sau được)")),
        h("dt", {}, "Hạn mức"), h("dd", {}, `${b.plan.rate_per_min}/phút, burst ${b.plan.burst}, ${b.plan.concurrency} đồng thời` + (b.plan.daily_quota ? `, ${b.plan.daily_quota}/ngày` : ""))),
        h("div", { class: "callout info" }, `Bấm Tạo: tạo credential ${"sys-" + b.code + "-1"} trong Keycloak, đẩy chính sách xuống Data API (hiệu lực ngay), hiện secret một lần.`));
    }
    pane.replaceChildren(panes[step]);
    backBtn.disabled = step === 0;
    nextBtn.textContent = step === 3 ? "Tạo" : "Tiếp";
  }
  async function create() {
    const b = body();
    const res = await api("POST", "/systems", b);
    handoverModal(`Đã tạo ${b.code}: bàn giao cho hệ thống`, res, b.code);
    location.hash = `#/systems/${b.code}`;
  }
  const view = h("div", {}, pageHead("Cấp API cho hệ thống mới"), h("div", { class: "card" }, stepsEl, pane, h("div", { class: "actions" }, backBtn, nextBtn)));
  go(0);
  return view;
}

async function pageSystem(code) {
  const d = await api("GET", `/systems/${code}`);
  const sy = d.system, admin = can("system.manage");
  const reasonAct = (title, path, okLabel, okClass, help) => promptModal(title, [{ name: "reason", label: "Lý do (ghi vào nhật ký)", type: "textarea", help }],
    async (v) => { await api("POST", `/systems/${code}${path}`, { reason: v.reason }); toast("Đã thực hiện, có hiệu lực ngay", "good"); route(); }, okLabel, okClass);
  const acts = admin ? [
    sy.status === "active" ? h("button", { class: "danger", onclick: () => reasonAct(`Tạm khóa ${code}`, "/suspend", "Tạm khóa", "danger", "Mọi request của hệ thống nhận 403 ngay, kể cả token còn hạn.") }, "Tạm khóa")
      : h("button", { onclick: () => reasonAct(`Mở lại ${code}`, "/resume", "Mở lại", "primary") }, "Mở lại"),
    h("button", { onclick: () => reasonAct("Thu hồi mọi token đang dùng", "/revoke-tokens", "Thu hồi", "danger", "Token đã cấp trước lúc này bị từ chối (401). Credential vẫn xin được token mới. Dùng khi nghi lộ token.") }, "Thu hồi token đang dùng"),
    h("button", { class: "primary", onclick: () => promptModal("Cấp credential mới", [{ name: "grace", label: "Credential cũ còn chạy thêm", type: "select", options: [["7", "7 ngày (khuyên dùng)"], ["1", "1 ngày"], ["30", "30 ngày"], ["0", "Thu hồi ngay"]] }],
      async (v) => { const res = await api("POST", `/systems/${code}/credentials`, { grace_days: +v.grace }); handoverModal(`Credential mới cho ${code}`, res, code); setTimeout(route, 50); }) }, "Đổi credential"),
  ] : [];
  const view = h("div", {}, pageHead(`${sy.name}`, h("span", { class: "inline" }, h("code", {}, sy.code), stateBadge(sy.status)), ...acts,
    h("button", { onclick: async () => { const sp = await api("GET", `/systems/${code}/openapi`); download(`${code}-openapi.json`, JSON.stringify(sp, null, 2), "application/json"); } }, "Tải OpenAPI")));

  // thông tin + hạn mức
  const f = {};
  const plan = planPicker(sy);
  const infoCard = h("div", { class: "card" }, h("h2", {}, "Thông tin và hạn mức"), h("div", { class: "form-grid" },
    h("label", { class: "field" }, h("span", {}, "Tên"), f.name = h("input", { value: sy.name, disabled: !admin })),
    h("label", { class: "field" }, h("span", {}, "Đầu mối"), f.contact = h("input", { value: sy.contact || "", disabled: !admin })),
    h("label", { class: "field" }, h("span", {}, "Email"), f.email = h("input", { value: sy.email || "", disabled: !admin })),
    h("label", { class: "field wide" }, h("span", {}, "IP được phép (mỗi dòng một giá trị, trống = không giới hạn)"), f.ips = h("textarea", { rows: 2, disabled: !admin, value: (sy.ip_allow || []).join("\n") })),
    h("label", { class: "field wide" }, h("span", {}, "Ghi chú"), f.note = h("textarea", { rows: 2, disabled: !admin, value: sy.note || "" }))),
    admin ? plan.el : h("div", { class: "muted" }, `${sy.rate_per_min}/phút, burst ${sy.burst}, ${sy.concurrency} đồng thời` + (sy.daily_quota ? `, ${sy.daily_quota}/ngày` : "")),
    admin ? h("div", { class: "actions" }, h("button", { class: "primary", onclick: (ev) => guarded(ev.target, async () => {
      const r = await api("PATCH", `/systems/${code}`, { name: f.name.value, contact: f.contact.value, email: f.email.value, note: f.note.value, ip_allow: f.ips.value.split(/\s+/).filter(Boolean), plan: plan.get() });
      toast(Object.keys(r.changed).length ? `Đã lưu (${Object.keys(r.changed).join(", ")}), hiệu lực ngay` : "Không có gì thay đổi", "good"); route();
    }) }, "Lưu thông tin và hạn mức")) : null);

  // API được cấp
  const all = (await api("GET", "/apis")).items.filter(a => a.status === "published");
  const granted = new Set(d.apis.map(a => a.name));
  const boxes = {};
  const apiCard = h("div", { class: "card" }, h("h2", {}, "API được cấp"),
    all.length ? all.map(a => h("div", {}, h("label", { class: "check" }, boxes[a.name] = h("input", { type: "checkbox", checked: granted.has(a.name), disabled: !admin }), h("code", {}, a.path), h("span", { class: "muted" }, ` ${a.name}`)))) : h("div", { class: "empty" }, "Chưa có API đã đăng"),
    admin ? h("div", { class: "actions" }, h("button", { class: "primary", onclick: (ev) => guarded(ev.target, async () => {
      const r = await api("PUT", `/systems/${code}/apis`, { apis: Object.entries(boxes).filter(([, el]) => el.checked).map(([n]) => n) });
      toast(`Thêm ${r.added.length}, bỏ ${r.removed.length} API; hiệu lực ngay với token đang dùng`, "good"); route();
    }) }, "Lưu danh sách API")) : null);

  const credCard = h("div", { class: "card" }, h("h2", {}, "Credential"), table([
    { label: "client_id", render: r => h("code", {}, r.client_id) }, { label: "Trạng thái", render: r => stateBadge(r.status) },
    { label: "Tạo", render: r => `${r.created_by}, ${fmtTime(r.created_at)}` },
    { label: "Hết hạn", render: r => r.status === "revoked" ? `thu hồi ${fmtTime(r.revoked_at)} (${r.revoked_by})` : fmtTime(r.expires_at) },
    { label: "Dùng gần nhất", render: r => ago(r.last_used_at) },
    { label: "", render: r => admin && r.status !== "revoked" ? h("button", { class: "danger small", onclick: () => promptModal(`Thu hồi ${r.client_id}`, [{ name: "reason", label: "Lý do", type: "textarea", help: "Data API từ chối ngay (401), kể cả token còn hạn; Keycloak không cấp token mới." }],
      async (v) => { await api("POST", `/systems/${code}/credentials/${r.client_id}/revoke`, { reason: v.reason }); toast("Đã thu hồi", "good"); route(); }, "Thu hồi", "danger") }, "Thu hồi") : "" },
  ], d.credentials));

  const usageCard = h("div", { class: "card" }, h("h2", {}, "Sử dụng 24 giờ"), h("p", { class: "muted" }, "Đang tải…"));
  api("GET", `/usage/summary?hours=24&system=${code}`).then(us => usageCard.replaceChildren(h("h2", {}, "Sử dụng 24 giờ"), usageBlock(us, 24))).catch(() => { });
  view.append(infoCard, apiCard, credCard, usageCard);
  return view;
}

// ------------------------------------------------------------------ Sử dụng

function usageBlock(us, hours) {
  const t = us.totals;
  return h("div", {},
    h("div", { class: "tiles" }, tile("Request", fmtNum(t.calls)), tile("Thành công", fmtNum(t.ok), t.calls ? `${Math.round(100 * t.ok / t.calls)}%` : ""),
      tile("Bị giới hạn (429)", fmtNum(t.throttled)), tile("Bị từ chối (401/403)", fmtNum(t.denied)),
      tile("Lỗi máy chủ (5xx)", fmtNum(t.server_errors)), tile("p95", fmtMs(t.p95), `p50 ${fmtMs(t.p50)}, cache hit ${fmtNum(t.cache_hits)}`)),
    trafficChart(us.series, hours, us.bucket_min),
    h("div", { class: "grid grid-2" },
      h("div", {}, h("h3", {}, "Theo API"), table([{ label: "API", render: r => r.api_name ? h("a", { href: `#/apis/${r.api_name}` }, r.api_name) : "—" },
        { label: "Request", num: true, render: r => fmtNum(r.calls) }, { label: "4xx", num: true, render: r => fmtNum(r.client_errors) },
        { label: "5xx", num: true, render: r => fmtNum(r.server_errors) }, { label: "p95", num: true, render: r => fmtMs(r.p95) }], us.by_api)),
      h("div", {}, h("h3", {}, "Mã lỗi"), table([{ label: "Mã", render: r => statusCodeBadge(r.status, r.code) }, { label: "Số lần", num: true, render: r => fmtNum(r.n) }], us.by_code, { empty: "Không có lỗi" }))),
    h("h3", {}, "Theo IP nguồn"), table([{ label: "IP", render: r => h("code", {}, r.ip || "—") }, { label: "Request", num: true, render: r => fmtNum(r.calls) },
      { label: "Bị từ chối", num: true, render: r => fmtNum(r.denied) }, { label: "Hệ thống", render: r => (r.systems || []).join(", ") || "—" }], us.by_ip));
}

async function pageUsage() {
  const sel = { hours: 24, system: "", api: "", errors: false };
  const [systems, apis] = await Promise.all([api("GET", "/systems").catch(() => ({ items: [] })), api("GET", "/apis")]);
  const body = h("div", {}), events = h("div", {});
  const hoursSel = h("select", { onchange: e => { sel.hours = +e.target.value; load(); } }, [[1, "1 giờ"], [6, "6 giờ"], [24, "24 giờ"], [168, "7 ngày"]].map(([v, l]) => h("option", { value: v, selected: v === 24 ? "selected" : null }, l)));
  const sysSel = h("select", { onchange: e => { sel.system = e.target.value; load(); } }, h("option", { value: "" }, "Mọi hệ thống"), systems.items.map(x => h("option", { value: x.code }, x.code)));
  const apiSel = h("select", { onchange: e => { sel.api = e.target.value; load(); } }, h("option", { value: "" }, "Mọi API"), apis.items.map(x => h("option", { value: x.name }, x.name)));
  const errBox = h("input", { type: "checkbox", onchange: e => { sel.errors = e.target.checked; load(); } });
  async function load() {
    const q = `hours=${sel.hours}&system=${encodeURIComponent(sel.system)}&api=${encodeURIComponent(sel.api)}`;
    const [us, ev] = await Promise.all([api("GET", `/usage/summary?${q}`), api("GET", `/usage/events?limit=100&system=${encodeURIComponent(sel.system)}&api=${encodeURIComponent(sel.api)}&errors_only=${sel.errors}`)]);
    body.replaceChildren(usageBlock(us, sel.hours));
    events.replaceChildren(table([{ label: "Lúc", render: r => fmtTime(r.ts) + ":" + String(new Date(r.ts).getSeconds()).padStart(2, "0") },
      { label: "Hệ thống", render: r => r.system_code || h("span", { class: "muted" }, "—") }, { label: "API", render: r => r.api_name || "—" },
      { label: "Kết quả", render: r => statusCodeBadge(r.status, r.code) }, { label: "ms", num: true, render: r => Math.round(r.ms) },
      { label: "Cache", render: r => r.cache || "" }, { label: "IP", render: r => h("code", {}, r.ip || "") },
      { label: "Request id", render: r => h("code", { class: "small" }, (r.request_id || "").slice(0, 8)) }], ev.items, { tall: true, empty: "Chưa có request" }));
  }
  await load();
  return h("div", {}, pageHead("Sử dụng", "Ghi từ Data API qua Redis Stream, không ghi header hay token"),
    h("div", { class: "card" }, h("div", { class: "inline" }, hoursSel, sysSel, apiSel), h("div", {}, " "), body),
    h("div", { class: "card" }, h("div", { class: "page-head" }, h("h2", {}, "Request gần nhất"), h("label", { class: "check" }, errBox, "Chỉ lỗi")), events));
}

// ------------------------------------------------------------------ Nhật ký

async function pageAudit() {
  const f = {};
  const out = h("div", {});
  async function load() {
    const q = new URLSearchParams({ action: f.action.value, actor: f.actor.value, target: f.target.value, limit: 300 });
    const d = await api("GET", `/audit?${q}`);
    out.replaceChildren(table([{ label: "Lúc", render: r => fmtTime(r.ts) }, { label: "Ai", render: r => h("span", {}, r.actor, " ", (r.roles || []).map(x => badge(x, "mute"))) },
      { label: "Hành động", render: r => h("code", {}, r.action) }, { label: "Đối tượng", render: r => `${r.target_type || ""} ${r.target_id || ""}` },
      { label: "Chi tiết", render: r => Object.keys(r.detail || {}).length ? h("details", {}, h("summary", {}, "xem"), h("pre", {}, JSON.stringify(r.detail, null, 2))) : "" },
      { label: "IP", render: r => h("code", {}, r.ip || "") }], d.items, { tall: true }));
  }
  const view = h("div", {}, pageHead("Nhật ký thao tác", "Chỉ ghi thêm: database chặn sửa/xóa dòng nhật ký"),
    h("div", { class: "card" }, h("div", { class: "form-grid" },
      h("label", { class: "field" }, h("span", {}, "Hành động bắt đầu bằng"), f.action = h("input", { placeholder: "api. / system. / auth." })),
      h("label", { class: "field" }, h("span", {}, "Người thực hiện"), f.actor = h("input", {})),
      h("label", { class: "field" }, h("span", {}, "Đối tượng (tên API / mã hệ thống)"), f.target = h("input", {}))),
      h("div", { class: "actions" }, h("button", { class: "primary", onclick: (ev) => guarded(ev.target, load) }, "Lọc")), out));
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
