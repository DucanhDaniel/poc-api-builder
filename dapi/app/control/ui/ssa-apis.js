// SSA · Shared APIs (admin): danh sách API đã share và trang quản lý từng API (phiên bản, rollback, ngừng hỗ trợ, gỡ,
// hiện/ẩn trong danh mục, người dùng được duyệt gọi, số liệu gọi). Gọi control API của DAPI; DAPI tự kiểm quyền:
//   api.read xem · api.publish rollback/ngừng hỗ trợ/gỡ/hiện trong danh mục · usage.read số liệu.
// Người dùng có quyền gọi API qua phiếu yêu cầu (Admin › API Requests), không cấp trực tiếp ở đây.
// Bản mới của API vẫn đăng từ SQL Editor (mở query nguồn → Share as API → Update).
"use strict";

const API_STATUS = { published: ["Published", "good"], draft: ["Draft", ""], retired: ["Retired", ""] };
const HEALTH = { ok: ["Healthy", "good"], error: ["Failing", "bad"], unknown: ["Unknown", "warn"] };
const V_STATE = { published: ["Live", "good"], superseded: ["Previous", ""], failed: ["Failed", "bad"], draft: ["Draft", "warn"],
  in_review: ["Draft", "warn"], rejected: ["Draft", "warn"] };
const tag = (map, k) => { const [t, c] = map[k] || [k || "—", ""]; return h("span", { class: `pill ${c}` }, t); };
const queryLink = (a) => a.source_system === "ssa" && /^query:\d+$/.test(a.source_ref || "")
  ? h("a", { href: "#" + a.source_ref, title: "Open the source query in the SQL Editor" }, icon("file-code"), "Source query") : null;
let justPublished = null;   // {name, version}: vừa đăng từ hộp thoại Share as API -> trang API hiện thông báo
const throwIfFailed = (r) => { if (r && r.ok === false) throw new ApiError(400, r.error || r.message || "Failed"); return r; };

// ------------------------------------------------------------------ danh sách

const APIS_PAGE = 20;
const apisState = { q: "", sort: "updated", page: 0 };
const SORTS = [["updated", "Recently updated"], ["created", "Newest first"], ["oldest", "Oldest first"], ["name", "Name"]];

async function apisPage() {
  const q = h("input", { type: "search", placeholder: "Search name or path", "aria-label": "Search APIs", value: apisState.q });
  const sort = h("select", { "aria-label": "Sort" }, SORTS.map(([v, l]) => h("option", { value: v, selected: v === apisState.sort }, l)));
  const box = h("section", { class: "card" }), pager = h("div", { class: "pager" });
  // Một cột trạng thái: chỉ nêu điều admin cần biết, không lặp "Published / Listed / Healthy" ở mọi dòng
  const state = (r) => {
    if (r.status !== "published") return tag(API_STATUS, r.status);
    const out = [];
    if (r.health === "error") out.push(h("span", { class: "pill bad", title: r.health_detail || "" }, "Failing"));
    if (r.visible === false) out.push(h("span", { class: "pill", title: "Not in the API Catalog, so nobody can request it" }, "Hidden"));
    if (r.open_version) out.push(h("span", { class: "pill warn", title: `Draft v${r.open_version} by ${r.open_author}` }, "Has a draft"));
    return h("span", { class: "row tight" }, out.length ? out : h("span", { class: "pill good" }, "Live"));
  };
  const cols = [
    { label: "API", render: r => h("div", {}, h("a", { href: `#/apis/${r.name}` }, r.summary || r.name), h("div", { class: "hint mono" }, r.path)) },
    { label: "Status", render: state },
    { label: "Users", num: true, render: r => fmtN(r.users) },
    { label: "Successful calls, 24 h", num: true, render: r => fmtN(r.calls_24h) },
    { label: "Updated", render: r => { const t = ["created", "oldest"].includes(apisState.sort) ? r.created_at : r.updated_at; return h("span", { class: "nowrap", title: fmtT(t) }, ago(t)); } },
  ];
  cols.onclick = (r) => { location.hash = `#/apis/${r.name}`; };
  let seq = 0;
  const load = async () => {
    const my = ++seq;
    const p = new URLSearchParams({ q: apisState.q, sort: apisState.sort, limit: APIS_PAGE, offset: apisState.page * APIS_PAGE });
    let d;
    try { d = await api("GET", `/apis?${p}`); } catch (e) { box.replaceChildren(h("div", { class: "callout bad" }, errText(e))); return; }
    if (my !== seq) return;   // đã có lần tải mới hơn (gõ tìm kiếm nhanh)
    cols[4].label = ["created", "oldest"].includes(apisState.sort) ? "Created" : "Updated";
    box.replaceChildren(grid(cols, d.items, !apisState.q ? "No API yet. Open a query in the SQL Editor and choose Share as API." : "No matching APIs"));
    const last = Math.max(0, Math.ceil(d.total / APIS_PAGE) - 1);
    pager.hidden = last === 0;
    pager.replaceChildren(h("span", { class: "hint" }, `Page ${apisState.page + 1} of ${last + 1}`),
      h("button", { disabled: apisState.page === 0, onclick: () => { apisState.page--; load(); } }, icon("chevron-left"), "Previous"),
      h("button", { disabled: apisState.page >= last, onclick: () => { apisState.page++; load(); } }, "Next", icon("chevron-right")));
  };
  let timer;
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => { apisState.q = q.value.trim(); apisState.page = 0; load(); }, 250); });
  sort.addEventListener("change", () => { apisState.sort = sort.value; apisState.page = 0; load(); });
  await load();
  return h("div", { class: "page mid" },
    h("div", { class: "page-head" }, h("div", {}, h("h1", {}, "Shared APIs"), h("p", { class: "lead" }, "To add one, open a query in the SQL Editor and choose Share as API.")),
      h("div", { class: "row" }, sort, q)),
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
  const live = a.status === "published", listed = a.visible !== false, canPublish = can("api.publish");
  const deprecated = spec.stability === "deprecated", mode = deliveryMode(spec), nUsers = d.users.length;
  const people = `${nUsers} user${nUsers === 1 ? "" : "s"}`;

  // ---- Overview: có ổn không, gọi ở đâu
  const t = us?.totals || {};
  const tile = (label, value, note) => h("div", { class: "tile" }, h("span", {}, label), h("b", {}, value), note ? h("small", {}, note) : null);
  const overview = () => [
    us ? h("section", { class: "card pad" }, h("h2", {}, "Last 24 hours"), t.calls ? h("div", { class: "tiles four" },
      tile("Calls", fmtN(t.calls), t.calls ? `${Math.round(100 * t.ok / t.calls)}% succeeded` : null),
      tile("Refused", fmtN((t.throttled || 0) + (t.denied || 0)), `${fmtN(t.throttled)} over the rate, ${fmtN(t.denied)} no access`),
      tile("Server errors", fmtN(t.server_errors)),
      tile("Response time", fmtMs(t.p95), "95% of calls are faster")) : h("p", { class: "hint" }, "No calls.")) : null,
    live && d.doc ? [endpointBar(ME.public_api_url + a.path, h("span", { class: "grow" }), listed ? h("a", { href: `#/catalog/${name}` }, "See what users see") : null),
      apiReference(d.doc)] : null];

  // ---- Users: ai gọi được, gọi bao nhiêu
  const used = Object.fromEntries((us?.by_user || []).map(u => [u.username, u]));
  const usersTab = () => h("section", { class: "card" }, grid([
    { label: "User", render: r => can("grant.manage") ? h("a", { href: `#/admin/api-access/${r.username}` }, r.username) : r.username },
    ...(us ? [{ label: "Calls, 24 h", num: true, render: r => fmtN(used[r.username]?.calls || 0) }, { label: "Errors", num: true, render: r => fmtN(used[r.username]?.errors || 0) }] : []),
    { label: "Calls per minute allowed", num: true, render: r => fmtN(r.rate_per_min) },
    { label: "Last call", render: r => h("span", { class: "nowrap" }, ago(r.last_call)) },
  ], d.users, !live ? "None" : listed ? "Nobody can call this API yet. Users request access from the API Catalog." : "Nobody can call this API. Show it in the catalog (Settings) so users can request access."));

  // ---- Versions
  const versionsTab = () => h("section", { class: "card" },
    d.open ? h("div", { class: "callout info inset" }, `Draft v${d.open.version} by ${d.open.author} is not published yet.`) : null,
    grid([
      { label: "Version", render: r => h("span", { class: "row" }, h("b", {}, `v${r.version}`), r.state === "superseded" ? null : tag(V_STATE, r.state)) },
      { label: "Change", render: r => r.note || ({ rollback: "Rollback", lifecycle: "Settings changed", portal: "Published" }[r.source] || r.source) },
      { label: "By", render: r => h("span", {}, r.author, h("div", { class: "hint" }, fmtT(r.published_at || r.created_at))) },
      { label: "", render: r => h("span", { class: "row gap" },
        h("button", { class: "link", onclick: () => showVersion(name, r.version, a.published_version) }, r.version === a.published_version ? "View" : "Compare"),
        r.commit_url ? h("a", { href: r.commit_url, target: "_blank", rel: "noopener", title: `Commit ${r.git_commit}` }, "Commit") : null,
        live && canPublish && r.state === "superseded"
          ? h("button", { class: "link", onclick: () => ask(`Go back to v${r.version}`, [{ name: "note", label: "Reason", type: "textarea",
              help: "Publishes this version again as a new one. The SQL is checked before it goes live." }], `Go back to v${r.version}`,
              async (v) => { throwIfFailed(await api("POST", `/apis/${name}/rollback`, { version: r.version, note: v.note })); toast(`v${r.version} is live again`); reload(); }) }, "Go back to this")
          : null) }], d.versions, "No versions"),
    d.store?.history_url ? h("p", { class: "after-list" }, h("a", { href: d.store.history_url, target: "_blank", rel: "noopener" }, "History in Git")) : null);

  // ---- Settings: mỗi dòng một cài đặt, nút đổi nằm ngay cạnh
  const setting = (title, value, act) => h("div", { class: "set-row" }, h("div", {}, h("b", {}, title), h("div", {}, value)), act || null);
  const act = (label, fn, cls = "") => canPublish ? h("button", { class: cls, onclick: fn }, label) : null;
  const settingsTab = () => [
    live ? h("section", { class: "card pad" }, h("h2", {}, "Settings"),
      setting("API Catalog", listed ? "Listed. Every user can find this API and request access." : "Hidden. Nobody can request access. Approved users keep calling it.",
        act(listed ? "Hide" : "Show in catalog", async () => {
          try { await api("POST", `/apis/${name}/visibility`, { visible: !listed }); toast(listed ? "Hidden from the API Catalog" : "Listed in the API Catalog"); reload(); }
          catch (e) { toast(errText(e), "bad"); } })),
      !ME.export_enabled ? (mode === "sync" ? null : setting(deliveryTitle(), mode === "async" ? "This API only returned files, which are turned off. Calls fail until it can answer in the response."
        : "Not confirmed for this API. Check it before you publish the next version.", act("Check size", () => editDelivery(name, d.published, reload))))
      : setting(deliveryTitle(), [`${DELIVERY[mode][0]}. ${DELIVERY[mode][1]}`,
        spec.delivery ? null : h("div", { class: "hint" }, "Nobody has chosen this yet. The next version must choose."),
        d.published?.check_result?.delivery ? h("div", { class: "hint" }, measuredText(d.published.check_result.delivery)) : null], act("Change", () => editDelivery(name, d.published, reload))),
      setting("Timeout", `${spec.timeout_sec || 60} seconds`, act("Change", () => editRuntime(name, spec, reload))),
      spec.max_date_range_days ? setting("Longest date range", `${spec.max_date_range_days} days per call`) : null,
      setting("Health", [a.health === "ok" ? "Healthy" : a.health === "error" ? `Failing. ${a.health_detail || ""}` : d.users.length ? "Could not be checked" : "Not checked until someone is approved", a.health_at && d.users.length ? h("div", { class: "hint" }, `Checked ${ago(a.health_at).toLowerCase()}`) : null],
        h("button", { onclick: () => checkHealth(name, reload) }, "Check now"))) : null,
    h("section", { class: "card pad" }, h("h2", {}, "Details"),
      h("dl", { class: "kv" }, h("dt", {}, "API name"), h("dd", {}, h("code", {}, a.name)),
        h("dt", {}, "Created by"), h("dd", {}, `${a.created_by} · ${fmtT(a.created_at)}`),
        h("dt", {}, "Reads tables"), h("dd", {}, d.access.objects.length ? d.access.objects.map(o => h("code", { title: (o.kind || "").toLowerCase() }, o.obj)) : "—")),
      spec.sql ? h("details", { class: "fold" }, h("summary", {}, "SQL"), h("pre", { class: "sql" }, spec.sql)) : null),
    canPublish && (live || a.status === "retired") ? h("section", { class: "card pad" }, h("h2", {}, live ? "Stop offering this API" : "Delete"),
      live ? setting(deprecated ? "Being retired" : "Announce the end", deprecated ? `Callers are told to move away${spec.sunset ? ` before ${spec.sunset}` : ""}. The API still works.` : "The API keeps working. Callers are told to move away.",
        deprecated ? act("Undo", () => ask("Keep offering this API", [{ name: "note", label: "Note", type: "textarea" }], "Keep offering",
            async (v) => { throwIfFailed(await api("POST", `/apis/${name}/deprecate`, { undo: true, note: v.note })); toast("Callers are no longer told to move away"); reload(); }))
          : act("Announce", () => ask("Announce the end of this API", [{ name: "sunset", label: "Last day (optional)", type: "date" }, { name: "note", label: "Note", type: "textarea" }], "Announce",
            async (v) => { throwIfFailed(await api("POST", `/apis/${name}/deprecate`, { sunset: v.sunset || null, note: v.note })); toast("Callers are now told to move away"); reload(); }))) : null,
      live ? setting("Retire", nUsers ? `The API stops now. ${people} ${nUsers === 1 ? "loses" : "lose"} access.` : "The API stops now. No user has access.", act("Retire", () => ask(`Retire ${name}`, [
        { name: "confirm", label: `Type ${name} to confirm`, help: (nUsers ? `These users lose access at once: ${d.users.map(u => u.username).join(", ")}. ` : "") + "Waiting requests for it are rejected." },
        { name: "note", label: "Reason", type: "textarea" }], "Retire",
        async (v) => { throwIfFailed(await api("POST", `/apis/${name}/retire`, { confirm: v.confirm, note: v.note })); toast(`${name} retired`); reload(); }, "danger"), "danger-ghost"))
      // Xóa hẳn: chỉ API đã gỡ. Audit và số liệu gọi cũ vẫn giữ.
      : setting("Delete permanently", "Removes the API and all its versions. Not possible if a request for it was ever approved: it is then kept for the history.", act("Delete", () => ask(`Delete ${name} permanently`, [
        { name: "confirm", label: `Type ${name} to confirm`, help: "The audit log and past usage are kept." }, { name: "note", label: "Reason", type: "textarea" }], "Delete permanently",
        async (v) => { throwIfFailed(await api("POST", `/apis/${name}/delete`, { confirm: v.confirm, note: v.note })); toast(`${name} deleted`); location.hash = "#/apis"; }, "danger"), "danger-ghost"))) : null];

  const banner = (cls, ...c) => h("div", { class: `callout ${cls}` }, c);
  return h("div", { class: "page mid" },
    h("a", { class: "back-link", href: "#/apis" }, icon("chevron-left"), "Shared APIs"),
    h("div", { class: "page-head" },
      h("div", {}, h("div", { class: "row" }, h("h1", {}, a.summary || a.name), live ? h("span", { class: "pill good" }, `Live · v${a.published_version}`) : tag(API_STATUS, a.status), live && !listed ? h("span", { class: "pill" }, "Hidden") : null),
        h("p", { class: "hint mono" }, a.path)),
      queryLink(a) ? h("a", { class: "act", href: "#" + a.source_ref }, icon("file-code"), "Edit the query") : null),
    fresh ? banner("good", `Published v${fresh.version}. `, nUsers ? `${people} can call it now.` : listed ? "Users can now find it in the API Catalog and request access." : "It is hidden from the API Catalog, so nobody can request access yet.") : null,
    fresh?.visErr ? banner("bad", "Published, but the catalog setting was not saved: ", fresh.visErr) : null,
    live && a.health === "error" ? banner("bad", "This API is failing. ", a.health_detail || "") : null,
    deprecated ? banner("warn", `Being retired${spec.sunset ? `, last day ${spec.sunset}` : ""}. Callers are told to move away.`) : null,
    tabView(`api:${name}`, [...(live ? [["overview", "Overview", overview], ["users", `Users (${nUsers})`, usersTab]] : []),
      ["versions", "Versions", versionsTab], ["settings", "Settings", settingsTab], ...(live ? [["yaml", "YAML", () => configView(name, a, reload)]] : [])], live ? "overview" : "settings"));
}

// ------------------------------------------------------------------ tab YAML: sửa cấu hình bằng YAML

function configView(name, a, done) {
  const box = h("section", { class: "card pad" }, h("p", { class: "hint" }, "Loading…"));
  api("GET", `/apis/${name}/config`).then(cfg => {
    const canEdit = cfg.editable && can("api.edit");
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
        if (!r.ok) { msg.replaceChildren(h("div", { class: "callout bad" }, `Publish failed at ${r.stage}: ${r.error}`)); return; }
        justPublished = { name, version: r.version }; tabMem[`api:${name}`] = "overview"; toast(`Published ${name} v${r.version}`); done();
      } catch (e) {
        if (e.status === 409 && e.detail?.code === "BREAKING_CHANGE") {
          const ok = h("input", { type: "checkbox" });
          msg.replaceChildren(h("div", { class: "callout warn" }, "Breaking changes for users calling this API:", h("ul", {}, e.detail.changes.map(c => h("li", {}, c))),
            h("label", { class: "row" }, ok, "I have notified the users calling this API"),
            h("button", { class: "danger", onclick: () => { if (ok.checked) send(true); } }, "Publish anyway")));
        } else msg.replaceChildren(h("div", { class: "callout bad" }, errText(e)));
      } finally { pub.disabled = false; }
    };
    pub.onclick = () => send(false);
    box.replaceChildren(
      h("div", { class: "card-head" }, h("h2", {}, `Live version v${cfg.version}`), h("div", { class: "row" }, cancel, canEdit ? edit : null, pub)),
      h("p", { class: "hint" }, canEdit
        ? "Every setting in one file, for advanced changes. It is tested before it goes live. Changing the SQL here does not change the source query."
        : "Read only."),
      msg, ta, noteRow);
  }).catch(e => box.replaceChildren(h("div", { class: "callout bad" }, errText(e))));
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

// ------------------------------------------------------------------ công tắc đồng bộ / bất đồng bộ
// Server đo API và cho biết kiểu nào đúng quy tắc (control/delivery.py); admin chọn trong các kiểu đó. Lúc đăng server
// kiểm lại. Dùng ở bước cuối của Share as API và ở trang API.

const DELIVERY = { sync: ["In the response", "Every call returns the rows at once."],
  both: ["Caller chooses", "Rows in the response, or files to download."],
  async: ["As files", "Every call starts an export. The caller downloads the files when they are ready."] };
const DELIVERY_EXC = { narrow: "callers can ask for less than 25 MB per call with the parameters (dates, filters, page size)",
  off_peak: "an off-peak run time is agreed with the callers" };
const deliveryTitle = () => ME.export_enabled ? "How callers get the data" : "Response size";
const deliveryMode = (spec) => spec.delivery?.mode || "both";
const measuredText = (m) => `Measured ${fmtT(m.at)}: ${fmtN(m.rows)} rows × ${fmtN(m.row_bytes)} bytes = ${m.total_mb} MB · slowest SQL run ${fmtMs(m.sql_ms)}`
  + (Object.keys(m.params || {}).length ? ` · with ${Object.entries(m.params).map(([k, v]) => `${k}=${v}`).join(", ")}` : "");

// state: {mode, exceptions}, sửa tại chỗ. getSpec() trả spec sẽ đăng. ready(ok): đã có lựa chọn hợp lệ hay chưa.
function deliveryPicker(getSpec, test, state, ready = () => {}) {
  const box = h("div", {});
  let seq = 0;
  const draw = (r) => {
    if (!r.allowed.includes(state.mode)) state.mode = null;
    const files = ME.export_enabled;   // export tắt: chỉ còn trả thẳng, nên không có gì để chọn, chỉ kiểm dung lượng
    if (!state.mode && r.allowed.length === 1) state.mode = r.allowed[0];
    state.exceptions = state.exceptions.filter(e => r.ask.includes(e));
    ready(!!state.mode);
    box.replaceChildren(h("div", {},   // qua h(): replaceChildren in null thành chữ "null"
      r.measured.rows ? null : h("div", { class: "callout warn" }, "The test values return no rows, so the size is unknown. Go back and use values that return data."),
      !files ? null : h("div", { class: "opts", role: "radiogroup", "aria-label": "How callers get the data" }, Object.entries(DELIVERY).map(([k, [title, text]]) => {
        const on = r.allowed.includes(k);
        return h("label", { class: `opt${on ? "" : " off"}` },
          h("input", { type: "radio", name: "delivery-mode", checked: state.mode === k, disabled: !on, onchange: () => { state.mode = k; ready(true); } }),
          h("span", {}, h("b", {}, title), h("div", { class: "hint" }, on ? text : "Not available for this API")));
      })),
      h("p", { class: !r.allowed.length ? "callout bad" : files ? "hint" : "callout good" }, r.reason + "."),
      r.ask.length ? [h("h3", {}, files ? "Tick what applies. It can unlock more choices" : "Tick what applies"), r.ask.map(e => h("label", { class: "row" },
        h("input", { type: "checkbox", checked: state.exceptions.includes(e), onchange: (ev) => {
          state.exceptions = state.exceptions.filter(x => x !== e).concat(ev.target.checked ? [e] : []); load();
        } }), DELIVERY_EXC[e][0].toUpperCase() + DELIVERY_EXC[e].slice(1)))] : null,
      h("details", { class: "fold" }, h("summary", {}, "Measurement"), h("p", { class: "hint" }, measuredText(r.measured)))));
  };
  const load = async () => {
    const my = ++seq;
    ready(false);
    box.replaceChildren(h("p", { class: "hint" }, "Measuring the whole result…"));
    try {
      const r = await api("POST", "/delivery/check", { spec: { ...getSpec(), delivery: { mode: "both", exceptions: state.exceptions } }, test_params: test });
      if (my !== seq) return;
      if (r.ok) draw(r); else box.replaceChildren(h("div", { class: "callout bad" }, r.error));
    } catch (e) { if (my === seq) box.replaceChildren(h("div", { class: "callout bad" }, errText(e))); }
  };
  load();
  return box;
}

function editDelivery(name, pub, done) {
  const state = { mode: pub.spec.delivery?.mode || null, exceptions: [...(pub.spec.delivery?.exceptions || [])] };
  const err = h("div", {}), note = h("input", { placeholder: "What changed and why" });
  const ok = h("button", { class: "primary", disabled: true }, "Publish");
  const close = dialog(deliveryTitle(), h("div", { class: "dlg-b" }, err,
    deliveryPicker(() => pub.spec, pub.test_params || {}, state, (v) => { ok.disabled = !v; err.replaceChildren(); }),
    h("label", { class: "field mt" }, h("span", {}, "Reason"), note)),
    h("div", { class: "dlg-f" }, h("button", { onclick: () => close() }, "Cancel"), ok), { wide: true, sticky: true });
  const send = async (ack) => {
    ok.disabled = true;
    try {
      const r = throwIfFailed(await api("POST", `/apis/${name}/delivery`, { ...state, note: note.value, ack_breaking: ack }));
      close(); toast(r.changed ? `Published v${r.version}` : "No changes"); done();
    } catch (e) {
      if (e.status === 409 && e.detail?.code === "BREAKING_CHANGE") {
        const seen = h("input", { type: "checkbox" });
        err.replaceChildren(h("div", { class: "callout warn" }, "Breaking changes for users calling this API:", h("ul", {}, e.detail.changes.map(c => h("li", {}, c))),
          h("label", { class: "row" }, seen, "I have notified the users calling this API"),
          h("button", { class: "danger", onclick: () => { if (seen.checked) send(true); } }, "Publish anyway")));
      } else err.replaceChildren(h("div", { class: "callout bad" }, errText(e)));
      ok.disabled = false;
    }
  };
  ok.onclick = () => send(false);
}

function editRuntime(name, spec, done) {
  ask("Change the timeout", [
    { name: "timeout", label: "Seconds", type: "number", min: 2, max: 300, value: spec.timeout_sec ?? 60, help: "2 to 300. A call that takes longer fails." },
    { name: "note", label: "Reason", type: "textarea" },
  ], "Publish", async (v) => {
    const r = throwIfFailed(await api("POST", `/apis/${name}/runtime`, { timeout_sec: Number(v.timeout), note: v.note }));
    toast(r.changed ? `Published v${r.version} with the new timeout` : "No changes"); done();
  });
}
