"""Action agents.

Each agent has one job, and every hand-off between agents is written to the agent trace
using the step numbers from the 'Process Log & Details' sheet, so a request can be replayed
as the swimlane in the workbook.

Write agents : LeaveRequestAgent (apply), ApprovalAgent (approve/reject, Manager + HRBP),
               CancelAgent, AccrualAgent, AuditFileAgent (SQLite ledger + flat file)
Read agents  : BalanceAgent, StatusAgent, TeamCalendarAgent, ReportingAgent
"""
import calendar
import csv
import io
import json
import os
from datetime import date, timedelta

from . import rules
from .db import (LOCK, employee_flat_file_path, flat_file_path, get_setting, ledger, now_iso, one,
                 rows, set_setting, today)

EMP, LRA, RVA, MAA, HRBP, AFA, SQL, FF = (
    "Employee", "Leave Request Agent", "Rules Validation Agent", "Manager Approval Agent",
    "HRBP Review", "Audit/File Agent", "SQLite DB", "Leave Flat File")
LANES = [EMP, LRA, RVA, MAA, HRBP, AFA, SQL, FF]

FLAT_HEADERS = ["Request ID", "Employee ID", "Leave Type", "Start Date", "End Date", "Days Requested",
                "Manager Action", "Audit/System Status"]


class ApiError(Exception):
    def __init__(self, status, message, details=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.details = details


# ---------------------------------------------------------------- shared helpers

def get_employee(conn, eid):
    return one(conn.execute("SELECT * FROM employee WHERE employee_id=?", (eid,)))


def full_name(e):
    return ("%s %s" % (e["first_name"], e["last_name"])).strip() if e else "Unknown"


def require_actor(conn, actor_id):
    a = get_employee(conn, actor_id) if actor_id else None
    if not a:
        raise ApiError(401, "Choose a user (persona) first.")
    return a


def notify(conn, recipient_id, kind, title, message, request_id=None):
    if recipient_id:
        conn.execute("INSERT INTO notification(recipient_id,request_id,kind,title,message,created_at) VALUES(?,?,?,?,?,?)",
                     (recipient_id, request_id, kind, title, message, now_iso()))


def parse_date(v, field):
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except (ValueError, TypeError):
        raise ApiError(400, "%s must be a valid date (YYYY-MM-DD)." % field)


def request_row(conn, request_id):
    r = one(conn.execute(
        "SELECT r.*, t.name AS leave_type_name, t.requires_hrbp, e.first_name||' '||e.last_name AS employee_name,"
        " e.department, a.first_name||' '||a.last_name AS approver_name,"
        " m.first_name||' '||m.last_name AS manager_name, h.first_name||' '||h.last_name AS hrbp_name"
        " FROM leave_request r JOIN leave_type t ON t.code=r.leave_type JOIN employee e ON e.employee_id=r.employee_id"
        " LEFT JOIN employee a ON a.employee_id=r.approver_id LEFT JOIN employee m ON m.employee_id=r.manager_id"
        " LEFT JOIN employee h ON h.employee_id=r.hrbp_id WHERE r.request_id=?", (request_id,)))
    if not r:
        raise ApiError(404, "Request %s not found." % request_id)
    return r


class Tracer:
    """Records one agent run (a message sequence) for the Agent Monitor / swimlane view."""

    def __init__(self, conn, kind, actor_id, request_id=None):
        self.conn = conn
        n = conn.execute("SELECT COUNT(*) FROM agent_run").fetchone()[0] + 1
        self.run_id = "RUN-%05d" % n
        self.seq = 0
        self.request_id = request_id
        conn.execute("INSERT INTO agent_run(run_id,kind,request_id,actor_id,started_at) VALUES(?,?,?,?,?)",
                     (self.run_id, kind, request_id, actor_id, now_iso()))

    def step(self, step_ref, source, target, action, detail="", outcome="info"):
        self.seq += 1
        self.conn.execute(
            "INSERT INTO agent_event(run_id,seq,step_ref,source,target,action,detail,outcome,ts) VALUES(?,?,?,?,?,?,?,?,?)",
            (self.run_id, self.seq, step_ref, source, target, action, detail, outcome, now_iso()))

    def finish(self, outcome, summary, request_id=None):
        if request_id:
            self.request_id = request_id
        self.conn.execute("UPDATE agent_run SET outcome=?, summary=?, finished_at=?, request_id=? WHERE run_id=?",
                          (outcome, summary, now_iso(), self.request_id, self.run_id))


class _Txn:
    """BEGIN IMMEDIATE ... COMMIT under the process lock."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        LOCK.acquire()
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None or (exc_type is ApiError and getattr(exc, "commit", False)):
                self.conn.execute("COMMIT")
            else:
                self.conn.execute("ROLLBACK")
        finally:
            LOCK.release()
        return False


# ---------------------------------------------------------------- Rules Validation Agent

class RulesValidationAgent:
    @staticmethod
    def run(conn, tracer, employee_id, leave_type, start, end, today_, exclude_request_id=None, scope="full"):
        days, checks = rules.validate(conn, employee_id, leave_type, start, end, today_, exclude_request_id, scope)
        if tracer:
            for c in checks:
                tracer.step(c["step"], RVA, RVA, ("↻ " if c["step"] in ("3", "4", "5") else "") + c["name"],
                            c["message"], "pass" if c["passed"] else "fail")
        return days, checks, all(c["passed"] for c in checks)


# ---------------------------------------------------------------- Audit / File Agent

class AuditFileAgent:
    """Persists decisions to SQLite and mirrors the Leave Log to the flat file (CSV with the same
    columns as the workbook's 'Leave Log_Audit' sheet). Also refreshes the Employee_Database extract."""

    @staticmethod
    def leave_log_rows(conn):
        return rows(conn.execute(
            "SELECT r.request_id, r.employee_id, t.name AS leave_type, r.start_date, r.end_date, r.days,"
            " r.status, r.audit_status FROM leave_request r JOIN leave_type t ON t.code=r.leave_type"
            " ORDER BY CAST(SUBSTR(r.request_id,4) AS INTEGER)"))

    @staticmethod
    def employee_db_rows(conn):
        return rows(conn.execute(
            "SELECT e.employee_id, e.first_name, e.last_name, e.department,"
            " COALESCE(m.first_name||' '||m.last_name,'') AS manager_name, e.status,"
            " v.entitlement AS vac_init, c.entitlement AS cas_init, v.used AS vac_used, c.used AS cas_used"
            " FROM employee e LEFT JOIN employee m ON m.employee_id=e.manager_id"
            " LEFT JOIN v_leave_balance v ON v.employee_id=e.employee_id AND v.leave_type='VAC'"
            " LEFT JOIN v_leave_balance c ON c.employee_id=e.employee_id AND c.leave_type='CAS'"
            " WHERE e.role='employee' ORDER BY e.employee_id"))

    @staticmethod
    def leave_log_csv(conn):
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(FLAT_HEADERS)
        for r in AuditFileAgent.leave_log_rows(conn):
            w.writerow([r["request_id"], r["employee_id"], r["leave_type"], r["start_date"], r["end_date"],
                        _num(r["days"]), r["status"], r["audit_status"]])
        return buf.getvalue()

    @staticmethod
    def employee_db_csv(conn):
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["Employee ID", "First Name", "Last Name", "Department", "Manager Name", "Status",
                    "Initial Vacation Leave", "Initial Casual Leave", "Used Vacation", "Used Casual",
                    "Remaining Vacation", "Remaining Casual"])
        for r in AuditFileAgent.employee_db_rows(conn):
            w.writerow([r["employee_id"], r["first_name"], r["last_name"], r["department"], r["manager_name"],
                        r["status"], _num(r["vac_init"]), _num(r["cas_init"]), _num(r["vac_used"]), _num(r["cas_used"]),
                        _num(r["vac_init"] - r["vac_used"]), _num(r["cas_init"] - r["cas_used"])])
        return buf.getvalue()

    @staticmethod
    def sync_flat_files(conn):
        """Mark closed requests 'Saved to Flat File' and write the CSVs. If the file can't be written
        (for example it is open and locked in Excel), the marks are rolled back and the requests stay
        'Processing' until the next successful sync."""
        conn.execute("SAVEPOINT flatfile")
        conn.execute("UPDATE leave_request SET audit_status='Saved to Flat File' "
                     "WHERE status<>'Pending' AND audit_status<>'Saved to Flat File'")
        try:
            _atomic_write(flat_file_path(), AuditFileAgent.leave_log_csv(conn))
            _atomic_write(employee_flat_file_path(), AuditFileAgent.employee_db_csv(conn))
            conn.execute("RELEASE flatfile")
            return True, None
        except OSError as e:
            conn.execute("ROLLBACK TO flatfile")
            conn.execute("RELEASE flatfile")
            return False, str(e)

    @staticmethod
    def persist(conn, tracer, req, outcome_label, step_save, step_saved, step_notify, actor, extra_notify=()):
        """Steps 10-12 (approve) / 14-16 (reject) / C3-C4 (cancel)."""
        tracer.step(step_save, AFA, SQL, "Save %s Record" % outcome_label,
                    "leave_request %s -> %s; immutable ledger entry appended." % (req["request_id"], req["status"]), "ok")
        ok, err = AuditFileAgent.sync_flat_files(conn)
        tracer.step(step_save, AFA, FF, "Save %s Record" % outcome_label, os.path.basename(flat_file_path()), "ok")
        if ok:
            tracer.step(step_saved, FF, AFA, "Saved", "Audit/System Status = 'Saved to Flat File'", "ok")
        else:
            tracer.step(step_saved, FF, AFA, "Write failed - will retry", err, "fail")
            ledger(conn, "FLAT_FILE_WRITE_FAILED", req["request_id"], req["employee_id"], "SYSTEM", "system",
                   details={"error": err})
        title = "Leave %s" % req["status"]
        msg = "%s: %s leave %s to %s (%g day(s)) was %s." % (
            req["request_id"], req["leave_type_name"], req["start_date"], req["end_date"], req["days"],
            req["status"].lower())
        notify(conn, req["employee_id"], req["status"].lower(), title, msg, req["request_id"])
        for rid in extra_notify:
            if rid and rid != req["employee_id"]:
                notify(conn, rid, req["status"].lower(), title, msg, req["request_id"])
        tracer.step(step_notify, AFA, EMP, "Notification: Leave %s" % req["status"], msg, "ok")
        return ok


def _num(v):
    v = float(v or 0)
    return int(v) if v.is_integer() else round(v, 2)


def _atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


# ---------------------------------------------------------------- Leave Request Agent (apply)

class LeaveRequestAgent:
    @staticmethod
    def _inputs(conn, payload):
        lt_code = (payload.get("leave_type") or "").strip()
        lt = one(conn.execute("SELECT * FROM leave_type WHERE code=? OR name=?", (lt_code, lt_code)))
        if not lt:
            raise ApiError(400, "Choose a valid leave type.")
        start = parse_date(payload.get("start_date"), "Start date")
        end = parse_date(payload.get("end_date") or payload.get("start_date"), "End date")
        if end < start:
            raise ApiError(400, "End date cannot be before start date.")
        if (end - start).days > 366:
            raise ApiError(400, "A single request cannot span more than a year.")
        reason = (payload.get("reason") or "").strip()[:500]
        return lt, start, end, reason

    @staticmethod
    def precheck(conn, actor, payload):
        """Dry run: the Rules Validation Agent's verdict without submitting anything."""
        employee_id = payload.get("employee_id") or actor["employee_id"]
        lt, start, end, _ = LeaveRequestAgent._inputs(conn, payload)
        days, checks, passed = RulesValidationAgent.run(conn, None, employee_id, lt["code"], start, end, today(conn))
        emp = get_employee(conn, employee_id)
        chain = rules.route(conn, emp, lt) if emp else []
        return {"days": days, "checks": checks, "passed": passed,
                "route": [{"stage": s, "approver_id": a, "approver_name": full_name(get_employee(conn, a))} for s, a in chain]}

    @staticmethod
    def submit(conn, actor, payload, channel="web"):
        employee_id = payload.get("employee_id") or actor["employee_id"]
        if employee_id != actor["employee_id"]:
            raise ApiError(403, "You can only apply for your own leave.")
        if actor["role"] not in ("employee", "manager"):
            raise ApiError(403, "Only employees and managers apply for leave in this POC.")
        lt, start, end, reason = LeaveRequestAgent._inputs(conn, payload)
        with _Txn(conn):
            emp = get_employee(conn, employee_id)
            t = Tracer(conn, "submit", actor["employee_id"])
            t.step("1", EMP, LRA, "Submit Leave Request",
                   "%s, %s to %s via %s" % (lt["name"], start, end, channel))
            t.step("2", LRA, RVA, "Validate Request", "Run eligibility, balance, overlap and policy checks")
            days, checks, passed = RulesValidationAgent.run(conn, t, employee_id, lt["code"], start, end, today(conn))
            t.step("4", RVA, RVA, "♦ Validation Passed?", "Yes" if passed else "No",
                   "pass" if passed else "fail")
            if not passed:
                failed = [c for c in checks if not c["passed"]]
                t.step("6", RVA, EMP, "Validation Error (process ends)",
                       "; ".join(c["message"] for c in failed), "fail")
                notify(conn, employee_id, "validation_error", "Leave request not accepted",
                       "%s request for %s to %s failed: %s" % (lt["name"], start, end,
                                                               "; ".join(c["name"] for c in failed)))
                ledger(conn, "VALIDATION_FAILED", None, employee_id, actor["employee_id"], actor["role"],
                       details={"run_id": t.run_id, "leave_type": lt["code"], "start": start.isoformat(),
                                "end": end.isoformat(), "failed": [c["id"] for c in failed]})
                t.finish("validation_failed", "Rejected by Rules Validation Agent: " +
                         ", ".join(c["name"] for c in failed))
                return {"ok": False, "run_id": t.run_id, "days": days, "checks": checks,
                        "message": "Validation failed. The request was not submitted."}

            t.step("7", RVA, LRA, "Passed", "All %d checks passed" % len(checks), "pass")
            chain = rules.route(conn, emp, lt)
            stage, approver = chain[0]
            hrbp_id = next((a for s, a in chain if s == "HRBP"), None)
            n = conn.execute("SELECT COALESCE(MAX(CAST(SUBSTR(request_id,4) AS INTEGER)),0) FROM leave_request "
                             "WHERE request_id LIKE 'REQ%'").fetchone()[0] + 1
            rid = "REQ%03d" % n
            conn.execute(
                "INSERT INTO leave_request(request_id,employee_id,leave_type,start_date,end_date,days,reason,status,"
                "stage,approver_id,manager_id,hrbp_id,audit_status,applied_on,channel) "
                "VALUES(?,?,?,?,?,?,?,'Pending',?,?,?,?,'Processing',?,?)",
                (rid, employee_id, lt["code"], start.isoformat(), end.isoformat(), days, reason, stage, approver,
                 emp["manager_id"], hrbp_id, now_iso(), channel))
            ledger(conn, "SUBMITTED", rid, employee_id, actor["employee_id"], actor["role"], None, "Pending",
                   {"leave_type": lt["code"], "start": start.isoformat(), "end": end.isoformat(), "days": days,
                    "route": [s for s, _ in chain], "run_id": t.run_id})
            target = MAA if stage == "Manager" else HRBP
            route_txt = " -> ".join("%s (%s)" % (s, full_name(get_employee(conn, a))) for s, a in chain)
            t.step("8", LRA, target, "Request Approval", "%s routed: %s" % (rid, route_txt), "ok")
            t.step("P", AFA, SQL, "Record Pending Request",
                   "%s saved with Manager Action 'Pending', Audit/System Status 'Processing'" % rid, "ok")
            AuditFileAgent.sync_flat_files(conn)
            t.step("P", AFA, FF, "Append to Leave Log", "Flat file row %s = Pending / Processing" % rid, "ok")
            notify(conn, approver, "approval_needed", "Approval needed: %s" % rid,
                   "%s requested %s leave %s to %s (%g day(s))." % (full_name(emp), lt["name"], start, end, days), rid)
            notify(conn, employee_id, "submitted", "Request %s submitted" % rid,
                   "Your %s leave %s to %s is pending %s approval." % (lt["name"], start, end, stage), rid)
            t.finish("submitted", "%s submitted, awaiting %s" % (rid, route_txt), rid)
            return {"ok": True, "run_id": t.run_id, "request_id": rid, "days": days, "checks": checks,
                    "route": [s for s, _ in chain],
                    "message": "%s submitted and routed to %s." % (rid, route_txt)}


# ---------------------------------------------------------------- Manager Approval Agent (+ HRBP stage)

class ApprovalAgent:
    @staticmethod
    def decide(conn, actor, request_id, decision, comment=""):
        decision = (decision or "").lower()
        if decision not in ("approve", "reject"):
            raise ApiError(400, "Decision must be 'approve' or 'reject'.")
        comment = (comment or "").strip()[:500]
        if decision == "reject" and not comment:
            raise ApiError(400, "Please give a reason when rejecting.")
        with _Txn(conn):
            req = request_row(conn, request_id)
            if req["status"] != "Pending":
                raise ApiError(409, "%s is already %s." % (request_id, req["status"]))
            stage = req["stage"]
            if stage == "Manager" and actor["employee_id"] != req["approver_id"]:
                raise ApiError(403, "Only %s (the direct manager) can decide on %s." % (req["approver_name"], request_id))
            if stage == "HRBP" and actor["role"] != "hrbp":
                raise ApiError(403, "%s is waiting for HRBP approval." % request_id)
            lane = MAA if stage == "Manager" else HRBP
            t = Tracer(conn, "decision", actor["employee_id"], request_id)
            t.step("2", LRA if stage == "Manager" else MAA, lane, "Review Request",
                   "%s reviewing %s (%s stage)" % (full_name(actor), request_id, stage))
            t.step("5", lane, lane, "♦ %s Decision" % ("Manager" if stage == "Manager" else "HRBP"),
                   decision.capitalize() + (": " + comment if comment else ""))
            ts = now_iso()

            if decision == "approve":
                # Re-check state-dependent rules right before the write commits.
                _, checks, ok = RulesValidationAgent.run(
                    conn, t, req["employee_id"], req["leave_type"], date.fromisoformat(req["start_date"]),
                    date.fromisoformat(req["end_date"]), today(conn), exclude_request_id=request_id, scope="decision")
                if not ok:
                    failed = [c for c in checks if not c["passed"]]
                    t.step("R", lane, lane, "Approval blocked", "; ".join(c["message"] for c in failed), "fail")
                    t.finish("blocked", "Approval blocked by re-validation", request_id)
                    err = ApiError(409, "Cannot approve: " + "; ".join(c["message"] for c in failed),
                                   {"checks": checks, "run_id": t.run_id})
                    err.commit = True  # keep the trace of the blocked attempt
                    raise err
                col = "manager" if stage == "Manager" else "hrbp"
                if stage == "Manager" and req["hrbp_id"]:
                    conn.execute("UPDATE leave_request SET stage='HRBP', approver_id=?, manager_decision='Approved',"
                                 " manager_comment=?, manager_decided_on=? WHERE request_id=?",
                                 (req["hrbp_id"], comment, ts, request_id))
                    ledger(conn, "MANAGER_APPROVED", request_id, req["employee_id"], actor["employee_id"], actor["role"],
                           "Pending", "Pending", {"next_stage": "HRBP", "comment": comment})
                    t.step("8H", MAA, HRBP, "Request HRBP Approval",
                           "%s is %s leave (requires_hrbp); manager approved, routed to %s" % (
                               request_id, req["leave_type_name"], req["hrbp_name"]), "ok")
                    t.step("P", AFA, SQL, "Record Stage Change", "Stage Manager -> HRBP, still Pending", "ok")
                    notify(conn, req["hrbp_id"], "approval_needed", "HRBP approval needed: %s" % request_id,
                           "%s's %s leave %s to %s was approved by the manager." % (
                               req["employee_name"], req["leave_type_name"], req["start_date"], req["end_date"]), request_id)
                    notify(conn, req["employee_id"], "stage_advanced", "%s approved by manager" % request_id,
                           "Your %s leave is now with the HRBP for final approval." % req["leave_type_name"], request_id)
                    t.finish("advanced", "Manager approved; awaiting HRBP", request_id)
                    return {"ok": True, "status": "Pending", "stage": "HRBP", "run_id": t.run_id,
                            "message": "%s approved at manager stage and sent to the HRBP." % request_id}
                conn.execute("UPDATE leave_request SET status='Approved', stage='Closed', %s_decision='Approved',"
                             " %s_comment=?, %s_decided_on=?, decided_on=? WHERE request_id=?" % (col, col, col),
                             (comment, ts, ts, request_id))
                ledger(conn, "APPROVED", request_id, req["employee_id"], actor["employee_id"], actor["role"],
                       "Pending", "Approved", {"stage": stage, "comment": comment})
                t.step("9", lane, AFA, "Approve Request", comment or "Approved", "pass")
                req = request_row(conn, request_id)
                AuditFileAgent.persist(conn, t, req, "Approved", "10", "11", "12", actor,
                                       extra_notify=[req["manager_id"]] if stage == "HRBP" else [])
                t.finish("approved", "%s approved" % request_id, request_id)
                return {"ok": True, "status": "Approved", "run_id": t.run_id, "message": "%s approved." % request_id}

            col = "manager" if stage == "Manager" else "hrbp"
            conn.execute("UPDATE leave_request SET status='Rejected', stage='Closed', %s_decision='Rejected',"
                         " %s_comment=?, %s_decided_on=?, decided_on=? WHERE request_id=?" % (col, col, col),
                         (comment, ts, ts, request_id))
            ledger(conn, "REJECTED", request_id, req["employee_id"], actor["employee_id"], actor["role"],
                   "Pending", "Rejected", {"stage": stage, "comment": comment})
            t.step("13", lane, AFA, "Reject Request", comment, "fail")
            req = request_row(conn, request_id)
            AuditFileAgent.persist(conn, t, req, "Rejection", "14", "15", "16", actor,
                                   extra_notify=[req["manager_id"]] if stage == "HRBP" else [])
            t.finish("rejected", "%s rejected" % request_id, request_id)
            return {"ok": True, "status": "Rejected", "run_id": t.run_id, "message": "%s rejected." % request_id}


# ---------------------------------------------------------------- Cancel Agent

class CancelAgent:
    @staticmethod
    def cancel(conn, actor, request_id, reason=""):
        with _Txn(conn):
            req = request_row(conn, request_id)
            if actor["employee_id"] != req["employee_id"] and actor["role"] != "admin":
                raise ApiError(403, "Only the employee (or HR admin) can cancel this request.")
            if req["status"] == "Approved":
                if date.fromisoformat(req["start_date"]) <= today(conn):
                    raise ApiError(409, "Leave that has already started cannot be cancelled.")
            elif req["status"] != "Pending":
                raise ApiError(409, "%s is %s and cannot be cancelled." % (request_id, req["status"]))
            prev = req["status"]
            t = Tracer(conn, "cancel", actor["employee_id"], request_id)
            t.step("C1", EMP, LRA, "Cancel Request", reason or "No reason given")
            t.step("C2", LRA, AFA, "Log Cancellation", "%s was %s; %g day(s) released back to balance" % (
                request_id, prev, req["days"]), "ok")
            conn.execute("UPDATE leave_request SET status='Cancelled', stage='Closed', cancelled_on=?, cancel_reason=?,"
                         " decided_on=COALESCE(decided_on, ?) WHERE request_id=?",
                         (now_iso(), reason[:500], now_iso(), request_id))
            ledger(conn, "CANCELLED", request_id, req["employee_id"], actor["employee_id"], actor["role"],
                   prev, "Cancelled", {"reason": reason})
            req = request_row(conn, request_id)
            AuditFileAgent.persist(conn, t, req, "Cancellation", "C3", "C3", "C4", actor,
                                   extra_notify=[req["approver_id"] if prev == "Pending" else req["manager_id"]])
            t.finish("cancelled", "%s cancelled (was %s)" % (request_id, prev), request_id)
            return {"ok": True, "status": "Cancelled", "run_id": t.run_id, "message": "%s cancelled." % request_id}


# ---------------------------------------------------------------- Accrual Agent

class AccrualAgent:
    @staticmethod
    def adjust(conn, actor, employee_id, leave_type, days, reason):
        if actor["role"] != "admin":
            raise ApiError(403, "Only HR admin can post accruals.")
        try:
            days = float(days)
        except (TypeError, ValueError):
            raise ApiError(400, "Days must be a number.")
        if days == 0 or abs(days) > 60:
            raise ApiError(400, "Adjustment must be non-zero and at most 60 days.")
        if not (reason or "").strip():
            raise ApiError(400, "A reason is required for every balance adjustment.")
        with _Txn(conn):
            b = rules.balance_row(conn, employee_id, leave_type)
            if not b:
                raise ApiError(404, "No %s balance for %s." % (leave_type, employee_id))
            if b["entitlement"] + days < b["used"] + b["pending"]:
                raise ApiError(409, "Adjustment would leave the balance below days already used or pending.")
            t = Tracer(conn, "accrual", actor["employee_id"])
            t.step("A1", AFA, SQL, "Post Accrual", "%s %s %+g day(s): %s" % (employee_id, leave_type, days, reason), "ok")
            conn.execute("UPDATE leave_balance SET adjustments=adjustments+? WHERE employee_id=? AND leave_type=?",
                         (days, employee_id, leave_type))
            ledger(conn, "BALANCE_ADJUSTED", None, employee_id, actor["employee_id"], actor["role"],
                   details={"leave_type": leave_type, "days": days, "reason": reason})
            AuditFileAgent.sync_flat_files(conn)
            t.step("A2", AFA, FF, "Refresh Employee_Database extract", "Remaining balances recalculated", "ok")
            notify(conn, employee_id, "accrual", "Leave balance adjusted",
                   "%+g %s day(s): %s" % (days, b["leave_type_name"], reason))
            t.finish("ok", "Accrual %+g %s for %s" % (days, leave_type, employee_id))
            return {"ok": True, "run_id": t.run_id, "balance": rules.balance_row(conn, employee_id, leave_type)}


# ---------------------------------------------------------------- Read agents

class BalanceAgent:
    @staticmethod
    def balances(conn, employee_id):
        out = rows(conn.execute(
            "SELECT v.*, t.category, t.requires_hrbp, t.notice_days, t.max_consecutive FROM v_leave_balance v "
            "JOIN leave_type t ON t.code=v.leave_type WHERE v.employee_id=? AND t.active=1 ORDER BY t.rowid",
            (employee_id,)))
        for b in out:
            b["remaining"] = b["entitlement"] - b["used"]
            b["available"] = b["remaining"] - b["pending"]
        return out


class StatusAgent:
    @staticmethod
    def list(conn, employee_id=None, approver_id=None, status=None, stage=None, department=None, manager_id=None):
        q = ("SELECT r.*, t.name AS leave_type_name, t.requires_hrbp, e.first_name||' '||e.last_name AS employee_name,"
             " e.department, a.first_name||' '||a.last_name AS approver_name FROM leave_request r"
             " JOIN leave_type t ON t.code=r.leave_type JOIN employee e ON e.employee_id=r.employee_id"
             " LEFT JOIN employee a ON a.employee_id=r.approver_id WHERE 1=1")
        p = []
        for col, val in (("r.employee_id", employee_id), ("r.approver_id", approver_id), ("r.status", status),
                         ("r.stage", stage), ("e.department", department), ("e.manager_id", manager_id)):
            if val:
                q += " AND %s=?" % col
                p.append(val)
        q += " ORDER BY r.applied_on DESC, r.request_id DESC"
        return rows(conn.execute(q, p))

    @staticmethod
    def detail(conn, request_id):
        r = request_row(conn, request_id)
        r["ledger"] = rows(conn.execute("SELECT * FROM audit_ledger WHERE request_id=? ORDER BY entry_id", (request_id,)))
        for l in r["ledger"]:
            l["details"] = json.loads(l["details"] or "{}")
        runs = rows(conn.execute("SELECT r.*, a.first_name||' '||a.last_name AS actor_name FROM agent_run r"
                                 " LEFT JOIN employee a ON a.employee_id=r.actor_id WHERE r.request_id=? ORDER BY r.run_id",
                                 (request_id,)))
        for run in runs:
            run["events"] = rows(conn.execute("SELECT * FROM agent_event WHERE run_id=? ORDER BY seq", (run["run_id"],)))
        r["runs"] = runs
        r["balance"] = rules.balance_row(conn, r["employee_id"], r["leave_type"])
        # Team context for the approver: who else in the same team is off on these dates
        emp = get_employee(conn, r["employee_id"])
        r["team_overlaps"] = rows(conn.execute(
            "SELECT r.request_id, r.start_date, r.end_date, r.status, e.first_name||' '||e.last_name AS employee_name"
            " FROM leave_request r JOIN employee e ON e.employee_id=r.employee_id"
            " WHERE e.manager_id IS ? AND r.employee_id<>? AND r.status IN ('Pending','Approved')"
            " AND r.start_date<=? AND r.end_date>=?",
            (emp["manager_id"], r["employee_id"], r["end_date"], r["start_date"]))) if emp else []
        if r["status"] == "Pending":
            _, checks = rules.validate(conn, r["employee_id"], r["leave_type"], date.fromisoformat(r["start_date"]),
                                       date.fromisoformat(r["end_date"]), today(conn), request_id, "decision")
            r["live_checks"] = checks
        return r


class TeamCalendarAgent:
    @staticmethod
    def month(conn, month, manager_id=None, department=None):
        try:
            y, m = [int(x) for x in month.split("-")]
            first = date(y, m, 1)
        except (ValueError, AttributeError):
            t = today(conn)
            y, m, first = t.year, t.month, date(t.year, t.month, 1)
        last = date(y, m, calendar.monthrange(y, m)[1])
        q = ("SELECT employee_id, first_name||' '||last_name AS name, department FROM employee "
             "WHERE role IN ('employee','manager')")
        p = []
        if manager_id:
            q += " AND (manager_id=? OR employee_id=?)"
            p += [manager_id, manager_id]
        if department:
            q += " AND department=?"
            p.append(department)
        people = rows(conn.execute(q + " ORDER BY department, employee_id", p))
        ids = [x["employee_id"] for x in people]
        reqs = []
        if ids:
            reqs = rows(conn.execute(
                "SELECT r.request_id, r.employee_id, r.start_date, r.end_date, r.status, r.days, t.name AS leave_type_name"
                " FROM leave_request r JOIN leave_type t ON t.code=r.leave_type WHERE r.status IN ('Pending','Approved')"
                " AND r.start_date<=? AND r.end_date>=? AND r.employee_id IN (%s)" % ",".join("?" * len(ids)),
                [last.isoformat(), first.isoformat()] + ids))
        q = "SELECT * FROM blackout WHERE start_date<=? AND end_date>=?"
        p = [last.isoformat(), first.isoformat()]
        if department:
            q += " AND department IN ('All', ?)"
            p.append(department)
        blackouts = rows(conn.execute(q, p))
        return {"month": "%04d-%02d" % (y, m), "first": first.isoformat(), "last": last.isoformat(),
                "today": today(conn).isoformat(), "people": people, "requests": reqs, "blackouts": blackouts}


class ReportingAgent:
    @staticmethod
    def summary(conn, manager_id=None):
        f, p = "", []
        if manager_id:
            f, p = " AND e.manager_id=?", [manager_id]
        base = " FROM leave_request r JOIN employee e ON e.employee_id=r.employee_id JOIN leave_type t ON t.code=r.leave_type WHERE 1=1" + f
        by_status = rows(conn.execute("SELECT r.status, COUNT(*) n, SUM(r.days) days" + base + " GROUP BY r.status", p))
        by_type = rows(conn.execute("SELECT t.name leave_type, r.status, COUNT(*) n, SUM(r.days) days" + base +
                                    " GROUP BY t.name, r.status ORDER BY t.name", p))
        by_dept = rows(conn.execute("SELECT e.department, COUNT(*) n, SUM(CASE WHEN r.status='Approved' THEN r.days ELSE 0 END) approved_days,"
                                    " SUM(CASE WHEN r.status='Pending' THEN 1 ELSE 0 END) pending" + base +
                                    " GROUP BY e.department ORDER BY approved_days DESC", p))
        turnaround = one(conn.execute(
            "SELECT ROUND(AVG(julianday(r.decided_on)-julianday(r.applied_on))*24,1) hours, COUNT(*) n" + base +
            " AND r.status IN ('Approved','Rejected') AND r.channel<>'seed'", p))
        failures = rows(conn.execute(
            "SELECT e.action rule, COUNT(*) n FROM agent_event e JOIN agent_run r ON r.run_id=e.run_id"
            " WHERE r.kind='submit' AND e.outcome='fail' AND e.source=e.target AND e.action NOT LIKE '♦%'"
            " GROUP BY e.action ORDER BY n DESC"))
        low = rows(conn.execute(
            "SELECT v.employee_id, e.first_name||' '||e.last_name name, v.leave_type_name,"
            " v.entitlement-v.used-v.pending available FROM v_leave_balance v JOIN employee e ON e.employee_id=v.employee_id"
            " WHERE e.role='employee' AND v.leave_type IN ('VAC','CAS')" + (" AND e.manager_id=?" if manager_id else "") +
            " ORDER BY available ASC LIMIT 6", p))
        runs = one(conn.execute("SELECT COUNT(*) n, SUM(kind='submit') submits,"
                                " SUM(outcome='validation_failed') failed FROM agent_run"))
        return {"by_status": by_status, "by_type": by_type, "by_department": by_dept, "turnaround": turnaround,
                "validation_failures": failures, "low_balances": low, "runs": runs}

    @staticmethod
    def statement(conn, employee_id):
        emp = get_employee(conn, employee_id)
        if not emp:
            raise ApiError(404, "Employee not found.")
        return {"employee": emp, "balances": BalanceAgent.balances(conn, employee_id),
                "requests": StatusAgent.list(conn, employee_id=employee_id),
                "ledger": rows(conn.execute("SELECT * FROM audit_ledger WHERE employee_id=? ORDER BY entry_id DESC",
                                            (employee_id,)))}


# ---------------------------------------------------------------- Admin operations (HR admin)

class AdminAgent:
    TYPE_FIELDS = {"annual_entitlement": float, "carry_forward_cap": float, "notice_days": int,
                   "max_consecutive": int, "requires_hrbp": int, "min_service_months": int, "backdate_days": int,
                   "blackout_applies": int, "active": int}

    @staticmethod
    def _require(actor):
        if actor["role"] != "admin":
            raise ApiError(403, "HR admin only.")

    @staticmethod
    def set_status(conn, actor, employee_id, status):
        AdminAgent._require(actor)
        if status not in ("Active", "Inactive"):
            raise ApiError(400, "Status must be Active or Inactive.")
        with _Txn(conn):
            e = get_employee(conn, employee_id)
            if not e:
                raise ApiError(404, "Employee not found.")
            conn.execute("UPDATE employee SET status=? WHERE employee_id=?", (status, employee_id))
            ledger(conn, "EMPLOYEE_STATUS_CHANGED", None, employee_id, actor["employee_id"], "admin",
                   e["status"], status)
            AuditFileAgent.sync_flat_files(conn)
        return {"ok": True}

    @staticmethod
    def update_leave_type(conn, actor, code, payload):
        AdminAgent._require(actor)
        sets, vals = [], []
        for k, cast in AdminAgent.TYPE_FIELDS.items():
            if k in payload:
                try:
                    v = cast(payload[k])
                except (TypeError, ValueError):
                    raise ApiError(400, "%s must be a number." % k)
                if v < 0:
                    raise ApiError(400, "%s cannot be negative." % k)
                sets.append("%s=?" % k)
                vals.append(v)
        if not sets:
            raise ApiError(400, "Nothing to update.")
        with _Txn(conn):
            before = one(conn.execute("SELECT * FROM leave_type WHERE code=?", (code,)))
            if not before:
                raise ApiError(404, "Leave type not found.")
            conn.execute("UPDATE leave_type SET %s WHERE code=?" % ", ".join(sets), vals + [code])
            ledger(conn, "POLICY_CHANGED", actor_id=actor["employee_id"], actor_role="admin",
                   details={"leave_type": code, "changes": {k: payload[k] for k in AdminAgent.TYPE_FIELDS if k in payload}})
        return {"ok": True}

    @staticmethod
    def add_blackout(conn, actor, payload):
        AdminAgent._require(actor)
        name = (payload.get("name") or "").strip()
        if not name:
            raise ApiError(400, "Name is required.")
        s = parse_date(payload.get("start_date"), "Start date")
        e = parse_date(payload.get("end_date"), "End date")
        if e < s:
            raise ApiError(400, "End date cannot be before start date.")
        dept = (payload.get("department") or "All").strip() or "All"
        with _Txn(conn):
            conn.execute("INSERT INTO blackout(name,start_date,end_date,department) VALUES(?,?,?,?)",
                         (name, s.isoformat(), e.isoformat(), dept))
            ledger(conn, "BLACKOUT_ADDED", actor_id=actor["employee_id"], actor_role="admin",
                   details={"name": name, "start": s.isoformat(), "end": e.isoformat(), "department": dept})
        return {"ok": True}

    @staticmethod
    def delete_blackout(conn, actor, bid):
        AdminAgent._require(actor)
        with _Txn(conn):
            b = one(conn.execute("SELECT * FROM blackout WHERE id=?", (bid,)))
            if not b:
                raise ApiError(404, "Blackout not found.")
            conn.execute("DELETE FROM blackout WHERE id=?", (bid,))
            ledger(conn, "BLACKOUT_REMOVED", actor_id=actor["employee_id"], actor_role="admin", details=b)
        return {"ok": True}

    @staticmethod
    def update_settings(conn, actor, payload):
        AdminAgent._require(actor)
        with _Txn(conn):
            if "day_count_mode" in payload:
                if payload["day_count_mode"] not in ("calendar", "working"):
                    raise ApiError(400, "day_count_mode must be calendar or working.")
                set_setting(conn, "day_count_mode", payload["day_count_mode"])
            if "as_of_date" in payload:
                v = (payload["as_of_date"] or "").strip()
                if v:
                    parse_date(v, "As-of date")
                set_setting(conn, "as_of_date", v)
            ledger(conn, "SETTINGS_CHANGED", actor_id=actor["employee_id"], actor_role="admin", details=payload)
        return {"ok": True}
