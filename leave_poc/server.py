"""UI / Routing layer: HTTP API + static web UI. Standard library only."""
import base64
import hmac
import json
import mimetypes
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import agents, assistant, db
from .agents import ApiError
from .db import get_setting, one, rows, today

STATIC = os.path.join(db.ROOT, "static")
ROUTES = []


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn))
        return fn
    return deco


# ---------------------------------------------------------------- meta / reads

@route("GET", "/api/meta")
def meta(conn, actor, q, body):
    people = rows(conn.execute(
        "SELECT e.employee_id, e.first_name||' '||e.last_name AS name, e.role, e.title, e.department, e.status,"
        " e.manager_id, m.first_name||' '||m.last_name AS manager_name FROM employee e"
        " LEFT JOIN employee m ON m.employee_id=e.manager_id"
        " ORDER BY CASE e.role WHEN 'employee' THEN 1 WHEN 'manager' THEN 2 WHEN 'hrbp' THEN 3 ELSE 4 END, e.employee_id"))
    return {"people": people,
            "leave_types": rows(conn.execute("SELECT * FROM leave_type ORDER BY rowid")),
            "departments": [r["department"] for r in conn.execute(
                "SELECT DISTINCT department FROM employee WHERE role='employee' ORDER BY 1")],
            "settings": {r["key"]: r["value"] for r in conn.execute("SELECT * FROM setting")},
            "today": today(conn).isoformat(), "lanes": agents.LANES,
            "flat_file": db.flat_file_path()}


@route("GET", "/api/me")
def me(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    out = dict(a)
    out["manager"] = agents.get_employee(conn, a["manager_id"]) if a["manager_id"] else None
    out["balances"] = agents.BalanceAgent.balances(conn, a["employee_id"])
    out["unread"] = conn.execute("SELECT COUNT(*) FROM notification WHERE recipient_id=? AND is_read=0",
                                 (a["employee_id"],)).fetchone()[0]
    out["queue"] = conn.execute("SELECT COUNT(*) FROM leave_request WHERE approver_id=? AND status='Pending'",
                                (a["employee_id"],)).fetchone()[0]
    return out


@route("GET", "/api/employees")
def employees(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    where, p = "WHERE e.role IN ('employee','manager')", []
    if a["role"] == "manager":
        where += " AND e.manager_id=?"
        p.append(a["employee_id"])
    elif a["role"] == "employee":
        where += " AND e.employee_id=?"
        p.append(a["employee_id"])
    out = rows(conn.execute(
        "SELECT e.*, m.first_name||' '||m.last_name AS manager_name FROM employee e"
        " LEFT JOIN employee m ON m.employee_id=e.manager_id %s ORDER BY e.role DESC, e.employee_id" % where, p))
    for e in out:
        e["balances"] = {b["leave_type"]: b for b in agents.BalanceAgent.balances(conn, e["employee_id"])}
    return out


@route("GET", "/api/statement/(?P<eid>[A-Z0-9]+)")
def statement(conn, actor, q, body, eid):
    a = agents.require_actor(conn, actor)
    emp = agents.get_employee(conn, eid)
    if a["role"] == "employee" and eid != a["employee_id"]:
        raise ApiError(403, "You can only see your own statement.")
    if a["role"] == "manager" and eid != a["employee_id"] and (not emp or emp["manager_id"] != a["employee_id"]):
        raise ApiError(403, "Not in your team.")
    return agents.ReportingAgent.statement(conn, eid)


@route("GET", "/api/requests")
def list_requests(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    g = lambda k: (q.get(k) or [None])[0]
    scope = g("scope") or "mine"
    if scope == "mine":
        return agents.StatusAgent.list(conn, employee_id=a["employee_id"], status=g("status"))
    if scope == "queue":
        return agents.StatusAgent.list(conn, approver_id=a["employee_id"], status="Pending")
    if scope == "team":
        if a["role"] not in ("manager",):
            raise ApiError(403, "Managers only.")
        return agents.StatusAgent.list(conn, manager_id=a["employee_id"], status=g("status"))
    if scope == "all":
        if a["role"] not in ("hrbp", "admin"):
            raise ApiError(403, "HRBP / admin only.")
        return agents.StatusAgent.list(conn, status=g("status"), stage=g("stage"), department=g("department"),
                                       employee_id=g("employee_id"))
    raise ApiError(400, "Unknown scope.")


@route("GET", "/api/requests/(?P<rid>REQ\\d+)")
def request_detail(conn, actor, q, body, rid):
    a = agents.require_actor(conn, actor)
    r = agents.StatusAgent.detail(conn, rid)
    allowed = (a["role"] in ("hrbp", "admin") or r["employee_id"] == a["employee_id"]
               or r["manager_id"] == a["employee_id"] or r["approver_id"] == a["employee_id"])
    if not allowed:
        raise ApiError(403, "You don't have access to %s." % rid)
    return r


@route("GET", "/api/calendar")
def team_calendar(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    g = lambda k: (q.get(k) or [None])[0]
    month = g("month") or today(conn).strftime("%Y-%m")
    if a["role"] == "manager":
        return agents.TeamCalendarAgent.month(conn, month, manager_id=a["employee_id"])
    if a["role"] == "employee":
        return agents.TeamCalendarAgent.month(conn, month, manager_id=a["manager_id"])
    return agents.TeamCalendarAgent.month(conn, month, department=g("department"))


@route("GET", "/api/notifications")
def notifications(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    return rows(conn.execute("SELECT * FROM notification WHERE recipient_id=? ORDER BY id DESC LIMIT 60",
                             (a["employee_id"],)))


@route("POST", "/api/notifications/read")
def notifications_read(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    with db.LOCK:
        conn.execute("UPDATE notification SET is_read=1 WHERE recipient_id=?", (a["employee_id"],))
    return {"ok": True}


def _run_scope(a):
    """Employees see their own runs; managers also see their team's; HRBP/admin see everything."""
    if a["role"] in ("hrbp", "admin"):
        return "", []
    f = (" AND (r.actor_id=? OR r.request_id IN (SELECT q.request_id FROM leave_request q JOIN employee e"
         " ON e.employee_id=q.employee_id WHERE q.employee_id=? OR e.manager_id=?))")
    return f, [a["employee_id"]] * 3


@route("GET", "/api/agents/runs")
def agent_runs(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    g = lambda k: (q.get(k) or [None])[0]
    lim = min(int(g("limit") or 80), 500)
    f, p = _run_scope(a)
    out = rows(conn.execute(
        "SELECT r.*, a.first_name||' '||a.last_name AS actor_name,"
        " (SELECT COUNT(*) FROM agent_event e WHERE e.run_id=r.run_id) AS steps"
        " FROM agent_run r LEFT JOIN employee a ON a.employee_id=r.actor_id WHERE 1=1" + f +
        " ORDER BY r.run_id DESC LIMIT ?", p + [lim]))
    return out


@route("GET", "/api/agents/runs/(?P<run_id>RUN-\\d+)")
def agent_run(conn, actor, q, body, run_id):
    a = agents.require_actor(conn, actor)
    f, p = _run_scope(a)
    r = one(conn.execute("SELECT r.*, a.first_name||' '||a.last_name AS actor_name FROM agent_run r"
                         " LEFT JOIN employee a ON a.employee_id=r.actor_id WHERE r.run_id=?" + f, [run_id] + p))
    if not r:
        raise ApiError(404, "Run not found.")
    r["events"] = rows(conn.execute("SELECT * FROM agent_event WHERE run_id=? ORDER BY seq", (run_id,)))
    return r


@route("GET", "/api/ledger")
def ledger_list(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    if a["role"] not in ("hrbp", "admin"):
        raise ApiError(403, "HRBP / admin only.")
    return rows(conn.execute("SELECT l.*, a.first_name||' '||a.last_name AS actor_name FROM audit_ledger l"
                             " LEFT JOIN employee a ON a.employee_id=l.actor_id ORDER BY entry_id DESC LIMIT 500"))


@route("GET", "/api/reports/summary")
def report_summary(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    if a["role"] == "employee":
        raise ApiError(403, "Managers, HRBP and admin only.")
    return agents.ReportingAgent.summary(conn, a["employee_id"] if a["role"] == "manager" else None)


def _require_reporting(a):
    if a["role"] not in ("manager", "hrbp", "admin"):
        raise ApiError(403, "The flat file and exports are for managers, HRBP and HR admin.")
    return a


@route("GET", "/api/flatfile")
def flatfile(conn, actor, q, body):
    _require_reporting(agents.require_actor(conn, actor))
    path = db.flat_file_path()
    text = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            text = f.read()
    return {"path": path, "content": text,
            "employee_path": db.employee_flat_file_path()}


@route("GET", "/api/blackouts")
def blackouts(conn, actor, q, body):
    agents.require_actor(conn, actor)
    return rows(conn.execute("SELECT * FROM blackout ORDER BY start_date"))


# ---------------------------------------------------------------- writes

@route("POST", "/api/requests/precheck")
def precheck(conn, actor, q, body):
    return agents.LeaveRequestAgent.precheck(conn, agents.require_actor(conn, actor), body)


@route("POST", "/api/requests")
def submit(conn, actor, q, body):
    return agents.LeaveRequestAgent.submit(conn, agents.require_actor(conn, actor), body)


@route("POST", "/api/requests/(?P<rid>REQ\\d+)/decision")
def decision(conn, actor, q, body, rid):
    return agents.ApprovalAgent.decide(conn, agents.require_actor(conn, actor), rid, body.get("decision"),
                                       body.get("comment"))


@route("POST", "/api/requests/(?P<rid>REQ\\d+)/cancel")
def cancel(conn, actor, q, body, rid):
    return agents.CancelAgent.cancel(conn, agents.require_actor(conn, actor), rid, body.get("reason") or "")


@route("POST", "/api/assistant")
def assistant_route(conn, actor, q, body):
    return assistant.handle(conn, agents.require_actor(conn, actor), body.get("message", ""))


@route("POST", "/api/admin/employees/(?P<eid>[A-Z0-9]+)/status")
def admin_status(conn, actor, q, body, eid):
    return agents.AdminAgent.set_status(conn, agents.require_actor(conn, actor), eid, body.get("status"))


@route("PUT", "/api/admin/leave-types/(?P<code>[A-Z]+)")
def admin_type(conn, actor, q, body, code):
    return agents.AdminAgent.update_leave_type(conn, agents.require_actor(conn, actor), code, body)


@route("POST", "/api/admin/blackouts")
def admin_blackout_add(conn, actor, q, body):
    return agents.AdminAgent.add_blackout(conn, agents.require_actor(conn, actor), body)


@route("DELETE", "/api/admin/blackouts/(?P<bid>\\d+)")
def admin_blackout_del(conn, actor, q, body, bid):
    return agents.AdminAgent.delete_blackout(conn, agents.require_actor(conn, actor), int(bid))


@route("POST", "/api/admin/accrual")
def admin_accrual(conn, actor, q, body):
    return agents.AccrualAgent.adjust(conn, agents.require_actor(conn, actor), body.get("employee_id"),
                                      body.get("leave_type"), body.get("days"), body.get("reason"))


@route("PUT", "/api/admin/settings")
def admin_settings(conn, actor, q, body):
    return agents.AdminAgent.update_settings(conn, agents.require_actor(conn, actor), body)


@route("POST", "/api/admin/reset")
def admin_reset(conn, actor, q, body):
    a = agents.require_actor(conn, actor)
    if a["role"] != "admin":
        raise ApiError(403, "HR admin only.")
    db.initialise(reset=True)
    return {"ok": True, "message": "Demo data reloaded from the workbook seed."}


# ---------------------------------------------------------------- exports (CSV)

EXPORTS = {
    "leave-log.csv": lambda c: agents.AuditFileAgent.leave_log_csv(c),
    "employee-database.csv": lambda c: agents.AuditFileAgent.employee_db_csv(c),
}


def _ledger_csv(conn):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    cols = ["entry_id", "ts", "request_id", "employee_id", "event", "actor_id", "actor_role", "from_status",
            "to_status", "details"]
    w.writerow(cols)
    for r in conn.execute("SELECT %s FROM audit_ledger ORDER BY entry_id" % ",".join(cols)):
        w.writerow(list(r))
    return buf.getvalue()


EXPORTS["audit-ledger.csv"] = _ledger_csv


# ---------------------------------------------------------------- HTTP plumbing

class Handler(BaseHTTPRequestHandler):
    server_version = "AgenticLeavePOC/1.0"

    def log_message(self, fmt, *args):
        if os.environ.get("LEAVE_QUIET"):
            return
        sys.stderr.write("%s  %s\n" % (self.log_date_time_string(), fmt % args))

    def _send(self, status, payload, ctype="application/json; charset=utf-8", extra=None):
        data = payload if isinstance(payload, bytes) else (
            payload.encode("utf-8") if isinstance(payload, str) else json.dumps(payload, default=str).encode("utf-8"))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _authorised(self):
        """Optional site-wide password (HTTP Basic auth) for public deployments.
        Active only when the APP_PASSWORD environment variable is set; any username is accepted."""
        password = os.environ.get("APP_PASSWORD", "")
        if not password:
            return True
        header = self.headers.get("Authorization") or ""
        if not header.startswith("Basic "):
            return False
        try:
            given = base64.b64decode(header[6:].strip()).decode("utf-8").partition(":")[2]
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(given.encode("utf-8"), password.encode("utf-8"))

    def _dispatch(self, method):
        url = urlparse(self.path)
        path = url.path
        if path == "/healthz":  # used by Render's health check; never password-protected
            return self._send(200, {"ok": True})
        if not self._authorised():
            return self._send(401, {"error": "Password required."},
                              extra={"WWW-Authenticate": 'Basic realm="Leave POC", charset="UTF-8"'})
        if path.startswith("/api/export/"):
            # download links can't send headers, so the persona comes in ?as=
            actor = self.headers.get("X-Actor-Id") or (parse_qs(url.query).get("as") or [""])[0]
            return self._export(path.rsplit("/", 1)[-1], actor)
        if not path.startswith("/api/"):
            return self._static(path)
        body = {}
        if method in ("POST", "PUT", "DELETE"):
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except ValueError:
                    return self._send(400, {"error": "Invalid JSON body."})
                if not isinstance(body, dict):
                    return self._send(400, {"error": "JSON body must be an object."})
        actor = self.headers.get("X-Actor-Id") or ""
        for m, rx, fn in ROUTES:
            if m != method:
                continue
            mt = rx.match(path)
            if mt:
                conn = db.connect()
                try:
                    out = fn(conn, actor, parse_qs(url.query), body, **mt.groupdict())
                    return self._send(200, out)
                except ApiError as e:
                    return self._send(e.status, {"error": e.message, "details": e.details})
                except Exception as e:  # pragma: no cover - surfaced to UI and console
                    traceback.print_exc()
                    return self._send(500, {"error": "Internal error: %s" % e})
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
        return self._send(404, {"error": "Not found: %s %s" % (method, path)})

    def _export(self, name, actor):
        fn = EXPORTS.get(name)
        if not fn:
            return self._send(404, {"error": "Unknown export."})
        conn = db.connect()
        try:
            try:
                _require_reporting(agents.require_actor(conn, actor))
            except ApiError as e:
                return self._send(e.status, {"error": e.message})
            text = fn(conn)
        finally:
            conn.close()
        return self._send(200, "﻿" + text, "text/csv; charset=utf-8",
                          {"Content-Disposition": 'attachment; filename="%s"' % name})

    def _static(self, path):
        if path in ("", "/"):
            path = "/index.html"
        full = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not full.startswith(STATIC) or not os.path.isfile(full):
            full = os.path.join(STATIC, "index.html")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            return self._send(200, f.read(), ctype)

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")


def make_server(host="127.0.0.1", port=8000):
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    db.initialise()
    return ThreadingHTTPServer((host, port), Handler)
