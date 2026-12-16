// SSA · Admin › API Access: hệ thống bên ngoài gọi API đã đăng. Chỉ role Admin của SSA thấy và dùng được.
// Mọi thao tác gọi control API của DAP (/systems, /usage) — trong SSA thật là qua sqllab-be với token người dùng;
// DAP vẫn tự kiểm quyền (system.manage, api.grant) trên token đó.
"use strict";

const can = (p) => (ME?.permissions || []).includes(p);
const isAdmin = () => can("system.manage") || can("api.grant");  // vào được Admin › API Access
const fmtN = (n) => n === null || n === undefined ? "—" : Number(n).toLocaleString("en-US");
const fmtMs = (n) => n === null || n === undefined ? "—" : `${Math.round(n)} ms`;
const fmtT = (t) => t ? new Date(t).toLocaleString("en-GB", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "—";
function ago(t) {
  if (!t) return "Never";
  const s = (Date.now() - new Date(t).getTime()) / 1000;
  return s < 60 ? "Just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} d ago`;
}
const STATUS = { active: ["Active", "good"], suspended: ["Suspended", "bad"], expiring: ["Expiring", "warn"], revoked: ["Revoked", ""] };
const pill = (st) => { const [t, k] = STATUS[st] || [st, ""]; return h("span", { class: `pill ${k}` }, t); };
// Hạn mức riêng trên một API: chỉ các mục đã đặt
const grantLimitsText = (g) => [g.rate_per_min ? `${fmtN(g.rate_per_min)}/min · burst ${g.burst}` : "", g.concurrency ? `${g.concurrency} concurrent` : "",
  g.daily_quota ? `${fmtN(g.daily_quota)}/day` : ""].filter(Boolean).join(" · ");
const limitsText = (p) => `${fmtN(p.rate_per_min)}/min · burst ${p.burst} · ${p.concurrency} concurrent` + (p.daily_quota ? ` · ${fmtN(p.daily_quota)}/day` : "");

function toast(msg, kind = "good") {
  const t = h("div", { class: `toast ${kind}`, role: "status" }, msg);
  $("#toast-root").append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 8000 : 4000);
}
function grid(cols, rows, empty) {
  if (!rows.length) return h("div", { class: "empty" }, empty);
  return h("div", { class: "tbl flat" }, h("table", {},
    h("thead", {}, h("tr", {}, cols.map(c => h("th", { class: c.num ? "num" : "" }, c.label)))),
    h("tbody", {}, rows.map(r => h("tr", { class: cols.onclick ? "click" : "", onclick: cols.onclick ? () => cols.onclick(r) : null },
      cols.map(c => h("td", { class: c.num ? "num" : "" }, c.render ? c.render(r) : (r[c.key] ?? "—"))))))));
}
function download(name, text, type = "text/plain") {
  const url = URL.createObjectURL(new Blob([text], { type: type + ";charset=utf-8" }));
  const a = h("a", { href: url, download: name }); document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
async function downloadOpenapi(code) {
  const sp = await api("GET", `/systems/${code}/openapi`);
  download(`${code}-openapi.json`, JSON.stringify(sp, null, 2), "application/json");
}

// ------------------------------------------------------------------ hộp thoại dùng chung

function dialog(title, body, foot, { wide = false, sticky = false } = {}) {
  const root = $("#modal-root");
  const close = () => root.replaceChildren();
  root.replaceChildren(h("div", { class: "back", onclick: (e) => { if (!sticky && e.target === e.currentTarget) close(); } },
    h("div", { class: "dlg" + (wide ? "" : " small"), role: "dialog", "aria-modal": "true" },
      h("div", { class: "dlg-h" }, typeof title === "string" ? h("h2", {}, title) : title), body, foot)));
  return close;
}
// Hộp thoại nhập liệu: action(v) chạy request; lỗi hiện trong hộp thoại, thành công thì đóng.
function ask(title, fields, okLabel, action, cls = "primary") {
  const inputs = {};
  const err = h("div", {});
  const body = h("div", { class: "dlg-b" }, err, fields.map(f => h("label", { class: "field" }, h("span", {}, f.label),
    inputs[f.name] = f.options ? h("select", {}, f.options.map(([v, l]) => h("option", { value: v }, l)))
      : f.type === "textarea" ? h("textarea", { rows: 3 }) : h("input", { type: f.type || "text", value: f.value, placeholder: f.placeholder, min: f.min }),
    f.help ? h("span", { class: "hint" }, f.help) : null)));
  const ok = h("button", { class: cls }, okLabel);
  const close = dialog(title, body, h("div", { class: "dlg-f" }, h("button", { onclick: () => close() }, "Cancel"), ok));
  ok.onclick = async () => {
    ok.disabled = true;
    try { await action(Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]))); close(); }
    catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    finally { ok.disabled = false; }
  };
  Object.values(inputs).forEach(el => el.addEventListener("keydown", (e) => { if (e.key === "Enter" && el.tagName === "INPUT") ok.click(); }));
  const first = Object.values(inputs)[0];
  first?.focus(); first?.select?.();
}

// Secret chỉ hiện một lần: bắt copy/tải hoặc tick xác nhận rồi mới cho đóng.
function credentialsView(res, code, onDone) {
  let kept = false;
  const confirm = h("input", { type: "checkbox" });
  const err = h("div", {});
  const body = h("div", { class: "dlg-b" }, err,
    h("div", { class: "callout warn" }, "The client secret is shown only once. Store it before closing."),
    h("dl", { class: "kv" }, h("dt", {}, "Client ID"), h("dd", {}, h("code", {}, res.client_id)),
      h("dt", {}, "Client secret"), h("dd", {}, h("code", { class: "secret" }, res.client_secret))),
    h("div", { class: "row" },
      h("button", { onclick: async () => { await navigator.clipboard.writeText(res.handover); kept = true; toast("Copied to clipboard"); } }, icon("copy"), "Copy"),
      h("button", { onclick: () => { download(`${code}-credentials.txt`, res.handover); kept = true; } }, icon("download"), "Download .txt"),
      h("button", { onclick: () => downloadOpenapi(code) }, icon("download"), "OpenAPI spec")),
    h("details", {}, h("summary", {}, "Preview"), h("pre", { class: "sql" }, res.handover)),
    h("label", { class: "row" }, confirm, "I have stored the secret securely"));
  const done = h("button", { class: "primary", onclick: () => {
    if (!kept && !confirm.checked) { err.replaceChildren(h("div", { class: "callout bad" }, "Copy or download the secret first.")); return; }
    onDone();
  } }, "Done");
  return { body, foot: h("div", { class: "dlg-f" }, done) };
}

// ------------------------------------------------------------------ hạn mức

const PLANS = [
  { id: "low", name: "Low", rate_per_min: 60, burst: 10, concurrency: 2, desc: "Scheduled reports" },
  { id: "mid", name: "Medium", rate_per_min: 300, burst: 30, concurrency: 5, desc: "Internal applications" },
  { id: "high", name: "High", rate_per_min: 1200, burst: 100, concurrency: 20, desc: "High-volume integrations" },
  { id: "custom", name: "Custom", desc: "Set limits manually" },
];
function planPicker(init, disabled = false) {
  let sel = (PLANS.find(p => p.rate_per_min === init.rate_per_min && p.burst === init.burst && p.concurrency === init.concurrency) || PLANS[3]).id;
  const f = {};
  const num = (label, key, val) => h("label", { class: "field" }, h("span", {}, label), f[key] = h("input", { type: "number", min: 0, value: val ?? "", disabled }));
  const custom = h("div", { class: "grid four" }, num("Requests per minute", "rate", init.rate_per_min), num("Burst", "burst", init.burst),
    num("Concurrent requests", "conc", init.concurrency), num("Daily quota", "quota", init.daily_quota));
  f.quota.placeholder = "Unlimited";
  const cards = h("div", { class: "plans" });
  const draw = () => cards.replaceChildren(...PLANS.map(p => h("button", { class: "plan" + (sel === p.id ? " on" : ""), type: "button", disabled, "aria-pressed": String(sel === p.id),
    onclick: () => { sel = p.id; if (p.id !== "custom") { f.rate.value = p.rate_per_min; f.burst.value = p.burst; f.conc.value = p.concurrency; } draw(); } },
    h("b", {}, p.name), h("span", {}, p.id === "custom" ? p.desc : `${p.rate_per_min}/min · ${p.concurrency} concurrent`), p.id !== "custom" ? h("small", {}, p.desc) : null)));
  draw();
  return { el: h("div", {}, cards, custom), get: () => ({ rate_per_min: +f.rate.value, burst: +f.burst.value, concurrency: +f.conc.value, daily_quota: f.quota.value ? +f.quota.value : null }) };
}

// ------------------------------------------------------------------ thêm hệ thống (4 bước)

async function newSystem(preApi) {
  const apis = (await api("GET", "/apis")).items.filter(a => a.status === "published");
  const f = {}, picked = new Set(preApi ? [preApi] : []);
  if (!can("api.grant")) picked.clear();  // không có quyền gán API: tạo hệ thống trống, gán sau
  const STEPS = ["Details", "APIs", "Limits", "Review"];
  let step = 0;
  const stepsEl = h("div", { class: "steps" }), body = h("div", {}), err = h("div", {}), wrap = h("div", { class: "dlg-b" }, err, body);
  const back = h("button", { onclick: () => go(step - 1) }, "Back");
  const next = h("button", { class: "primary", onclick: () => step < 3 ? go(step + 1) : create() }, "Next");
  const foot = h("div", { class: "dlg-f" }, h("button", { onclick: () => close() }, "Cancel"), back, next);
  const close = dialog(h("div", {}, h("h2", {}, "New external system"), stepsEl), wrap, foot, { wide: true, sticky: true });

  const inp = (key, label, attrs = {}, full = false) => h("label", { class: "field" + (full ? " full" : "") }, h("span", {}, label), f[key] = f[key] || h(attrs.rows ? "textarea" : "input", attrs));
  const details = h("div", { class: "grid" },
    inp("code", "System code", { placeholder: "report-x", pattern: "[a-z][a-z0-9-]{2,30}" }), inp("name", "Name", { placeholder: "Reporting System X" }),
    inp("contact", "Contact"), inp("email", "Contact email", { type: "email" }),
    h("label", { class: "field full" }, h("span", {}, "Allowed IPs and CIDR ranges"), f.ips = h("textarea", { rows: 3, placeholder: "10.20.0.0/16\n172.16.5.10" }),
      h("span", { class: "hint" }, "One per line. Leave empty to allow any source.")),
    inp("note", "Note", { rows: 2 }, true));
  const apiList = apis.length ? h("div", { class: "checklist" }, apis.map(a => h("label", { class: "check-row" },
    h("input", { type: "checkbox", checked: picked.has(a.name), disabled: !can("api.grant"), onchange: (e) => e.target.checked ? picked.add(a.name) : picked.delete(a.name) }),
    h("div", {}, h("b", {}, a.name), h("code", {}, a.path), a.summary ? h("div", { class: "hint" }, a.summary) : null))))
    : h("div", { class: "empty" }, "No published APIs");
  const plan = planPicker(PLANS[0]);
  const payload = () => ({ code: f.code.value.trim(), name: f.name.value.trim(), contact: f.contact.value.trim(), email: f.email.value.trim(),
    note: f.note.value, ip_allow: f.ips.value.split(/\s+/).filter(Boolean), apis: [...picked], plan: plan.get() });

  function go(i) {
    err.replaceChildren();
    if (i > step && step === 0 && (!/^[a-z][a-z0-9-]{2,30}$/.test(f.code.value.trim()) || !f.name.value.trim())) {
      err.replaceChildren(h("div", { class: "callout bad" }, "Code must be 3–31 lowercase letters, digits or hyphens and start with a letter. Name is required."));
      return;
    }
    step = Math.max(0, i);
    stepsEl.replaceChildren(...STEPS.map((s, j) => h("div", { class: "step" + (j === step ? " on" : j < step ? " done" : "") }, `${j + 1}. ${s}`)));
    if (step === 3) {
      const b = payload();
      body.replaceChildren(h("dl", { class: "kv" },
        h("dt", {}, "System"), h("dd", {}, `${b.name} · ${b.code}`),
        h("dt", {}, "Contact"), h("dd", {}, [b.contact, b.email].filter(Boolean).join(" · ") || "—"),
        h("dt", {}, "Allowed IPs"), h("dd", {}, b.ip_allow.join(", ") || "Any"),
        h("dt", {}, "APIs"), h("dd", {}, b.apis.length ? b.apis.map(n => h("code", {}, n)) : "None"),
        h("dt", {}, "Limits"), h("dd", {}, limitsText(b.plan))),
        h("p", { class: "hint" }, `Creates client sys-${b.code}-1 and StarRocks user dap_sys_${b.code.replace(/-/g, "_")}. The secret is shown once.`));
    } else body.replaceChildren([details, apiList, plan.el][step]);
    back.disabled = step === 0;
    next.textContent = step === 3 ? "Create" : "Next";
  }
  async function create() {
    next.disabled = true;
    try {
      const b = payload();
      const res = await api("POST", "/systems", b);
      const v = credentialsView(res, b.code, () => { close(); location.hash = `#/admin/api-access/${b.code}`; route(); });
      stepsEl.replaceChildren(h("div", { class: "step done" }, `${b.code} created`));
      wrap.replaceWith(v.body); foot.replaceWith(v.foot);
    } catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    finally { next.disabled = false; }
  }
  go(0);
}

// ------------------------------------------------------------------ trang danh sách

async function systemsPage() {
  const d = await api("GET", "/systems");
  const cols = [
    { label: "System", render: r => h("div", {}, h("b", {}, r.name), h("div", { class: "hint mono" }, r.code)) },
    { label: "Status", render: r => pill(r.status) },
    { label: "APIs", num: true, render: r => fmtN(r.api_count) },
    { label: "Limits", render: r => h("span", { class: "hint" }, limitsText(r)) },
    { label: "Requests 24h", num: true, render: r => fmtN(r.calls_24h) },
    { label: "Throttled 24h", num: true, render: r => fmtN(r.throttled_24h) },
    { label: "Last call", render: r => ago(r.last_call) },
  ];
  cols.onclick = (r) => { location.hash = `#/admin/api-access/${r.code}`; };
  return h("div", { class: "page" },
    h("div", { class: "page-head" }, h("h1", {}, "API Access"),
      h("button", { class: "primary", onclick: () => newSystem().catch(e => toast(errText(e), "bad")) }, icon("plus"), "New system")),
    h("section", { class: "card" }, grid(cols, d.items, "No external systems yet")));
}

// ------------------------------------------------------------------ trang một hệ thống

async function systemPage(code) {
  const [d, all, us] = await Promise.all([api("GET", `/systems/${code}`), api("GET", "/apis"),
    api("GET", `/usage/summary?hours=24&system=${code}`).catch(() => null)]);
  const sy = d.system;
  const reload = () => route();
  const reasonAct = (title, path, okLabel, help, cls = "danger") => ask(title, [{ name: "reason", label: "Reason", type: "textarea", help }], okLabel,
    async (v) => { await api("POST", `/systems/${code}${path}`, { reason: v.reason }); toast("Done"); reload(); }, cls);

  const actions = [
    sy.status === "active"
      ? h("button", { class: "danger-ghost", onclick: () => reasonAct(`Suspend ${code}`, "/suspend", "Suspend", "All requests from this system will be rejected with 403.") }, "Suspend")
      : h("button", { onclick: () => reasonAct(`Resume ${code}`, "/resume", "Resume", null, "primary") }, "Resume"),
    h("button", { onclick: () => reasonAct("Revoke active tokens", "/revoke-tokens", "Revoke", "Tokens issued before now will be rejected with 401. The system can still request new tokens.") }, "Revoke tokens"),
    h("button", { onclick: () => ask("Rotate credential", [{ name: "grace", label: "Keep the current credential valid for", options: [["7", "7 days"], ["1", "1 day"], ["30", "30 days"], ["0", "Revoke immediately"]] }], "Rotate",
      async (v) => {
        const res = await api("POST", `/systems/${code}/credentials`, { grace_days: +v.grace });
        setTimeout(() => { const cv = credentialsView(res, code, () => { $("#modal-root").replaceChildren(); reload(); }); dialog(`New credential for ${code}`, cv.body, cv.foot, { sticky: true }); }, 0);
      }) }, "Rotate credential"),
    h("button", { onclick: () => downloadOpenapi(code).catch(e => toast(errText(e), "bad")) }, icon("download"), "OpenAPI spec"),
  ];

  // API được mở cho hệ thống
  const published = all.items.filter(a => a.status === "published");
  const granted = new Set(d.apis.map(a => a.name));
  const boxes = {};
  const grants = Object.fromEntries(d.apis.map(a => [a.name, a]));
  const editLimits = (g) => {
    const n = (x) => x === "" ? null : Number(x);
    ask(`Limits for ${g.name}`, [
      { name: "rate", label: "Requests per minute", type: "number", min: 1, value: g.rate_per_min ?? "", placeholder: `System: ${sy.rate_per_min}`,
        help: `Applies on top of the system limits, which cover all APIs of ${code}. Leave a field empty to use only the system limit.` },
      { name: "burst", label: "Burst", type: "number", min: 1, value: g.rate_per_min ? g.burst : "", placeholder: "Same as the system, capped at the rate" },
      { name: "conc", label: "Concurrent requests", type: "number", min: 1, value: g.concurrency ?? "", placeholder: `System: ${sy.concurrency}` },
      { name: "quota", label: "Daily quota", type: "number", min: 1, value: g.daily_quota ?? "", placeholder: sy.daily_quota ? `System: ${fmtN(sy.daily_quota)}` : "Unlimited" },
    ], "Save", async (v) => {
      const r = await api("PUT", `/systems/${code}/apis/${g.name}/limits`, { rate_per_min: n(v.rate), burst: n(v.burst), concurrency: n(v.conc), daily_quota: n(v.quota) });
      toast(Object.keys(r.changed).length ? `Limits for ${g.name} saved` : "No changes"); reload();
    });
  };
  const limitLine = (g) => {
    const own = grantLimitsText(g);
    return h("div", { class: "lim" + (own ? " own" : "") }, own ? own : "System limits only",
      can("api.grant") && h("button", { class: "link", type: "button", onclick: (e) => { e.preventDefault(); editLimits(g); } }, own ? "Edit" : "Set limits"));
  };
  const apiCard = h("section", { class: "card pad" }, h("h2", {}, "Granted APIs"),
    published.length ? h("div", { class: "checklist" }, published.map(a => h("label", { class: "check-row" },
      boxes[a.name] = h("input", { type: "checkbox", checked: granted.has(a.name), disabled: !can("api.grant") }),
      h("div", {}, h("b", {}, a.name), h("code", {}, a.path), a.summary ? h("div", { class: "hint" }, a.summary) : null,
        grants[a.name] ? limitLine(grants[a.name]) : null))))
      : h("div", { class: "empty" }, "No published APIs"),
    can("api.grant") && h("div", { class: "row end" }, h("button", { class: "primary", onclick: async (ev) => {
      ev.target.disabled = true;
      try {
        const r = await api("PUT", `/systems/${code}/apis`, { apis: Object.entries(boxes).filter(([, el]) => el.checked).map(([n]) => n) });
        toast(r.db_error ? r.db_error : `${r.added.length} added, ${r.removed.length} removed`, r.db_error ? "bad" : "good"); reload();
      } catch (e) { toast(errText(e), "bad"); } finally { ev.target.disabled = false; }
    } }, "Save")));

  // thông tin + hạn mức
  const f = {};
  const plan = planPicker(sy);
  const field = (key, label, val, full) => h("label", { class: "field" + (full ? " full" : "") }, h("span", {}, label),
    f[key] = key === "ips" || key === "note" ? h("textarea", { rows: 2, value: val }) : h("input", { value: val }));
  const infoCard = h("section", { class: "card pad" }, h("h2", {}, "Details and limits"),
    h("div", { class: "grid" }, field("name", "Name", sy.name), field("contact", "Contact", sy.contact || ""), field("email", "Contact email", sy.email || ""),
      h("span", {}), field("ips", "Allowed IPs and CIDR ranges", (sy.ip_allow || []).join("\n"), true), field("note", "Note", sy.note || "", true)),
    h("h3", {}, "System limits"), h("p", { class: "hint" }, "Shared by all APIs of this system. Set tighter limits for a single API under Granted APIs."), plan.el,
    h("div", { class: "row end" }, h("button", { class: "primary", onclick: async (ev) => {
      ev.target.disabled = true;
      try {
        const r = await api("PATCH", `/systems/${code}`, { name: f.name.value, contact: f.contact.value, email: f.email.value, note: f.note.value,
          ip_allow: f.ips.value.split(/\s+/).filter(Boolean), plan: plan.get() });
        toast(Object.keys(r.changed).length ? `Saved: ${Object.keys(r.changed).join(", ")}` : "No changes"); reload();
      } catch (e) { toast(errText(e), "bad"); } finally { ev.target.disabled = false; }
    } }, "Save")));

  const credCard = h("section", { class: "card pad" }, h("h2", {}, "Credentials"), grid([
    { label: "Client ID", render: r => h("code", {}, r.client_id) }, { label: "Status", render: r => pill(r.status) },
    { label: "Created", render: r => h("span", {}, fmtT(r.created_at), h("div", { class: "hint" }, r.created_by)) },
    { label: "Expires", render: r => r.status === "revoked" ? h("span", { class: "hint" }, `Revoked ${fmtT(r.revoked_at)}`) : fmtT(r.expires_at) },
    { label: "Last used", render: r => ago(r.last_used_at) },
    { label: "", render: r => r.status === "revoked" ? "" : h("button", { class: "link", onclick: () => ask(`Revoke ${r.client_id}`, [{ name: "reason", label: "Reason", type: "textarea",
      help: "Existing tokens are rejected immediately and no new tokens can be issued." }], "Revoke",
      async (v) => { await api("POST", `/systems/${code}/credentials/${r.client_id}/revoke`, { reason: v.reason }); toast("Credential revoked"); reload(); }, "danger") }, "Revoke") },
  ], d.credentials, "No credentials"));

  const accessCard = h("section", { class: "card pad" }, h("h2", {}, "Data access"),
    h("p", { class: "hint" }, "StarRocks user ", h("code", {}, d.db_user), d.access_backend === "ranger" ? " · Apache Ranger policies" : " · StarRocks grants"),
    grid([{ label: "Object", render: r => h("code", {}, r.obj) }, { label: "Type", render: r => (r.kind || "").toLowerCase() },
      ...(d.access_backend === "ranger" ? [{ label: "Ranger policy", render: r => h("code", {}, r.policy) }] : []),
      { label: "Granted", render: r => fmtT(r.granted_at) }], d.db_access, "No access granted"));

  const t = us?.totals || {};
  const tile = (label, value, note) => h("div", { class: "tile" }, h("span", {}, label), h("b", {}, value), note ? h("small", {}, note) : null);
  const usageCard = h("section", { class: "card pad" }, h("h2", {}, "Last 24 hours"), h("div", { class: "tiles" },
    tile("Requests", fmtN(t.calls)), tile("Success", fmtN(t.ok), t.calls ? `${Math.round(100 * t.ok / t.calls)}%` : null),
    tile("Throttled", fmtN(t.throttled)), tile("Denied", fmtN(t.denied)), tile("Server errors", fmtN(t.server_errors)),
    tile("Latency p95", fmtMs(t.p95), t.p50 != null ? `p50 ${fmtMs(t.p50)}` : null)));

  return h("div", { class: "page" },
    h("a", { class: "back-link", href: "#/admin/api-access" }, icon("chevron-left"), "API Access"),
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, sy.name), h("div", { class: "row" }, h("code", {}, sy.code), pill(sy.status))), h("div", { class: "row" }, actions)),
    usageCard, h("div", { class: "cols" }, h("div", {}, apiCard, credCard), h("div", {}, infoCard, accessCard)));
}

// ------------------------------------------------------------------ mở API cho hệ thống ngay sau khi đăng (hộp thoại Share as API)

function grantPanel(apiName) {
  const box = h("div", { class: "grant" });
  if (!can("api.grant")) { box.append(h("p", { class: "hint" }, "An SSA administrator opens this API to external systems.")); return box; }
  const sel = h("select", { "aria-label": "External system" }, h("option", { value: "" }, "Select a system…"));
  const btn = h("button", { class: "primary" }, "Grant");
  const msg = h("div", {});
  api("GET", "/systems").then(d => d.items.forEach(s => sel.append(h("option", { value: s.code }, `${s.name} · ${s.code}`)))).catch(() => {});
  btn.onclick = async () => {
    if (!sel.value) return;
    btn.disabled = true;
    try {
      const cur = await api("GET", `/systems/${sel.value}`);
      const names = new Set(cur.apis.map(a => a.name)); names.add(apiName);
      const r = await api("PUT", `/systems/${sel.value}/apis`, { apis: [...names] });
      msg.replaceChildren(h("div", { class: r.db_error ? "callout bad" : "callout good" }, r.db_error || `✓ ${apiName} granted to ${sel.value}`));
    } catch (e) { msg.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    finally { btn.disabled = false; }
  };
  box.append(h("div", { class: "row" }, sel, btn, h("span", { class: "hint" }, "or"),
    h("button", { onclick: () => { $("#modal-root").replaceChildren(); location.hash = "#/admin/api-access"; route().then(() => newSystem(apiName)); } }, icon("plus"), "New system")), msg);
  return box;
}

// ------------------------------------------------------------------ điều hướng

function setCrumb(parts) {
  $("#crumb").replaceChildren(...parts.flatMap((p, i) => i < parts.length - 1 ? [p, icon("chevron-right")] : [h("b", {}, p)]));
}
// #/admin/api-access[/<hệ thống>] · #/apis[/<tên API>] · còn lại là SQL Editor
async function route() {
  const hs = location.hash;
  const sys = hs.match(/^#\/admin\/api-access(?:\/([a-z][a-z0-9-]*))?$/);
  const ap = hs.match(/^#\/apis(?:\/([a-z][a-z0-9_]*))?$/);
  if ((sys && !isAdmin()) || (ap && !can("api.read"))) { location.hash = "#/"; return; }
  const page = sys ? "api-access" : ap ? "apis" : "editor";
  $("#editor-view").hidden = page !== "editor";
  $("#admin-view").hidden = page === "editor";
  document.querySelectorAll(".side-nav .nav").forEach(a => {
    const on = a.dataset.page === page;
    a.classList.toggle("on", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  if (page === "editor") { setCrumb(["Query", "SQL Editor"]); return; }
  const key = (sys || ap)[1];
  setCrumb(sys ? ["Admin", "API Access", ...(key ? [key] : [])] : ["Query", "Shared APIs", ...(key ? [key] : [])]);
  const v = $("#admin-view");
  v.replaceChildren(h("p", { class: "hint" }, "Loading…"));
  try { v.replaceChildren(await (sys ? (key ? systemPage(key) : systemsPage()) : (key ? apiPage(key) : apisPage()))); }
  catch (e) { v.replaceChildren(h("div", { class: "page" }, h("div", { class: "callout bad" }, "✕ ", errText(e)))); }
}
window.addEventListener("hashchange", route);
