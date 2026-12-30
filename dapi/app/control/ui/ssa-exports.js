// SSA · My Exports (24/12/2026): kết quả lớn của API đã được duyệt, xuất ra file (disposition=export).
//   Người dùng chọn API + tham số -> DAPI ghi job; worker chạy SQL bằng chính danh tính người đó (EXECUTE AS, Ranger
//   lọc dòng / che cột như khi gọi API) vào bảng tạm, tài khoản xuất ghi bảng đó ra Parquet/CSV. File tải qua DAPI
//   bằng phiên đăng nhập này, giữ 24 giờ. Chương trình gọi API làm đúng việc này bằng ?disposition=export.
"use strict";

const EXPORT_STATUS = { PENDING: ["Queued", "warn"], RUNNING: ["Running", "warn"], SUCCEEDED: ["Ready", "good"], FAILED: ["Failed", "bad"], CANCELLED: ["Cancelled", ""] };
const exportPill = (st) => { const [t, k] = EXPORT_STATUS[st] || [st, ""]; return h("span", { class: `pill ${k}` }, t); };
const fmtBytes = (n) => n === null || n === undefined ? "—" : n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB`
  : n < 1073741824 ? `${(n / 1048576).toFixed(1)} MB` : `${(n / 1073741824).toFixed(2)} GB`;
const paramsText = (p) => Object.entries(p || {}).filter(([, v]) => v !== null && v !== "").map(([k, v]) => `${k}=${v}`).join(" · ") || "No parameters";
const isActive = (j) => j.status === "PENDING" || j.status === "RUNNING";
let exportTimer = null;

// Hủy: job còn chờ thì hủy ngay; đang chạy thì worker dừng câu SQL (thường 1-2 giây), danh sách tự làm mới.
async function cancelExport(j, refresh) {
  if (!confirm(`Cancel the export of ${j.api}${ME.username !== j.user ? ` by ${j.user}` : ""}?`)) return;
  try {
    const r = await api("POST", `/me/exports/${j.job_id}/cancel`);
    toast(r.cancel_pending ? "Stopping the export…" : "Export cancelled");
  } catch (e) { toast(errText(e), "bad"); }
  await refresh();
}

function exportCols(refresh, all) {
  return [
    { label: "Export", render: j => h("div", {}, apiLink(j.api), h("div", { class: "hint" }, paramsText(j.params)),
        h("div", { class: "hint", title: fmtT(j.created_at) }, [all ? j.user : null, ago(j.created_at), j.source === "api" ? "from your program" : null].filter(Boolean).join(" · "))) },
    { label: "Status", render: j => h("div", {}, h("span", { class: "row" }, exportPill(j.status), isActive(j) ? h("span", { class: "spin", "aria-hidden": "true" }) : null),
        j.error ? h("div", { class: "hint danger-text" }, j.error.message + (j.error.hint ? `. ${j.error.hint}` : "")) : null) },
    { label: "Rows", num: true, render: j => fmtN(j.rows) },
    { label: "", render: j => j.files.length
        ? h("span", { class: "row wrap" }, j.files.map(f => h("a", { class: "act", href: f.url, download: "" }, icon("download"), `${j.files.length > 1 ? `Part ${f.index + 1}` : j.format === "csv" ? "CSV" : "Parquet"}, ${fmtBytes(f.bytes)}`)))
        : isActive(j) ? h("button", { onclick: () => cancelExport(j, refresh) }, "Cancel") : null },
  ];
}

async function myExportsPage() {
  clearTimeout(exportTimer);
  const d = await api("GET", "/me/exports");
  if (!d.enabled) return h("div", { class: "page" }, h("div", { class: "callout info" }, "Export is not enabled on this server."));
  const list = h("div", {});
  // Admin (grant.manage): xem và hủy export của mọi người
  const admin = can("grant.manage");
  let all = false;
  const draw = (items) => {
    list.replaceChildren(grid(exportCols(refresh, all), items, all ? "No exports in the last 24 h." : "No exports yet. Choose New export to start."));
    clearTimeout(exportTimer);
    if (items.some(isActive)) exportTimer = setTimeout(refresh, 2000);
  };
  const refresh = async () => {
    if (location.hash !== "#/my-exports") return;
    try { draw((await api("GET", all ? "/exports" : "/me/exports")).items); } catch (e) { toast(errText(e), "bad"); }
  };
  const scope = admin ? h("label", { class: "row" }, h("input", { type: "checkbox", onchange: (e) => { all = e.target.checked; refresh(); } }), "All users") : null;
  draw(d.items);
  return h("div", { class: "page mid" },
    h("div", { class: "page-head" },
      h("div", {}, h("h1", {}, "My Exports"), h("p", { class: "lead" }, `Get large results as files. Files are deleted after ${d.limits.ttl_hours} hours.`)),
      h("div", { class: "row" }, scope, h("button", { class: "primary", onclick: () => newExport(null, refresh) }, icon("download"), "New export"))),
    h("section", { class: "card" }, list));
}

// Hộp thoại tạo export: chọn API đã được duyệt, nhập tham số (theo danh mục), chọn định dạng.
async function newExport(apiName, done) {
  const gr = await api("GET", "/me/grants");
  if (!gr.items.length) { toast("You have no approved API yet. Request access in the API Catalog.", "bad"); return; }
  gr.items = gr.items.filter(g => g.delivery !== "sync");   // API chỉ đồng bộ không cho xuất file
  if (!gr.items.length) { toast("None of the APIs approved for you offers file export.", "bad"); return; }
  const pick = h("select", { "aria-label": "API" }, gr.items.map(g => h("option", { value: g.api_name, selected: g.api_name === apiName }, g.summary || g.api_name)));
  const fmt = h("select", { "aria-label": "Format" }, h("option", { value: "parquet" }, "Parquet, for data tools"), h("option", { value: "csv" }, "CSV, for Excel"));
  const paramBox = h("div", { class: "grid" });
  const err = h("div", {});
  let inputs = {};
  const load = async () => {
    paramBox.replaceChildren(h("p", { class: "hint" }, "Loading…"));
    try {
      const a = await api("GET", `/catalog/${pick.value}`);
      const ps = a.params;
      inputs = {};
      paramBox.replaceChildren(...(ps.length ? ps.map(p => h("label", { class: "field" },
        h("span", {}, p.name, p.required ? h("span", { class: "req" }, " *") : null),
        inputs[p.name] = paramInput(p),
        p.description ? h("span", { class: "hint" }, p.description) : null)) : [h("p", { class: "hint" }, "This API takes no parameters.")]));
    } catch (e) { paramBox.replaceChildren(h("div", { class: "callout bad" }, errText(e))); }
  };
  pick.onchange = load;
  const ok = h("button", { class: "primary" }, icon("download"), "Start export");
  const close = dialog("New export", h("div", { class: "dlg-b" }, err,
    h("label", { class: "field" }, h("span", {}, "API"), pick), paramBox,
    h("label", { class: "field mt" }, h("span", {}, "Format"), fmt),
    h("p", { class: "hint" }, "The files contain only the data you are allowed to see.")),
    h("div", { class: "dlg-f" }, h("button", { onclick: () => close() }, "Cancel"), ok), { wide: true });
  ok.onclick = async () => {
    ok.disabled = true;
    try {
      const params = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]).filter(([, v]) => v !== ""));
      const j = await api("POST", "/me/exports", { api: pick.value, params, format: fmt.value });
      close(); toast(`Export of ${j.api} started`);
      if (location.hash !== "#/my-exports") location.hash = "#/my-exports"; else done?.();
    } catch (e) { err.replaceChildren(h("div", { class: "callout bad" }, errText(e))); }
    finally { ok.disabled = false; }
  };
  await load();
}

function paramInput(p) {
  // Chỉ điền sẵn ví dụ cho tham số bắt buộc; "string" là giá trị giữ chỗ của danh mục, điền vào thì export ra rỗng
  const v = p.default ?? (p.required && p.example !== "string" ? p.example : "") ?? "";
  if (p.dapi_type === "bool") return h("select", {}, h("option", { value: "" }, "—"), ["true", "false"].map(x => h("option", { value: x, selected: String(v) === x }, x)));
  const type = { date: "date", datetime: "datetime-local", int: "number", float: "number", decimal: "number" }[p.dapi_type] || "text";
  return h("input", { type, value: v ?? "", min: p.minimum ?? undefined, max: p.maximum ?? undefined, step: p.dapi_type === "int" ? 1 : p.dapi_type === "str" ? undefined : "any",
    maxlength: p.max_length ?? undefined, placeholder: p.required ? "required" : "optional" });
}
