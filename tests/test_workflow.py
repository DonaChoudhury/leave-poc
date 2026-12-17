"""End-to-end tests for the leave workflow. Run:  python -m unittest discover -s tests -v"""
import csv
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

TMP = tempfile.mkdtemp(prefix="leave_poc_test_")
os.environ["LEAVE_DATA_DIR"] = TMP
os.environ["LEAVE_QUIET"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from leave_poc import agents, assistant, db  # noqa: E402
from leave_poc.agents import ApiError  # noqa: E402

AS_OF = "2026-12-14"  # a Monday; pinned so notice/back-date rules are deterministic


def flat_rows():
    with open(db.flat_file_path(), newline="", encoding="utf-8") as f:
        return {r["Request ID"]: r for r in csv.DictReader(f)}


class Base(unittest.TestCase):
    def setUp(self):
        db.initialise(reset=True)
        self.c = db.connect()
        db.set_setting(self.c, "as_of_date", AS_OF)

    def tearDown(self):
        self.c.close()

    def actor(self, eid):
        return agents.get_employee(self.c, eid)

    def submit(self, eid, lt, s, e, reason="test"):
        return agents.LeaveRequestAgent.submit(self.c, self.actor(eid), {
            "leave_type": lt, "start_date": s, "end_date": e, "reason": reason})

    def decide(self, eid, rid, d, comment="ok"):
        return agents.ApprovalAgent.decide(self.c, self.actor(eid), rid, d, comment)

    def req(self, rid):
        return agents.request_row(self.c, rid)

    def bal(self, eid, lt):
        return {b["leave_type"]: b for b in agents.BalanceAgent.balances(self.c, eid)}[lt]

    def steps(self, run_id):
        return [r["step_ref"] for r in self.c.execute("SELECT step_ref FROM agent_event WHERE run_id=? ORDER BY seq", (run_id,))]

    def failed(self, res):
        return {c["id"] for c in res["checks"] if not c["passed"]}


class SeedTests(Base):
    def test_seed_matches_workbook(self):
        n = self.c.execute("SELECT COUNT(*) FROM employee WHERE role='employee'").fetchone()[0]
        self.assertEqual(n, 20)
        # Employee_Database SUMIFS: EMP001 used 2 vacation (REQ001 approved) -> remaining 17; REQ004 rejected -> casual unused
        self.assertEqual(self.bal("EMP001", "VAC")["remaining"], 17)
        self.assertEqual(self.bal("EMP001", "CAS")["remaining"], 7)
        self.assertEqual(self.bal("EMP002", "CAS")["remaining"], 9)
        self.assertEqual(self.bal("EMP003", "VAC")["pending"], 5)  # REQ003 pending
        rows = flat_rows()
        self.assertEqual(list(rows), ["REQ001", "REQ002", "REQ003", "REQ004"])
        self.assertEqual(rows["REQ003"]["Manager Action"], "Pending")
        self.assertEqual(rows["REQ003"]["Audit/System Status"], "Processing")
        self.assertEqual(rows["REQ004"]["Manager Action"], "Rejected")
        # managers from the sheet are linked
        self.assertEqual(self.actor("EMP003")["manager_id"], "MGR002")  # Clark Kent

    def test_employee_database_extract(self):
        with open(db.employee_flat_file_path(), newline="", encoding="utf-8") as f:
            r = list(csv.DictReader(f))
        self.assertEqual(len(r), 20)
        self.assertEqual(r[0]["Remaining Vacation"], "17")
        self.assertEqual(r[1]["Used Casual"], "1")


class HappyPathTests(Base):
    def test_submit_and_manager_approves(self):
        res = self.submit("EMP004", "VAC", "2026-12-21", "2026-12-23")
        self.assertTrue(res["ok"], res)
        rid = res["request_id"]
        self.assertEqual(rid, "REQ005")
        self.assertEqual(res["days"], 3)
        steps = self.steps(res["run_id"])
        for s in ["1", "2", "3", "4", "5", "5a", "5b", "5c", "5d", "7", "8", "P"]:
            self.assertIn(s, steps)
        self.assertNotIn("6", steps)
        r = self.req(rid)
        self.assertEqual((r["status"], r["stage"], r["approver_id"]), ("Pending", "Manager", "MGR002"))
        self.assertEqual(flat_rows()[rid]["Audit/System Status"], "Processing")
        self.assertEqual(self.bal("EMP004", "VAC")["pending"], 3)
        # manager notified
        self.assertTrue(self.c.execute("SELECT 1 FROM notification WHERE recipient_id='MGR002' AND request_id=?", (rid,)).fetchone())

        d = self.decide("MGR002", rid, "approve", "Enjoy")
        self.assertEqual(d["status"], "Approved")
        st = self.steps(d["run_id"])
        for s in ["9", "10", "11", "12"]:
            self.assertIn(s, st)
        r = self.req(rid)
        self.assertEqual((r["status"], r["audit_status"], r["manager_decision"]), ("Approved", "Saved to Flat File", "Approved"))
        row = flat_rows()[rid]
        self.assertEqual((row["Manager Action"], row["Audit/System Status"], row["Leave Type"]), ("Approved", "Saved to Flat File", "Vacation"))
        b = self.bal("EMP004", "VAC")
        self.assertEqual((b["used"], b["pending"], b["remaining"]), (3, 0, 13))
        self.assertTrue(self.c.execute("SELECT 1 FROM notification WHERE recipient_id='EMP004' AND kind='approved'").fetchone())
        events = [r[0] for r in self.c.execute("SELECT event FROM audit_ledger WHERE request_id=? ORDER BY entry_id", (rid,))]
        self.assertEqual(events, ["SUBMITTED", "APPROVED"])

    def test_manager_rejects(self):
        rid = self.submit("EMP001", "CAS", "2026-12-16", "2026-12-16")["request_id"]
        with self.assertRaises(ApiError) as e:
            self.decide("MGR001", rid, "reject", "")
        self.assertEqual(e.exception.status, 400)
        d = self.decide("MGR001", rid, "reject", "Quarter-end support rota")
        for s in ["13", "14", "15", "16"]:
            self.assertIn(s, self.steps(d["run_id"]))
        self.assertEqual(flat_rows()[rid]["Manager Action"], "Rejected")
        self.assertEqual(self.bal("EMP001", "CAS")["pending"], 0)
        with self.assertRaises(ApiError) as e:
            self.decide("MGR001", rid, "approve")
        self.assertEqual(e.exception.status, 409)

    def test_seeded_pending_request_can_be_approved(self):
        d = self.decide("MGR002", "REQ003", "approve", "Retro-approved")
        self.assertEqual(d["status"], "Approved")
        self.assertEqual(flat_rows()["REQ003"]["Audit/System Status"], "Saved to Flat File")
        self.assertEqual(self.bal("EMP003", "VAC")["remaining"], 6)


class ValidationTests(Base):
    def assert_blocked(self, res, check_id):
        before = self.c.execute("SELECT COUNT(*) FROM leave_request").fetchone()[0]
        self.assertFalse(res["ok"])
        self.assertIn(check_id, self.failed(res))
        self.assertIn("6", self.steps(res["run_id"]))
        self.assertNotIn("8", self.steps(res["run_id"]))
        self.assertEqual(self.c.execute("SELECT COUNT(*) FROM leave_request").fetchone()[0], before)
        self.assertEqual(len(flat_rows()), before)

    def test_inactive_employee(self):
        agents.AdminAgent.set_status(self.c, self.actor("ADM001"), "EMP005", "Inactive")
        self.assert_blocked(self.submit("EMP005", "VAC", "2026-12-21", "2026-12-21"), "active")

    def test_insufficient_balance(self):
        agents.AdminAgent.update_leave_type(self.c, self.actor("ADM001"), "VAC", {"max_consecutive": 30})
        self.assert_blocked(self.submit("EMP010", "VAC", "2027-01-04", "2027-01-14"), "balance")  # 11 > 10

    def test_date_overlap(self):
        self.assertTrue(self.submit("EMP006", "VAC", "2026-12-21", "2026-12-23")["ok"])
        self.c.execute("SELECT 1")
        res = self.submit("EMP006", "CAS", "2026-12-23", "2026-12-23")
        self.assertFalse(res["ok"])
        self.assertIn("overlap", self.failed(res))

    def test_notice_period_and_past_dates(self):
        self.assert_blocked(self.submit("EMP007", "VAC", "2026-12-15", "2026-12-15"), "notice")  # 1 day < 3
        self.assert_blocked(self.submit("EMP007", "CAS", "2026-12-10", "2026-12-10"), "notice")  # past
        self.assertTrue(self.submit("EMP007", "CAS", "2026-12-15", "2026-12-15")["ok"])  # 1 day notice ok

    def test_sick_can_be_backdated_within_window(self):
        self.assertTrue(self.submit("EMP009", "SCK", "2026-12-10", "2026-12-11")["ok"])
        self.assert_blocked(self.submit("EMP009", "SCK", "2026-12-01", "2026-12-01"), "notice")

    def test_max_consecutive(self):
        self.assert_blocked(self.submit("EMP012", "CAS", "2026-12-21", "2026-12-24"), "max_consecutive")

    def test_blackout_department_scoped(self):
        self.assert_blocked(self.submit("EMP014", "VAC", "2026-12-29", "2026-12-30"), "blackout")  # Finance
        self.assertTrue(self.submit("EMP013", "VAC", "2026-12-29", "2026-12-30")["ok"])  # IT Support unaffected
        self.assertTrue(self.submit("EMP017", "SCK", "2026-12-14", "2026-12-14")["ok"])  # sick exempt

    def test_sabbatical_eligibility(self):
        self.assert_blocked(self.submit("EMP003", "SAB", "2027-02-01", "2027-02-10"), "eligibility")  # joined 2024

    def test_all_failures_reported_together(self):
        agents.AdminAgent.set_status(self.c, self.actor("ADM001"), "EMP014", "Inactive")
        res = self.submit("EMP014", "CAS", "2026-12-28", "2026-12-31")
        self.assertTrue({"active", "blackout", "max_consecutive"} <= self.failed(res))

    def test_pending_requests_hold_balance(self):
        self.assertTrue(self.submit("EMP010", "CAS", "2026-12-16", "2026-12-18")["ok"])
        self.assertTrue(self.submit("EMP010", "CAS", "2027-01-05", "2027-01-07")["ok"])
        res = self.submit("EMP010", "CAS", "2027-01-12", "2027-01-13")  # 7 - 6 pending = 1 free
        self.assertIn("balance", self.failed(res))

    def test_bad_input(self):
        with self.assertRaises(ApiError):
            self.submit("EMP001", "VAC", "2026-12-23", "2026-12-21")
        with self.assertRaises(ApiError):
            self.submit("EMP001", "NOPE", "2026-12-23", "2026-12-23")
        with self.assertRaises(ApiError):
            self.submit("EMP001", "VAC", "not-a-date", "2026-12-23")


class RoutingTests(Base):
    def test_special_leave_manager_then_hrbp(self):
        res = self.submit("EMP008", "SAB", "2027-01-25", "2027-02-05")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["route"], ["Manager", "HRBP"])
        rid = res["request_id"]
        with self.assertRaises(ApiError):
            self.decide("HRB001", rid, "approve")  # not yet at HRBP stage
        d = self.decide("MGR003", rid, "approve", "Fine by me")
        self.assertEqual((d["status"], d["stage"]), ("Pending", "HRBP"))
        self.assertIn("8H", self.steps(d["run_id"]))
        r = self.req(rid)
        self.assertEqual((r["approver_id"], r["manager_decision"]), ("HRB001", "Approved"))
        with self.assertRaises(ApiError):
            self.decide("MGR003", rid, "approve")
        d = self.decide("HRB001", rid, "approve", "Approved by HR")
        self.assertEqual(d["status"], "Approved")
        self.assertEqual(flat_rows()[rid]["Manager Action"], "Approved")

    def test_hrbp_can_reject_special_leave(self):
        rid = self.submit("EMP008", "SAB", "2027-01-25", "2027-02-05")["request_id"]
        self.decide("MGR003", rid, "approve")
        d = self.decide("HRB001", rid, "reject", "Headcount freeze")
        self.assertEqual(self.req(rid)["status"], "Rejected")
        self.assertIn("16", self.steps(d["run_id"]))

    def test_only_direct_manager_can_decide(self):
        rid = self.submit("EMP004", "VAC", "2026-12-21", "2026-12-21")["request_id"]
        for who in ("MGR001", "EMP004", "ADM001"):
            with self.assertRaises(ApiError) as e:
                self.decide(who, rid, "approve")
            self.assertEqual(e.exception.status, 403)

    def test_manager_leave_routes_to_hrbp(self):
        res = self.submit("MGR001", "VAC", "2026-12-21", "2026-12-22")
        self.assertEqual(res["route"], ["HRBP"])
        self.assertEqual(self.decide("HRB001", res["request_id"], "approve")["status"], "Approved")

    def test_cannot_apply_for_someone_else(self):
        with self.assertRaises(ApiError):
            agents.LeaveRequestAgent.submit(self.c, self.actor("EMP001"), {
                "employee_id": "EMP002", "leave_type": "VAC", "start_date": "2026-12-21", "end_date": "2026-12-21"})

    def test_revalidation_blocks_approval(self):
        rid = self.submit("EMP016", "VAC", "2026-12-21", "2026-12-22")["request_id"]
        agents.AdminAgent.set_status(self.c, self.actor("ADM001"), "EMP016", "Inactive")
        with self.assertRaises(ApiError) as e:
            self.decide("MGR002", rid, "approve")
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(self.req(rid)["status"], "Pending")
        run = self.c.execute("SELECT outcome FROM agent_run WHERE request_id=? ORDER BY run_id DESC", (rid,)).fetchone()
        self.assertEqual(run[0], "blocked")  # the blocked attempt is still traced


class CancelAccrualTests(Base):
    def test_cancel_pending_and_approved(self):
        rid = self.submit("EMP011", "VAC", "2026-12-21", "2026-12-23")["request_id"]
        self.assertEqual(self.bal("EMP011", "VAC")["pending"], 3)
        with self.assertRaises(ApiError):
            agents.CancelAgent.cancel(self.c, self.actor("EMP012"), rid)
        res = agents.CancelAgent.cancel(self.c, self.actor("EMP011"), rid, "Plans changed")
        self.assertIn("C1", self.steps(res["run_id"]))
        self.assertEqual(self.bal("EMP011", "VAC")["pending"], 0)
        self.assertEqual(flat_rows()[rid]["Manager Action"], "Cancelled")
        rid2 = self.submit("EMP011", "VAC", "2026-12-28", "2026-12-28")["request_id"]
        self.decide("MGR004", rid2, "approve")
        self.assertEqual(self.bal("EMP011", "VAC")["used"], 1)
        agents.CancelAgent.cancel(self.c, self.actor("EMP011"), rid2)
        self.assertEqual(self.bal("EMP011", "VAC")["used"], 0)

    def test_cannot_cancel_started_leave(self):
        with self.assertRaises(ApiError) as e:
            agents.CancelAgent.cancel(self.c, self.actor("EMP001"), "REQ001")  # approved, Oct 2026
        self.assertEqual(e.exception.status, 409)

    def test_accrual(self):
        before = self.bal("EMP010", "VAC")["remaining"]
        agents.AccrualAgent.adjust(self.c, self.actor("ADM001"), "EMP010", "VAC", 1.5, "Monthly accrual")
        self.assertEqual(self.bal("EMP010", "VAC")["remaining"], before + 1.5)
        with self.assertRaises(ApiError):
            agents.AccrualAgent.adjust(self.c, self.actor("EMP010"), "EMP010", "VAC", 5, "self-service")
        with self.assertRaises(ApiError):
            agents.AccrualAgent.adjust(self.c, self.actor("ADM001"), "EMP010", "VAC", 2, "")


class PlatformTests(Base):
    def test_ledger_is_immutable(self):
        with self.assertRaises(sqlite3.DatabaseError):
            self.c.execute("UPDATE audit_ledger SET event='X'")
        with self.assertRaises(sqlite3.DatabaseError):
            self.c.execute("DELETE FROM audit_ledger")

    def test_working_day_mode(self):
        agents.AdminAgent.update_settings(self.c, self.actor("ADM001"), {"day_count_mode": "working"})
        res = self.submit("EMP002", "VAC", "2026-12-25", "2026-12-28")  # Fri..Mon
        self.assertEqual(res["days"], 2)
        res = agents.LeaveRequestAgent.precheck(self.c, self.actor("EMP002"), {
            "leave_type": "VAC", "start_date": "2027-01-02", "end_date": "2027-01-03"})  # weekend only
        self.assertFalse(res["passed"])

    def test_flat_file_lock_is_retried(self):
        rid = self.submit("EMP004", "VAC", "2026-12-21", "2026-12-21")["request_id"]
        orig = agents._atomic_write

        def locked(path, text):
            raise PermissionError("file is open in Excel")
        agents._atomic_write = locked
        try:
            d = self.decide("MGR002", rid, "approve")
        finally:
            agents._atomic_write = orig
        self.assertEqual(self.req(rid)["status"], "Approved")
        self.assertEqual(self.req(rid)["audit_status"], "Processing")
        self.assertIn("fail", [r[0] for r in self.c.execute("SELECT outcome FROM agent_event WHERE run_id=?", (d["run_id"],))])
        self.submit("EMP001", "CAS", "2026-12-16", "2026-12-16")  # next write syncs the backlog
        self.assertEqual(self.req(rid)["audit_status"], "Saved to Flat File")
        self.assertEqual(flat_rows()[rid]["Audit/System Status"], "Saved to Flat File")

    def test_reports(self):
        self.submit("EMP014", "VAC", "2026-12-29", "2026-12-30")  # blackout fail
        rid = self.submit("EMP004", "VAC", "2026-12-21", "2026-12-21")["request_id"]
        self.decide("MGR002", rid, "approve")
        s = agents.ReportingAgent.summary(self.c)
        self.assertEqual(sum(x["n"] for x in s["by_status"]), 5)
        self.assertTrue(any("Blackout" in f["rule"] for f in s["validation_failures"]))
        self.assertEqual(s["runs"]["failed"], 1)
        cal = agents.TeamCalendarAgent.month(self.c, "2026-12", manager_id="MGR002")
        self.assertTrue(any(r["request_id"] == rid for r in cal["requests"]))


class AssistantTests(Base):
    def say(self, eid, msg):
        return assistant.handle(self.c, self.actor(eid), msg)

    def test_apply_balance_cancel(self):
        r = self.say("EMP001", "apply casual leave on 2026-12-16 for dentist")
        self.assertEqual(r["intent"], "apply")
        self.assertTrue(r["result"]["ok"], r)
        rid = r["request_id"]
        self.assertEqual(self.req(rid)["channel"], "assistant")
        self.assertEqual(self.req(rid)["reason"], "dentist")
        self.assertIn("Casual", self.say("EMP001", "how many leaves do I have left?")["reply"])
        self.assertIn(rid, self.say("EMP001", "show my requests")["reply"])
        self.assertEqual(self.say("EMP001", "cancel %s" % rid)["intent"], "cancel")
        self.assertEqual(self.req(rid)["status"], "Cancelled")

    def test_natural_dates(self):
        r = self.say("EMP004", "book vacation from Jan 5 to Jan 7")
        self.assertTrue(r["result"]["ok"], r)
        req = self.req(r["request_id"])
        self.assertEqual((req["start_date"], req["end_date"]), ("2027-01-05", "2027-01-07"))
        r = self.say("EMP009", "I'm sick today")
        self.assertEqual(self.req(r["request_id"])["leave_type"], "SCK")

    def test_validation_reported(self):
        r = self.say("EMP014", "vacation 2026-12-29 to 2026-12-30")
        self.assertFalse(r["result"]["ok"])
        self.assertIn("Blackout", r["reply"])

    def test_manager_commands(self):
        rid = self.say("EMP004", "apply vacation from 2026-12-21 to 2026-12-22")["request_id"]
        self.assertIn(rid, self.say("MGR002", "pending approvals")["reply"])
        self.assertIn("reason", self.say("MGR002", "reject %s" % rid)["reply"])
        self.assertEqual(self.say("MGR002", "approve %s" % rid)["intent"], "approve")
        self.assertEqual(self.req(rid)["status"], "Approved")
        self.assertIn("Diana", self.say("MGR002", "who is off this month?")["reply"])


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from leave_poc.server import make_server
        db.initialise(reset=True)
        c = db.connect()
        db.set_setting(c, "as_of_date", AS_OF)
        c.close()
        cls.httpd = make_server("127.0.0.1", 0)
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def call(self, method, path, body=None, actor="EMP001"):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", "X-Actor-Id": actor})
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read().decode("utf-8")
                return r.status, (json.loads(raw) if r.headers.get_content_type() == "application/json" else raw)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_end_to_end_over_http(self):
        s, html = self.call("GET", "/")
        self.assertEqual(s, 200)
        self.assertIn("Agentic Leave Management", html)
        self.assertEqual(self.call("GET", "/api/me", actor="")[0], 401)
        s, meta = self.call("GET", "/api/meta")
        self.assertEqual(len([p for p in meta["people"] if p["role"] == "employee"]), 20)
        s, pre = self.call("POST", "/api/requests/precheck", {"leave_type": "VAC", "start_date": "2026-12-21", "end_date": "2026-12-22"})
        self.assertTrue(pre["passed"])
        s, res = self.call("POST", "/api/requests", {"leave_type": "VAC", "start_date": "2026-12-21", "end_date": "2026-12-22"})
        self.assertEqual(s, 200)
        rid = res["request_id"]
        s, q = self.call("GET", "/api/requests?scope=queue", actor="MGR001")
        self.assertIn(rid, [r["request_id"] for r in q])
        self.assertEqual(self.call("GET", "/api/requests/%s" % rid, actor="EMP002")[0], 403)
        self.assertEqual(self.call("POST", "/api/requests/%s/decision" % rid, {"decision": "approve"}, actor="MGR002")[0], 403)
        s, d = self.call("POST", "/api/requests/%s/decision" % rid, {"decision": "approve", "comment": "ok"}, actor="MGR001")
        self.assertEqual(d["status"], "Approved")
        s, det = self.call("GET", "/api/requests/%s" % rid, actor="EMP001")
        self.assertEqual(len(det["runs"]), 2)
        self.assertEqual(self.call("GET", "/api/export/leave-log.csv")[0], 403)  # employees can't export
        s, csv_text = self.call("GET", "/api/export/leave-log.csv?as=HRB001", actor="")
        self.assertIn("%s,EMP001,Vacation,2026-12-21,2026-12-22,2,Approved,Saved to Flat File" % rid, csv_text)
        for path, who in (("/api/reports/summary", "ADM001"), ("/api/ledger", "HRB001"), ("/api/calendar?month=2026-12", "MGR002"),
                          ("/api/agents/runs", "EMP001"), ("/api/employees", "ADM001"), ("/api/flatfile", "MGR001"),
                          ("/api/statement/EMP003", "MGR002"), ("/api/notifications", "EMP001")):
            self.assertEqual(self.call("GET", path, actor=who)[0], 200, path)
        self.assertEqual(self.call("GET", "/api/ledger", actor="EMP001")[0], 403)
        self.assertEqual(self.call("GET", "/api/flatfile", actor="EMP001")[0], 403)
        s, mine = self.call("GET", "/api/agents/runs", actor="EMP001")
        self.assertTrue(mine and all(r["request_id"] == rid for r in mine))
        s, others = self.call("GET", "/api/agents/runs", actor="EMP002")
        self.assertEqual(others, [])
        self.assertEqual(self.call("GET", "/api/agents/runs/%s" % mine[0]["run_id"], actor="EMP002")[0], 404)
        s, team = self.call("GET", "/api/agents/runs", actor="MGR001")
        self.assertEqual(len(team), len(mine))
        self.assertEqual(self.call("POST", "/api/admin/reset", {}, actor="EMP001")[0], 403)
        s, a = self.call("POST", "/api/assistant", {"message": "what's my balance"})
        self.assertEqual(a["intent"], "balance")
        s, r = self.call("POST", "/api/admin/reset", {}, actor="ADM001")
        self.assertTrue(r["ok"])
        s, q = self.call("GET", "/api/requests?scope=all", actor="ADM001")
        self.assertEqual(len(q), 4)


class DeploymentTests(unittest.TestCase):
    """Health check and the optional APP_PASSWORD gate used for public (Render) deployments."""

    @classmethod
    def setUpClass(cls):
        from leave_poc.server import make_server
        db.initialise(reset=True)
        cls.httpd = make_server("127.0.0.1", 0)
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        os.environ.pop("APP_PASSWORD", None)
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def get(self, path, auth=None):
        import base64
        headers = {"X-Actor-Id": "EMP001"}
        if auth is not None:
            headers["Authorization"] = "Basic " + base64.b64encode(auth.encode()).decode()
        req = urllib.request.Request(self.base + path, headers=headers)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers)

    def test_no_password_by_default(self):
        os.environ.pop("APP_PASSWORD", None)
        self.assertEqual(self.get("/api/me")[0], 200)
        self.assertEqual(self.get("/")[0], 200)

    def test_password_gate(self):
        os.environ["APP_PASSWORD"] = "s3cret-demo"
        try:
            self.assertEqual(self.get("/healthz")[0], 200)  # health check stays open
            status, headers = self.get("/")
            self.assertEqual(status, 401)
            self.assertIn("Basic", headers.get("WWW-Authenticate", ""))
            self.assertEqual(self.get("/api/me")[0], 401)
            self.assertEqual(self.get("/api/me", auth="anyone:wrong")[0], 401)
            self.assertEqual(self.get("/api/me", auth="demo:s3cret-demo")[0], 200)
            self.assertEqual(self.get("/", auth="reviewer:s3cret-demo")[0], 200)
        finally:
            os.environ.pop("APP_PASSWORD", None)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
