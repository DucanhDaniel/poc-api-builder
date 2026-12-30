// SSA · Data APIs (21/12/2026): luồng lấy quyền gọi API của người dùng.
//   Mọi người   API Catalog (#/catalog): mọi API đang hiện trong danh mục — request, response, ví dụ, OpenAPI, các bảng
//               API đọc kèm mô tả + cấu trúc (không lộ dữ liệu). Gửi phiếu yêu cầu (PYC): API nào, IP nào gọi, tốc độ
//               đề xuất, lý do; hoặc xin API mới.
//               My API Access (#/my-apis): phiếu của mình, API đã được duyệt, client_id/client_secret để gọi API
//               (mỗi người một client, DAPI tạo khi admin duyệt API đầu tiên; secret xem lại được, đổi được).
//   Admin       API Requests (#/admin/requests): duyệt từng dòng phiếu (sửa IP/tốc độ trước khi duyệt) -> DAPI cấp
//               SELECT trên bảng qua Ranger REST + cấp API. API Access (#/admin/api-access): quyền gọi API theo người
//               dùng, sửa / thu hồi, thu hồi / cấp lại client.
// Mọi thao tác gọi control API của DAPI; DAPI tự kiểm quyền (catalog.read, request.create, client.self, request.review,
// grant.manage) trên token người dùng.
"use strict";

const can = (p) => (ME?.permissions || []).includes(p);
const isAdmin = () => can("request.review") || can("grant.manage");   // vào được Admin › API Requests / API Access
const fmtN = (n) => n === null || n === undefined ? "—" : Number(n).toLocaleString("en-US");
const fmtMs = (n) => n === null || n === undefined ? "—" : `${Math.round(n)} ms`;
const fmtT = (t) => t ? new Date(t).toLocaleString("en-GB", { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "—";
function ago(t) {
  if (!t) return "Never";
  const s = (Date.now() - new Date(t).getTime()) / 1000;
  return s < 60 ? "Just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} d ago`;
}
const STATUS = {
  active: ["Active", "good"], expired: ["Expired", ""], revoked: ["Revoked", ""],
  pending: ["Waiting", "warn"], approved: ["Approved", "good"], partial: ["Partly approved", "good"], rejected: ["Rejected", "bad"],
  cancelled: ["Cancelled", ""], granted: ["Approved", "good"],
};
const pill = (st) => { const [t, k] = STATUS[st] || [st, ""]; return h("span", { class: `pill ${k}` }, t); };
const splitIps = (s) => (s || "").split(/[\s,;]+/).map(x => x.trim()).filter(Boolean);
const ipsView = (ips) => (ips || []).length ? h("span", { class: "row wrap" }, ips.map(ip => h("code", {}, ip))) : "—";
const apiLink = (name) => h("a", { href: `#/catalog/${name}` }, name);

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
async function downloadOpenapi(query, file) {
  try {
    const sp = await api("GET", `/catalog/openapi.json?${query}`);
    download(file, JSON.stringify(sp, null, 2), "application/json");
  } catch (e) { toast(errText(e), "bad"); }
}
const copyBtn = (text, label = "Copy") => h("button", { onclick: async () => { await navigator.clipboard.writeText(text); toast("Copied to clipboard"); } }, icon("copy"), label);
const codeBlock = (text) => h("div", { class: "code-box" }, h("pre", { class: "sql" }, text), h("button", { class: "icon-btn copy", title: "Copy", "aria-label": "Copy",
  onclick: async () => { await navigator.clipboard.writeText(text); toast("Copied to clipboard"); } }, icon("copy")));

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
    inputs[f.name] = f.options ? h("select", {}, f.options.map(([v, l]) => h("option", { value: v, selected: String(v) === String(f.value) }, l)))
      : f.type === "textarea" ? h("textarea", { rows: f.rows || 3, placeholder: f.placeholder, value: f.value })
      : h("input", { type: f.type || "text", value: f.value, placeholder: f.placeholder, min: f.min, max: f.max }),
    f.help ? h("span", { class: "hint" }, f.help) : null)));
  const ok = h("button", { class: cls }, okLabel);
  const close = dialog(title, body, h("div", { class: "dlg-f" }, h("button", { onclick: () => close() }, "Cancel"), ok));
  ok.onclick = async () => {
    ok.disabled = true;
    try { await action(Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]))); close(); }
    catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, errText(e))); }
    finally { ok.disabled = false; }
  };
  Object.values(inputs).forEach(el => el.addEventListener("keydown", (e) => { if (e.key === "Enter" && el.tagName === "INPUT") ok.click(); }));
  const first = Object.values(inputs)[0] || ok;
  first.focus(); first.select?.();
}

// ------------------------------------------------------------------ thanh bước, tab, hộp thoại nhiều bước

// at: bước đang làm (từ 0). Bước trước đó hiện dấu ✓.
const stepper = (labels, at) => h("ol", { class: "flow" }, labels.map((l, i) =>
  h("li", { class: i < at ? "done" : i === at ? "on" : "todo", "aria-current": i === at ? "step" : null },
    h("span", { class: "n" }, i < at ? "✓" : i + 1), l)));

// items: [[khóa, nhãn, () => nội dung]]. Tab đang mở được nhớ theo id, nên tải lại trang vẫn đứng ở tab cũ.
const tabMem = {};
function tabView(id, items, first = items[0][0], onpick = null) {
  const bar = h("div", { class: "tabbar", role: "tablist" }), panel = h("div", { role: "tabpanel" });
  const show = (key) => {
    tabMem[id] = key;
    bar.replaceChildren(...items.map(([k, l]) => h("button", { class: k === key ? "on" : "", role: "tab", "aria-selected": String(k === key),
      onclick: () => { show(k); onpick?.(k); } }, l)));
    panel.replaceChildren(h("div", {}, items.find(([k]) => k === key)[2]()));
  };
  show(items.some(([k]) => k === tabMem[id]) ? tabMem[id] : first);
  return h("div", {}, bar, panel);
}

// steps: [{label, view: () => nội dung, check?: () => ném ApiError nếu chưa đủ}]. Ô nhập tạo một lần ở ngoài view() nên
// đi tới đi lui không mất dữ liệu.
function wizard(title, steps, okLabel, submit) {
  let at = 0;
  const bar = h("div", {}), err = h("div", {}), body = h("div", {}), foot = h("div", { class: "dlg-f" });
  const close = dialog(h("div", {}, h("h2", {}, title), bar), h("div", { class: "dlg-b" }, err, body), foot, { wide: true, sticky: true });
  const show = (i) => {
    at = i;
    const last = at === steps.length - 1;
    const next = h("button", { class: "primary" }, last ? okLabel : "Next");
    next.onclick = async () => {
      next.disabled = true; err.replaceChildren();
      try { steps[at].check?.(); if (last) { await submit(); close(); } else show(at + 1); }
      catch (e) { err.replaceChildren(h("div", { class: "callout bad", role: "alert" }, errText(e))); }
      finally { next.disabled = false; }
    };
    bar.replaceChildren(stepper(steps.map(s => s.label), at)); err.replaceChildren();
    body.replaceChildren(h("div", {}, steps[at].view()));
    foot.replaceChildren(h("button", { onclick: () => close() }, "Cancel"), h("span", { class: "grow" }),
      ...(at ? [h("button", { onclick: () => show(at - 1) }, "Back")] : []), next);
    body.querySelector("input:not([type=checkbox]), textarea, select")?.focus();
  };
  show(0);
}

// ================================================================== API Catalog (mọi người dùng)

const catState = { q: "" };
const personal = (tags) => (tags || []).includes("PII.Sensitive") ? h("span", { class: "pill warn", title: "Returns personal data such as phone numbers" }, "Personal data") : null;
const deprecatedPill = (a) => a.stability === "deprecated" ? h("span", { class: "pill warn" }, "Being retired") : null;
const accessPill = (st) => st === "granted" ? h("span", { class: "pill good" }, "You have access") : st === "pending" ? h("span", { class: "pill warn" }, "Waiting for approval") : null;

async function catalogPage() {
  const d = await api("GET", "/catalog");
  const q = h("input", { type: "search", class: "big-search", placeholder: "What data do you need? Try a topic, column or table", "aria-label": "Search the catalog", value: catState.q });
  const list = h("div", { class: "cat-list" });
  const match = (a, s) => !s || [a.name, a.path, a.summary, a.description, ...a.columns, ...a.params, ...a.tables.map(t => t.obj), ...a.tags]
    .some(x => (x || "").toLowerCase().includes(s));
  const draw = () => {
    const s = catState.q.toLowerCase();
    const rows = d.items.filter(a => match(a, s));
    if (!rows.length) { list.replaceChildren(h("div", { class: "card empty" }, d.items.length ? "No API matches your search." : "No API is available yet.")); return; }
    list.replaceChildren(...rows.map(a => h("article", { class: "card cat-item" },
      h("div", { class: "cat-main" },
        h("div", { class: "row" }, h("a", { class: "cat-name", href: `#/catalog/${a.name}` }, a.summary || a.name), personal(a.tags), deprecatedPill(a)),
        a.description ? h("p", { class: "cat-desc" }, a.description) : null),
      h("div", { class: "cat-side" }, a.access ? accessPill(a.access)
        : h("button", { "aria-label": `Request access to ${a.summary || a.name}`, onclick: () => requestAccess(a, d.items) }, "Request access")))));
  };
  let timer;
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => { catState.q = q.value.trim(); draw(); }, 150); });
  draw();
  return h("div", { class: "page mid" },
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "API Catalog"), h("p", { class: "lead" }, "Find data your programs can call, then request access."))),
    d.items.some(a => a.access) ? null : h("div", { class: "card pad" }, stepper(["Request access", "An admin approves", "Call the API from your program"], 0)),
    q, list,
    h("p", { class: "after-list" }, "Can't find the data you need? ", h("button", { class: "link", onclick: () => requestNewApi() }, "Request a new API")));
}

// ------------------------------------------------------------------ Request / Response (29/12/2026)
// Bố cục của trang tài liệu API quen thuộc (GitHub, Mintlify, Stripe): GET + URL ở đầu, tham số và trường trả về bên trái,
// ví dụ request và response đi cặp bên phải. `x` là phần mô tả do catalog.describe ở server sinh ra.

const refType = (p) => ({ date: "date", datetime: "datetime", int: "integer", float: "number", decimal: "decimal string", str: "string", bool: "boolean" }[p.dapi_type] || p.type);
function constraintText(p) {
  const c = [];
  if (p.dapi_type === "date") c.push("YYYY-MM-DD");
  if (p.dapi_type === "datetime") c.push("YYYY-MM-DDThh:mm:ss");
  if (p.minimum != null) c.push(`at least ${p.minimum}`);
  if (p.maximum != null) c.push(`at most ${p.maximum}`);
  if (p.max_length != null) c.push(`up to ${p.max_length} characters`);
  if (p.default != null) c.push(`default ${p.default}`);
  return c.join(", ");
}

const refField = (name, type, { required, optional, text, note } = {}) => h("div", { class: "ref-field" },
  h("div", { class: "ref-name" }, h("code", {}, name), h("span", { class: "ref-type" }, type),
    required ? h("span", { class: "ref-req" }, "required") : optional ? h("span", { class: "ref-type" }, "optional") : null),
  text ? h("p", {}, text) : null, note ? h("p", { class: "hint" }, note) : null);

// Khung mã có tab. tabs: [[nhãn, nội dung, loại nhãn]]
function codePanel(title, tabs) {
  let text = tabs[0][1];
  const pre = h("pre", {}), bar = h("div", { class: "cp-tabs", role: "tablist", "aria-label": title });
  const show = (i) => {
    text = tabs[i][1]; pre.textContent = text; pre.scrollTop = 0;
    bar.replaceChildren(...tabs.map(([l, , kind], j) => h("button", { class: `${j === i ? "on" : ""} ${kind || ""}`, role: "tab", "aria-selected": String(j === i), onclick: () => show(j) }, l)));
  };
  show(0);
  return h("section", { class: "code-panel" }, h("div", { class: "cp-head" }, h("h3", {}, title), bar,
    h("button", { class: "icon-btn", title: "Copy", "aria-label": `Copy ${title.toLowerCase()}`, onclick: async () => { await navigator.clipboard.writeText(text); toast("Copied to clipboard"); } }, icon("copy"))), pre);
}
const requestPanel = (x) => codePanel("Request", x.delivery === "async" && x.export ? [["cURL", x.export.curl]] : [["cURL", x.example.curl], ["Python", x.example.python]]);
const responsePanel = (x) => x.delivery === "async" ? null
  : codePanel("Response", [["200", JSON.stringify(x.example.response, null, 2), "ok"], ...x.errors.map(er => [String(er.status), JSON.stringify(er.body, null, 2), "err"])]);

const endpointBar = (url, ...extra) => h("div", { class: "endpoint" }, h("span", { class: "verb" }, "GET"), h("code", {}, url), copyBtn(url), ...extra);

// more: nội dung thêm dưới cột trái
function apiReference(x, ...more) {
  const params = [...x.params].sort((a, b) => !!b.required - !!a.required || a.name.localeCompare(b.name));   // bắt buộc trước
  const limits = x.limits, age = limits.cache_ttl_sec, files = x.delivery === "async";
  return h("div", { class: "ref" },
    h("div", { class: "ref-main" },
      h("section", { class: "card pad" }, h("h2", {}, "Request"),
        h("h3", {}, "Header"),
        refField("Authorization", "string", { required: true, text: ["Send ", h("code", {}, "Bearer <token>"), ". A token works for 5 minutes."] }),
        h("details", { class: "fold" }, h("summary", {}, "How to get a token"),
          h("p", {}, "Use the client ID and secret from ", h("a", { href: "#/my-apis/connect" }, "My API Access"), "."), codeBlock(x.example.token)),
        h("h3", {}, "Query parameters"),
        params.length ? params.map(p => refField(p.name, refType(p), { required: p.required, optional: !p.required, text: p.description, note: [constraintText(p), p.note].filter(Boolean).join(". ") }))
          : h("p", { class: "hint" }, "None."),
        limits.max_date_range_days ? h("p", { class: "hint" }, `One call covers at most ${limits.max_date_range_days} days.`) : null),
      h("section", { class: "card pad" }, h("div", { class: "card-head" }, h("h2", {}, "Response"), h("span", { class: "ref-type" }, files ? "Parquet or CSV files" : "200 · application/json")),
        files ? null : refField("items", "array of objects", { text: "One object per row." }),
        h("div", { class: files ? "" : "ref-nest" }, x.response.columns.map(c => refField(c.name, refType(c), { text: c.description }))),
        h("p", { class: "hint" }, [!files && limits.max_response_mb ? `Up to ${limits.max_response_mb} MB per call.` : null,
          age ? `Results can be up to ${age >= 120 ? `${Math.round(age / 60)} minutes` : `${age} seconds`} old.` : null].filter(Boolean).join(" ")),
        x.errors.length ? h("details", { class: "fold" }, h("summary", {}, `Errors (${x.errors.length})`), grid([
          { label: "Status", render: r => r.status }, { label: "Code", render: r => h("code", {}, r.code) }, { label: "What it means", render: r => r.meaning }], x.errors, "")) : null,
        x.export ? (files ? exportHelp(x.export) : h("details", { class: "fold" }, h("summary", {}, "Result too large? Get it as files"), codeBlock(x.export.curl), exportHelp(x.export))) : null),
      ...more),
    h("aside", { class: "ref-side" }, requestPanel(x), responsePanel(x)));
}

function tableCard(t, open = false) {
  return h("details", { class: "tbl-doc", open },
    h("summary", {}, h("code", {}, t.obj), t.description ? h("span", { class: "hint" }, t.description) : null),
    t.columns?.length ? grid([
      { label: "Column", render: c => h("code", {}, c.name) }, { label: "Meaning", render: c => c.description || h("span", { class: "hint" }, "No description") },
      { label: "Type", render: c => h("span", { class: "hint" }, c.type || "—") }], t.columns, "") : h("p", { class: "hint" }, "No description yet."));
}

// `x` trong câu giải thích -> <code>x</code>
function ticks(s) {
  return String(s).split("`").map((part, i) => i % 2 ? h("code", {}, part) : part);
}

// Cách tính: sinh từ SQL ở server, không chứa SQL hay giá trị cố định
function howItWorks(w) {
  if (!w) return null;
  const items = [];
  if (w.filters.length) items.push(h("li", {}, "Filters: ", h("ul", {}, w.filters.map(f => h("li", {}, ticks(f))))));
  if (w.fixed_conditions) items.push(h("li", {}, `${w.fixed_conditions} more filter${w.fixed_conditions > 1 ? "s are" : " is"} built in and cannot be changed.`));
  if (w.grain.length) items.push(h("li", {}, "One row per ", ticks(w.grain.map(g => "`" + g + "`").join(", ")), "."));
  if (w.computed.length) items.push(h("li", {}, "Calculated: ", h("ul", {}, w.computed.map(c => h("li", {}, h("code", {}, c.column), " = ", h("code", {}, c.formula))))));
  if (w.order.length) items.push(h("li", {}, "Sorted by ", ticks(w.order.map(o => o.replace(/^(\S+)/, "`$1`")).join(", ")), "."));
  return items.length ? h("details", { class: "card pad fold" }, h("summary", {}, "How the data is calculated"), h("ul", { class: "rules" }, items)) : null;
}

async function catalogApiPage(name) {
  const a = await api("GET", `/catalog/${name}`);
  const g = a.my_grant;
  // ---- bước tiếp theo của người dùng với API này
  const next = h("section", { class: "card pad next" }, stepper(["Request access", "An admin approves", "Call the API"], g ? 2 : a.pending_request ? 1 : 0),
    h("div", { class: "row" }, g
      ? [a.export ? h("button", { onclick: () => newExport(a.name) }, icon("download"), "Download as files") : null,
         h("a", { class: "act primary", href: "#/my-apis/connect", onclick: () => { connectApi = name; } }, "Connect your program")]
      : a.pending_request ? h("a", { class: "act", href: "#/my-apis/requests" }, `View request #${a.pending_request}`)
        : h("button", { class: "primary", onclick: () => requestAccess(a) }, "Request access")));

  return h("div", { class: "page wide" },
    h("a", { class: "back-link", href: "#/catalog" }, icon("chevron-left"), "API Catalog"),
    h("div", { class: "page-head" }, h("div", {}, h("div", { class: "row" }, h("h1", {}, a.summary || a.name), personal(a.tags)),
      a.description ? h("p", { class: "lead" }, a.description) : null)),
    a.stability === "deprecated" ? h("div", { class: "callout warn" }, a.sunset ? `This API stops working on ${a.sunset}. Move to another API before then.` : "This API is being retired. Avoid using it in new programs.") : null,
    next,
    endpointBar(a.base_url + a.path, h("span", { class: "grow" }), h("a", { class: "act", href: a.ca_url, target: "_blank", rel: "noopener" }, icon("download"), "ca.crt"),
      h("button", { onclick: () => downloadOpenapi(`apis=${encodeURIComponent(name)}`, `${name}-openapi.json`) }, icon("download"), "OpenAPI")),
    apiReference(a, howItWorks(a.how_it_works),
      a.tables.length ? h("details", { class: "card pad fold" }, h("summary", {}, `Source tables (${a.tables.length})`),
        h("p", { class: "hint" }, "When your request is approved, you can also read these tables directly."), a.tables.map(t => tableCard(t))) : null));
}
function numberedFrom(n, title, ...body) {
  return h("div", { class: "num-step" }, h("span", { class: "n" }, n), h("div", {}, h("h3", {}, title), ...body));
}
const exportHelp = (x) => [h("p", {}, "The answer contains a job ID. Check the job until it is SUCCEEDED, then download each file:"), codeBlock(x.poll), codeBlock(x.download),
  h("p", { class: "hint" }, `Files are kept for ${x.ttl_hours} hours. You can run ${x.max_active} exports at a time.`)];

// ================================================================== phiếu yêu cầu

// Ô nhập "gọi từ đâu, bao nhiêu lần": dùng cho cả hai loại phiếu
function callerFields(label = "") {
  const ips = h("textarea", { rows: 2, placeholder: "10.1.2.3 or 10.1.4.0/24", "aria-label": `Server IP addresses ${label}`.trim() });
  const rpm = h("input", { type: "number", min: 1, max: 6000, value: 60, "aria-label": `Calls per minute ${label}`.trim() });
  return {
    ips, rpm,
    view: () => h("div", {},
      h("label", { class: "field" }, h("span", {}, "Server IP addresses"), ips,
        h("span", { class: "hint" }, "The servers that will run your program. Separate several with commas. Calls from anywhere else are refused.")),
      h("label", { class: "field short" }, h("span", {}, "Calls per minute, at peak"), rpm, h("span", { class: "hint" }, "60 means about one call per second."))),
    read: (who = "") => {
      const ip_allow = splitIps(ips.value), rate_per_min = Number(rpm.value), of = who ? ` for ${who}` : "";
      if (!ip_allow.length) throw new ApiError(400, `Enter at least one server IP address${of}.`);
      const bad = ip_allow.find(x => !/^([0-9]{1,3}(\.[0-9]{1,3}){3}|[0-9a-f:]*:[0-9a-f:.]*)(\/\d{1,3})?$/i.test(x));
      if (bad) throw new ApiError(400, `"${bad}" is not an IP address. Use a form like 10.1.2.3 or 10.1.4.0/24.`);
      if (ip_allow.some(x => /\/0$/.test(x))) throw new ApiError(400, "You cannot allow every address. List only the servers that will call.");
      if (!(rate_per_min >= 1 && rate_per_min <= 6000)) throw new ApiError(400, `Calls per minute${of} must be between 1 and 6000.`);
      return { ip_allow, rate_per_min };
    },
  };
}
const reasonField = () => h("textarea", { rows: 4, placeholder: "Example: nightly revenue report of the sales team, runs once a day", "aria-label": "Purpose" });
function readReason(el) {
  const v = el.value.trim();
  if (v.length < 10) throw new ApiError(400, "Describe the purpose in at least 10 characters.");
  return v;
}
const callerSummary = (c) => `${c.ip_allow.join(", ")} · ${fmtN(c.rate_per_min)} calls per minute`;
const requestSent = (id) => { toast(`Request #${id} sent. An admin will review it.`); tabMem.my = "requests"; if (location.hash === "#/my-apis/requests") route(); else location.hash = "#/my-apis/requests"; };

// ---- dùng API có sẵn. all: cả danh mục, để xin thêm API khác trong cùng phiếu.
function requestAccess(first, all = []) {
  const title = (a) => a.summary || a.name;
  const line = (a) => ({ a, f: callerFields(`for ${title(a)}`) });
  const others = all.filter(a => a.name !== first.name && !a.access);
  const common = callerFields(), reason = reasonField();
  let each = [line(first)], separate = false;
  const items = () => each.map(({ a, f }) => ({ api_name: a.name, ...(separate && each.length > 1 ? f.read(title(a)) : common.read()) }));
  const callerStep = () => {
    const box = h("div", {});
    const draw = () => {
      const split = separate && each.length > 1;
      box.replaceChildren(h("div", {}, split ? each.map(({ a, f }) => h("div", { class: "sub" }, h("h3", {}, title(a)), f.view())) : common.view(),
        each.length > 1 ? h("label", { class: "row" }, h("input", { type: "checkbox", checked: separate, onchange: (e) => {
          separate = e.target.checked;
          if (separate) each.forEach(({ f }) => { if (!f.ips.value) { f.ips.value = common.ips.value; f.rpm.value = common.rpm.value; } });
          draw(); } }), "Use different settings for each API") : null));
    };
    draw();
    return [h("p", { class: "lead" }, "Where will your program run?"), box,
      others.length ? h("details", { class: "fold", open: each.length > 1 }, h("summary", {}, "Request more APIs at the same time"),
        h("div", { class: "pick-list" }, others.map(o => h("label", { class: "row pick" }, h("input", { type: "checkbox", checked: each.some(({ a }) => a.name === o.name), onchange: (e) => {
          each = e.target.checked ? [...each, line(o)] : each.filter(({ a }) => a.name !== o.name); draw(); } }), title(o))))) : null];
  };
  wizard(`Request access: ${title(first)}`, [
    { label: "Your program", view: callerStep, check: items },
    { label: "Purpose", view: () => h("label", { class: "field" }, h("p", { class: "lead" }, "What will you use the data for?"), reason, h("span", { class: "hint" }, "The admin decides based on this.")), check: () => readReason(reason) },
    { label: "Check and send", view: () => h("dl", { class: "kv" },
        items().map((i, k) => [h("dt", {}, k ? "" : `API${each.length > 1 ? "s" : ""}`), h("dd", { class: "stack" }, h("b", {}, title(each[k].a)), h("span", { class: "hint" }, callerSummary(i)))]),
        h("dt", {}, "Purpose"), h("dd", {}, reason.value.trim())) },
  ], "Send request", async () => {
    const r = await api("POST", "/requests", { reason: readReason(reason), items: items() });
    requestSent(r.id);
  });
}

// ---- xin API mới
async function requestNewApi() {
  let tables = [];
  try { tables = (await api("GET", "/catalog/tables")).items; } catch { /* không có danh sách bảng: vẫn gửi được */ }
  const title = h("input", { placeholder: "Example: daily data usage by subscriber" });
  const desc = h("textarea", { rows: 4, placeholder: "Example: total data used per subscriber per day, filtered by province and date range" });
  const caller = callerFields(), reason = reasonField(), picked = new Set();
  const tq = h("input", { type: "search", placeholder: "Search tables", "aria-label": "Search tables" }), tlist = h("div", { class: "pick-list" });
  const drawTables = () => {
    const s = tq.value.trim().toLowerCase();
    const rows = tables.filter(t => !s || t.obj.includes(s) || (t.description || "").toLowerCase().includes(s));
    tlist.replaceChildren(...(rows.length ? rows.map(t => h("label", { class: "row pick" }, h("input", { type: "checkbox", checked: picked.has(t.obj), onchange: (e) => e.target.checked ? picked.add(t.obj) : picked.delete(t.obj) }),
      h("span", {}, h("code", {}, t.obj), h("div", { class: "hint" }, t.description || "No description")))) : [h("p", { class: "hint" }, "No tables found")]));
  };
  tq.addEventListener("input", drawTables); drawTables();
  wizard("Request a new API", [
    { label: "Data you need", view: () => [
        h("label", { class: "field" }, h("span", {}, "Title"), title),
        h("label", { class: "field" }, h("span", {}, "Which data, filtered by what, with which columns?"), desc),
        tables.length ? h("details", { class: "fold", open: picked.size > 0 }, h("summary", {}, "I know which tables it should read (optional)"), tq, tlist) : null],
      check: () => {
        if (title.value.trim().length < 3) throw new ApiError(400, "Enter a title.");
        if (desc.value.trim().length < 10) throw new ApiError(400, "Describe the data you need in at least 10 characters.");
      } },
    { label: "Your program", view: () => [h("p", { class: "lead" }, "Where will your program run?"), caller.view()], check: () => caller.read() },
    { label: "Purpose", view: () => h("label", { class: "field" }, h("p", { class: "lead" }, "What will you use the data for?"), reason), check: () => readReason(reason) },
    { label: "Check and send", view: () => h("dl", { class: "kv" }, h("dt", {}, "New API"), h("dd", { class: "stack" }, h("b", {}, title.value.trim()), h("span", {}, desc.value.trim())),
        picked.size ? [h("dt", {}, "Tables"), h("dd", {}, [...picked].map(t => h("code", {}, t)))] : null,
        h("dt", {}, "Your program"), h("dd", {}, callerSummary(caller.read())), h("dt", {}, "Purpose"), h("dd", {}, reason.value.trim())) },
  ], "Send request", async () => {
    const r = await api("POST", "/requests", { reason: readReason(reason), new_api: { title: title.value.trim(), description: desc.value.trim(), tables: [...picked], ...caller.read() } });
    requestSent(r.id);
  });
}

// ================================================================== My API Access (mọi người dùng)

const requestTitle = (r) => r.kind === "new_api" ? `New API: ${r.new_api?.title || "—"}` : r.items.map(i => i.summary || i.api_name).join(", ");
let connectApi = null;      // API chọn sẵn ở tab Connect

async function myApisPage(tab) {
  const [cl, gr, rq] = await Promise.all([api("GET", "/me/client"), api("GET", "/me/grants"), api("GET", "/requests?scope=mine")]);
  const pol = cl.policy, c = cl.client, reload = () => route();
  if (tab) tabMem.my = tab;

  // ---- API gọi được
  const apisTab = () => h("section", { class: "card" }, grid([
    { label: "API", render: g => h("a", { href: `#/catalog/${g.api_name}` }, g.summary || g.api_name) },
    { label: "Allowed servers", render: g => ipsView(g.ip_allow) },
    { label: "Calls per minute", num: true, render: g => fmtN(g.rate_per_min) },
    { label: "Last call", render: g => ago(g.last_call) },
    { label: "", render: g => h("button", { class: "link", onclick: () => { connectApi = g.api_name; tabMem.my = "connect"; location.hash = "#/my-apis/connect"; } }, "How to call") },
  ], gr.items, ""));

  // ---- nối chương trình: 3 bước
  const connectTab = () => {
    if (!c) return h("section", { class: "card pad" }, cl.last?.status === "revoked"
      ? h("div", { class: "callout warn" }, "An admin turned off your credentials. Ask an admin to issue new ones.")
      : h("p", { class: "empty" }, "Your credentials are being created. Reload this page in a minute."));
    const out = h("div", {});
    const pick = h("select", { "aria-label": "API to call" }, gr.items.map(g => h("option", { value: g.api_name, selected: g.api_name === connectApi }, g.summary || g.api_name)));
    const load = async () => {
      const g = gr.items.find(x => x.api_name === pick.value); connectApi = pick.value;
      let panels = [codePanel("Request", [["cURL", `curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" \\\n  "${pol.base_url}${g.path}"`]])], full = null;
      try { const a = await api("GET", `/catalog/${g.api_name}`); panels = [requestPanel(a), responsePanel(a)].filter(Boolean); full = h("a", { href: `#/catalog/${g.api_name}` }, "All parameters and fields"); }
      catch { /* API ẩn khỏi danh mục: chỉ hiện đường dẫn */ }
      if (pick.value === g.api_name) out.replaceChildren(...panels, h("p", { class: "hint" }, `Works from ${(g.ip_allow || []).join(", ")}, up to ${fmtN(g.rate_per_min)} calls per minute. `, full));
    };
    pick.onchange = load; if (gr.items.length) load();
    return h("section", { class: "card pad" },
      numberedFrom(1, "Copy your credentials", h("p", {}, "They identify you. Do not share them or put them in source code."),
        h("dl", { class: "kv" }, h("dt", {}, "Client ID"), h("dd", {}, h("code", {}, c.client_id), copyBtn(c.client_id)),
          h("dt", {}, "Client secret"), h("dd", {}, h("button", { onclick: () => revealSecret(reload) }, icon("key"), "Show secret"))),
        h("details", { class: "fold" }, h("summary", {}, "Secret leaked?"), h("p", {}, `Create a new one. Programs using the old secret stop working at once. Last changed ${ago(c.secret_at).toLowerCase()}.`),
          h("button", { class: "danger-ghost", onclick: () => regenerateSecret(c, reload) }, "Create a new secret"))),
      numberedFrom(2, "Get an access token", h("p", {}, `A token works for ${Math.round(pol.token_lifespan_sec / 60)} minutes. Reuse it, then get a new one the same way.`),
        codeBlock(`curl --cacert ca.crt -s ${pol.token_url} \\\n  -d grant_type=client_credentials -d client_id=$CLIENT_ID -d client_secret=$CLIENT_SECRET`),
        h("p", { class: "hint" }, "You also need the certificate file ", h("a", { href: pol.ca_url, target: "_blank", rel: "noopener" }, "ca.crt"), ".")),
      numberedFrom(3, "Call an API", gr.items.length ? [gr.items.length > 1 ? h("label", { class: "field pick-api" }, h("span", {}, "API"), pick) : null, out] : h("p", {}, "You have no approved API right now.")),
      gr.items.length ? h("div", { class: "row mt" }, h("button", { onclick: () => downloadOpenapi("mine=true", `dapi-${ME.username}-openapi.json`) }, icon("download"), "OpenAPI file for all my APIs")) : null);
  };

  // ---- phiếu của tôi
  const requestsTab = () => h("section", { class: "card" }, grid([
    { label: "Request", render: r => h("div", {}, h("b", {}, requestTitle(r)), h("div", { class: "hint" }, `#${r.id} · sent ${ago(r.created_at).toLowerCase()}`)) },
    { label: "Status", render: r => h("div", {}, pill(r.status),
        r.status === "partial" ? r.items.map(i => h("div", { class: "hint" }, `${i.summary || i.api_name || "New API"}: ${STATUS[i.status]?.[0].toLowerCase() || i.status}`)) : null,
        [r.review_note, ...r.items.map(i => i.note)].filter(Boolean).map(n => h("div", { class: "hint" }, n))) },
    { label: "", render: r => r.status === "pending" ? h("button", { class: "link danger-text", onclick: () => ask(`Cancel request #${r.id}?`, [], "Cancel request",
        async () => { await api("POST", `/requests/${r.id}/cancel`, { note: "" }); toast(`Request #${r.id} cancelled`); reload(); }, "danger") }, "Cancel") : null },
  ], rq.items, "You have not sent any request."));

  const head = h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "My API Access"), h("p", { class: "lead" }, "The APIs you can call and how to connect your program.")));
  if (!gr.items.length && !rq.items.length && !c)
    return h("div", { class: "page mid" }, head, h("section", { class: "card pad next" }, stepper(["Request access", "An admin approves", "Call the API"], 0),
      h("div", { class: "next-do" }, h("p", {}, "Start by choosing the data you need."), h("a", { class: "act primary", href: "#/catalog" }, "Open the API Catalog"))));
  const items = [["requests", `Requests${rq.pending ? ` (${rq.pending} waiting)` : ""}`, requestsTab]];
  if (gr.items.length || c) items.unshift(["apis", "APIs", gr.items.length ? apisTab : () => h("section", { class: "card empty" }, "You have no approved API. ", h("a", { href: "#/catalog" }, "Open the API Catalog"))], ["connect", "Connect your program", connectTab]);
  return h("div", { class: "page mid" }, head, tabView("my", items, items[0][0], (k) => history.replaceState(null, "", `#/my-apis/${k}`)));
}

// Secret đọc từ Keycloak mỗi lần xem (DAPI không lưu; mỗi lần xem ghi audit).
function showSecret(res, title, onDone) {
  const env = `CLIENT_ID=${res.client_id}\nCLIENT_SECRET=${res.client_secret}\nTOKEN_URL=${res.token_url}\nDAPI_BASE_URL=${res.base_url}\n`;
  const body = h("div", { class: "dlg-b" },
    h("dl", { class: "kv" }, h("dt", {}, "Client ID"), h("dd", {}, h("code", {}, res.client_id)),
      h("dt", {}, "Client secret"), h("dd", {}, h("code", { class: "secret" }, res.client_secret), copyBtn(res.client_secret))),
    h("p", {}, "Keep the secret out of source code and shared folders. Every view is logged."),
    h("button", { onclick: () => download(`${res.client_id}.env`, env) }, icon("download"), "Download as .env file"));
  const close = dialog(title, body, h("div", { class: "dlg-f" }, h("button", { class: "primary", onclick: () => { close(); onDone?.(); } }, "Done")));
}

async function revealSecret(done) {
  try { const r = await api("POST", "/me/client/secret/reveal"); showSecret(r, "Your client secret", done); }
  catch (e) { toast(errText(e), "bad"); }
}
function regenerateSecret(c, done) {
  ask("Create a new secret", [{ name: "confirm", label: `Type ${c.client_id} to confirm`, help: "Programs using the current secret stop working at once, until you give them the new one." }],
    "Create new secret", async (v) => {
      if (v.confirm.trim() !== c.client_id) throw new ApiError(400, "Type the client ID to confirm");
      const r = await api("POST", "/me/client/secret");
      setTimeout(() => showSecret(r, "Your new client secret", done), 0);
    }, "danger");
}
function revokeClient(c, done) {
  ask(`Turn off credentials of ${c.username}`, [{ name: "reason", label: "Reason", type: "textarea",
    help: `All programs of ${c.username} stop working at once. You can issue new credentials later.` }],
    "Turn off", async (v) => { await api("POST", `/clients/${c.client_id}/revoke`, { reason: v.reason }); toast("Credentials turned off"); done(); }, "danger");
}
async function issueClient(username, done) {
  try { await api("POST", `/users/${username}/client`); toast(`New credentials issued to ${username}`); done(); }
  catch (e) { toast(errText(e), "bad"); }
}

// ================================================================== Admin › API Requests

const reqState = { status: "pending" };

async function requestsPage() {
  const d = await api("GET", `/requests?scope=all&status=${reqState.status}`);
  const seg = h("div", { class: "seg", role: "tablist" }, [["pending", `Waiting${d.pending ? ` (${d.pending})` : ""}`], ["", "All"]].map(([k, l]) =>
    h("button", { class: reqState.status === k ? "on" : "", role: "tab", "aria-selected": String(reqState.status === k), onclick: () => { reqState.status = k; route(); } }, l)));
  const cols = [
    { label: "From", render: r => h("span", {}, h("b", {}, r.requester_name || r.requester), r.requester_name ? h("div", { class: "hint" }, r.requester) : null) },
    { label: "Wants", render: r => h("a", { href: `#/admin/requests/${r.id}` }, requestTitle(r)) },
    { label: "Purpose", render: r => h("span", { class: "clip", title: r.reason }, r.reason) },
    ...(reqState.status ? [] : [{ label: "Status", render: r => pill(r.status) }]),
    { label: "Sent", render: r => h("span", { class: "nowrap", title: fmtT(r.created_at) }, ago(r.created_at)) },
  ];
  cols.onclick = (r) => { location.hash = `#/admin/requests/${r.id}`; };
  return h("div", { class: "page mid" },
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "API Requests"), h("p", { class: "lead" }, "Open a request to approve or reject it.")), seg),
    h("section", { class: "card" }, grid(cols, d.items, reqState.status ? "Nothing is waiting for you." : "No requests yet.")));
}

async function requestReviewPage(id) {
  const r = await api("GET", `/requests/${id}`);
  const open = r.status === "pending", who = r.requester_name || r.requester, na = r.new_api;
  let published = [];
  if (open && na) { try { published = (await api("GET", "/apis?limit=200&sort=name")).items.filter(a => a.status === "published"); } catch { /* danh sách trống */ } }
  const err = h("div", {}), submit = h("button", { class: "primary" }), effect = h("span", { class: "hint" });
  const drawSubmit = () => {
    const ok = lines.filter(L => L.approve).length, no = lines.length - ok;
    submit.textContent = !no ? (ok > 1 ? `Approve ${ok} APIs` : "Approve") : !ok ? "Reject request" : `Approve ${ok}, reject ${no}`;
    submit.className = ok ? "primary" : "danger";
    effect.textContent = ok ? `${who} can call the approved API${ok > 1 ? "s" : ""} right away.` : `${who} gets no access.`;
  };
  const lines = r.items.map(it => {
    const L = { it, approve: true };
    L.ips = h("textarea", { rows: 2, value: (it.ip_allow || []).join(", ") });
    L.rpm = h("input", { type: "number", min: 1, max: 6000, value: it.rate_per_min });
    L.note = h("input", { placeholder: "Example: use the summary API instead" });
    L.api = it.api_name ? null : h("select", {}, h("option", { value: "" }, "Choose an API"), published.map(a => h("option", { value: a.name }, `${a.summary || a.name} · ${a.path}`)));
    const tables = r.tables?.[it.api_name] || [];
    const title = it.api_name ? h("a", { href: `#/catalog/${it.api_name}` }, it.summary || it.api_name) : "API to give";
    if (!open) {
      L.el = h("section", { class: "card pad" }, h("div", { class: "card-head" }, h("h2", {}, it.api_name ? title : "New API"), r.status === "cancelled" ? null : pill(it.status)),
        h("p", {}, callerSummary({ ip_allow: it.ip_allow || [], rate_per_min: it.rate_per_min })), it.note ? h("p", { class: "hint" }, it.note) : null);
      return L;
    }
    const decision = h("div", { class: "seg" }), form = h("div", {});
    const draw = () => {
      decision.replaceChildren(...[[true, "Approve"], [false, "Reject"]].map(([v, l]) => h("button", { type: "button", class: L.approve === v ? "on" : "", "aria-pressed": String(L.approve === v), onclick: () => { L.approve = v; draw(); drawSubmit(); } }, l)));
      form.replaceChildren(h("div", {}, L.approve
        ? [L.api ? h("label", { class: "field" }, h("span", {}, "API you built for this request"), L.api, h("span", { class: "hint" }, "Not built yet? Write the query in the SQL Editor, choose Share as API, then come back here.")) : null,
           h("div", { class: "grid" }, h("label", { class: "field" }, h("span", {}, "Allowed server IP addresses"), L.ips), h("label", { class: "field" }, h("span", {}, "Calls per minute"), L.rpm)),
           tables.length ? h("details", { class: "fold" }, h("summary", {}, `Also gives ${who} read access to ${tables.length} whole table${tables.length > 1 ? "s" : ""}`), tables.map(t => tableCard(t))) : null]
        : h("label", { class: "field" }, h("span", {}, "Why? The requester sees this"), L.note)));
    };
    draw();
    L.el = h("div", { class: "sub" }, h("div", { class: "card-head" }, h("h3", {}, title), decision),
      it.api_status && it.api_status !== "published" ? h("div", { class: "callout bad" }, "This API is no longer published and cannot be approved.") : null, form);
    return L;
  });
  submit.onclick = async () => {
    submit.disabled = true; err.replaceChildren();
    try {
      const decisions = lines.map(L => {
        const d = { item_id: L.it.id, approve: L.approve, note: L.approve ? "" : L.note.value.trim() };
        if (L.approve) {
          if (L.api) { if (!L.api.value) throw new ApiError(400, "Choose the API you built for this request."); d.api_name = L.api.value; }
          d.ip_allow = splitIps(L.ips.value); d.rate_per_min = Number(L.rpm.value);
        }
        return d;
      });
      const res = await api("POST", `/requests/${id}/review`, { decisions, note: "" });
      toast(`Request #${id}: ${(STATUS[res.status]?.[0] || res.status).toLowerCase()}`);
      if (res.client_error) toast("Approved. The user's credentials are not ready yet and will be created automatically.", "bad");
      location.hash = "#/admin/requests";
    } catch (e) { err.replaceChildren(h("div", { class: "callout bad", role: "alert" }, errText(e))); }
    finally { submit.disabled = false; }
  };
  if (open) drawSubmit();
  const grants = r.current_grants || [];
  const about = h("section", { class: "card pad" }, h("h2", {}, open ? "1. Read the request" : "Request"),
    h("dl", { class: "kv" }, h("dt", {}, "From"), h("dd", {}, `${who} · ${fmtT(r.created_at)}`),
      na ? [h("dt", {}, "Needs"), h("dd", { class: "stack" }, h("b", {}, na.title), h("span", { class: "prose" }, na.description))] : null,
      (na?.tables || []).length ? [h("dt", {}, "Suggested tables"), h("dd", {}, na.tables.map(t => h("code", {}, t)))] : null,
      h("dt", {}, "Purpose"), h("dd", { class: "prose" }, r.reason),
      h("dt", {}, "Has access to"), h("dd", {}, grants.length ? grants.map(g => h("code", {}, g.api_name)) : "No API yet"),
      r.reviewed_by ? [h("dt", {}, "Reviewed by"), h("dd", {}, `${r.reviewed_by} · ${fmtT(r.reviewed_at)}`)] : null,
      r.review_note ? [h("dt", {}, "Note"), h("dd", {}, r.review_note)] : null));
  return h("div", { class: "page mid" },
    h("a", { class: "back-link", href: "#/admin/requests" }, icon("chevron-left"), "API Requests"),
    h("div", { class: "page-head" }, h("div", { class: "row" }, h("h1", {}, `Request #${r.id}`), open ? null : pill(r.status))),
    about,
    open ? h("section", { class: "card pad" }, h("h2", {}, "2. Decide"), lines.map(L => L.el)) : lines.map(L => L.el),
    open ? h("section", { class: "card pad" }, h("h2", {}, "3. Confirm"), err, h("div", { class: "row" }, submit, effect)) : null);
}

// ================================================================== Admin › API Access

const accessState = { q: "" };
async function accessPage(username) {
  if (username) return userAccessPage(username);
  const d = await api("GET", "/grants");
  const box = h("section", { class: "card" });
  const q = h("input", { type: "search", placeholder: "Search user or API", "aria-label": "Search user or API", value: accessState.q });
  const cols = [
    { label: "User", render: u => h("a", { href: `#/admin/api-access/${u.username}` }, u.username) },
    { label: "Can call", render: u => d.items.filter(g => g.username === u.username).map(g => g.summary || g.api_name).join(", ") },
    { label: "Last call", render: u => h("span", { class: "nowrap" }, ago(u.last_call)) },
    { label: "", render: u => u.clients ? null : h("span", { class: "pill warn", title: "This user cannot call any API until you issue credentials" }, "No credentials") },
  ];
  cols.onclick = (u) => { location.hash = `#/admin/api-access/${u.username}`; };
  const draw = () => {
    const s = accessState.q = q.value.trim(), l = s.toLowerCase();
    box.replaceChildren(grid(cols, d.users.filter(u => !l || u.username.toLowerCase().includes(l)
      || d.items.some(g => g.username === u.username && `${g.api_name} ${g.summary || ""}`.toLowerCase().includes(l))), l ? "No match." : "Nobody can call an API yet. Access starts when you approve a request."));
  };
  q.addEventListener("input", draw); draw();
  return h("div", { class: "page mid" },
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "API Access"), h("p", { class: "lead" }, "Who can call which API. Open a user to change or remove access.")), q), box);
}

async function userAccessPage(username) {
  const q = `?username=${encodeURIComponent(username)}`;
  const [gr, cl] = await Promise.all([api("GET", `/grants${q}`), api("GET", `/clients${q}`)]);
  const reload = () => route(), active = cl.items.find(c => c.status === "active"), old = cl.items.filter(c => c.status !== "active");
  const edit = (g) => ask(`Change access: ${g.summary || g.api_name}`, [
    { name: "ips", label: "Allowed server IP addresses", type: "textarea", value: (g.ip_allow || []).join(", ") },
    { name: "rpm", label: "Calls per minute", type: "number", min: 1, max: 6000, value: g.rate_per_min }], "Save",
    async (v) => { await api("PATCH", `/grants/${g.username}/${g.api_name}`, { ip_allow: splitIps(v.ips), rate_per_min: Number(v.rpm), note: "" }); toast("Saved"); reload(); });
  const remove = (g) => ask(`Remove access: ${g.summary || g.api_name}`, [{ name: "reason", label: "Reason", type: "textarea",
    help: `${g.username}'s calls to this API stop at once. Read access to its tables is removed too, unless another approved API needs them.` }], "Remove access",
    async (v) => { const r = await api("POST", `/grants/${g.username}/${g.api_name}/revoke`, { reason: v.reason });
      toast(r.error ? `Calls are blocked, but table access was not removed: ${r.error}` : "Access removed", r.error ? "bad" : "good"); reload(); }, "danger");
  return h("div", { class: "page mid" },
    h("a", { class: "back-link", href: "#/admin/api-access" }, icon("chevron-left"), "API Access"),
    h("div", { class: "page-head" }, h("h1", {}, username)),
    h("section", { class: "card pad" }, h("h2", {}, "APIs this user can call"), grid([
      { label: "API", render: g => h("span", {}, h("a", { href: `#/apis/${g.api_name}` }, g.summary || g.api_name), g.api_status !== "published" ? h("span", { class: "pill bad" }, g.api_status) : null) },
      { label: "Allowed servers", render: g => ipsView(g.ip_allow) },
      { label: "Calls per minute", num: true, render: g => fmtN(g.rate_per_min) },
      { label: "Last call", render: g => h("span", { class: "nowrap" }, ago(g.last_call)) },
      { label: "", render: g => h("span", { class: "row gap" }, h("button", { class: "link", onclick: () => edit(g) }, "Change"), h("button", { class: "link danger-text", onclick: () => remove(g) }, "Remove")) }], gr.items, "None")),
    h("section", { class: "card pad" }, h("h2", {}, "Credentials"),
      active ? h("div", { class: "card-head" }, h("span", {}, h("code", {}, active.client_id), h("span", { class: "hint" }, ` last used ${ago(active.last_used_at).toLowerCase()}`)), h("button", { class: "danger-ghost", onclick: () => revokeClient(active, reload) }, "Turn off"))
        : gr.items.length ? h("div", { class: "card-head" }, h("span", {}, "No active credentials. This user cannot call any API."), h("button", { class: "primary", onclick: () => issueClient(username, reload) }, "Issue credentials"))
        : h("p", { class: "hint" }, "Created automatically when an API is approved."),
      old.length ? h("details", { class: "fold" }, h("summary", {}, `Turned off (${old.length})`), old.map(c => h("p", { class: "hint" }, h("code", {}, c.client_id), ` by ${c.revoked_by || "—"}, ${fmtT(c.revoked_at)}`))) : null));
}

// ------------------------------------------------------------------ điều hướng

function setCrumb(parts) {
  $("#crumb").replaceChildren(...parts.flatMap((p, i) => i < parts.length - 1 ? [p, icon("chevron-right")] : [h("b", {}, p)]));
}
async function refreshRequestCount() {
  if (!can("request.review")) return;
  try {
    const d = await api("GET", "/requests?scope=all&status=pending&limit=1");
    const b = $("#nav-req-count");
    b.textContent = d.pending; b.hidden = !d.pending;
  } catch { /* chỉ là số đếm */ }
}
// #/catalog[/<API>] · #/my-apis[/<tab>] · #/my-exports · #/admin/requests[/<id>] · #/admin/api-access[/<user>] · #/apis[/<API>] · còn lại là SQL Editor
const ROUTES = [
  { re: /^#\/catalog(?:\/([a-z][a-z0-9_]*))?$/, page: "catalog", ok: () => can("catalog.read"),
    crumb: (k) => ["Data APIs", "API Catalog", ...(k ? [k] : [])], view: (k) => k ? catalogApiPage(k) : catalogPage() },
  { re: /^#\/my-apis(?:\/(apis|connect|requests))?$/, page: "my-apis", ok: () => can("client.self"), crumb: () => ["Data APIs", "My API Access"], view: (k) => myApisPage(k) },
  { re: /^#\/my-exports$/, page: "my-exports", ok: () => can("client.self") && ME.export_enabled, crumb: () => ["Data APIs", "My Exports"], view: () => myExportsPage() },
  { re: /^#\/admin\/requests(?:\/(\d+))?$/, page: "requests", ok: () => can("request.review"),
    crumb: (k) => ["Admin", "API Requests", ...(k ? [`#${k}`] : [])], view: (k) => k ? requestReviewPage(k) : requestsPage() },
  { re: /^#\/admin\/api-access(?:\/([A-Za-z0-9][A-Za-z0-9_.-]*))?$/, page: "api-access", ok: () => can("grant.manage"),
    crumb: (k) => ["Admin", "API Access", ...(k ? [k] : [])], view: (k) => accessPage(k) },
  { re: /^#\/apis(?:\/([a-z][a-z0-9_]*))?$/, page: "apis", ok: () => can("api.read"),
    crumb: (k) => ["Admin", "Shared APIs", ...(k ? [k] : [])], view: (k) => k ? apiPage(k) : apisPage() },
];
async function route() {
  const hs = location.hash;
  let hit = null, key = null;
  for (const r of ROUTES) { const m = hs.match(r.re); if (m) { hit = r; key = m[1]; break; } }
  if (hit && !hit.ok()) { location.hash = "#/"; return; }
  const page = hit ? hit.page : "editor";
  $("#editor-view").hidden = page !== "editor";
  $("#admin-view").hidden = page === "editor";
  document.body.classList.toggle("api-page", page !== "editor");
  document.querySelectorAll(".side-nav .nav").forEach(a => {
    const on = a.dataset.page === page;
    a.classList.toggle("on", on);
    if (on) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  refreshRequestCount();
  if (page === "editor") { setCrumb(["Query", "SQL Editor"]); return; }
  setCrumb(hit.crumb(key));
  const v = $("#admin-view");
  v.replaceChildren(h("p", { class: "hint" }, "Loading…"));
  try { v.replaceChildren(await hit.view(key)); }
  catch (e) { v.replaceChildren(h("div", { class: "page" }, h("div", { class: "callout bad" }, errText(e)))); }
}
window.addEventListener("hashchange", route);
