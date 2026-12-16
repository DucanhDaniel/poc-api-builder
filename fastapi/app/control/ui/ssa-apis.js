// SSA · Shared APIs: danh sách API đã share và trang quản lý từng API (phiên bản, rollback, ngừng hỗ trợ, gỡ,
// hệ thống đang dùng, số liệu gọi). Gọi control API của DAP; DAP tự kiểm quyền trên token người dùng:
//   api.read xem · api.publish rollback/ngừng hỗ trợ/gỡ · api.grant mở cho hệ thống · usage.read số liệu.
// Bản mới của API vẫn đăng từ SQL Editor (mở query nguồn → Share as API → Update).
"use strict";

const API_STATUS = { published: ["Published", "good"], draft: ["Draft", ""], retired: ["Retired", ""] };
const HEALTH = { ok: ["Healthy", "good"], error: ["Failing", "bad"], unknown: ["Unknown", "warn"] };
const V_STATE = { published: ["Live", "good"], superseded: ["Previous", ""], failed: ["Failed", "bad"], draft: ["Draft", "warn"],
  in_review: ["Draft", "warn"], rejected: ["Draft", "warn"] };
const tag = (map, k) => { const [t, c] = map[k] || [k || "—", ""]; return h("span", { class: `pill ${c}` }, t); };
const queryLink = (a) => a.source_system === "ssa" && /^query:\d+$/.test(a.source_ref || "")
  ? h("a", { href: "#" + a.source_ref, title: "Open the source query in the SQL Editor" }, icon("file-code"), "Source query") : null;
const mine = (a) => (ME.groups || []).includes(a.owner_group);
let justPublished = null;   // {name, version}: vừa đăng từ hộp thoại Share as API -> trang API hiện thông báo
const throwIfFailed = (r) => { if (r && r.ok === false) throw new ApiError(400, r.error || r.message || "Failed"); return r; };

// ------------------------------------------------------------------ danh sách

const APIS_PAGE = 20;
const apisState = { mine: true, q: "", sort: "updated", page: 0 };
const SORTS = [["updated", "Recently updated"], ["created", "Newest first"], ["oldest", "Oldest first"], ["name", "Name"]];

async function apisPage() {
  const q = h("input", { type: "search", placeholder: "Search name or path", "aria-label": "Search APIs", value: apisState.q });
  const sort = h("select", { "aria-label": "Sort" }, SORTS.map(([v, l]) => h("option", { value: v, selected: v === apisState.sort }, l)));
  const seg = h("div", { class: "seg", role: "tablist" });
  const box = h("section", { class: "card" }), pager = h("div", { class: "pager" });
  const cols = [
    { label: "API", render: r => h("div", {}, h("b", {}, r.name), h("div", { class: "hint mono" }, r.path)) },
    { label: "Status", render: r => h("span", { class: "row tight" }, tag(API_STATUS, r.status), r.open_version ? h("span", { class: "pill warn", title: `Draft v${r.open_version} by ${r.open_author}` }, "Draft") : null) },
    { label: "Version", num: true, render: r => r.published_version ? `v${r.published_version}` : "—" },
    { label: "Owner group", render: r => r.owner_group ? h("code", {}, r.owner_group) : "—" },
    { label: "Systems", num: true, render: r => fmtN(r.systems) },
    { label: "Requests 24h", num: true, render: r => fmtN(r.calls_24h) },
    { label: "Health", render: r => r.status === "published" ? tag(HEALTH, r.health) : "—" },
    { label: apisState.sort === "updated" ? "Updated" : "Created", render: r => { const t = apisState.sort === "updated" ? r.updated_at : r.created_at; return h("span", { title: fmtT(t) }, ago(t)); } },
  ];
  cols.onclick = (r) => { location.hash = `#/apis/${r.name}`; };
  let seq = 0;
  const load = async () => {
    const my = ++seq;
    seg.replaceChildren(...[[true, "My groups"], [false, "All"]].map(([k, l]) =>
      h("button", { class: apisState.mine === k ? "on" : "", "aria-selected": String(apisState.mine === k), onclick: () => { apisState.mine = k; apisState.page = 0; load(); } }, l)));
    const p = new URLSearchParams({ q: apisState.q, mine: apisState.mine, sort: apisState.sort, limit: APIS_PAGE, offset: apisState.page * APIS_PAGE });
    let d;
    try { d = await api("GET", `/apis?${p}`); } catch (e) { box.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))); return; }
    if (my !== seq) return;   // đã có lần tải mới hơn (gõ tìm kiếm nhanh)
    cols[7].label = apisState.sort === "updated" ? "Updated" : "Created";
    box.replaceChildren(grid(cols, d.items, apisState.mine && !apisState.q ? "No APIs owned by your groups. Share a query from the SQL Editor, or switch to All." : "No matching APIs"));
    const from = d.total ? d.offset + 1 : 0, to = d.offset + d.items.length, last = Math.max(0, Math.ceil(d.total / APIS_PAGE) - 1);
    pager.replaceChildren(h("span", { class: "hint" }, d.total ? `${fmtN(from)}–${fmtN(to)} of ${fmtN(d.total)}` : ""),
      h("button", { disabled: apisState.page === 0, onclick: () => { apisState.page--; load(); } }, icon("chevron-left"), "Previous"),
      h("span", { class: "hint" }, d.total ? `Page ${apisState.page + 1} of ${last + 1}` : ""),
      h("button", { disabled: apisState.page >= last, onclick: () => { apisState.page++; load(); } }, "Next", icon("chevron-right")));
  };
  let timer;
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => { apisState.q = q.value.trim(); apisState.page = 0; load(); }, 250); });
  sort.addEventListener("change", () => { apisState.sort = sort.value; apisState.page = 0; load(); });
  await load();
  return h("div", { class: "page" },
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Shared APIs"), h("p", { class: "hint" }, "Queries shared as APIs. To publish a new version, open the source query and choose Share as API.")),
      h("div", { class: "row" }, seg, sort, q)),
    box, pager);
}

// ------------------------------------------------------------------ một API

async function apiPage(name) {
  const [d, us] = await Promise.all([api("GET", `/apis/${name}`),
    can("usage.read") ? api("GET", `/usage/summary?hours=24&api=${name}`).catch(() => null) : null]);
  const a = d.api, spec = d.published?.spec || {};
  const fresh = justPublished?.name === name ? justPublished : null;
  justPublished = null;
  const reload = () => route();
  const live = a.status === "published";
  const deprecated = spec.stability === "deprecated";

  // ---- thao tác vòng đời (api.publish)
  const actions = [queryLink(a) && h("a", { class: "act", href: "#" + a.source_ref }, icon("file-code"), "Open source query")];
  if (live) actions.push(h("button", { onclick: () => checkHealth(name, reload) }, icon("refresh"), "Check health"));
  if (live && can("api.publish")) {
    actions.push(deprecated
      ? h("button", { onclick: () => ask(`Remove deprecation of ${name}`, [{ name: "note", label: "Note", type: "textarea" }], "Remove deprecation",
          async (v) => { throwIfFailed(await api("POST", `/apis/${name}/deprecate`, { undo: true, note: v.note })); toast("Deprecation removed"); reload(); }, "primary") }, "Remove deprecation")
      : h("button", { onclick: () => ask(`Deprecate ${name}`, [
          { name: "sunset", label: "Sunset date", type: "date", help: "Optional. Callers receive Deprecation and Sunset headers on every response." },
          { name: "note", label: "Note", type: "textarea" }], "Deprecate",
          async (v) => { throwIfFailed(await api("POST", `/apis/${name}/deprecate`, { sunset: v.sunset || null, note: v.note })); toast(`${name} marked as deprecated`); reload(); }, "danger") }, "Deprecate"));
    actions.push(h("button", { class: "danger-ghost", onclick: () => ask(`Retire ${name}`, [
      { name: "confirm", label: `Type ${name} to confirm`, help: d.systems.length
        ? `${d.systems.length} system${d.systems.length > 1 ? "s" : ""} lose access immediately: ${d.systems.map(s => s.code).join(", ")}.`
        : "No system has access. The endpoint stops serving immediately." },
      { name: "note", label: "Reason", type: "textarea" }], "Retire",
      async (v) => { throwIfFailed(await api("POST", `/apis/${name}/retire`, { confirm: v.confirm, note: v.note })); toast(`${name} retired`); reload(); }, "danger") }, "Retire"));
  }

  // ---- số liệu 24h
  const t = us?.totals || {};
  const tile = (label, value, note) => h("div", { class: "tile" }, h("span", {}, label), h("b", {}, value), note ? h("small", {}, note) : null);
  const usageCard = us && h("section", { class: "card pad" }, h("h2", {}, "Last 24 hours"), h("div", { class: "tiles" },
    tile("Requests", fmtN(t.calls)), tile("Success", fmtN(t.ok), t.calls ? `${Math.round(100 * t.ok / t.calls)}%` : null),
    tile("Throttled", fmtN(t.throttled)), tile("Denied", fmtN(t.denied)), tile("Server errors", fmtN(t.server_errors)),
    tile("Latency p95", fmtMs(t.p95), t.p50 != null ? `p50 ${fmtMs(t.p50)}` : null)),
    us.by_system?.length ? h("div", { class: "mt" }, grid([
      { label: "System", render: r => h("code", {}, r.system_code || "—") }, { label: "Requests", num: true, render: r => fmtN(r.calls) },
      { label: "Throttled", num: true, render: r => fmtN(r.throttled) }, { label: "Errors", num: true, render: r => fmtN(r.errors) },
      { label: "p95", num: true, render: r => fmtMs(r.p95) }, { label: "Last call", render: r => ago(r.last) }], us.by_system, "")) : null);

  // ---- endpoint: tham số, ví dụ gọi, cột trả về
  const params = Object.entries(spec.params || {});
  const sample = d.published?.test_params || {};   // giá trị đã dùng khi chạy thử lúc đăng
  const example = params.filter(([n, p]) => p.required || sample[n] != null).map(([n, p]) => `${n}=${encodeURIComponent(sample[n] ?? (p.format === "yyyymmdd" ? "20260101" : p.type === "date" ? "2026-01-01" : p.type === "int" ? "1" : "value"))}`).join("&");
  const endpointCard = h("section", { class: "card pad" }, h("h2", {}, "Endpoint"),
    h("div", { class: "row" }, h("span", { class: "pill" }, "GET"), h("code", {}, `${ME.public_api_url}${a.path}`)),
    deprecated ? h("div", { class: "callout warn mt" }, "Deprecated", spec.sunset ? `. Sunset on ${spec.sunset}.` : ".", " Callers receive Deprecation headers.") : null,
    h("h3", {}, "Parameters"),
    grid([{ label: "Name", render: ([n]) => h("code", {}, n) }, { label: "Type", render: ([, p]) => TYPE_LABEL(p) },
      { label: "Required", render: ([, p]) => p.required ? "Yes" : "No" }],
      [...params, ["limit", { type: "int", required: false }]], ""),
    spec.date_range ? h("p", { class: "hint" }, `Date range ${spec.date_range.join(" → ")}, at most ${spec.max_date_range_days ?? "—"} days.`) : null,
    h("h3", {}, "Example"),
    h("pre", { class: "sql" }, `curl --cacert ca.crt -H "Authorization: Bearer $TOKEN" \\\n  "${ME.public_api_url}${a.path}${example ? "?" + example : ""}"`),
    spec.response ? h("details", {}, h("summary", {}, `Response columns (${Object.keys(spec.response).length})`),
      h("div", { class: "row wrap" }, Object.entries(spec.response).map(([c, ty]) => h("code", { title: ty }, c)))) : null);

  // ---- hệ thống đang được mở
  const sysCols = [
    { label: "System", render: r => isAdmin() ? h("a", { href: `#/admin/api-access/${r.code}` }, h("b", {}, r.name)) : h("b", {}, r.name), },
    { label: "Status", render: r => pill(r.status) },
    { label: "Granted", render: r => h("span", {}, fmtT(r.granted_at), h("div", { class: "hint" }, r.granted_by)) },
    { label: "Last call", render: r => ago(r.last_call) },
  ];
  const systemsCard = h("section", { class: "card pad" }, h("h2", {}, "External systems"),
    grid(sysCols, d.systems, live ? "No external system can call this API yet." : "None"),
    live && can("api.grant") ? h("div", { class: "mt" }, grantPanel(name)) : null);

  // ---- phiên bản
  const verCols = [
    { label: "Version", render: r => h("b", {}, `v${r.version}`) },
    { label: "State", render: r => tag(V_STATE, r.state) },
    { label: "Change", render: r => h("span", {}, ({ rollback: "Rollback", lifecycle: "Lifecycle", portal: "Published" }[r.source] || r.source), r.note ? h("div", { class: "hint" }, r.note) : null) },
    { label: "By", render: r => h("span", {}, r.author, h("div", { class: "hint" }, fmtT(r.published_at || r.created_at))) },
    { label: "", render: r => h("span", { class: "row", style: "gap: 14px" },
      h("button", { class: "link", onclick: () => showVersion(name, r.version, a.published_version) }, "View"),
      r.commit_url ? h("a", { href: r.commit_url, target: "_blank", rel: "noopener", title: `Commit ${r.git_commit}` }, "Commit") : null,
      live && can("api.publish") && r.state === "superseded"
        ? h("button", { class: "link", onclick: () => ask(`Roll back ${name} to v${r.version}`, [{ name: "note", label: "Reason", type: "textarea",
            help: "Publishes the content of this version as a new version. The SQL is checked again before it goes live." }], "Roll back",
            async (v) => { throwIfFailed(await api("POST", `/apis/${name}/rollback`, { version: r.version, note: v.note })); toast(`Rolled back to v${r.version}`); reload(); }) }, "Roll back")
        : null) },
  ];
  const versionsCard = h("section", { class: "card pad" }, h("div", { class: "card-head" }, h("h2", {}, "Versions"),
      d.store?.history_url ? h("a", { href: d.store.history_url, target: "_blank", rel: "noopener" }, "History in Git") : null),
    d.open ? h("div", { class: "callout info" }, `Draft v${d.open.version} by ${d.open.author} is not published yet.`) : null,
    grid(verCols, d.versions, "No versions"));

  // ---- trần tài nguyên + timeout (api.publish)
  const rs = spec.resources || {};
  const runtimeCard = live && h("section", { class: "card pad" },
    h("div", { class: "card-head" }, h("h2", {}, "Runtime limits"),
      can("api.publish") ? h("button", { onclick: () => editRuntime(name, spec, reload) }, "Edit") : null),
    h("dl", { class: "kv" },
      h("dt", {}, "Concurrent requests"), h("dd", {}, rs.max_concurrency ? `${rs.max_concurrency}, across all systems` : h("span", { class: "pill warn" }, "No limit")),
      h("dt", {}, "Timeout"), h("dd", {}, `${spec.timeout_sec || 60} s`),
      h("dt", {}, "Memory per query"), h("dd", {}, rs.mem_mb ? `${fmtN(rs.mem_mb)} MB` : "Resource group default"),
      h("dt", {}, "Threads per query"), h("dd", {}, rs.dop ? String(rs.dop) : "StarRocks default")),
    h("p", { class: "hint" }, "Applies to every system calling this API, on top of each system's own limits. Over the concurrency limit callers get 503 API_BUSY; a query over the memory limit is stopped with 422. Set when the query is shared; administrators can raise them here."));

  // ---- chủ sở hữu và dữ liệu
  const ownerCard = h("section", { class: "card pad" }, h("h2", {}, "Ownership and data"),
    h("dl", { class: "kv" },
      h("dt", {}, "Owner group"), h("dd", {}, a.owner_group ? h("code", {}, a.owner_group) : "—", a.owner_access && a.owner_access !== "ok" ? h("span", { class: "pill bad", title: a.owner_access_detail || "" }, "Lost access") : null),
      h("dt", {}, "Created by"), h("dd", {}, `${a.created_by} · ${fmtT(a.created_at)}`),
      h("dt", {}, "Source"), h("dd", {}, queryLink(a) || (a.source_system ? `${a.source_system} ${a.source_ref || ""}` : "—")),
      h("dt", {}, "Health"), h("dd", {}, live ? tag(HEALTH, a.health) : "—", a.health_detail ? h("span", { class: "hint" }, a.health_detail) : null, a.health_at ? h("span", { class: "hint" }, `checked ${ago(a.health_at)}`) : null),
      h("dt", {}, "Reads"), h("dd", {}, d.access.objects.length ? d.access.objects.map(o => h("code", { title: (o.kind || "").toLowerCase() }, o.obj)) : "—")),
    spec.sql ? h("details", {}, h("summary", {}, "SQL"), h("pre", { class: "sql" }, spec.sql)) : null);

  return h("div", { class: "page" },
    h("a", { class: "back-link", href: "#/apis" }, icon("chevron-left"), "Shared APIs"),
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, a.name), h("div", { class: "row" }, h("code", {}, a.path), tag(API_STATUS, a.status), deprecated ? h("span", { class: "pill warn" }, "Deprecated") : null,
        a.published_version ? h("span", { class: "hint" }, `v${a.published_version}`) : null), a.summary && a.summary !== a.name ? h("p", { class: "hint" }, a.summary) : null),
      h("div", { class: "row" }, actions)),
    fresh ? h("div", { class: "callout good" }, `✓ Published v${fresh.version}. `, d.systems.length
      ? `${d.systems.length} external system${d.systems.length > 1 ? "s" : ""} can call it.`
      : can("api.grant") ? "Open it to an external system under External systems." : "An SSA administrator opens it to external systems.") : null,
    live ? apiTabs(name) : null,
    apiTab === "config" && live ? configView(name, a, reload)
      : [usageCard, h("div", { class: "cols" }, h("div", {}, endpointCard, systemsCard), h("div", {}, runtimeCard, versionsCard, ownerCard))]);
}

// ------------------------------------------------------------------ tab Config: sửa cấu hình bằng YAML

let apiTab = "overview", apiTabFor = "";
function apiTabs(name) {
  if (apiTabFor !== name) { apiTab = "overview"; apiTabFor = name; }
  return h("div", { class: "seg tabs-bar", role: "tablist" }, [["overview", "Overview"], ["config", "Config (YAML)"]].map(([k, l]) =>
    h("button", { class: apiTab === k ? "on" : "", role: "tab", "aria-selected": String(apiTab === k), onclick: () => { apiTab = k; route(); } }, l)));
}

function configView(name, a, done) {
  const box = h("section", { class: "card pad" }, h("p", { class: "hint" }, "Loading…"));
  api("GET", `/apis/${name}/config`).then(cfg => {
    const canEdit = cfg.editable && (mine(a) || can("api.publish"));
    const ta = h("textarea", { class: "yaml-edit", spellcheck: "false", readonly: true, "aria-label": `${name} configuration` }, cfg.yaml);
    ta.value = cfg.yaml;
    const note = h("input", { placeholder: "What changed and why" });
    const msg = h("div", {});
    const edit = h("button", { class: "primary" }, "Edit");
    const pub = h("button", { class: "primary", hidden: true }, "Publish");
    const cancel = h("button", { hidden: true }, "Cancel");
    const noteRow = h("label", { class: "field", hidden: true }, h("span", {}, "Version note"), note);
    const setEditing = (on) => { ta.readOnly = !on; edit.hidden = on; pub.hidden = cancel.hidden = noteRow.hidden = !on; if (on) ta.focus(); };
    edit.onclick = () => setEditing(true);
    cancel.onclick = () => { ta.value = cfg.yaml; msg.replaceChildren(); setEditing(false); };
    const send = async (ack) => {
      pub.disabled = true; msg.replaceChildren(h("p", { class: "hint" }, "Checking and publishing…"));
      try {
        const r = await api("POST", `/apis/${name}/config`, { yaml: ta.value, note: note.value, ack_breaking: ack });
        if (!r.ok) { msg.replaceChildren(h("div", { class: "callout bad" }, `✕ Publish failed at ${r.stage}: ${r.error}`)); return; }
        justPublished = { name, version: r.version }; apiTab = "overview"; toast(`Published ${name} v${r.version}`); done();
      } catch (e) {
        if (e.status === 409 && e.detail?.code === "BREAKING_CHANGE") {
          const ok = h("input", { type: "checkbox" });
          msg.replaceChildren(h("div", { class: "callout warn" }, "⚠ Breaking changes for systems calling this API:", h("ul", {}, e.detail.changes.map(c => h("li", {}, c))),
            h("label", { class: "row" }, ok, "I have notified the affected systems"),
            h("button", { class: "danger", onclick: () => { if (ok.checked) send(true); } }, "Publish anyway")));
        } else msg.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e)));
      } finally { pub.disabled = false; }
    };
    pub.onclick = () => send(false);
    box.replaceChildren(
      h("div", { class: "card-head" }, h("h2", {}, `Live configuration · v${cfg.version}`), h("div", { class: "row" }, cancel, canEdit ? edit : null, pub)),
      h("p", { class: "hint" }, canEdit
        ? "Publishing runs the same checks as Share as API: owner group, runtime limits, breaking changes and a test run with the last test values. Lifecycle fields (stability, sunset) change only on the Overview tab. Editing the SQL here does not change the source query."
        : `Read only. Members of ${a.owner_group || "the owner group"} and SSA administrators can edit it.`),
      msg, ta, noteRow);
  }).catch(e => box.replaceChildren(h("div", { class: "callout bad" }, "✕ ", errText(e))));
  return box;
}

async function checkHealth(name, done) {
  try {
    const r = await api("POST", `/apis/${name}/health`);
    const x = (Array.isArray(r) ? r : r.items || [r]).find(i => i.name === name) || {};
    toast(x.health === "ok" ? "Healthy" : `${(HEALTH[x.health] || [x.health])[0]}: ${x.detail || ""}`, x.health === "ok" ? "good" : "bad");
    done();
  } catch (e) { toast(errText(e), "bad"); }
}

async function showVersion(name, version, liveVersion) {
  const [v, diff] = await Promise.all([api("GET", `/apis/${name}/versions/${version}`),
    liveVersion && liveVersion !== version ? api("GET", `/apis/${name}/diff?a=${liveVersion}&b=${version}`).catch(() => null) : null]);
  const body = h("div", { class: "dlg-b" },
    h("h3", {}, "SQL"), h("pre", { class: "sql" }, v.spec?.sql || "—"),
    h("h3", {}, "Parameters"), h("div", { class: "row wrap" }, Object.entries(v.spec?.params || {}).map(([n, p]) => h("code", {}, `${n}: ${TYPE_LABEL(p)}${p.required ? "" : "?"}`))),
    diff ? [h("h3", {}, `Changes from live v${liveVersion}`), diff.changed ? h("pre", { class: "sql" }, diff.diff) : h("p", { class: "hint" }, "Identical to the live version.")] : null);
  const close = dialog(`${name} · v${version}`, body, h("div", { class: "dlg-f" }, h("button", { onclick: () => close() }, "Close")), { wide: true });
}

function editRuntime(name, spec, done) {
  const rs = spec.resources || {}, n = (x) => x === "" ? null : Number(x);
  ask(`Runtime limits for ${name}`, [
    { name: "conc", label: "Concurrent requests, all systems combined", type: "number", min: 1, value: rs.max_concurrency ?? "", placeholder: "No limit",
      help: "Protects StarRocks from this API as a whole. Each system's own limits still apply." },
    { name: "timeout", label: "Timeout, seconds", type: "number", min: 2, value: spec.timeout_sec ?? "", placeholder: "60", help: "2 to 300." },
    { name: "mem", label: "Memory per query, MB", type: "number", min: 16, value: rs.mem_mb ?? "", placeholder: "Resource group default" },
    { name: "dop", label: "Threads per query", type: "number", min: 1, value: rs.dop ?? "", placeholder: "StarRocks default" },
    { name: "note", label: "Reason", type: "textarea" },
  ], "Publish", async (v) => {
    const r = throwIfFailed(await api("POST", `/apis/${name}/runtime`, { max_concurrency: n(v.conc), timeout_sec: n(v.timeout), mem_mb: n(v.mem), dop: n(v.dop), note: v.note }));
    toast(r.changed ? `Published v${r.version} with the new limits` : "No changes"); done();
  });
}
