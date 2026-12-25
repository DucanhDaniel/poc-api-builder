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
  pending: ["Pending", "warn"], approved: ["Approved", "good"], partial: ["Partly approved", "good"], rejected: ["Rejected", "bad"],
  cancelled: ["Cancelled", ""], granted: ["Approved", "good"],
};
const pill = (st) => { const [t, k] = STATUS[st] || [st, ""]; return h("span", { class: `pill ${k}` }, t); };
const splitIps = (s) => (s || "").split(/[\s,;]+/).map(x => x.trim()).filter(Boolean);
const ipsView = (ips) => (ips || []).length ? h("span", { class: "row wrap" }, ips.map(ip => h("code", {}, ip))) : "—";
const rpmText = (r) => `${fmtN(r.rate_per_min)}/min` + (r.burst ? ` · burst ${r.burst}` : "");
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
    catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    finally { ok.disabled = false; }
  };
  Object.values(inputs).forEach(el => el.addEventListener("keydown", (e) => { if (e.key === "Enter" && el.tagName === "INPUT") ok.click(); }));
  const first = Object.values(inputs)[0];
  first?.focus(); first?.select?.();
}

// ================================================================== API Catalog (mọi người dùng)

const catState = { q: "", picked: new Set() };

async function catalogPage() {
  const d = await api("GET", "/catalog");
  const q = h("input", { type: "search", placeholder: "Search APIs, columns or tables", "aria-label": "Search the catalog", value: catState.q });
  const list = h("div", { class: "cat-list" });
  const reqBtn = h("button", { class: "primary" });
  catState.picked = new Set([...catState.picked].filter(n => d.items.some(a => a.name === n && !a.access)));
  const drawBtn = () => {
    const n = catState.picked.size;
    reqBtn.replaceChildren(icon("key"), n ? `Request access (${n})` : "Request access");
    reqBtn.disabled = !n;
  };
  reqBtn.onclick = () => requestAccess([...catState.picked].map(n => d.items.find(a => a.name === n)));
  const match = (a, s) => !s || [a.name, a.path, a.summary, a.description, ...a.columns, ...a.params, ...a.tables.map(t => t.obj), ...a.tags]
    .some(x => (x || "").toLowerCase().includes(s));
  const draw = () => {
    const s = catState.q.toLowerCase();
    const rows = d.items.filter(a => match(a, s));
    if (!rows.length) { list.replaceChildren(h("div", { class: "card empty" }, d.items.length ? "No matching APIs" : "No API is in the catalog yet.")); return; }
    list.replaceChildren(...rows.map(a => {
      const pick = h("input", { type: "checkbox", "aria-label": `Select ${a.name}`, checked: catState.picked.has(a.name), disabled: !!a.access,
        title: a.access === "granted" ? "You can already call this API" : a.access === "pending" ? "Waiting for approval" : "Select to request access",
        onclick: (e) => e.stopPropagation(),
        onchange: (e) => { e.target.checked ? catState.picked.add(a.name) : catState.picked.delete(a.name); drawBtn(); } });
      return h("article", { class: "card cat-item", tabindex: "0", onclick: () => { location.hash = `#/catalog/${a.name}`; },
        onkeydown: (e) => { if (e.key === "Enter") location.hash = `#/catalog/${a.name}`; } },
        h("div", { class: "cat-pick" }, pick),
        h("div", { class: "cat-main" },
          h("div", { class: "row" }, h("b", { class: "cat-name" }, a.summary || a.name), a.access ? pill(a.access) : null,
            a.stability === "deprecated" ? h("span", { class: "pill warn" }, "Deprecated") : null,
            a.tags.includes("PII.Sensitive") ? h("span", { class: "pill bad", title: "Returns personal data" }, "PII") : null),
          h("div", { class: "row tight" }, h("span", { class: "method" }, "GET"), h("code", {}, a.path), h("span", { class: "hint" }, `· ${a.name} · v${a.version}`)),
          a.description ? h("p", { class: "cat-desc" }, a.description) : null,
          h("div", { class: "row wrap hint" }, "Reads ", a.tables.length ? a.tables.map(t => h("code", { title: t.description || "No description yet" }, t.obj)) : "—",
            " · ", `${a.params.length} parameter${a.params.length === 1 ? "" : "s"}, ${a.columns.length} column${a.columns.length === 1 ? "" : "s"}`)));
    }));
  };
  let timer;
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => { catState.q = q.value.trim(); draw(); }, 150); });
  draw(); drawBtn();
  return h("div", { class: "page" },
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "API Catalog"), h("p", { class: "hint" },
        "Data APIs you can ask to use. Each shows its request, response and the tables it reads. Select the APIs you need and request access; an admin reviews the request.")),
      h("div", { class: "row" }, q,
        h("button", { onclick: () => downloadOpenapi("", "dapi-catalog-openapi.json") }, icon("download"), "OpenAPI"),
        h("button", { onclick: () => requestNewApi() }, icon("plus"), "Request a new API"), reqBtn)),
    list);
}

const typeText = (p) => p.format ? `${p.type} (${p.format})` : p.type;
function constraintText(p) {
  const c = [];
  if (p.minimum != null) c.push(`≥ ${p.minimum}`);
  if (p.maximum != null) c.push(`≤ ${p.maximum}`);
  if (p.max_length != null) c.push(`max ${p.max_length} chars`);
  if (p.default != null) c.push(`default ${p.default}`);
  if (p.note) c.push(p.note);
  return c.join(" · ");
}
const exampleText = (v) => v === null || v === undefined ? "" : typeof v === "object" ? JSON.stringify(v) : String(v);

function tableCard(t, open = false) {
  return h("details", { class: "tbl-doc", open },
    h("summary", {}, h("code", {}, t.obj), h("span", { class: "hint" }, (t.kind || "").toLowerCase()),
      t.tags?.map(g => h("span", { class: "pill" }, g)), !t.documented ? h("span", { class: "pill warn" }, "No description yet") : null),
    t.description ? h("p", {}, t.description) : null,
    t.owner || t.tier ? h("p", { class: "hint" }, [t.owner ? `Owner ${t.owner}` : null, t.tier ? `Tier ${t.tier}` : null].filter(Boolean).join(" · ")) : null,
    t.columns?.length ? grid([
      { label: "Column", render: c => h("code", {}, c.name) }, { label: "Type", render: c => h("span", { class: "mono hint" }, c.type || "—") },
      { label: "Description", render: c => c.description || h("span", { class: "hint" }, "—") },
      { label: "Example", render: c => c.example != null ? h("code", {}, exampleText(c.example)) : "—" }], t.columns, "") : null);
}

// `x` trong câu giải thích -> <code>x</code>
function ticks(s) {
  return String(s).split("`").map((part, i) => i % 2 ? h("code", {}, part) : part);
}

// "How it works": sinh từ SQL ở server, không chứa SQL hay giá trị cố định
function howItWorks(w) {
  if (!w) return null;
  const items = [];
  if (w.filters.length) items.push(h("li", {}, "Returns rows where:", h("ul", {}, w.filters.map(f => h("li", {}, ticks(f))))));
  else items.push(h("li", {}, "No filter from your parameters."));
  if (w.fixed_conditions) items.push(h("li", {}, `Plus ${w.fixed_conditions} fixed condition${w.fixed_conditions > 1 ? "s" : ""} set by the API owner (not shown).`));
  if (w.grain.length) items.push(h("li", {}, "One row per ", ticks(w.grain.map(g => "`" + g + "`").join(", ")), "."));
  else if (w.distinct) items.push(h("li", {}, "Duplicate rows are removed."));
  else items.push(h("li", {}, "One row per source record (no grouping)."));
  if (w.computed.length) items.push(h("li", {}, "Computed columns:",
    h("ul", {}, w.computed.map(c => h("li", {}, h("code", {}, c.column), " = ", h("code", {}, c.formula))))));
  if (w.order.length) items.push(h("li", {}, "Sorted by ", ticks(w.order.map(o => o.replace(/^(\S+)/, "`$1`")).join(", ")), "."));
  if (w.other_params.length) items.push(h("li", {}, "Also uses ", ticks(w.other_params.map(p => "`" + p + "`").join(", ")), "."));
  w.notes.forEach(n => items.push(h("li", {}, ticks(n) , ".")));
  return h("section", { class: "card pad" }, h("h2", {}, "How it works"),
    h("ul", { class: "rules" }, items),
    h("p", { class: "hint" }, "Generated from the API's SQL. Fixed values are hidden (shown as ?)."));
}

async function catalogApiPage(name) {
  const a = await api("GET", `/catalog/${name}`);
  const params = a.params.filter(p => p.name !== "limit" && p.name !== "cursor"), paging = a.params.filter(p => p.name === "limit" || p.name === "cursor");
  const accessBox = a.my_grant
    ? h("div", { class: "callout good" }, "✓ You can call this API from ", (a.my_grant.ip_allow || []).join(", "), ` at up to ${fmtN(a.my_grant.rate_per_min)} requests/min. `,
        h("a", { href: "#/my-apis" }, "Get your client ID and secret"))
    : a.pending_request ? h("div", { class: "callout info" }, `Your request #${a.pending_request} is waiting for an admin. `, h("a", { href: "#/my-apis" }, "View my requests"))
    : null;
  const paramCols = [
    { label: "Name", render: p => h("span", {}, h("code", {}, p.name), p.required ? h("span", { class: "req", title: "Required" }, " *") : null) },
    { label: "Type", render: p => h("span", { class: "mono hint" }, typeText(p)) },
    { label: "Description", render: p => h("span", {}, p.description || "—", constraintText(p) ? h("div", { class: "hint" }, constraintText(p)) : null) },
    { label: "Example", render: p => p.example != null ? h("code", {}, exampleText(p.example)) : "—" },
  ];
  const opJson = a.openapi ? JSON.stringify({ paths: { [a.openapi.path]: a.openapi.operation } }, null, 2) : null;
  return h("div", { class: "page" },
    h("a", { class: "back-link", href: "#/catalog" }, icon("chevron-left"), "API Catalog"),
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, a.summary || a.name),
        h("div", { class: "row" }, h("span", { class: "method" }, a.method), h("code", {}, `${a.base_url}${a.path}`), h("span", { class: "hint" }, `${a.name} · v${a.version} · published ${fmtT(a.published_at)}`),
          a.stability === "deprecated" ? h("span", { class: "pill warn" }, a.sunset ? `Deprecated · sunset ${a.sunset}` : "Deprecated") : null,
          a.my_grant ? pill("granted") : a.pending_request ? pill("pending") : null)),
      h("div", { class: "row" },
        h("button", { onclick: () => downloadOpenapi(`apis=${encodeURIComponent(name)}`, `${name}-openapi.json`) }, icon("download"), "OpenAPI"),
        a.my_grant && a.export ? h("button", { onclick: () => newExport(a.name) }, icon("download"), "Export results") : null,
        !a.my_grant && !a.pending_request ? h("button", { class: "primary", onclick: () => requestAccess([a]) }, icon("key"), "Request access") : null)),
    accessBox,
    a.description ? h("section", { class: "card pad" }, h("h2", {}, "Description"), h("p", { class: "prose" }, a.description),
      a.tags.length ? h("div", { class: "row wrap" }, a.tags.map(t => h("span", { class: "pill" }, t))) : null) : null,
    howItWorks(a.how_it_works),
    h("div", { class: "cols" },
      h("div", {},
        h("section", { class: "card pad" }, h("h2", {}, "Request"),
          h("p", { class: "hint" }, "Query parameters. ", h("span", { class: "req" }, "*"), " required."),
          grid(paramCols, params, "No parameters"),
          h("h3", {}, "Paging"), grid(paramCols, paging, ""),
          a.export ? [h("h3", {}, "Large results"), h("p", { class: "hint" }, "Need the whole result? Add disposition=export: it is written to files (Parquet or CSV) that you download, instead of pages of JSON."), grid(paramCols, a.export.params, "")] : null,
          a.rules.length ? [h("h3", {}, "Rules"), h("ul", { class: "rules" }, a.rules.map(r => h("li", {}, r)))] : null),
        h("section", { class: "card pad" }, h("h2", {}, "Response"),
          h("p", { class: "hint" }, "JSON object: ", h("code", {}, "items"), " (rows), ", h("code", {}, "has_more"), ", ", h("code", {}, "next_cursor"), ". Each row has these fields:"),
          grid([
            { label: "Field", render: c => h("code", {}, c.name) }, { label: "Type", render: c => h("span", { class: "mono hint" }, typeText(c)) },
            { label: "Description", render: c => c.description || h("span", { class: "hint" }, "—") }], a.response.columns, "—"))),
      h("div", {},
        h("section", { class: "card pad" }, h("h2", {}, "Example"),
          h("h3", {}, "1. Get an access token"), codeBlock(a.example.token),
          h("p", { class: "hint" }, "Use your client ID and secret from ", h("a", { href: "#/my-apis" }, "My API Access"), `. Tokens last a few minutes; request a new one when it expires. CA certificate: `,
            h("a", { href: a.ca_url, target: "_blank", rel: "noopener" }, "ca.crt"), "."),
          h("h3", {}, "2. Call the API"), codeBlock(a.example.curl),
          h("h3", {}, "Response (illustrative values)"), h("pre", { class: "sql" }, JSON.stringify(a.example.response, null, 2)),
          a.export ? [h("h3", {}, "3. Large results: export to files"), codeBlock(a.export.curl),
            h("p", { class: "hint" }, `The answer is a job. 200 with the files if it finished within wait_timeout, otherwise 202: poll status_url, then download each file. Files are kept ${a.export.ttl_hours} h; at most ${a.export.max_active} exports of yours run at a time.`),
            codeBlock(a.export.poll), codeBlock(a.export.download),
            a.export.cancel ? [h("p", { class: "hint" }, "Changed your mind? Cancel a queued or running export: it stops at once and leaves no files."), codeBlock(a.export.cancel)] : null] : null),
        h("section", { class: "card pad" }, h("h2", {}, "Limits"),
          h("dl", { class: "kv" },
            h("dt", {}, "Rows per call"), h("dd", {}, `${fmtN(a.limits.default_limit)} by default, at most ${fmtN(a.limits.max_limit)}`),
            h("dt", {}, "Timeout"), h("dd", {}, `${a.limits.timeout_sec} s`),
            a.limits.max_date_range_days ? [h("dt", {}, "Date range"), h("dd", {}, `At most ${a.limits.max_date_range_days} days per call`)] : null,
            a.limits.cache_ttl_sec ? [h("dt", {}, "Cache"), h("dd", {}, `${a.limits.cache_ttl_sec} s`)] : null,
            h("dt", {}, "Request rate"), h("dd", {}, a.my_grant ? `${fmtN(a.my_grant.rate_per_min)} per minute (yours)` : "Set per user when the request is approved")),
          h("p", { class: "hint" }, "Every call runs with your own data access: the admin grants you SELECT on the tables below when approving the request.")),
        opJson ? h("section", { class: "card pad" }, h("h2", {}, "OpenAPI"), h("details", {}, h("summary", {}, "Operation"), h("pre", { class: "sql" }, opJson))) : null)),
    h("section", { class: "card pad" }, h("h2", {}, `Tables read (${a.tables.length})`),
      h("p", { class: "hint" }, "Description and structure only. Approval grants you read access to these tables."),
      a.tables.length ? a.tables.map((t, i) => tableCard(t, i === 0)) : h("p", { class: "hint" }, "—")));
}

// ---- phiếu yêu cầu: dùng API có sẵn
function requestAccess(apis) {
  apis = apis.filter(Boolean);
  if (!apis.length) return;
  const err = h("div", {});
  const lines = apis.map(a => ({ a, ips: h("textarea", { rows: 2, placeholder: "10.1.2.3, 10.1.4.0/24", "aria-label": `Caller IPs for ${a.name}` }),
    rpm: h("input", { type: "number", min: 1, max: 6000, value: 60, "aria-label": `Requests per minute for ${a.name}` }) }));
  const reason = h("textarea", { rows: 3, placeholder: "What the data is for, which system or job will call, how often" });
  const sameIps = lines.length > 1 ? h("button", { class: "link", onclick: () => lines.slice(1).forEach(l => l.ips.value = lines[0].ips.value) }, "Use the first IPs for all") : null;
  const body = h("div", { class: "dlg-b" }, err,
    h("p", { class: "hint" }, "For each API, list the IPs or CIDR ranges that will call it and the request rate you need. An admin reviews the request and may adjust both."),
    h("div", { class: "req-lines" }, lines.map(l => h("div", { class: "req-line" },
      h("div", {}, h("b", {}, l.a.summary || l.a.name), h("div", { class: "hint mono" }, `GET ${l.a.path}`)),
      h("label", { class: "field" }, h("span", {}, "Caller IPs / CIDRs *"), l.ips),
      h("label", { class: "field" }, h("span", {}, "Requests per minute *"), l.rpm)))),
    sameIps,
    h("label", { class: "field mt" }, h("span", {}, "Reason *"), reason));
  const ok = h("button", { class: "primary" }, "Send request");
  const close = dialog(apis.length > 1 ? `Request access to ${apis.length} APIs` : `Request access to ${apis[0].name}`, body,
    h("div", { class: "dlg-f" }, h("span", { class: "grow" }, "Goes to the Data API admins"), h("button", { onclick: () => close() }, "Cancel"), ok), { wide: true });
  ok.onclick = async () => {
    ok.disabled = true;
    try {
      const items = lines.map(l => {
        const ip_allow = splitIps(l.ips.value), rate_per_min = Number(l.rpm.value);
        if (!ip_allow.length) throw new ApiError(400, `List the caller IPs for ${l.a.name}`);
        if (!(rate_per_min >= 1)) throw new ApiError(400, `Set requests per minute for ${l.a.name}`);
        return { api_name: l.a.name, ip_allow, rate_per_min };
      });
      if (reason.value.trim().length < 10) throw new ApiError(400, "Give a reason (at least 10 characters)");
      const r = await api("POST", "/requests", { reason: reason.value.trim(), items });
      close(); catState.picked.clear();
      toast(`Request #${r.id} sent to the admins`);
      location.hash = "#/my-apis";
    } catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    finally { ok.disabled = false; }
  };
  lines[0].ips.focus();
}

// ---- phiếu yêu cầu: API mới
async function requestNewApi() {
  let tables = [];
  try { tables = (await api("GET", "/catalog/tables")).items; } catch { /* vẫn gõ tay được */ }
  const err = h("div", {});
  const title = h("input", { placeholder: "e.g. Daily data usage by subscriber" });
  const desc = h("textarea", { rows: 4, placeholder: "Which data, filtered by what, which fields you need back" });
  const picked = new Set();
  const tq = h("input", { type: "search", placeholder: "Filter tables", "aria-label": "Filter tables" });
  const tlist = h("div", { class: "pick-list" });
  const drawTables = () => {
    const s = tq.value.trim().toLowerCase();
    tlist.replaceChildren(...tables.filter(t => !s || t.obj.includes(s) || (t.description || "").toLowerCase().includes(s)).map(t =>
      h("label", { class: "row pick" }, h("input", { type: "checkbox", checked: picked.has(t.obj), onchange: (e) => e.target.checked ? picked.add(t.obj) : picked.delete(t.obj) }),
        h("span", {}, h("code", {}, t.obj), h("div", { class: "hint" }, t.description || "No description yet")))));
    if (!tlist.children.length) tlist.append(h("p", { class: "hint" }, "No tables"));
  };
  tq.addEventListener("input", drawTables);
  drawTables();
  const ips = h("textarea", { rows: 2, placeholder: "10.1.2.3, 10.1.4.0/24" });
  const rpm = h("input", { type: "number", min: 1, max: 6000, value: 60 });
  const reason = h("textarea", { rows: 3, placeholder: "What the data is for, which system or job will call, how often" });
  const body = h("div", { class: "dlg-b" }, err,
    h("p", { class: "hint" }, "Describe the API you need. An admin builds it from the SQL Editor and approves your request against it."),
    h("label", { class: "field" }, h("span", {}, "Title *"), title),
    h("label", { class: "field" }, h("span", {}, "What you need *"), desc),
    h("div", { class: "field" }, h("span", {}, "Tables it should read (if known)"), tq, tlist),
    h("div", { class: "grid" },
      h("label", { class: "field" }, h("span", {}, "Caller IPs / CIDRs *"), ips),
      h("label", { class: "field" }, h("span", {}, "Requests per minute *"), rpm)),
    h("label", { class: "field mt" }, h("span", {}, "Reason *"), reason));
  const ok = h("button", { class: "primary" }, "Send request");
  const close = dialog("Request a new API", body, h("div", { class: "dlg-f" }, h("button", { onclick: () => close() }, "Cancel"), ok), { wide: true });
  ok.onclick = async () => {
    ok.disabled = true;
    try {
      const ip_allow = splitIps(ips.value);
      if (!ip_allow.length) throw new ApiError(400, "List the caller IPs");
      const r = await api("POST", "/requests", { reason: reason.value.trim(), new_api: {
        title: title.value.trim(), description: desc.value.trim(), tables: [...picked], ip_allow, rate_per_min: Number(rpm.value) } });
      close(); toast(`Request #${r.id} sent to the admins`); location.hash = "#/my-apis";
    } catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    finally { ok.disabled = false; }
  };
  title.focus();
}

// ================================================================== My API Access (mọi người dùng)

const requestTitle = (r) => r.kind === "new_api" ? `New API: ${r.new_api?.title || "—"}` : r.items.map(i => i.api_name).join(", ");
function requestItemsView(r) {
  return h("div", { class: "req-items" }, r.items.map(i => h("div", { class: "row tight" },
    i.api_name ? apiLink(i.api_name) : h("span", { class: "hint" }, "new API"),
    h("span", { class: "hint" }, `${fmtN(i.rate_per_min)}/min · ${(i.ip_allow || []).join(", ")}`),
    r.status !== "pending" && r.status !== "cancelled" ? pill(i.status) : null,
    i.note ? h("span", { class: "hint" }, `— ${i.note}`) : null)));
}

async function myApisPage() {
  const [cl, gr, rq] = await Promise.all([api("GET", "/me/client"), api("GET", "/me/grants"), api("GET", "/requests?scope=mine")]);
  const pol = cl.policy;
  const reload = () => route();

  // ---- client của tôi (một client, DAPI tạo khi duyệt API đầu tiên)
  const c = cl.client;
  const clientBody = c
    ? [h("dl", { class: "kv" },
        h("dt", {}, "Client ID"), h("dd", {}, h("code", {}, c.client_id), copyBtn(c.client_id)),
        h("dt", {}, "Client secret"), h("dd", {}, h("span", { class: "mono hint" }, "••••••••••••"),
          h("button", { onclick: () => revealSecret(reload) }, icon("key"), "Show secret")),
        h("dt", {}, "Token URL"), h("dd", {}, h("code", {}, pol.token_url), copyBtn(pol.token_url)),
        h("dt", {}, "Created"), h("dd", {}, fmtT(c.created_at)),
        h("dt", {}, "Secret changed"), h("dd", {}, h("span", { title: fmtT(c.secret_at) }, ago(c.secret_at))),
        h("dt", {}, "Last used"), h("dd", {}, ago(c.last_used_at))),
      h("div", { class: "row" }, h("button", { class: "danger-ghost", onclick: () => regenerateSecret(c, reload) }, icon("refresh"), "Regenerate secret"),
        h("span", { class: "hint" }, "If the secret may have leaked. The current secret and its tokens stop working at once."))]
    : cl.last?.status === "revoked"
      ? h("div", { class: "callout warn" }, `Your client ${cl.last.client_id} was revoked by ${cl.last.revoked_by || "an admin"} on ${fmtT(cl.last.revoked_at)}. Ask an admin to issue a new one.`)
      : h("p", { class: "empty" }, cl.has_grants
        ? "Your client is being set up. Reload in a minute."
        : "You get a client automatically when an admin approves your first API. Request access from the API Catalog.");
  const clientsCard = h("section", { class: "card pad" },
    h("div", { class: "card-head" }, h("h2", {}, "Client credentials")),
    h("p", { class: "hint" }, "Your programs exchange this client ID and secret for an access token, then call the APIs approved for you. Calls run as you, with your data access: do not share it."),
    clientBody,
    h("details", { class: "mt" }, h("summary", {}, "How to call"),
      h("h3", {}, "1. Get an access token"),
      codeBlock(`curl --cacert ca.crt -s ${pol.token_url} \\\n  -d grant_type=client_credentials -d client_id=$CLIENT_ID -d client_secret=$CLIENT_SECRET`),
      h("p", { class: "hint" }, `The response has access_token, valid ${Math.round(pol.token_lifespan_sec / 60)} minutes. CA certificate: `, h("a", { href: pol.ca_url, target: "_blank", rel: "noopener" }, "ca.crt"), "."),
      h("h3", {}, "2. Call an API"),
      codeBlock(`curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" \\\n  "${pol.base_url}/v1/..."`),
      h("p", { class: "hint" }, "Calls must come from the IPs approved for that API. Responses carry X-DAPI-Usage and RateLimit-Remaining headers.")));

  // ---- API đã được duyệt
  const grantCols = [
    { label: "API", render: g => h("span", {}, apiLink(g.api_name), h("div", { class: "hint mono" }, g.path)) },
    { label: "Caller IPs", render: g => ipsView(g.ip_allow) },
    { label: "Rate", render: g => rpmText(g) },
    { label: "Approved", render: g => h("span", { title: g.granted_by ? `by ${g.granted_by}` : "" }, fmtT(g.granted_at)) },
    { label: "Calls 24h", num: true, render: g => fmtN(g.calls_24h) },
    { label: "Last call", render: g => ago(g.last_call) },
  ];
  const grantsCard = h("section", { class: "card pad" },
    h("div", { class: "card-head" }, h("h2", {}, "APIs you can call"),
      gr.items.length ? h("button", { onclick: () => downloadOpenapi("mine=true", `dapi-${ME.username}-openapi.json`) }, icon("download"), "OpenAPI") : null),
    grid(grantCols, gr.items, "None yet. Pick APIs in the API Catalog and request access."),
    gr.tables?.length ? h("p", { class: "hint mt" }, "Read access granted for these APIs: ", gr.tables.map(t => h("code", {}, t.obj))) : null);

  // ---- phiếu của tôi
  const reqCols = [
    { label: "#", render: r => h("b", {}, `#${r.id}`) },
    { label: "Request", render: r => h("div", {}, h("b", {}, requestTitle(r)), requestItemsView(r), h("div", { class: "hint" }, `Reason: ${r.reason}`)) },
    { label: "Status", render: r => h("span", {}, pill(r.status), r.reviewed_by ? h("div", { class: "hint" }, `by ${r.reviewed_by}`) : null, r.review_note ? h("div", { class: "hint" }, r.review_note) : null) },
    { label: "Sent", render: r => h("span", { title: fmtT(r.created_at) }, ago(r.created_at)) },
    { label: "", render: r => r.status === "pending" ? h("button", { class: "link danger-text", onclick: () => ask(`Cancel request #${r.id}`, [{ name: "note", label: "Note", type: "textarea" }],
        "Cancel request", async (v) => { await api("POST", `/requests/${r.id}/cancel`, { note: v.note }); toast(`Request #${r.id} cancelled`); reload(); }, "danger") }, "Cancel") : null },
  ];
  const reqCard = h("section", { class: "card pad" },
    h("div", { class: "card-head" }, h("h2", {}, "My requests"), h("a", { href: "#/catalog" }, "Open the API Catalog")),
    grid(reqCols, rq.items, "No requests yet."));

  return h("div", { class: "page" },
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "My API Access"),
      h("p", { class: "hint" }, "Your requests, the APIs approved for you and the client credentials your programs use to call them."))),
    rq.pending ? h("div", { class: "callout info" }, `${rq.pending} request${rq.pending > 1 ? "s" : ""} waiting for an admin.`) : null,
    clientsCard, grantsCard, reqCard);
}

// Secret đọc từ Keycloak mỗi lần xem (DAPI không lưu; mỗi lần xem ghi audit).
function showSecret(res, title, onDone) {
  const env = `CLIENT_ID=${res.client_id}\nCLIENT_SECRET=${res.client_secret}\nTOKEN_URL=${res.token_url}\nDAPI_BASE_URL=${res.base_url}\n`;
  const snippet = `TOKEN=$(curl --cacert ca.crt -s "$TOKEN_URL" -d grant_type=client_credentials \\\n  -d client_id="$CLIENT_ID" -d client_secret="$CLIENT_SECRET" | jq -r .access_token)\n` +
    `curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" "$DAPI_BASE_URL/v1/..."`;
  const body = h("div", { class: "dlg-b" },
    h("div", { class: "callout warn" }, "Keep the secret out of source code and shared folders. Every view is logged."),
    h("dl", { class: "kv" },
      h("dt", {}, "Client ID"), h("dd", {}, h("code", {}, res.client_id)),
      h("dt", {}, "Client secret"), h("dd", {}, h("code", { class: "secret" }, res.client_secret), copyBtn(res.client_secret)),
      h("dt", {}, "Token URL"), h("dd", {}, h("code", {}, res.token_url)),
      h("dt", {}, "Token lifetime"), h("dd", {}, `${Math.round(res.token_lifespan_sec / 60)} minutes`)),
    h("div", { class: "row" },
      h("button", { onclick: async () => { await navigator.clipboard.writeText(env); toast("Copied to clipboard"); } }, icon("copy"), "Copy as .env"),
      h("button", { onclick: () => download(`${res.client_id}.env`, env) }, icon("download"), "Download .env"),
      h("a", { class: "act", href: res.ca_url, target: "_blank", rel: "noopener" }, icon("download"), "CA certificate")),
    h("h3", {}, "Use it"), h("pre", { class: "sql" }, snippet));
  const close = dialog(title, body, h("div", { class: "dlg-f" }, h("button", { class: "primary", onclick: () => { close(); onDone?.(); } }, "Close")));
}

async function revealSecret(done) {
  try { const r = await api("POST", "/me/client/secret/reveal"); showSecret(r, `Client ${r.client_id}`, done); }
  catch (e) { toast(errText(e), "bad"); }
}
function regenerateSecret(c, done) {
  ask(`Regenerate the secret of ${c.client_id}`, [{ name: "confirm", label: `Type ${c.client_id} to confirm`,
    help: "The current secret stops working now, and tokens issued with it are rejected immediately. Update your programs with the new secret." }],
    "Regenerate secret", async (v) => {
      if (v.confirm.trim() !== c.client_id) throw new ApiError(400, "Type the client ID to confirm");
      const r = await api("POST", "/me/client/secret");
      setTimeout(() => showSecret(r, `New secret for ${c.client_id}`, done), 0);
    }, "danger");
}
function revokeClient(c, done) {
  ask(`Revoke ${c.client_id}`, [{ name: "reason", label: "Reason", type: "textarea",
    help: `Calls with this client stop immediately. ${c.username} gets a new client on their next approval, or when you issue one.` }],
    "Revoke", async (v) => { await api("POST", `/clients/${c.client_id}/revoke`, { reason: v.reason }); toast(`${c.client_id} revoked`); done(); }, "danger");
}
async function issueClient(username, done) {
  try { const r = await api("POST", `/users/${username}/client`); toast(`Issued ${r.client?.client_id || "a client"} to ${username}`); done(); }
  catch (e) { toast(errText(e), "bad"); }
}

// ================================================================== Admin › API Requests

const reqState = { status: "pending" };

async function requestsPage() {
  const d = await api("GET", `/requests?scope=all&status=${reqState.status}`);
  const seg = h("div", { class: "seg", role: "tablist" }, [["pending", "Pending"], ["", "All"]].map(([k, l]) =>
    h("button", { class: reqState.status === k ? "on" : "", "aria-selected": String(reqState.status === k), onclick: () => { reqState.status = k; route(); } }, l)));
  const cols = [
    { label: "#", render: r => h("b", {}, `#${r.id}`) },
    { label: "Requester", render: r => h("span", {}, h("b", {}, r.requester), r.requester_name ? h("div", { class: "hint" }, r.requester_name) : null) },
    { label: "Request", render: r => h("div", {}, h("b", {}, requestTitle(r)), requestItemsView(r)) },
    { label: "Reason", render: r => h("span", { class: "clip", title: r.reason }, r.reason) },
    { label: "Status", render: r => pill(r.status) },
    { label: "Sent", render: r => h("span", { title: fmtT(r.created_at) }, ago(r.created_at)) },
  ];
  cols.onclick = (r) => { location.hash = `#/admin/requests/${r.id}`; };
  return h("div", { class: "page" },
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "API Requests"),
      h("p", { class: "hint" }, "Requests from SSA users to call Data APIs. Approving grants the user read access to the API's tables (Ranger) and the API itself, with the IPs and rate you set.")),
      seg),
    h("section", { class: "card" }, grid(cols, d.items, reqState.status ? "No pending requests." : "No requests yet.")));
}

async function requestReviewPage(id) {
  const r = await api("GET", `/requests/${id}`);
  const open = r.status === "pending";
  const reload = () => route();
  let published = [];
  if (open && r.kind === "new_api") {
    try { published = (await api("GET", "/apis?mine=false&limit=200&sort=name")).items.filter(a => a.status === "published"); } catch { /* chọn tay */ }
  }
  const err = h("div", {});
  const lines = r.items.map(it => {
    const L = { it, approve: true };
    L.ips = h("textarea", { rows: 2, disabled: !open, value: (it.ip_allow || []).join(", ") });
    L.rpm = h("input", { type: "number", min: 1, max: 6000, value: it.rate_per_min, disabled: !open });
    L.note = h("input", { placeholder: "Note to the requester", disabled: !open, value: it.note || "" });
    L.api = it.api_name ? null : h("select", { disabled: !open }, h("option", { value: "" }, "— pick the API you built —"),
      published.map(a => h("option", { value: a.name }, `${a.name} · ${a.path}`)));
    const tables = it.api_name ? (r.tables?.[it.api_name] || []) : [];
    const decision = h("div", { class: "seg" });
    const drawDecision = () => decision.replaceChildren(...[[true, "Approve"], [false, "Reject"]].map(([v, l]) =>
      h("button", { type: "button", class: L.approve === v ? "on" : "", disabled: !open, onclick: () => { L.approve = v; drawDecision(); } }, l)));
    drawDecision();
    L.el = h("section", { class: "card pad review-line" },
      h("div", { class: "card-head" },
        h("div", {}, it.api_name ? h("h2", {}, apiLink(it.api_name), " ", h("span", { class: "hint mono" }, it.path || "")) : h("h2", {}, "New API"),
          it.api_status && it.api_status !== "published" ? h("span", { class: "pill bad" }, `API is ${it.api_status}`) : null),
        open ? decision : pill(it.status)),
      L.api ? h("label", { class: "field" }, h("span", {}, "API built for this request *"), L.api,
        h("span", { class: "hint" }, "Build it from the SQL Editor (Share as API), then pick it here.")) : null,
      h("div", { class: "grid" },
        h("label", { class: "field" }, h("span", {}, "Caller IPs / CIDRs"), L.ips),
        h("label", { class: "field" }, h("span", {}, "Requests per minute"), L.rpm)),
      h("label", { class: "field mt" }, h("span", {}, "Note"), L.note),
      it.api_name ? h("details", { class: "mt", open: open }, h("summary", {}, `Approving grants SELECT on ${tables.length} table${tables.length === 1 ? "" : "s"}`),
        tables.length ? tables.map(t => tableCard(t)) : h("p", { class: "hint" }, "—")) : null);
    return L;
  });
  const reviewNote = h("textarea", { rows: 2, placeholder: "Shown to the requester" });
  const submit = h("button", { class: "primary" }, "Submit review");
  submit.onclick = async () => {
    submit.disabled = true; err.replaceChildren();
    try {
      const decisions = lines.map(L => {
        const d = { item_id: L.it.id, approve: L.approve, note: L.note.value.trim() };
        if (L.approve) {
          if (L.api) { if (!L.api.value) throw new ApiError(400, "Pick the API you built for the new-API line"); d.api_name = L.api.value; }
          d.ip_allow = splitIps(L.ips.value);
          d.rate_per_min = Number(L.rpm.value);
        }
        return d;
      });
      const res = await api("POST", `/requests/${id}/review`, { decisions, note: reviewNote.value.trim() });
      toast(`Request #${id} ${STATUS[res.status]?.[0].toLowerCase() || res.status}` + (res.select_granted?.length ? ` · SELECT granted on ${res.select_granted.length} table(s)` : "")
        + (res.client_created ? ` · client ${res.client_created} created` : ""));
      if (res.client_error) toast(`Approved, but the client was not created yet (retried automatically): ${res.client_error}`, "bad");
      reload();
    } catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); }
    finally { submit.disabled = false; }
  };
  const na = r.new_api;
  return h("div", { class: "page" },
    h("a", { class: "back-link", href: "#/admin/requests" }, icon("chevron-left"), "API Requests"),
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, `Request #${r.id}`), h("div", { class: "row" }, pill(r.status), h("span", { class: "hint" }, `from ${r.requester}${r.requester_name ? ` (${r.requester_name})` : ""} · ${fmtT(r.created_at)}`),
        r.reviewed_by ? h("span", { class: "hint" }, `· reviewed by ${r.reviewed_by} ${fmtT(r.reviewed_at)}`) : null))),
    h("div", { class: "cols" },
      h("section", { class: "card pad" }, h("h2", {}, "Reason"), h("p", { class: "prose" }, r.reason),
        r.review_note ? [h("h3", {}, "Review note"), h("p", { class: "prose" }, r.review_note)] : null),
      h("section", { class: "card pad" }, h("h2", {}, `What ${r.requester} can call today`),
        grid([{ label: "API", render: g => apiLink(g.api_name) }, { label: "Rate", render: g => `${fmtN(g.rate_per_min)}/min` },
          { label: "IPs", render: g => ipsView(g.ip_allow) }, { label: "Since", render: g => fmtT(g.granted_at) }], r.current_grants || [], "Nothing yet."))),
    na ? h("section", { class: "card pad" }, h("h2", {}, `New API: ${na.title}`), h("p", { class: "prose" }, na.description),
      (r.new_api_tables || []).length ? [h("h3", {}, "Tables suggested"), r.new_api_tables.map(t => tableCard(t))] : null) : null,
    err,
    lines.map(L => L.el),
    open ? h("section", { class: "card pad" },
      h("label", { class: "field" }, h("span", {}, "Review note"), reviewNote),
      h("div", { class: "row end" }, submit)) : null);
}

// ================================================================== Admin › API Access

async function accessPage(username) {
  const q = username ? `?username=${encodeURIComponent(username)}` : "";
  const [gr, cl] = await Promise.all([api("GET", `/grants${q}`), api("GET", `/clients${q}`)]);
  const reload = () => route();
  const userCols = [
    { label: "User", render: u => h("b", {}, u.username) },
    { label: "APIs", num: true, render: u => fmtN(u.apis) },
    { label: "Client", render: u => u.clients ? pill("active") : h("span", { class: "row tight" }, h("span", { class: "pill warn" }, "None"),
        can("grant.manage") ? h("button", { class: "link", onclick: (e) => { e.stopPropagation(); issueClient(u.username, reload); } }, "Issue") : null) },
    { label: "Last call", render: u => ago(u.last_call) },
  ];
  userCols.onclick = (u) => { location.hash = `#/admin/api-access/${u.username}`; };
  const grantCols = [
    ...(username ? [] : [{ label: "User", render: g => h("a", { href: `#/admin/api-access/${g.username}` }, g.username) }]),
    { label: "API", render: g => h("span", {}, h("a", { href: `#/apis/${g.api_name}` }, g.api_name), g.api_status !== "published" ? h("span", { class: "pill bad" }, g.api_status) : null) },
    { label: "Caller IPs", render: g => ipsView(g.ip_allow) },
    { label: "Rate", render: g => rpmText(g) },
    { label: "Approved", render: g => h("span", {}, fmtT(g.granted_at), h("div", { class: "hint" }, [g.granted_by, g.request_id ? `request #${g.request_id}` : null].filter(Boolean).join(" · "))) },
    { label: "Calls 24h", num: true, render: g => fmtN(g.calls_24h) },
    { label: "Last call", render: g => ago(g.last_call) },
    { label: "", render: g => can("grant.manage") ? h("span", { class: "row", style: "gap: 14px" },
        h("button", { class: "link", onclick: () => ask(`${g.username} · ${g.api_name}`, [
          { name: "ips", label: "Caller IPs / CIDRs", type: "textarea", value: (g.ip_allow || []).join(", ") },
          { name: "rpm", label: "Requests per minute", type: "number", min: 1, max: 6000, value: g.rate_per_min, help: "Burst is set to a tenth of this (at least 1)." },
          { name: "note", label: "Reason", type: "textarea" }], "Save",
          async (v) => { await api("PATCH", `/grants/${g.username}/${g.api_name}`, { ip_allow: splitIps(v.ips), rate_per_min: Number(v.rpm), note: v.note }); toast("Saved"); reload(); }) }, "Edit"),
        h("button", { class: "link danger-text", onclick: () => ask(`Revoke ${g.api_name} from ${g.username}`, [
          { name: "reason", label: "Reason", type: "textarea", help: "Calls stop immediately. SELECT on tables no other approved API of this user reads is revoked in Ranger." }], "Revoke",
          async (v) => { const r = await api("POST", `/grants/${g.username}/${g.api_name}/revoke`, { reason: v.reason });
            toast(r.error ? `Revoked; Ranger sync failed: ${r.error}` : `Revoked` + (r.revoked?.length ? ` · SELECT revoked on ${r.revoked.length} table(s)` : ""), r.error ? "bad" : "good"); reload(); }, "danger") }, "Revoke")) : null },
  ];
  const clientCols = [
    ...(username ? [] : [{ label: "User", render: c => c.username }]),
    { label: "Client ID", render: c => h("code", {}, c.client_id) },
    { label: "Status", render: c => h("span", {}, pill(c.status), c.status === "revoked" ? h("div", { class: "hint" }, `by ${c.revoked_by || "—"} · ${fmtT(c.revoked_at)}`) : null) },
    { label: "Created", render: c => fmtT(c.created_at) },
    { label: "Secret changed", render: c => ago(c.secret_at) },
    { label: "Last used", render: c => ago(c.last_used_at) },
    { label: "", render: c => c.status === "active" ? h("button", { class: "link danger-text", onclick: () => revokeClient(c, reload) }, "Revoke") : null },
  ];
  return h("div", { class: "page" },
    username ? h("a", { class: "back-link", href: "#/admin/api-access" }, icon("chevron-left"), "API Access") : null,
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, username || "API Access"),
      h("p", { class: "hint" }, username ? "APIs this user may call and their client credentials." : "Who can call which API, from which IPs, at what rate. Access is added by approving requests."))),
    username ? null : h("section", { class: "card pad" }, h("h2", {}, "Users"), grid(userCols, gr.users, "No user can call an API yet.")),
    h("section", { class: "card pad" }, h("h2", {}, "Approved APIs"), grid(grantCols, gr.items, "None")),
    h("section", { class: "card pad" }, h("div", { class: "card-head" }, h("h2", {}, "Client credentials"),
        username && gr.items.length && !cl.items.some(c => c.status === "active") && can("grant.manage")
          ? h("button", { class: "primary", onclick: () => issueClient(username, reload) }, icon("plus"), "Issue client") : null),
      h("p", { class: "hint" }, "One client per user, created by DAPI when their first API is approved."),
      grid(clientCols, cl.items, "None")));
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
// #/catalog[/<API>] · #/my-apis · #/my-exports · #/admin/requests[/<id>] · #/admin/api-access[/<user>] · #/apis[/<API>] · còn lại là SQL Editor
const ROUTES = [
  { re: /^#\/catalog(?:\/([a-z][a-z0-9_]*))?$/, page: "catalog", ok: () => can("catalog.read"),
    crumb: (k) => ["Data APIs", "API Catalog", ...(k ? [k] : [])], view: (k) => k ? catalogApiPage(k) : catalogPage() },
  { re: /^#\/my-apis$/, page: "my-apis", ok: () => can("client.self"), crumb: () => ["Data APIs", "My API Access"], view: () => myApisPage() },
  { re: /^#\/my-exports$/, page: "my-exports", ok: () => can("client.self") && ME.export_enabled, crumb: () => ["Data APIs", "My Exports"], view: () => myExportsPage() },
  { re: /^#\/admin\/requests(?:\/(\d+))?$/, page: "requests", ok: () => can("request.review"),
    crumb: (k) => ["Admin", "API Requests", ...(k ? [`#${k}`] : [])], view: (k) => k ? requestReviewPage(k) : requestsPage() },
  { re: /^#\/admin\/api-access(?:\/([A-Za-z0-9][A-Za-z0-9_.-]*))?$/, page: "api-access", ok: () => can("grant.manage"),
    crumb: (k) => ["Admin", "API Access", ...(k ? [k] : [])], view: (k) => accessPage(k) },
  { re: /^#\/apis(?:\/([a-z][a-z0-9_]*))?$/, page: "apis", ok: () => can("api.read"),
    crumb: (k) => ["Query", "Shared APIs", ...(k ? [k] : [])], view: (k) => k ? apiPage(k) : apisPage() },
];
async function route() {
  const hs = location.hash;
  let hit = null, key = null;
  for (const r of ROUTES) { const m = hs.match(r.re); if (m) { hit = r; key = m[1]; break; } }
  if (hit && !hit.ok()) { location.hash = "#/"; return; }
  const page = hit ? hit.page : "editor";
  $("#editor-view").hidden = page !== "editor";
  $("#admin-view").hidden = page === "editor";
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
  catch (e) { v.replaceChildren(h("div", { class: "page" }, h("div", { class: "callout bad" }, "✕ ", errText(e)))); }
}
window.addEventListener("hashchange", route);
