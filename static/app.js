/* Agentic Leave Management POC - single-page UI (no framework, no build step). */
"use strict";

const S = { actor: localStorage.getItem("leave.actor") || "EMP001", me: null, meta: null, page: null, calMonth: null };
const $ = (sel, el = document) => el.querySelector(sel);
const $$ = (sel, el = document) => Array.from(el.querySelectorAll(sel));
const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const n = (v) => { const x = Number(v || 0); return Number.isInteger(x) ? String(x) : x.toFixed(1); };
const pill = (s) => `<span class="pill s-${esc(s)}">${esc(s)}</span>`;
const fmtDate = (d) => { if (!d) return "—"; const x = new Date(d.slice(0, 10) + "T00:00:00"); return x.toLocaleDateString(undefined, { day: "2-digit", month: "short", year: "numeric" }); };
const fmtTs = (d) => d ? d.replace("T", " ").slice(0, 16) : "—";
const range = (a, b) => a === b ? fmtDate(a) : `${fmtDate(a)} → ${fmtDate(b)}`;

async function api(method, path, body) {
  const res = await fetch(path, {
    method, headers: { "Content-Type": "application/json", "X-Actor-Id": S.actor },
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch (e) { data = { error: "Unexpected response from server" }; }
  if (!res.ok) { const err = new Error(data.error || res.statusText); err.status = res.status; err.details = data.details; throw err; }
  return data;
}

function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = "toast " + kind; t.textContent = msg;
  $("#toasts").appendChild(t);
  setTimeout(() => t.remove(), kind === "err" ? 6500 : 4000);
}

/* ------------------------------------------------------------------ navigation */
const NAV = {
  employee: [["My Leave", [["myleave", "Apply & balances"], ["calendar", "Team calendar"]]]],
  manager: [["My Leave", [["myleave", "Apply & balances"]]],
            ["Manager", [["approvals", "Approval queue", "queue"], ["team", "My team"], ["calendar", "Team calendar"], ["reports", "Team reports"]]]],
  hrbp: [["HR Business Partner", [["approvals", "HRBP approvals", "queue"], ["requests", "All requests"], ["calendar", "Org calendar"], ["reports", "Reports"], ["ledger", "Audit ledger"]]]],
  admin: [["HR Admin", [["employees", "Employees & balances"], ["policies", "Policies & blackouts"], ["requests", "All requests"], ["calendar", "Org calendar"], ["reports", "Reports"], ["ledger", "Audit ledger"]]]],
};
const COMMON = [["Platform", [["agents", "Agent monitor"], ["files", "Flat file & exports"], ["flow", "Process & architecture"]]]];
const EMP_COMMON = [["Platform", [["agents", "My agent runs"], ["flow", "Process & architecture"]]]];
const commonFor = (role) => (role === "employee" ? EMP_COMMON : COMMON);
const exp = (file) => `/api/export/${file}?as=${encodeURIComponent(S.actor)}`;

function renderNav() {
  const me = S.me;
  const groups = (NAV[me.role] || []).concat(commonFor(me.role));
  const mgr = me.manager ? `${me.manager.first_name} ${me.manager.last_name}` : (me.role === "manager" ? "Routes to HRBP" : "—");
  $("#nav").innerHTML = `
    <div class="who"><div class="name">${esc(me.first_name)} ${esc(me.last_name)}</div>
      <div class="meta">${esc(me.employee_id)} · ${esc(me.title || me.role)}</div>
      <div class="meta">${esc(me.department)}${me.role === "employee" ? " · Manager: " + esc(mgr) : ""}</div>
      ${me.status !== "Active" ? '<div class="mt-s">' + pill(me.status) + "</div>" : ""}</div>` +
    groups.map(([g, items]) => `<div class="nav-group">${esc(g)}</div>` + items.map(([k, label, cnt]) =>
      `<a class="nav-item ${S.page === k ? "active" : ""}" data-nav="${k}"><span>${esc(label)}</span>${cnt && me[cnt] ? `<span class="nav-count">${me[cnt]}</span>` : ""}</a>`).join("")).join("");
}

function defaultPage(role) { return { employee: "myleave", manager: "approvals", hrbp: "approvals", admin: "employees" }[role] || "agents"; }

async function loadMe() {
  S.me = await api("GET", "/api/me");
  const b = $("#bell-count");
  b.textContent = S.me.unread; b.classList.toggle("hidden", !S.me.unread);
}

async function go(page, opts = {}) {
  const allowed = (NAV[S.me.role] || []).concat(commonFor(S.me.role)).flatMap(([, items]) => items.map((i) => i[0]));
  if (!allowed.includes(page)) page = defaultPage(S.me.role);
  S.page = page;
  if (!opts.keep) location.hash = page;
  renderNav();
  const main = $("#main");
  try {
    await PAGES[page](main);
  } catch (e) {
    main.innerHTML = `<div class="callout bad">${esc(e.message)}</div>`;
  }
}

async function refresh() { await loadMe(); await go(S.page, { keep: true }); }

/* ------------------------------------------------------------------ pages */
const PAGES = {};

PAGES.myleave = async (main) => {
  const [reqs] = await Promise.all([api("GET", "/api/requests?scope=mine")]);
  const types = S.meta.leave_types.filter((t) => t.active);
  const bal = S.me.balances;
  const start = nextWorkday(addDays(S.meta.today, 4));
  main.innerHTML = `
    <div class="page-head"><div><h1>My leave</h1><p>Balances use the workbook's logic: remaining = initial entitlement − approved days. Pending requests are held back from what you can book.</p></div></div>
    <div class="grid g4">${bal.map(balanceCard).join("")}</div>
    <div class="grid g-apply mt">
      <div class="card">
        <div class="card-h"><h2>Apply for leave</h2><span class="tag blue">Leave Request Agent</span></div>
        <form class="card-b" id="apply-form" autocomplete="off">
          <label class="f"><span>Leave type</span><select name="leave_type">${types.map((t) => `<option value="${t.code}">${esc(t.name)}${t.requires_hrbp ? " (Manager + HRBP)" : ""}</option>`).join("")}</select></label>
          <div class="hint" id="type-hint"></div>
          <div class="frow">
            <label class="f"><span>Start date</span><input type="date" name="start_date" value="${start}" required></label>
            <label class="f"><span>End date</span><input type="date" name="end_date" value="${start}" required></label>
          </div>
          <label class="f"><span>Reason (optional)</span><textarea name="reason" maxlength="500" placeholder="e.g. Family function"></textarea></label>
          <div class="row spread"><span class="muted small" id="days-label"></span>
            <button class="btn btn-primary" type="submit" id="submit-btn">Submit request</button></div>
          <div id="submit-result" class="mt"></div>
        </form>
      </div>
      <div class="card">
        <div class="card-h"><h2>Live pre-check</h2><span class="tag blue">Rules Validation Agent</span></div>
        <div class="card-b" id="precheck"><div class="muted">Pick dates to see how the rules evaluate.</div></div>
      </div>
    </div>
    <div class="card mt">
      <div class="card-h"><h2>My requests</h2><span class="muted small">${reqs.length} total · click a row for its agent trace and audit history</span></div>
      <div class="card-b flush table-wrap">${requestTable(reqs, { employee: false })}</div>
    </div>`;
  const form = $("#apply-form");
  const typeHint = () => {
    const t = types.find((x) => x.code === form.leave_type.value);
    $("#type-hint").innerHTML = `<b>${esc(t.name)}</b> · ${t.backdate_days ? `can be back-dated ${t.backdate_days} day(s)` : `${t.notice_days} day(s) notice`} · max ${t.max_consecutive} consecutive day(s)` +
      `${t.min_service_months ? ` · needs ${t.min_service_months} months' service` : ""}${t.blackout_applies ? "" : " · exempt from blackouts"} · ` +
      (t.requires_hrbp ? `<span class="tag hr">Manager → HRBP</span>` : `<span class="tag">Manager only</span>`);
  };
  let timer = null;
  const pre = () => { clearTimeout(timer); timer = setTimeout(runPrecheck, 250); };
  async function runPrecheck() {
    if (form.end_date.value && form.start_date.value && form.end_date.value < form.start_date.value) form.end_date.value = form.start_date.value;
    try {
      const r = await api("POST", "/api/requests/precheck", formData(form));
      $("#days-label").textContent = `${n(r.days)} day(s) requested (${S.meta.settings.day_count_mode} days)`;
      $("#precheck").innerHTML =
        `<div class="callout ${r.passed ? "ok" : "bad"}">${r.passed ? "✓ All checks pass. Submitting will route this for approval." : "✕ This request would be rejected at validation. Fix the items marked below."}</div>
         <ul class="checks mt">${r.checks.map(checkLi).join("")}</ul>
         <div class="mt"><div class="small muted" style="margin-bottom:6px">Approval route</div>${routeHtml(r.route)}</div>`;
    } catch (e) { $("#precheck").innerHTML = `<div class="callout warn">${esc(e.message)}</div>`; }
  }
  form.addEventListener("input", () => { $("#submit-result").innerHTML = ""; pre(); });
  form.leave_type.addEventListener("change", () => { typeHint(); pre(); });
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = $("#submit-btn"); btn.disabled = true;
    try {
      const r = await api("POST", "/api/requests", formData(form));
      if (r.ok) {
        toast(r.message, "ok");
        await refresh();
        showRun(r.run_id, `${r.request_id} submitted`);
      } else {
        $("#submit-result").innerHTML = `<div class="callout bad"><b>Validation error — the process ended (Process Log step 6).</b>
          <ul class="checks mt">${r.checks.filter((c) => !c.passed).map(checkLi).join("")}</ul>
          <a data-run="${r.run_id}">View agent trace ${r.run_id}</a></div>`;
        await loadMe(); renderNav();
      }
    } catch (e) { toast(e.message, "err"); }
    btn.disabled = false;
  });
  typeHint(); runPrecheck();
};

PAGES.approvals = async (main) => {
  const isHr = S.me.role === "hrbp";
  const [queue, recent] = await Promise.all([
    api("GET", "/api/requests?scope=queue"),
    isHr ? api("GET", "/api/requests?scope=all") : api("GET", "/api/requests?scope=team"),
  ]);
  const decided = recent.filter((r) => r.status !== "Pending" && (isHr ? r.hrbp_id && r.hrbp_decision : r.manager_decision)).slice(0, 10);
  main.innerHTML = `
    <div class="page-head"><div><h1>${isHr ? "HRBP approvals" : "Approval queue"}</h1>
      <p>${isHr ? "Special leave (requires_hrbp) arrives here after the manager approves. So do requests from managers, who have no manager above them." :
      "Standard leave from your direct reports. Approval re-runs the active, balance and overlap checks before anything is saved."}</p></div></div>
    <div class="card"><div class="card-h"><h2>Waiting for you</h2><span class="muted small">${queue.length} pending</span></div>
      <div class="card-b flush table-wrap">${queue.length ? queueTable(queue) : '<div class="empty">Nothing waiting. New requests appear here as soon as the Leave Request Agent routes them.</div>'}</div></div>
    <div class="card mt"><div class="card-h"><h2>Recently decided</h2></div>
      <div class="card-b flush table-wrap">${requestTable(decided, { employee: true })}</div></div>`;
  $$("[data-quick]").forEach((b) => b.addEventListener("click", async (ev) => {
    ev.stopPropagation();
    const [rid, d] = b.dataset.quick.split("|");
    if (d === "reject") return openRequest(rid, { focusReject: true });
    try { const r = await api("POST", `/api/requests/${rid}/decision`, { decision: d, comment: "Approved from queue" }); toast(r.message, "ok"); await refresh(); }
    catch (e) { toast(e.message, "err"); openRequest(rid); }
  }));
};

PAGES.team = async (main) => {
  const [emps, reqs] = await Promise.all([api("GET", "/api/employees"), api("GET", "/api/requests?scope=team")]);
  main.innerHTML = `
    <div class="page-head"><div><h1>My team</h1><p>${emps.length} direct reports. Balances come from the Balance Agent (read-only).</p></div></div>
    <div class="card"><div class="card-b flush table-wrap"><table><thead><tr><th>Employee</th><th>Department</th><th>Status</th>
      <th class="num">Vacation avail.</th><th class="num">Casual avail.</th><th class="num">Sick avail.</th><th class="num">Pending days</th><th></th></tr></thead><tbody>
      ${emps.map((e) => { const b = e.balances; const p = Object.values(b).reduce((a, x) => a + x.pending, 0);
        return `<tr><td><b>${esc(e.first_name)} ${esc(e.last_name)}</b><div class="small muted">${e.employee_id}</div></td><td>${esc(e.department)}</td><td>${pill(e.status)}</td>
        <td class="num">${n(b.VAC.available)} / ${n(b.VAC.entitlement)}</td><td class="num">${n(b.CAS.available)} / ${n(b.CAS.entitlement)}</td><td class="num">${n(b.SCK.available)}</td><td class="num">${n(p)}</td>
        <td><a data-statement="${e.employee_id}">Statement</a></td></tr>`; }).join("")}
    </tbody></table></div></div>
    <div class="card mt"><div class="card-h"><h2>Team requests</h2></div><div class="card-b flush table-wrap">${requestTable(reqs, { employee: true })}</div></div>`;
};

PAGES.requests = async (main) => {
  const f = S.reqFilter || (S.reqFilter = { status: "", stage: "", department: "" });
  const qs = new URLSearchParams(Object.entries(f).filter(([, v]) => v)).toString();
  const reqs = await api("GET", "/api/requests?scope=all&" + qs);
  main.innerHTML = `
    <div class="page-head"><div><h1>All requests</h1><p>Organisation-wide view from the leave_request table (Status Agent).</p></div>
      <a class="btn" href="${exp("leave-log.csv")}">Export Leave Log CSV</a></div>
    <div class="card"><div class="card-h"><div class="filters">
      <select data-f="status"><option value="">All statuses</option>${["Pending", "Approved", "Rejected", "Cancelled"].map((s) => `<option ${f.status === s ? "selected" : ""}>${s}</option>`).join("")}</select>
      <select data-f="stage"><option value="">All stages</option>${["Manager", "HRBP", "Closed"].map((s) => `<option ${f.stage === s ? "selected" : ""}>${s}</option>`).join("")}</select>
      <select data-f="department"><option value="">All departments</option>${S.meta.departments.map((s) => `<option ${f.department === s ? "selected" : ""}>${esc(s)}</option>`).join("")}</select>
    </div><span class="muted small">${reqs.length} request(s)</span></div>
    <div class="card-b flush table-wrap">${requestTable(reqs, { employee: true, stage: true })}</div></div>`;
  $$("[data-f]").forEach((s) => s.addEventListener("change", () => { f[s.dataset.f] = s.value; go("requests", { keep: true }); }));
};

PAGES.calendar = async (main) => {
  const isOrg = ["hrbp", "admin"].includes(S.me.role);
  S.calMonth = S.calMonth || S.meta.today.slice(0, 7);
  const dept = S.calDept || "";
  const c = await api("GET", `/api/calendar?month=${S.calMonth}${isOrg && dept ? "&department=" + encodeURIComponent(dept) : ""}`);
  const days = []; for (let d = c.first; d <= c.last; d = addDays(d, 1)) days.push(d);
  const blk = (d) => c.blackouts.filter((b) => b.start_date <= d && b.end_date >= d);
  const label = new Date(c.first + "T00:00:00").toLocaleDateString(undefined, { month: "long", year: "numeric" });
  const byEmp = {}; c.requests.forEach((r) => (byEmp[r.employee_id] = byEmp[r.employee_id] || []).push(r));
  const people = isOrg && !dept ? c.people.filter((p) => byEmp[p.employee_id]) : c.people;
  main.innerHTML = `
    <div class="page-head"><div><h1>${isOrg ? "Organisation" : "Team"} calendar</h1><p>Team Calendar Agent. Shows approved and pending leave plus blackout windows, so overlaps are visible before anyone decides.</p></div>
      <div class="row">${isOrg ? `<select id="cal-dept" style="width:auto"><option value="">All departments (people with leave)</option>${S.meta.departments.map((d) => `<option ${d === dept ? "selected" : ""}>${esc(d)}</option>`).join("")}</select>` : ""}
      <button class="btn" data-cal="-1">‹</button><b style="min-width:130px;text-align:center">${esc(label)}</b><button class="btn" data-cal="1">›</button><button class="btn btn-ghost" data-cal="0">Today</button></div></div>
    <div class="card"><div class="card-h"><div class="legend-row">
      <span><i class="sw" style="background:#0f62fe"></i>Approved</span>
      <span><i class="sw" style="background:repeating-linear-gradient(135deg,#78a9ff 0 3px,#d0e2ff 3px 6px)"></i>Pending</span>
      <span><i class="sw" style="background:#fff;box-shadow:inset 0 -3px 0 #da1e28;border:1px solid #e0e0e0"></i>Blackout day</span>
      <span><i class="sw" style="background:#f7f7f8;border:1px solid #e0e0e0"></i>Weekend</span></div>
      <span class="muted small">${c.requests.length} request(s) this month</span></div>
    <div class="card-b flush cal-wrap"><table class="cal"><thead><tr><th class="name">Employee</th>
      ${days.map((d) => { const dt = new Date(d + "T00:00:00"); const we = [0, 6].includes(dt.getDay()); const b = blk(d);
        return `<th class="${we ? "we" : ""} ${d === c.today ? "today" : ""} ${b.length ? "bo" : ""}" title="${esc(d + (b.length ? " · Blackout: " + b.map((x) => x.name + " (" + x.department + ")").join(", ") : ""))}">${"SMTWTFS"[dt.getDay()]}<br>${dt.getDate()}</th>`; }).join("")}
    </tr></thead><tbody>
      ${people.length ? people.map((p) => `<tr><td class="name"><div>${esc(p.name)}</div><div class="d">${p.employee_id} · ${esc(p.department)}</div></td>${days.map((d) => {
        const dt = new Date(d + "T00:00:00"); const we = [0, 6].includes(dt.getDay());
        const r = (byEmp[p.employee_id] || []).find((x) => x.start_date <= d && x.end_date >= d);
        return `<td class="c ${we ? "we" : ""}">${r ? `<span class="seg ${r.status} ${r.start_date === d || d === c.first ? "s" : ""} ${r.end_date === d || d === c.last ? "e" : ""}" data-req="${r.request_id}" title="${esc(`${r.request_id} · ${r.leave_type_name} · ${r.status} · ${r.start_date} → ${r.end_date}`)}"></span>` : ""}</td>`; }).join("")}</tr>`).join("")
      : `<tr><td class="name empty" colspan="${days.length + 1}">No leave booked in this period.</td></tr>`}
    </tbody></table></div></div>
    ${c.blackouts.length ? `<div class="card mt"><div class="card-h"><h3>Blackout windows this month</h3></div><div class="card-b">${c.blackouts.map((b) => `<div class="row mt-s"><span class="tag">${esc(b.department)}</span><b>${esc(b.name)}</b><span class="muted">${range(b.start_date, b.end_date)}</span></div>`).join("")}</div></div>` : ""}`;
  $$("[data-cal]").forEach((b) => b.addEventListener("click", () => {
    const k = +b.dataset.cal;
    if (!k) S.calMonth = S.meta.today.slice(0, 7);
    else { const [y, m] = S.calMonth.split("-").map(Number); const d = new Date(y, m - 1 + k, 1); S.calMonth = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`; }
    go("calendar", { keep: true });
  }));
  const dsel = $("#cal-dept"); if (dsel) dsel.addEventListener("change", () => { S.calDept = dsel.value; go("calendar", { keep: true }); });
};

PAGES.reports = async (main) => {
  const r = await api("GET", "/api/reports/summary");
  const st = Object.fromEntries(r.by_status.map((x) => [x.status, x]));
  const total = r.by_status.reduce((a, x) => a + x.n, 0);
  const maxDept = Math.max(1, ...r.by_department.map((d) => d.approved_days || 0));
  const maxFail = Math.max(1, ...r.validation_failures.map((d) => d.n));
  const types = {}; r.by_type.forEach((x) => { (types[x.leave_type] = types[x.leave_type] || {})[x.status] = x; });
  main.innerHTML = `
    <div class="page-head"><div><h1>${S.me.role === "manager" ? "Team reports" : "Reports"}</h1><p>Reporting Agent. Plain SQL over the SQLite schema, with no ERP joins.</p></div>
      <div class="row"><a class="btn" href="${exp("employee-database.csv")}">Employee_Database CSV</a><a class="btn" href="${exp("leave-log.csv")}">Leave Log CSV</a></div></div>
    <div class="grid g4">
      ${kpi("Requests", total, `${st.Pending ? st.Pending.n : 0} pending`)}
      ${kpi("Approved days", n(st.Approved ? st.Approved.days : 0), `${st.Approved ? st.Approved.n : 0} approved request(s)`)}
      ${kpi("Rejected / cancelled", (st.Rejected ? st.Rejected.n : 0) + (st.Cancelled ? st.Cancelled.n : 0), `${st.Rejected ? st.Rejected.n : 0} rejected · ${st.Cancelled ? st.Cancelled.n : 0} cancelled`)}
      ${kpi("Blocked at validation", r.runs.failed || 0, `of ${r.runs.submits || 0} submission attempt(s) (all users)`)}
    </div>
    <div class="grid g2 mt">
      <div class="card"><div class="card-h"><h3>Approved leave days by department</h3></div><div class="card-b"><div class="bars">
        ${r.by_department.length ? r.by_department.map((d) => `<div class="bar-row" title="${esc(d.department)}: ${n(d.approved_days)} approved day(s), ${d.n} request(s), ${d.pending} pending"><span>${esc(d.department)}</span><div class="bar-track"><div class="bar-fill" style="width:${(100 * (d.approved_days || 0)) / maxDept}%"></div></div><span class="v">${n(d.approved_days)} d</span></div>`).join("") : '<div class="empty">No data yet</div>'}
      </div></div></div>
      <div class="card"><div class="card-h"><h3>Why submissions fail validation</h3><span class="muted small">count of failed rule checks</span></div><div class="card-b"><div class="bars">
        ${r.validation_failures.length ? r.validation_failures.map((d) => `<div class="bar-row" title="${esc(d.rule)}: ${d.n}"><span>${esc(d.rule.replace("↻ ", ""))}</span><div class="bar-track"><div class="bar-fill" style="width:${(100 * d.n) / maxFail}%"></div></div><span class="v">${d.n}</span></div>`).join("") : '<div class="empty">No validation failures recorded yet</div>'}
      </div></div></div>
    </div>
    <div class="grid g2 mt">
      <div class="card"><div class="card-h"><h3>Requests by leave type</h3></div><div class="card-b flush"><table><thead><tr><th>Leave type</th><th class="num">Pending</th><th class="num">Approved</th><th class="num">Rejected</th><th class="num">Cancelled</th></tr></thead><tbody>
        ${Object.keys(types).length ? Object.entries(types).map(([t, x]) => `<tr><td>${esc(t)}</td>${["Pending", "Approved", "Rejected", "Cancelled"].map((s) => `<td class="num">${x[s] ? `${x[s].n} <span class="muted small">(${n(x[s].days)} d)</span>` : "–"}</td>`).join("")}</tr>`).join("") : '<tr><td colspan="5" class="empty">No requests</td></tr>'}
      </tbody></table></div></div>
      <div class="card"><div class="card-h"><h3>Lowest available balances</h3><span class="muted small">after pending holds</span></div><div class="card-b flush"><table><thead><tr><th>Employee</th><th>Type</th><th class="num">Available</th></tr></thead><tbody>
        ${r.low_balances.map((x) => `<tr><td>${esc(x.name)} <span class="muted small">${x.employee_id}</span></td><td>${esc(x.leave_type_name)}</td><td class="num">${n(x.available)}</td></tr>`).join("")}
      </tbody></table></div></div>
    </div>
    <div class="callout info mt">Average decision turnaround for requests submitted in this app: <b>${r.turnaround && r.turnaround.n ? n(r.turnaround.hours) + " hour(s)" : "no decisions yet"}</b>${r.turnaround && r.turnaround.n ? ` across ${r.turnaround.n} decision(s)` : ""}.</div>`;
};

PAGES.ledger = async (main) => {
  const L = await api("GET", "/api/ledger");
  main.innerHTML = `
    <div class="page-head"><div><h1>Audit ledger</h1><p>Every state change is appended to <code>audit_ledger</code>. SQLite triggers block UPDATE and DELETE, so entries are immutable.</p></div>
      <a class="btn" href="${exp("audit-ledger.csv")}">Export ledger CSV</a></div>
    <div class="card"><div class="card-b flush table-wrap"><table><thead><tr><th>#</th><th>Time</th><th>Event</th><th>Request</th><th>Employee</th><th>Actor</th><th>Transition</th><th>Details</th></tr></thead><tbody>
    ${L.map((l) => `<tr><td class="num">${l.entry_id}</td><td class="mono">${fmtTs(l.ts)}</td><td><span class="tag">${esc(l.event)}</span></td>
      <td>${l.request_id ? `<a data-req="${l.request_id}">${l.request_id}</a>` : "—"}</td><td>${esc(l.employee_id || "—")}</td>
      <td>${esc(l.actor_name || l.actor_id || "")}<div class="small muted">${esc(l.actor_role || "")}</div></td>
      <td>${l.from_status || l.to_status ? `${esc(l.from_status || "∅")} → ${esc(l.to_status || "")}` : "—"}</td>
      <td class="mono small" style="max-width:340px;word-break:break-word">${esc(l.details)}</td></tr>`).join("")}
    </tbody></table></div></div>`;
};

PAGES.employees = async (main) => {
  const emps = await api("GET", "/api/employees");
  main.innerHTML = `
    <div class="page-head"><div><h1>Employees & balances</h1><p>Master data seeded from the workbook's Employee_Database sheet. Used and remaining days are calculated with the same logic as its SUMIFS formulas.</p></div>
      <a class="btn" href="${exp("employee-database.csv")}">Export Employee_Database CSV</a></div>
    <div class="card"><div class="card-b flush table-wrap"><table><thead><tr><th>ID</th><th>Name</th><th>Department</th><th>Manager</th><th>Joined</th><th>Status</th>
      <th class="num">Vacation<br><span class="muted small">init · used · rem</span></th><th class="num">Casual<br><span class="muted small">init · used · rem</span></th><th class="num">Sick rem.</th><th class="num">Sabbatical rem.</th><th></th></tr></thead><tbody>
    ${emps.map((e) => { const b = e.balances; const cell = (x) => `${n(x.entitlement)} · ${n(x.used)} · <b>${n(x.remaining)}</b>${x.pending ? ` <span class="tag" title="pending">${n(x.pending)}p</span>` : ""}`;
      return `<tr><td class="mono">${e.employee_id}</td><td><b>${esc(e.first_name)} ${esc(e.last_name)}</b>${e.role === "manager" ? ' <span class="tag blue">Manager</span>' : ""}</td><td>${esc(e.department)}</td>
      <td>${esc(e.manager_name || "→ HRBP")}</td><td>${fmtDate(e.join_date)}</td>
      <td><label class="switch"><input type="checkbox" data-status="${e.employee_id}" ${e.status === "Active" ? "checked" : ""}> ${pill(e.status)}</label></td>
      <td class="num">${cell(b.VAC)}</td><td class="num">${cell(b.CAS)}</td><td class="num">${n(b.SCK.remaining)}</td><td class="num">${n(b.SAB.remaining)}</td>
      <td class="row" style="flex-wrap:nowrap"><button class="btn btn-sm" data-accrue="${e.employee_id}">Adjust</button><a data-statement="${e.employee_id}">Statement</a></td></tr>`; }).join("")}
    </tbody></table></div></div>`;
  $$("[data-status]").forEach((c) => c.addEventListener("change", async () => {
    try { await api("POST", `/api/admin/employees/${c.dataset.status}/status`, { status: c.checked ? "Active" : "Inactive" }); toast(`${c.dataset.status} set to ${c.checked ? "Active" : "Inactive"}`, "ok"); await refresh(); }
    catch (e) { toast(e.message, "err"); c.checked = !c.checked; }
  }));
  $$("[data-accrue]").forEach((b) => b.addEventListener("click", () => accrualModal(emps.find((e) => e.employee_id === b.dataset.accrue))));
};

PAGES.policies = async (main) => {
  const bl = await api("GET", "/api/blackouts");
  const types = S.meta.leave_types;
  const set = S.meta.settings;
  const F = [["annual_entitlement", "Default<br>entitlement"], ["carry_forward_cap", "Carry-fwd<br>cap"], ["notice_days", "Notice<br>days"], ["max_consecutive", "Max<br>consecutive"], ["min_service_months", "Min service<br>(months)"], ["backdate_days", "Back-date<br>days"]];
  main.innerHTML = `
    <div class="page-head"><div><h1>Policies & blackouts</h1><p>Business Rules Engine configuration. Changes apply to the next validation run and are written to the audit ledger.</p></div></div>
    <div class="card"><div class="card-h"><h2>Leave types (leave_type)</h2><span class="muted small">Vacation and Casual entitlements are per employee (from the workbook). The default applies to new balances.</span></div>
      <div class="card-b flush table-wrap policy"><table><thead><tr><th>Code</th><th>Name</th>${F.map(([, l]) => `<th>${l}</th>`).join("")}<th>Requires<br>HRBP</th><th>Blackouts<br>apply</th><th>Active</th><th></th></tr></thead><tbody>
      ${types.map((t) => `<tr data-type="${t.code}"><td class="mono">${t.code}</td><td><b>${esc(t.name)}</b><div class="small muted">${esc(t.category)}</div></td>
        ${F.map(([k]) => `<td><input type="number" min="0" step="${k.includes("entitle") || k.includes("cap") ? "0.5" : "1"}" name="${k}" value="${t[k]}"></td>`).join("")}
        ${["requires_hrbp", "blackout_applies", "active"].map((k) => `<td><input type="checkbox" name="${k}" ${t[k] ? "checked" : ""}></td>`).join("")}
        <td><button class="btn btn-sm btn-primary" data-save-type="${t.code}">Save</button></td></tr>`).join("")}
      </tbody></table></div></div>
    <div class="grid g2 mt">
      <div class="card"><div class="card-h"><h2>Blackout windows</h2></div>
        <div class="card-b flush"><table><thead><tr><th>Name</th><th>Dates</th><th>Applies to</th><th></th></tr></thead><tbody>
          ${bl.length ? bl.map((b) => `<tr><td>${esc(b.name)}</td><td>${range(b.start_date, b.end_date)}</td><td><span class="tag">${esc(b.department)}</span></td><td><button class="btn btn-sm btn-danger" data-del-bo="${b.id}">Remove</button></td></tr>`).join("") : '<tr><td colspan="4" class="empty">No blackout windows</td></tr>'}
        </tbody></table></div>
        <form class="card-b" id="bo-form" style="border-top:1px solid var(--line)">
          <div class="frow"><label class="f"><span>Name</span><input name="name" required placeholder="e.g. Quarter-end close"></label>
          <label class="f"><span>Applies to</span><select name="department"><option>All</option>${S.meta.departments.map((d) => `<option>${esc(d)}</option>`).join("")}</select></label></div>
          <div class="frow"><label class="f"><span>Start</span><input type="date" name="start_date" required></label><label class="f"><span>End</span><input type="date" name="end_date" required></label></div>
          <button class="btn btn-primary">Add blackout</button></form></div>
      <div class="card"><div class="card-h"><h2>Engine settings</h2></div><form class="card-b" id="set-form">
        <label class="f"><span>Day counting</span><select name="day_count_mode">
          <option value="calendar" ${set.day_count_mode === "calendar" ? "selected" : ""}>Calendar days (as in the reference Leave Log)</option>
          <option value="working" ${set.day_count_mode === "working" ? "selected" : ""}>Working days (exclude Sat/Sun)</option></select></label>
        <label class="f"><span>Business "as of" date (blank = today's system date)</span><input type="date" name="as_of_date" value="${esc(set.as_of_date || "")}"></label>
        <div class="hint">The as-of date drives the notice-period, back-dating and cancellation rules. Pin it to rehearse a demo on any date.</div>
        <button class="btn btn-primary">Save settings</button>
        <hr style="border:0;border-top:1px solid var(--line);margin:20px 0">
        <h3>Demo data</h3><p class="muted small">Drops the current data and reloads the 20 employees and 4 leave-log rows from the workbook seed, plus the POC supplement.</p>
        <button type="button" class="btn btn-danger" id="reset-btn">Reset demo data</button></form></div>
    </div>`;
  $$("[data-save-type]").forEach((b) => b.addEventListener("click", async () => {
    const tr = b.closest("tr"); const body = {};
    $$("input", tr).forEach((i) => (body[i.name] = i.type === "checkbox" ? (i.checked ? 1 : 0) : i.value));
    try { await api("PUT", `/api/admin/leave-types/${b.dataset.saveType}`, body); S.meta = await api("GET", "/api/meta"); toast(`${b.dataset.saveType} policy saved`, "ok"); }
    catch (e) { toast(e.message, "err"); }
  }));
  $$("[data-del-bo]").forEach((b) => b.addEventListener("click", async () => {
    try { await api("DELETE", `/api/admin/blackouts/${b.dataset.delBo}`); toast("Blackout removed", "ok"); go("policies", { keep: true }); } catch (e) { toast(e.message, "err"); }
  }));
  $("#bo-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try { await api("POST", "/api/admin/blackouts", formData(ev.target)); toast("Blackout added", "ok"); go("policies", { keep: true }); } catch (e) { toast(e.message, "err"); }
  });
  $("#set-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try { await api("PUT", "/api/admin/settings", formData(ev.target)); await boot(true); toast("Settings saved", "ok"); } catch (e) { toast(e.message, "err"); }
  });
  $("#reset-btn").addEventListener("click", () => confirmModal("Reset demo data?", "This drops every request, run and ledger entry and reloads the seed from the workbook. It cannot be undone.", "Reset", async () => {
    try { await api("POST", "/api/admin/reset"); await boot(true); toast("Demo data reloaded", "ok"); } catch (e) { toast(e.message, "err"); }
  }));
};

PAGES.agents = async (main) => {
  const runs = await api("GET", "/api/agents/runs?limit=150");
  main.innerHTML = `
    <div class="page-head"><div><h1>Agent monitor</h1><p>Every run of the orchestrator, newest first. Open one to replay it as a swimlane, numbered with the steps from the workbook's Process Log.</p></div></div>
    <div class="card"><div class="card-b flush table-wrap"><table><thead><tr><th>Run</th><th>Started</th><th>Kind</th><th>Actor</th><th>Request</th><th>Outcome</th><th class="num">Steps</th><th>Summary</th></tr></thead><tbody>
      ${runs.length ? runs.map((r) => `<tr class="click" data-run="${r.run_id}"><td class="mono">${r.run_id}</td><td class="mono">${fmtTs(r.started_at)}</td><td><span class="tag">${esc(r.kind)}</span></td>
        <td>${esc(r.actor_name || r.actor_id)}</td><td>${r.request_id ? esc(r.request_id) : "—"}</td><td>${outcomeTag(r.outcome)}</td><td class="num">${r.steps}</td><td class="small">${esc(r.summary)}</td></tr>`).join("")
      : '<tr><td colspan="8" class="empty">No agent runs yet. Submit a leave request to see the agents at work. (The four seeded workbook rows were imported, not processed.)</td></tr>'}
    </tbody></table></div></div>`;
};

PAGES.files = async (main) => {
  const f = await api("GET", "/api/flatfile");
  main.innerHTML = `
    <div class="page-head"><div><h1>Flat file & exports</h1><p>The Audit/File Agent mirrors the leave log to a flat file after every change, with the same columns and allowed values as the workbook's <b>Leave Log_Audit</b> sheet.</p></div></div>
    <div class="card"><div class="card-h"><div><h2>Leave flat file</h2><div class="mono muted">${esc(f.path)}</div></div><a class="btn" href="${exp("leave-log.csv")}">Download</a></div>
      <div class="card-b">${csvTable(f.content)}</div></div>
    <div class="grid g3 mt">
      ${[["Leave Log_Audit", "leave-log.csv", "Request ID · Employee ID · Leave Type · Start/End Date · Days Requested · Manager Action · Audit/System Status"],
         ["Employee_Database", "employee-database.csv", "Workbook columns, including Used and Remaining Vacation/Casual calculated like its SUMIFS formulas. Also written to " + f.employee_path],
         ["Audit ledger", "audit-ledger.csv", "Immutable event history: every submission, decision, cancellation, policy change and accrual"]]
        .map(([t, file, d]) => `<div class="card"><div class="card-b"><h3>${t}</h3><p class="muted small">${esc(d)}</p><a class="btn btn-sm" href="${exp(file)}">Download ${file}</a></div></div>`).join("")}
    </div>`;
};

PAGES.flow = async (main) => {
  const lanes = ["Employee", "Leave Request Agent", "Rules Validation Agent", "Manager Approval Agent", "Audit/File Agent", "sqlite db"];
  main.innerHTML = `
    <div class="page-head"><div><h1>Process & architecture</h1><p>The reference design this POC implements: the swimlane and sequence logic from the workbook, and the four layers from the deck.</p></div></div>
    <div class="card"><div class="card-h"><h2>Architecture blueprint → code</h2></div><div class="card-b layers">
      ${[["UI / Routing Layer", "Central orchestrator for apply, cancel, approve and check balance, plus the Leave Assistant's natural-language routing.", "leave_poc/server.py · assistant.py · static/"],
         ["Business Rules Engine", "Eligibility, notice period, blackout dates, max consecutive days, balance and overlap checks; Manager vs Manager + HRBP routing.", "leave_poc/rules.py"],
         ["Action Agents", "Read agents: Balance, Status, Team Calendar, Reporting. Write agents: Leave Request (apply), Approval, Cancel, Accrual, Audit/File.", "leave_poc/agents.py"],
         ["Persistence Layer (SQLite)", "employee, leave_type, leave_balance, leave_request, immutable audit_ledger, agent trace, plus the CSV flat file.", "leave_poc/db.py · data/"]]
        .map(([a, b, c]) => `<div class="layer"><b>${a}</b><span class="small">${b}</span><code>${c}</code></div>`).join("")}
    </div></div>
    <div class="card mt"><div class="card-h"><h2>Swimlane flow (workbook sheet “Visual Swimlane Flow”)</h2></div><div class="card-b flush table-wrap">
      <table class="flow-table"><thead><tr><th>Seq #</th>${lanes.map((l) => `<th>${l}</th>`).join("")}</tr></thead><tbody>
      ${SWIM.map(([seq, ...cells]) => `<tr><td class="mono">${seq}</td>${cells.map((c) => `<td class="${c ? "lane-cell" + (/^No:|Reject|Rejected|Error/.test(c) ? " alt-no" : /^Yes|Approve|Approved|Passed/.test(c) ? " alt-yes" : "") : ""}">${esc(c)}</td>`).join("")}</tr>`).join("")}
      </tbody></table></div></div>
    <div class="card mt"><div class="card-h"><h2>Sequence logic (workbook sheet “Process Log & Details”)</h2><span class="muted small">The step numbers in the agent trace refer to these rows</span></div><div class="card-b flush table-wrap">
      <table><thead><tr><th>Step</th><th>Source actor</th><th>Message / action</th><th>Target actor</th><th>Condition / rule</th></tr></thead><tbody>
      ${PLOG.map(([s, a, m, t, c]) => `<tr${String(s).startsWith("Alt") ? ' style="background:#f8f9fb"' : ""}><td class="mono">${s}</td><td>${esc(a)}</td><td>${String(s).startsWith("Alt") ? `<b>${esc(m)}</b>` : esc(m)}</td><td>${esc(t)}</td><td class="muted">${esc(c)}</td></tr>`).join("")}
      </tbody></table></div></div>
    <div class="callout info mt"><b>Extensions from the deck</b> appear in the trace as steps <span class="mono">5a–5d</span> (eligibility, notice, max consecutive, blackout), <span class="mono">8H</span> (HRBP stage for requires_hrbp leave), <span class="mono">R</span> (re-validation before approval commits), <span class="mono">P</span> (pending record persisted), <span class="mono">C1–C4</span> (cancellation) and <span class="mono">A1–A2</span> (accrual).</div>`;
};

const SWIM = [
  ["1", "Submit Leave Request ➔", "Receive Request", "", "", "", ""],
  ["2", "", "Validate Request ➔", "Process Validation", "", "", ""],
  ["3", "", "", "↻ Check Active Employee\n↻ Check Leave Balance\n↻ Check Date Overlap", "", "", ""],
  ["4", "", "", "♦ Validation Passed?", "", "", ""],
  ["4a", "Receive Error\n(Process Ends)", "", "No: Validation Error ➔", "", "", ""],
  ["4b", "", "Request Approval ➔", "Yes: Passed ➔", "Review Request", "", ""],
  ["5", "", "", "", "♦ Manager Decision", "", ""],
  ["5a", "", "", "", "No: Reject Request ➔", "Log Rejection ➔", "Save Rejection Record"],
  ["6a", "Notification: Rejected", "", "", "", "Leave Rejected ➔", "Confirm Saved ➔"],
  ["5b", "", "", "", "Yes: Approve Request ➔", "Log Approval ➔", "Save Approved Record"],
  ["6b", "Notification: Approved", "", "", "", "Leave Approved ➔", "Confirm Saved ➔"],
];
const PLOG = [
  [1, "Employee", "Submit Leave Request", "Leave Request Agent", ""], [2, "Leave Request Agent", "Validate Request", "Rules Validation Agent", ""],
  [3, "Rules Validation Agent", "Check Active Employee", "Rules Validation Agent", "Internal Rule Check"], [4, "Rules Validation Agent", "Check Leave Balance", "Rules Validation Agent", "Internal Rule Check"],
  [5, "Rules Validation Agent", "Check Date Overlap", "Rules Validation Agent", "Internal Rule Check"], ["Alt 1", "[Condition]", "If Validation Fails", "", ""],
  [6, "Rules Validation Agent", "Validation Error", "Employee", "Validation Failed"], ["Alt 2", "[Condition]", "If Validation Passes", "", ""],
  [7, "Rules Validation Agent", "Passed", "Leave Request Agent", "Validation Passed"], [8, "Leave Request Agent", "Request Approval", "Manager Approval Agent", ""],
  ["Alt 2.A", "[Condition]", "If Manager Approves", "", ""], [9, "Manager Approval Agent", "Approve Request", "Audit/File Agent", "Manager Approves"],
  [10, "Audit/File Agent", "Save Approved Record", "Leave Flat File", ""], [11, "Leave Flat File", "Saved", "Audit/File Agent", ""],
  [12, "Audit/File Agent", "Leave Approved", "Employee", ""], ["Alt 2.B", "[Condition]", "If Manager Rejects", "", ""],
  [13, "Manager Approval Agent", "Reject Request", "Audit/File Agent", "Manager Rejects"], [14, "Audit/File Agent", "Save Rejection Record", "Leave Flat File", ""],
  [15, "Leave Flat File", "Saved", "Audit/File Agent", ""], [16, "Audit/File Agent", "Leave Rejected", "Employee", ""],
];

/* ------------------------------------------------------------------ components */
function balanceCard(b) {
  const tot = Math.max(b.entitlement, 0.0001);
  return `<div class="card bal"><div class="t"><span>${esc(b.leave_type_name)}</span>${b.requires_hrbp ? '<span class="tag hr">Mgr + HRBP</span>' : '<span class="tag">Standard</span>'}</div>
    <div class="big">${n(b.available)} <small>of ${n(b.entitlement)} available</small></div>
    <div class="meter" title="${n(b.used)} used, ${n(b.pending)} pending, ${n(b.available)} available"><i class="used" style="width:${(100 * b.used) / tot}%"></i><i class="pend" style="width:${(100 * b.pending) / tot}%"></i></div>
    <div class="legend"><span><i class="dot" style="background:#0f62fe"></i>${n(b.used)} used</span><span><i class="dot" style="background:#a6c8ff"></i>${n(b.pending)} pending</span><span>${n(b.remaining)} remaining</span></div></div>`;
}
function checkLi(c) {
  return `<li><span class="ck ${c.passed ? "pass" : "fail"}">${c.passed ? "✓" : "✕"}</span><span class="step">${esc(c.step)}</span>
    <div><div class="n">${esc(c.name)} <span class="src">· ${esc(c.source)}</span></div><div class="m">${esc(c.message)}</div></div></li>`;
}
function routeHtml(route) {
  return `<div class="route"><span class="node">Employee</span>›${route.map((r) => `<span class="node ${r.stage === "HRBP" ? "hr" : ""}">${esc(r.stage)}: ${esc(r.approver_name)}</span>`).join("›")}›<span class="node">Audit/File Agent</span></div>`;
}
function requestTable(reqs, o = {}) {
  if (!reqs.length) return '<div class="empty">No requests</div>';
  return `<table><thead><tr><th>Request</th>${o.employee ? "<th>Employee</th>" : ""}<th>Type</th><th>Dates</th><th class="num">Days</th><th>Status</th>${o.stage ? "<th>Stage</th>" : ""}<th>Approver / decided</th><th>Audit status</th></tr></thead><tbody>
  ${reqs.map((r) => `<tr class="click" data-req="${r.request_id}"><td class="mono">${r.request_id}${r.channel === "assistant" ? ' <span class="tag blue" title="via Leave Assistant">AI</span>' : ""}</td>
    ${o.employee ? `<td>${esc(r.employee_name)}<div class="small muted">${esc(r.department)}</div></td>` : ""}
    <td>${esc(r.leave_type_name)}${r.requires_hrbp ? ' <span class="tag hr">HRBP</span>' : ""}</td><td>${range(r.start_date, r.end_date)}</td><td class="num">${n(r.days)}</td>
    <td>${pill(r.status)}</td>${o.stage ? `<td>${esc(r.stage)}</td>` : ""}
    <td class="small">${r.status === "Pending" ? `Waiting: ${esc(r.approver_name || "—")} <span class="muted">(${esc(r.stage)})</span>` : r.decided_on ? fmtTs(r.decided_on) : "—"}</td>
    <td class="small">${esc(r.audit_status)}</td></tr>`).join("")}</tbody></table>`;
}
function queueTable(q) {
  return `<table><thead><tr><th>Request</th><th>Employee</th><th>Type</th><th>Dates</th><th class="num">Days</th><th>Applied</th><th>Reason</th><th></th></tr></thead><tbody>
  ${q.map((r) => `<tr class="click" data-req="${r.request_id}"><td class="mono">${r.request_id}</td><td><b>${esc(r.employee_name)}</b><div class="small muted">${esc(r.department)}</div></td>
    <td>${esc(r.leave_type_name)}${r.requires_hrbp ? ' <span class="tag hr">HRBP</span>' : ""}</td><td>${range(r.start_date, r.end_date)}</td><td class="num">${n(r.days)}</td>
    <td class="small">${fmtTs(r.applied_on)}</td><td class="small" style="max-width:220px">${esc(r.reason || "—")}</td>
    <td><div class="row" style="flex-wrap:nowrap"><button class="btn btn-sm btn-success" data-quick="${r.request_id}|approve">Approve</button><button class="btn btn-sm btn-danger" data-quick="${r.request_id}|reject">Reject</button></div></td></tr>`).join("")}</tbody></table>`;
}
function kpi(l, v, s) { return `<div class="card kpi"><div class="l">${esc(l)}</div><div class="v">${esc(v)}</div><div class="s">${esc(s)}</div></div>`; }
function outcomeTag(o) {
  const m = { submitted: "s-Pending", approved: "s-Approved", rejected: "s-Rejected", validation_failed: "s-Rejected", blocked: "s-Rejected", cancelled: "s-Cancelled", advanced: "s-Pending", ok: "s-Approved" };
  return `<span class="pill ${m[o] || ""}" style="${m[o] ? "" : "background:#f2f4f8"}">${esc((o || "").replace("_", " "))}</span>`;
}
function csvTable(text) {
  const lines = text.trim().split(/\r?\n/).filter(Boolean).map((l) => l.split(","));
  if (!lines.length) return '<div class="empty">Flat file not written yet</div>';
  return `<div class="table-wrap"><table><thead><tr>${lines[0].map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>${lines.slice(1).map((r) => `<tr class="click" data-req="${esc(r[0])}">${r.map((c, i) => `<td>${i === 6 ? pill(c) : esc(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

/* swimlane renderer for a trace */
function traceSvg(events) {
  const order = S.meta.lanes;
  const used = new Set(); events.forEach((e) => { used.add(e.source); used.add(e.target); });
  if (used.has("Leave Request Agent")) ["Employee", "Leave Request Agent", "Rules Validation Agent"].forEach((l) => used.add(l));
  const lanes = order.filter((l) => used.has(l));
  const LW = Math.max(118, Math.min(146, Math.floor((1010 - 52) / lanes.length))), L0 = 52, RH = 40, H0 = 52;
  const W = L0 + lanes.length * LW + 10, H = H0 + events.length * RH + 16;
  const x = (l) => L0 + lanes.indexOf(l) * LW + LW / 2;
  const col = (o) => o === "fail" ? "#da1e28" : o === "pass" || o === "ok" ? "#198038" : "#0f62fe";
  let s = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" font-family="IBM Plex Sans, Segoe UI, sans-serif">
    <defs>${["#0f62fe", "#198038", "#da1e28"].map((c) => `<marker id="ah${c.slice(1)}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="${c}"/></marker>`).join("")}</defs>`;
  lanes.forEach((l, i) => {
    const cx = L0 + i * LW;
    s += `<rect x="${cx + 4}" y="6" width="${LW - 8}" height="34" rx="6" fill="${l === "HRBP Review" ? "#f6f2ff" : l === "SQLite DB" || l === "Leave Flat File" ? "#f2f4f8" : "#edf5ff"}" stroke="#d0e2ff"/>
      <text x="${cx + LW / 2}" y="27" text-anchor="middle" font-size="11" font-weight="600" fill="#161616">${esc(l)}</text>
      <line x1="${cx + LW / 2}" y1="40" x2="${cx + LW / 2}" y2="${H - 6}" stroke="#c6c6c6" stroke-dasharray="3 4"/>`;
  });
  events.forEach((e, i) => {
    const y = H0 + i * RH + 22, c = col(e.outcome), mk = `url(#ah${c.slice(1)})`;
    const label = `${e.action}`.length > 30 ? e.action.slice(0, 29) + "…" : e.action;
    s += `<g><title>${esc(`Step ${e.step_ref || ""} · ${e.source} → ${e.target}\n${e.action}\n${e.detail || ""}`)}</title>`;
    s += `<rect x="4" y="${y - 11}" width="40" height="20" rx="10" fill="${c}" opacity=".12"/><text x="24" y="${y + 3}" text-anchor="middle" font-size="11" font-weight="600" fill="${c}">${esc(e.step_ref || e.seq)}</text>`;
    if (e.source === e.target) {
      const cx = x(e.source);
      s += `<path d="M${cx} ${y - 8} h18 v14 h-16" fill="none" stroke="${c}" stroke-width="1.6" marker-end="${mk}"/>
        <text x="${cx + 24}" y="${y + 3}" font-size="11.5" fill="#161616">${esc(label)}</text>`;
    } else {
      const x1 = x(e.source), x2 = x(e.target), dir = x2 > x1 ? 1 : -1;
      s += `<line x1="${x1 + dir * 4}" y1="${y + 4}" x2="${x2 - dir * 4}" y2="${y + 4}" stroke="${c}" stroke-width="1.6" marker-end="${mk}"/>
        <text x="${(x1 + x2) / 2}" y="${y - 3}" text-anchor="middle" font-size="11.5" fill="#161616">${esc(label)}</text>`;
    }
    s += `<circle cx="${x(e.source)}" cy="${y + 4}" r="3" fill="${c}"/></g>`;
  });
  return s + "</svg>";
}
function traceBlock(run) {
  return `<div class="run-head"><span class="mono"><b>${run.run_id}</b></span><span class="tag">${esc(run.kind)}</span>${outcomeTag(run.outcome)}
      <span class="muted small">${fmtTs(run.started_at)} · by ${esc(run.actor_name || run.actor_id || "")}</span><span class="small">${esc(run.summary || "")}</span></div>
    <div class="lane-svg">${traceSvg(run.events)}</div>
    <details class="mt-s"><summary class="small" style="cursor:pointer">Step details (${run.events.length})</summary>
      <table class="mt-s"><thead><tr><th>#</th><th>Step</th><th>From → To</th><th>Action</th><th>Detail</th></tr></thead><tbody>
      ${run.events.map((e) => `<tr><td class="num">${e.seq}</td><td class="mono">${esc(e.step_ref)}</td><td class="small">${esc(e.source)} → ${esc(e.target)}</td><td class="o-${e.outcome}">${esc(e.action)}</td><td class="small">${esc(e.detail)}</td></tr>`).join("")}
      </tbody></table></details>`;
}

/* ------------------------------------------------------------------ modals */
function openModal(html, cls = "") {
  const m = $("#modal-body"); m.className = "modal " + cls; m.innerHTML = html;
  $("#modal").classList.remove("hidden");
}
function closeModal() { $("#modal").classList.add("hidden"); $("#modal-body").innerHTML = ""; }

async function showRun(runId, title) {
  try {
    const run = await api("GET", `/api/agents/runs/${runId}`);
    openModal(`<div class="modal-h"><div><h2>${esc(title || "Agent run " + runId)}</h2><div class="muted small">Agent trace, numbered with the Process Log steps</div></div>
      <div class="row">${run.request_id ? `<button class="btn" data-req="${run.request_id}">Open ${run.request_id}</button>` : ""}<button class="icon-btn" data-modal-close>✕</button></div></div>
      <div class="modal-b">${traceBlock(run)}</div>`);
  } catch (e) { toast(e.message, "err"); }
}

async function openRequest(rid, opt = {}) {
  let r;
  try { r = await api("GET", `/api/requests/${rid}`); } catch (e) { return toast(e.message, "err"); }
  const me = S.me, today = S.meta.today;
  const canDecide = r.status === "Pending" && ((r.stage === "Manager" && r.approver_id === me.employee_id) || (r.stage === "HRBP" && me.role === "hrbp"));
  const canCancel = (r.employee_id === me.employee_id || me.role === "admin") && (r.status === "Pending" || (r.status === "Approved" && r.start_date > today));
  const stages = [{ k: "Submitted", st: "done", sub: fmtTs(r.applied_on) }];
  const mgrState = (dec) => dec === "Approved" ? "done" : dec === "Rejected" ? "rej" : r.status === "Cancelled" ? "can" : r.status === "Pending" ? "cur" : "";
  if (r.manager_id) stages.push({ k: "Manager", st: r.manager_decision ? mgrState(r.manager_decision) : (r.status === "Pending" && r.stage === "Manager" ? "cur" : r.status === "Cancelled" ? "can" : r.status === "Pending" ? "" : mgrState(r.status)), sub: (r.manager_name || "") + (r.manager_decided_on ? " · " + fmtTs(r.manager_decided_on) : "") });
  if (r.hrbp_id) stages.push({ k: "HRBP", st: r.hrbp_decision ? mgrState(r.hrbp_decision) : (r.status === "Pending" && r.stage === "HRBP" ? "cur" : r.status === "Cancelled" ? "can" : ""), sub: (r.hrbp_name || "") + (r.hrbp_decided_on ? " · " + fmtTs(r.hrbp_decided_on) : "") });
  stages.push({ k: r.status === "Pending" ? "Final decision" : r.status, st: r.status === "Approved" ? "done" : r.status === "Rejected" ? "rej" : r.status === "Cancelled" ? "can" : "", sub: r.audit_status });
  const icon = { done: "✓", rej: "✕", cur: "…", can: "⊘" };
  const runs = r.runs.length ? r.runs.slice().reverse().map(traceBlock).join('<hr style="border:0;border-top:1px solid #e0e0e0;margin:18px 0">') :
    '<div class="callout info">This request was imported from the workbook\'s Leave Log_Audit sheet, so it has no agent run yet. Any decision or cancellation from here on will be traced.</div>';
  openModal(`
    <div class="modal-h"><div><div class="row"><h2>${r.request_id}</h2>${pill(r.status)}${r.requires_hrbp ? '<span class="tag hr">Special · Manager + HRBP</span>' : '<span class="tag">Standard · Manager</span>'}<span class="tag">${esc(r.audit_status)}</span></div>
      <div class="muted mt-s">${esc(r.employee_name)} (${r.employee_id}, ${esc(r.department)}) · ${esc(r.leave_type_name)} · ${range(r.start_date, r.end_date)} · <b>${n(r.days)} day(s)</b></div></div>
      <button class="icon-btn" data-modal-close aria-label="Close">✕</button></div>
    <div class="modal-b">
      <div class="chain">${stages.map((s, i) => `${i ? '<div class="ln"></div>' : ""}<div class="st ${s.st}"><div class="c">${icon[s.st] || i + 1}</div><b>${esc(s.k)}</b><span class="muted">${esc(s.sub || "")}</span></div>`).join("")}</div>
      <div class="grid g2 mt">
        <div><dl class="kv">
          <dt>Reason</dt><dd>${esc(r.reason || "—")}</dd><dt>Applied</dt><dd>${fmtTs(r.applied_on)} <span class="tag">${esc(r.channel)}</span></dd>
          <dt>Manager decision</dt><dd>${r.manager_decision ? esc(r.manager_decision) + (r.manager_comment ? " — " + esc(r.manager_comment) : "") : "—"}</dd>
          ${r.hrbp_id ? `<dt>HRBP decision</dt><dd>${r.hrbp_decision ? esc(r.hrbp_decision) + (r.hrbp_comment ? " — " + esc(r.hrbp_comment) : "") : "—"}</dd>` : ""}
          ${r.cancelled_on ? `<dt>Cancelled</dt><dd>${fmtTs(r.cancelled_on)} — ${esc(r.cancel_reason || "")}</dd>` : ""}
          <dt>${esc(r.leave_type_name)} balance</dt><dd>${r.balance ? `${n(r.balance.entitlement - r.balance.used)} remaining · ${n(r.balance.pending)} pending · ${n(r.balance.used)} used` : "—"}</dd>
        </dl>
        ${r.team_overlaps.length ? `<div class="callout warn mt"><b>Team overlap:</b> ${r.team_overlaps.map((o) => `${esc(o.employee_name)} (${o.status}, ${range(o.start_date, o.end_date)})`).join("; ")}</div>` : (r.status === "Pending" ? '<div class="callout ok mt">No one else in the team is off on these dates.</div>' : "")}
        </div>
        <div>${r.live_checks ? `<h4>Live re-check (runs again when approved)</h4><ul class="checks">${r.live_checks.map(checkLi).join("")}</ul>` : ""}
          ${canDecide ? `<div class="mt"><label class="f"><span>Comment (required to reject)</span><textarea id="dec-comment" placeholder="Add a note for the employee"></textarea></label>
            <div class="row"><button class="btn btn-success" data-decide="approve">${r.stage === "Manager" && r.hrbp_id ? "Approve → send to HRBP" : "Approve"}</button><button class="btn btn-danger" data-decide="reject">Reject</button></div></div>` : ""}
          ${canCancel ? `<div class="mt"><label class="f"><span>Cancel this request</span><input id="cancel-reason" placeholder="Reason (optional)"></label><button class="btn btn-danger" data-cancel>Cancel request</button></div>` : ""}
          ${!canDecide && r.status === "Pending" && !canCancel ? `<div class="callout info">Waiting for ${esc(r.approver_name)} (${esc(r.stage)} stage).</div>` : ""}
        </div>
      </div>
      <div class="tabs"><div class="tab active" data-tab="trace">Agent trace (${r.runs.length}, newest first)</div><div class="tab" data-tab="ledger">Audit ledger (${r.ledger.length})</div></div>
      <div data-pane="trace">${runs}</div>
      <div data-pane="ledger" class="hidden"><table><thead><tr><th>#</th><th>Time</th><th>Event</th><th>Actor</th><th>Transition</th><th>Details</th></tr></thead><tbody>
        ${r.ledger.map((l) => `<tr><td>${l.entry_id}</td><td class="mono">${fmtTs(l.ts)}</td><td><span class="tag">${esc(l.event)}</span></td><td>${esc(l.actor_id)} <span class="muted small">${esc(l.actor_role)}</span></td><td>${esc(l.from_status || "∅")} → ${esc(l.to_status || "")}</td><td class="mono small">${esc(JSON.stringify(l.details))}</td></tr>`).join("")}
      </tbody></table></div>
    </div>`);
  const m = $("#modal-body");
  $$("[data-tab]", m).forEach((t) => t.addEventListener("click", () => {
    $$("[data-tab]", m).forEach((x) => x.classList.toggle("active", x === t));
    $$("[data-pane]", m).forEach((p) => p.classList.toggle("hidden", p.dataset.pane !== t.dataset.tab));
  }));
  if (opt.focusReject && $("#dec-comment")) $("#dec-comment").focus();
  $$("[data-decide]", m).forEach((b) => b.addEventListener("click", async () => {
    const comment = $("#dec-comment").value.trim();
    if (b.dataset.decide === "reject" && !comment) { $("#dec-comment").focus(); return toast("Add a comment to explain the rejection.", "err"); }
    b.disabled = true;
    try { const res = await api("POST", `/api/requests/${rid}/decision`, { decision: b.dataset.decide, comment }); toast(res.message, "ok"); await refresh(); openRequest(rid); }
    catch (e) { toast(e.message, "err"); b.disabled = false; if (e.details && e.details.run_id) openRequest(rid); }
  }));
  const cb = $("[data-cancel]", m);
  if (cb) cb.addEventListener("click", () => {
    const reason = $("#cancel-reason").value;
    confirmModal(`Cancel ${rid}?`, `${n(r.days)} day(s) of ${r.leave_type_name} will go back to the balance, and the approver will be notified.`, "Cancel request", async () => {
      try { const res = await api("POST", `/api/requests/${rid}/cancel`, { reason }); toast(res.message, "ok"); await refresh(); openRequest(rid); } catch (e) { toast(e.message, "err"); }
    });
  });
}

function confirmModal(title, text, okLabel, fn) {
  openModal(`<div class="modal-h"><h2>${esc(title)}</h2><button class="icon-btn" data-modal-close>✕</button></div>
    <div class="modal-b"><p>${esc(text)}</p><div class="row" style="justify-content:flex-end"><button class="btn" data-modal-close>Keep it</button><button class="btn btn-danger" id="confirm-ok">${esc(okLabel)}</button></div></div>`, "modal-sm");
  $("#confirm-ok").addEventListener("click", async () => { closeModal(); await fn(); });
}

function accrualModal(e) {
  openModal(`<div class="modal-h"><div><h2>Adjust balance</h2><div class="muted small">Accrual Agent · ${esc(e.first_name)} ${esc(e.last_name)} (${e.employee_id})</div></div><button class="icon-btn" data-modal-close>✕</button></div>
    <form class="modal-b" id="acc-form">
      <label class="f"><span>Leave type</span><select name="leave_type">${S.meta.leave_types.map((t) => `<option value="${t.code}">${esc(t.name)} · now ${n(e.balances[t.code] ? e.balances[t.code].remaining : 0)} remaining</option>`).join("")}</select></label>
      <label class="f"><span>Days (+ to credit, − to debit)</span><input name="days" type="number" step="0.5" value="1" required></label>
      <label class="f"><span>Reason</span><input name="reason" required placeholder="e.g. Monthly accrual, comp-off for weekend release"></label>
      <div class="row" style="justify-content:flex-end"><button type="button" class="btn" data-modal-close>Close</button><button class="btn btn-primary">Post adjustment</button></div></form>`, "modal-sm");
  $("#acc-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const body = formData(ev.target); body.employee_id = e.employee_id;
    try { await api("POST", "/api/admin/accrual", body); toast("Balance adjusted and logged", "ok"); closeModal(); await refresh(); } catch (err) { toast(err.message, "err"); }
  });
}

async function statementModal(eid) {
  try {
    const s = await api("GET", `/api/statement/${eid}`);
    openModal(`<div class="modal-h"><div><h2>Leave statement · ${esc(s.employee.first_name)} ${esc(s.employee.last_name)}</h2><div class="muted small">${eid} · ${esc(s.employee.department)} · joined ${fmtDate(s.employee.join_date)} · Reporting Agent</div></div><button class="icon-btn" data-modal-close>✕</button></div>
      <div class="modal-b"><div class="grid g4">${s.balances.map(balanceCard).join("")}</div>
      <h3 class="mt">Request history</h3><div class="card mt-s"><div class="card-b flush table-wrap">${requestTable(s.requests)}</div></div>
      <h3 class="mt">Ledger entries</h3><div class="card mt-s"><div class="card-b flush table-wrap"><table><thead><tr><th>Time</th><th>Event</th><th>Request</th><th>Transition</th></tr></thead><tbody>
      ${s.ledger.map((l) => `<tr><td class="mono">${fmtTs(l.ts)}</td><td><span class="tag">${esc(l.event)}</span></td><td>${esc(l.request_id || "—")}</td><td>${esc(l.from_status || "∅")} → ${esc(l.to_status || "")}</td></tr>`).join("") || '<tr><td colspan="4" class="empty">No entries</td></tr>'}
      </tbody></table></div></div></div>`);
  } catch (e) { toast(e.message, "err"); }
}

/* ------------------------------------------------------------------ drawers: notifications & assistant */
async function openNotifications() {
  const list = await api("GET", "/api/notifications");
  $("#notif-list").innerHTML = list.length ? list.map((x) => `<div class="notif ${x.is_read ? "" : "unread"}" ${x.request_id ? `data-req="${x.request_id}"` : ""}>
    <div class="t">${esc(x.title)}</div><div class="m">${esc(x.message)}</div><div class="d">${fmtTs(x.created_at)}</div></div>`).join("") : '<div class="empty">No notifications yet</div>';
  drawer("notif-drawer", true);
  if (list.some((x) => !x.is_read)) { await api("POST", "/api/notifications/read"); await loadMe(); }
}
function drawer(id, open) {
  $$(".drawer").forEach((d) => { if (d.id !== id) { d.classList.remove("open"); d.setAttribute("aria-hidden", "true"); } });
  const d = $("#" + id); d.classList.toggle("open", open); d.setAttribute("aria-hidden", open ? "false" : "true");
}
function chatSuggestions() {
  const r = S.me.role, t = S.meta.today;
  const base = ["What's my leave balance?", `Apply casual leave on ${nextWorkday(addDays(t, 2))}`, `Book vacation from ${nextWorkday(addDays(t, 14))} to ${addDays(nextWorkday(addDays(t, 14)), 2)} for family trip`, "I'm sick today", "Show my requests"];
  const mgr = ["Pending approvals", "Who is off this month?"];
  return r === "employee" ? base : r === "manager" ? mgr.concat(base.slice(0, 2)) : r === "hrbp" ? ["Pending approvals", "help"] : ["help"];
}
function resetChat() {
  $("#chat").innerHTML = "";
  addMsg("bot", `Hi ${S.me.first_name}! I route plain-English requests to the leave agents. Every action is validated and traced just like the screens.`);
  $("#chat-chips").innerHTML = chatSuggestions().map((s) => `<button class="chip" type="button">${esc(s)}</button>`).join("");
}
function addMsg(who, text, extra = "") {
  const d = document.createElement("div"); d.className = "msg " + who; d.textContent = text;
  if (extra) d.insertAdjacentHTML("beforeend", extra);
  $("#chat").appendChild(d); $("#chat").scrollTop = 1e9;
}
async function sendChat(text) {
  if (!text.trim()) return;
  addMsg("me", text);
  try {
    const r = await api("POST", "/api/assistant", { message: text });
    addMsg("bot", r.reply, `${r.request_id ? `<div class="mt-s"><a data-req="${r.request_id}">Open ${r.request_id}</a></div>` : ""}${r.run_id ? `<div><a data-run="${r.run_id}">View agent trace ${r.run_id}</a></div>` : ""}`);
    if (r.refresh) await refresh();
  } catch (e) { addMsg("bot err", e.message); }
}

/* ------------------------------------------------------------------ utils */
function formData(form) { const o = {}; new FormData(form).forEach((v, k) => (o[k] = v)); return o; }
function addDays(iso, k) { const d = new Date(iso + "T00:00:00"); d.setDate(d.getDate() + k); return ymd(d); }
function ymd(d) { return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; }
function nextWorkday(iso) { let d = iso; while ([0, 6].includes(new Date(d + "T00:00:00").getDay())) d = addDays(d, 1); return d; }

/* ------------------------------------------------------------------ boot & global events */
async function boot(keepPage) {
  S.meta = await api("GET", "/api/meta");
  const sel = $("#persona");
  const groups = { employee: "Employees", manager: "Managers", hrbp: "HR Business Partner", admin: "HR Admin" };
  sel.innerHTML = Object.entries(groups).map(([role, label]) => `<optgroup label="${label}">${S.meta.people.filter((p) => p.role === role).map((p) =>
    `<option value="${p.employee_id}">${esc(p.name)} · ${p.employee_id}${p.role === "employee" ? " · " + esc(p.department) : ""}${p.status !== "Active" ? " (Inactive)" : ""}</option>`).join("")}</optgroup>`).join("");
  if (!S.meta.people.some((p) => p.employee_id === S.actor)) S.actor = "EMP001";
  sel.value = S.actor;
  $("#asof").textContent = (S.meta.settings.as_of_date ? "As of " : "Today ") + fmtDate(S.meta.today);
  await loadMe();
  resetChat();
  const hashPage = location.hash.slice(1);
  await go(keepPage && S.page ? S.page : (hashPage && PAGES[hashPage] ? hashPage : defaultPage(S.me.role)), { keep: false });
}

document.addEventListener("click", (ev) => {
  const t = ev.target.closest("[data-nav],[data-req],[data-run],[data-modal-close],[data-close],[data-statement],.chip");
  if (!t) { if (ev.target.id === "modal") closeModal(); return; }
  if (t.dataset.nav) { ev.preventDefault(); go(t.dataset.nav); }
  else if (t.dataset.req) { ev.preventDefault(); openRequest(t.dataset.req); }
  else if (t.dataset.run) { ev.preventDefault(); showRun(t.dataset.run); }
  else if (t.dataset.statement) { ev.preventDefault(); statementModal(t.dataset.statement); }
  else if (t.hasAttribute("data-modal-close")) closeModal();
  else if (t.dataset.close) drawer(t.dataset.close, false);
  else if (t.classList.contains("chip")) sendChat(t.textContent);
});
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") { closeModal(); $$(".drawer").forEach((d) => d.classList.remove("open")); } });
$("#persona").addEventListener("change", async (ev) => {
  S.actor = ev.target.value; localStorage.setItem("leave.actor", S.actor); S.page = null; S.calDept = ""; closeModal();
  await loadMe(); resetChat(); go(defaultPage(S.me.role));
});
$("#bell").addEventListener("click", () => ($("#notif-drawer").classList.contains("open") ? drawer("notif-drawer", false) : openNotifications()));
$("#assistant-btn").addEventListener("click", () => { drawer("assistant-drawer", !$("#assistant-drawer").classList.contains("open")); $("#chat-input").focus(); });
$("#chat-form").addEventListener("submit", (ev) => { ev.preventDefault(); const i = $("#chat-input"); const v = i.value; i.value = ""; sendChat(v); });
window.addEventListener("hashchange", () => { const p = location.hash.slice(1); if (S.me && p && p !== S.page && PAGES[p]) go(p, { keep: true }); });

boot().catch((e) => { $("#main").innerHTML = `<div class="callout bad">Could not reach the server: ${esc(e.message)}. Is <code>python run.py</code> running?</div>`; });
