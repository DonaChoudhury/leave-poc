"""Persistence layer (SQLite).

Owns transactional state AND employee/org master data, so nothing depends on an ERP.
Schema follows the deck (employee, leave_type, leave_balance, leave_request) plus the
supporting tables the workflow needs: an immutable audit ledger, agent trace,
notifications, blackout windows and settings.
"""
import csv
import json
import os
import sqlite3
import threading
from datetime import date, datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("LEAVE_DATA_DIR", os.path.join(ROOT, "data"))
SEED_DIR = os.path.join(ROOT, "data", "seed")

# One process-wide lock: SQLite plus a flat file are written together, so writes are serialised.
LOCK = threading.RLock()

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS employee (
    employee_id  TEXT PRIMARY KEY,
    first_name   TEXT NOT NULL,
    last_name    TEXT NOT NULL,
    department   TEXT NOT NULL,
    manager_id   TEXT REFERENCES employee(employee_id),
    role         TEXT NOT NULL CHECK (role IN ('employee','manager','hrbp','admin')),
    title        TEXT,
    join_date    TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('Active','Inactive'))
);

CREATE TABLE IF NOT EXISTS leave_type (
    code                TEXT PRIMARY KEY,
    name                TEXT NOT NULL UNIQUE,
    category            TEXT NOT NULL CHECK (category IN ('Standard','Special')),
    annual_entitlement  REAL NOT NULL,
    carry_forward_cap   REAL NOT NULL DEFAULT 0,
    notice_days         INTEGER NOT NULL DEFAULT 0,
    max_consecutive     INTEGER NOT NULL DEFAULT 0,
    requires_hrbp       INTEGER NOT NULL DEFAULT 0,
    min_service_months  INTEGER NOT NULL DEFAULT 0,
    backdate_days       INTEGER NOT NULL DEFAULT 0,
    blackout_applies    INTEGER NOT NULL DEFAULT 1,
    active              INTEGER NOT NULL DEFAULT 1,
    description         TEXT
);

-- accrued = entitlement granted for the period; adjustments = Accrual Agent credits/debits.
-- used / pending / available are derived in v_leave_balance (same logic as the workbook's SUMIFS).
CREATE TABLE IF NOT EXISTS leave_balance (
    employee_id      TEXT NOT NULL REFERENCES employee(employee_id),
    leave_type       TEXT NOT NULL REFERENCES leave_type(code),
    accrued          REAL NOT NULL,
    carried_forward  REAL NOT NULL DEFAULT 0,
    adjustments      REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (employee_id, leave_type)
);

CREATE TABLE IF NOT EXISTS leave_request (
    request_id          TEXT PRIMARY KEY,
    employee_id         TEXT NOT NULL REFERENCES employee(employee_id),
    leave_type          TEXT NOT NULL REFERENCES leave_type(code),
    start_date          TEXT NOT NULL,
    end_date            TEXT NOT NULL,
    days                REAL NOT NULL,
    reason              TEXT,
    status              TEXT NOT NULL CHECK (status IN ('Pending','Approved','Rejected','Cancelled')),
    stage               TEXT NOT NULL CHECK (stage IN ('Manager','HRBP','Closed')),
    approver_id         TEXT REFERENCES employee(employee_id),
    manager_id          TEXT,
    hrbp_id             TEXT,
    manager_decision    TEXT,
    manager_comment     TEXT,
    manager_decided_on  TEXT,
    hrbp_decision       TEXT,
    hrbp_comment        TEXT,
    hrbp_decided_on     TEXT,
    audit_status        TEXT NOT NULL CHECK (audit_status IN ('Processing','Saved to Flat File')),
    applied_on          TEXT NOT NULL,
    decided_on          TEXT,
    cancelled_on        TEXT,
    cancel_reason       TEXT,
    channel             TEXT NOT NULL DEFAULT 'web'
);
CREATE INDEX IF NOT EXISTS ix_req_emp ON leave_request(employee_id, status);
CREATE INDEX IF NOT EXISTS ix_req_approver ON leave_request(approver_id, status);

-- Immutable ledger: every state change is appended here and can never be edited or deleted.
CREATE TABLE IF NOT EXISTS audit_ledger (
    entry_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    request_id   TEXT,
    employee_id  TEXT,
    event        TEXT NOT NULL,
    actor_id     TEXT,
    actor_role   TEXT,
    from_status  TEXT,
    to_status    TEXT,
    details      TEXT
);
CREATE TRIGGER IF NOT EXISTS trg_ledger_no_update BEFORE UPDATE ON audit_ledger
BEGIN SELECT RAISE(ABORT, 'audit_ledger is immutable'); END;
CREATE TRIGGER IF NOT EXISTS trg_ledger_no_delete BEFORE DELETE ON audit_ledger
BEGIN SELECT RAISE(ABORT, 'audit_ledger is immutable'); END;

CREATE TABLE IF NOT EXISTS agent_run (
    run_id       TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    request_id   TEXT,
    actor_id     TEXT,
    outcome      TEXT,
    summary      TEXT,
    started_at   TEXT NOT NULL,
    finished_at  TEXT
);

CREATE TABLE IF NOT EXISTS agent_event (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id    TEXT NOT NULL REFERENCES agent_run(run_id),
    seq       INTEGER NOT NULL,
    step_ref  TEXT,
    source    TEXT NOT NULL,
    target    TEXT NOT NULL,
    action    TEXT NOT NULL,
    detail    TEXT,
    outcome   TEXT NOT NULL DEFAULT 'info',
    ts        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_event_run ON agent_event(run_id, seq);

CREATE TABLE IF NOT EXISTS notification (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient_id  TEXT NOT NULL,
    request_id    TEXT,
    kind          TEXT NOT NULL,
    title         TEXT NOT NULL,
    message       TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    is_read       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS blackout (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    department  TEXT NOT NULL DEFAULT 'All'
);

CREATE TABLE IF NOT EXISTS setting (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

CREATE VIEW IF NOT EXISTS v_leave_balance AS
SELECT b.employee_id,
       b.leave_type,
       t.name AS leave_type_name,
       b.accrued,
       b.carried_forward,
       b.adjustments,
       b.accrued + b.carried_forward + b.adjustments AS entitlement,
       COALESCE((SELECT SUM(r.days) FROM leave_request r
                 WHERE r.employee_id = b.employee_id AND r.leave_type = b.leave_type
                   AND r.status = 'Approved'), 0) AS used,
       COALESCE((SELECT SUM(r.days) FROM leave_request r
                 WHERE r.employee_id = b.employee_id AND r.leave_type = b.leave_type
                   AND r.status = 'Pending'), 0) AS pending
FROM leave_balance b JOIN leave_type t ON t.code = b.leave_type;
"""


def db_path():
    return os.path.join(DATA_DIR, "leave_poc.sqlite")


def flat_file_path():
    return os.path.join(DATA_DIR, "leave_flat_file.csv")


def employee_flat_file_path():
    return os.path.join(DATA_DIR, "employee_database.csv")


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(db_path(), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def now_iso():
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def rows(cur):
    return [dict(r) for r in cur.fetchall()]


def one(cur):
    r = cur.fetchone()
    return dict(r) if r else None


def get_setting(conn, key, default=None):
    r = conn.execute("SELECT value FROM setting WHERE key=?", (key,)).fetchone()
    return r["value"] if r and r["value"] is not None else default


def set_setting(conn, key, value):
    conn.execute("INSERT INTO setting(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


def today(conn):
    """Business date. HR admin can pin an 'as of' date for demos; otherwise the system date."""
    v = get_setting(conn, "as_of_date", "")
    if v:
        try:
            return date.fromisoformat(v)
        except ValueError:
            pass
    return date.today()


def ledger(conn, event, request_id=None, employee_id=None, actor_id=None, actor_role=None,
           from_status=None, to_status=None, details=None):
    conn.execute(
        "INSERT INTO audit_ledger(ts,request_id,employee_id,event,actor_id,actor_role,from_status,to_status,details)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (now_iso(), request_id, employee_id, event, actor_id, actor_role, from_status, to_status,
         json.dumps(details or {}, default=str)))


# ---------------------------------------------------------------- seeding

def _split_name(full):
    parts = full.strip().split(" ", 1)
    return parts[0], (parts[1] if len(parts) > 1 else "")


def initialise(reset=False):
    """Create schema and seed from data/seed (workbook extracts + POC supplement) if empty."""
    with LOCK:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = connect()
        try:
            if reset:
                # Drop objects in place rather than deleting the file (safer on Windows file locks).
                # DROP TABLE does not fire the ledger's no-delete trigger.
                conn.execute("PRAGMA foreign_keys = OFF")
                objs = conn.execute("SELECT type, name FROM sqlite_master WHERE type IN ('view','table') "
                                    "AND name NOT LIKE 'sqlite_%'").fetchall()
                for o in sorted(objs, key=lambda o: o["type"] != "view"):
                    conn.execute("DROP %s IF EXISTS %s" % (o["type"].upper(), o["name"]))
                conn.execute("DELETE FROM sqlite_sequence") if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone() else None
                conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(SCHEMA)
            if conn.execute("SELECT COUNT(*) FROM employee").fetchone()[0] == 0:
                _seed(conn)
        finally:
            conn.close()
    # the flat files mirror the DB from the start
    from . import agents  # local import to avoid a cycle
    conn = connect()
    try:
        with LOCK:
            agents.AuditFileAgent.sync_flat_files(conn)
    finally:
        conn.close()


def _seed(conn):
    with open(os.path.join(SEED_DIR, "poc_supplement.json"), encoding="utf-8") as f:
        sup = json.load(f)
    conn.execute("BEGIN")
    try:
        for t in sup["leave_types"]:
            conn.execute(
                "INSERT INTO leave_type(code,name,category,annual_entitlement,carry_forward_cap,notice_days,"
                "max_consecutive,requires_hrbp,min_service_months,backdate_days,blackout_applies,active,description)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?)",
                (t["code"], t["name"], t["category"], t["annual_entitlement"], t["carry_forward_cap"],
                 t["notice_days"], t["max_consecutive"], t["requires_hrbp"], t["min_service_months"],
                 t["backdate_days"], t["blackout_applies"], t["description"]))
        types = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM leave_type")}
        name_to_code = {t["name"]: c for c, t in types.items()}

        mgr_by_name = {}
        for m in sup["managers"]:
            fn, ln = _split_name(m["name"])
            conn.execute("INSERT INTO employee VALUES(?,?,?,?,NULL,'manager',?,?,'Active')",
                         (m["employee_id"], fn, ln, m["department"], m["title"], m["join_date"]))
            mgr_by_name[m["name"]] = m["employee_id"]
        for key, role in (("hrbp", "hrbp"), ("admin", "admin")):
            p = sup[key]
            fn, ln = _split_name(p["name"])
            conn.execute("INSERT INTO employee VALUES(?,?,?,?,NULL,?,?,?,'Active')",
                         (p["employee_id"], fn, ln, p["department"], role, p["title"], p["join_date"]))

        # Employees: straight from the workbook's Employee_Database sheet
        with open(os.path.join(SEED_DIR, "employee_database.csv"), newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                eid = r["Employee ID"].strip()
                mname = r["Manager Name"].strip()
                if mname not in mgr_by_name:  # unknown manager in the sheet -> create one on the fly
                    mid = "MGR%03d" % (len(mgr_by_name) + 1)
                    fn, ln = _split_name(mname)
                    conn.execute("INSERT INTO employee VALUES(?,?,?,?,NULL,'manager','Manager','2015-01-01','Active')",
                                 (mid, fn, ln, "Management"))
                    mgr_by_name[mname] = mid
                conn.execute("INSERT INTO employee VALUES(?,?,?,?,?,'employee',?,?,?)",
                             (eid, r["First Name"], r["Last Name"], r["Department"], mgr_by_name[mname],
                              r["Department"] + " Associate", sup["employee_join_dates"].get(eid, "2022-01-01"),
                              r["Status"].strip() or "Active"))
                per_emp = {"VAC": float(r["Initial Vacation Leave"]), "CAS": float(r["Initial Casual Leave"])}
                for code, t in types.items():
                    conn.execute("INSERT INTO leave_balance(employee_id,leave_type,accrued) VALUES(?,?,?)",
                                 (eid, code, per_emp.get(code, t["annual_entitlement"])))
        # Managers get the policy default entitlements (their requests route to the HRBP).
        for mid in mgr_by_name.values():
            for code, t in types.items():
                conn.execute("INSERT INTO leave_balance(employee_id,leave_type,accrued) VALUES(?,?,?)",
                             (mid, code, t["annual_entitlement"]))

        hrbp_id = sup["settings"]["hrbp_id"]
        # Leave log: straight from the workbook's Leave Log_Audit sheet
        with open(os.path.join(SEED_DIR, "leave_log_audit.csv"), newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                emp = conn.execute("SELECT * FROM employee WHERE employee_id=?", (r["Employee ID"],)).fetchone()
                code = name_to_code[r["Leave Type"]]
                status = r["Manager Action"]
                start = date.fromisoformat(r["Start Date"])
                applied = (start - timedelta(days=10)).isoformat() + " 09:00:00"
                decided = (start - timedelta(days=8)).isoformat() + " 11:30:00" if status != "Pending" else None
                conn.execute(
                    "INSERT INTO leave_request(request_id,employee_id,leave_type,start_date,end_date,days,reason,status,"
                    "stage,approver_id,manager_id,hrbp_id,manager_decision,manager_comment,manager_decided_on,"
                    "audit_status,applied_on,decided_on,channel) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'seed')",
                    (r["Request ID"], r["Employee ID"], code, r["Start Date"], r["End Date"],
                     float(r["Days Requested"]), "Imported from Leave Log_Audit", status,
                     "Manager" if status == "Pending" else "Closed", emp["manager_id"], emp["manager_id"],
                     hrbp_id if types[code]["requires_hrbp"] else None,
                     None if status == "Pending" else status, None, decided,
                     r["Audit/System Status"], applied, decided))
                ledger(conn, "SEEDED", r["Request ID"], r["Employee ID"], "SYSTEM", "system", None, status,
                       {"source": "Leave Log_Audit sheet", "audit_status": r["Audit/System Status"]})

        for b in sup["blackouts"]:
            conn.execute("INSERT INTO blackout(name,start_date,end_date,department) VALUES(?,?,?,?)",
                         (b["name"], b["start_date"], b["end_date"], b["department"]))
        for k, v in sup["settings"].items():
            set_setting(conn, k, v)
        set_setting(conn, "seeded_at", now_iso())
        ledger(conn, "DATA_SEEDED", actor_id="SYSTEM", actor_role="system",
               details={"employees": "Employee_Database sheet", "requests": "Leave Log_Audit sheet"})
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
