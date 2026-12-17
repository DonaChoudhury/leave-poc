"""Business Rules Engine.

Pure policy logic used by the Rules Validation Agent. Every check returns a structured
result so the UI, the agent trace and the tests all see the same verdicts.

Check order follows the Process Log sheet (steps 3, 4, 5), followed by the extra policy
rules from the deck (eligibility, notice period, max consecutive days, blackout windows).
"""
from datetime import date, timedelta

from .db import get_setting, one, rows


def count_days(start, end, mode="calendar"):
    """Days requested. 'calendar' matches the reference Leave Log (weekends counted);
    'working' excludes Saturdays and Sundays."""
    if end < start:
        return 0
    n = (end - start).days + 1
    if mode == "calendar":
        return n
    return sum(1 for i in range(n) if (start + timedelta(days=i)).weekday() < 5)


def months_between(d1, d2):
    m = (d2.year - d1.year) * 12 + (d2.month - d1.month)
    if d2.day < d1.day:
        m -= 1
    return m


def balance_row(conn, employee_id, leave_type):
    return one(conn.execute("SELECT * FROM v_leave_balance WHERE employee_id=? AND leave_type=?",
                            (employee_id, leave_type)))


def _check(cid, step, name, source, passed, message, data=None):
    return {"id": cid, "step": step, "name": name, "source": source,
            "passed": bool(passed), "message": message, "data": data or {}}


def validate(conn, employee_id, leave_type, start, end, today, exclude_request_id=None, scope="full"):
    """Run the rule checks. scope='full' at submission; scope='decision' re-checks the
    state-dependent rules (active, balance, overlap) just before an approval is committed."""
    mode = get_setting(conn, "day_count_mode", "calendar")
    days = count_days(start, end, mode)
    emp = one(conn.execute("SELECT * FROM employee WHERE employee_id=?", (employee_id,)))
    lt = one(conn.execute("SELECT * FROM leave_type WHERE code=?", (leave_type,)))
    checks = []

    # Step 3 - Check Active Employee
    if not emp:
        checks.append(_check("active", "3", "Check Active Employee", "Process Log step 3", False,
                             "Employee %s does not exist in the employee master." % employee_id))
        return days, checks
    active = emp["status"] == "Active"
    checks.append(_check("active", "3", "Check Active Employee", "Process Log step 3", active,
                         "%s %s is Active." % (emp["first_name"], emp["last_name"]) if active else
                         "%s %s is %s; only Active employees can take leave." % (
                             emp["first_name"], emp["last_name"], emp["status"])))
    if not lt or not lt["active"]:
        checks.append(_check("type", "3", "Leave Type Valid", "Deck: leave_type", False,
                             "Leave type %s is not available." % leave_type))
        return days, checks

    # Step 4 - Check Leave Balance (pending requests are reserved so balance can't be double-booked)
    b = balance_row(conn, employee_id, leave_type) or {"entitlement": 0, "used": 0, "pending": 0}
    pending_other = b["pending"]
    if exclude_request_id:
        r = one(conn.execute("SELECT days,status FROM leave_request WHERE request_id=?", (exclude_request_id,)))
        if r and r["status"] == "Pending":
            pending_other -= r["days"]
    available = b["entitlement"] - b["used"]
    free = available - pending_other
    ok = days <= free + 1e-9 and days > 0
    if days <= 0:
        msg = "The selected dates contain no chargeable leave days (weekends are excluded in working-day mode)."
    elif ok:
        msg = "%g %s day(s) requested; %g available (%g remaining, %g held by other pending requests)." % (
            days, lt["name"], free, available, pending_other)
    else:
        msg = "Insufficient %s balance: %g day(s) requested but only %g available (%g remaining, %g held by pending requests)." % (
            lt["name"], days, max(free, 0), available, pending_other)
    checks.append(_check("balance", "4", "Check Leave Balance", "Process Log step 4", ok, msg,
                         {"requested": days, "remaining": available, "pending_other": pending_other, "free": free}))

    # Step 5 - Check Date Overlap
    q = ("SELECT request_id,leave_type,start_date,end_date,status FROM leave_request WHERE employee_id=? "
         "AND status IN ('Pending','Approved') AND start_date<=? AND end_date>=?")
    params = [employee_id, end.isoformat(), start.isoformat()]
    if exclude_request_id:
        q += " AND request_id<>?"
        params.append(exclude_request_id)
    clashes = rows(conn.execute(q, params))
    checks.append(_check("overlap", "5", "Check Date Overlap", "Process Log step 5", not clashes,
                         "No overlap with existing requests." if not clashes else
                         "Overlaps with " + ", ".join("%s (%s %s to %s)" % (c["request_id"], c["status"], c["start_date"], c["end_date"])
                                                       for c in clashes) + ".",
                         {"clashes": clashes}))

    if scope == "decision":
        return days, checks

    # 5a - Eligibility (tenure for special leave)
    join = date.fromisoformat(emp["join_date"])
    tenure = months_between(join, today)
    need = lt["min_service_months"]
    elig = tenure >= need
    if not need:
        msg = "%s has no minimum service requirement." % lt["name"]
    elif elig:
        msg = "Service of %d month(s) meets the %d-month minimum for %s." % (tenure, need, lt["name"])
    else:
        msg = "%s needs %d months of service; %s %s has %d." % (
            lt["name"], need, emp["first_name"], emp["last_name"], tenure)
    checks.append(_check("eligibility", "5a", "Eligibility", "Deck: Rule Agent", elig, msg,
                         {"tenure_months": tenure, "required_months": need}))

    # 5b - Notice period (and the back-dating window for leave such as Sick)
    if lt["backdate_days"] > 0:
        earliest = today - timedelta(days=lt["backdate_days"])
        ok = start >= earliest
        msg = ("%s can be applied up to %d day(s) after the fact; start date is within the window." % (lt["name"], lt["backdate_days"])
               if ok else "%s can only be back-dated %d day(s); the earliest allowed start is %s." % (
                   lt["name"], lt["backdate_days"], earliest.isoformat()))
    else:
        earliest = today + timedelta(days=lt["notice_days"])
        ok = start >= earliest
        lead = (start - today).days
        msg = ("%d day(s) notice given; %s requires %d." % (lead, lt["name"], lt["notice_days"]) if ok else
               ("Start date is in the past." if lead < 0 else "Only %d day(s) notice given;" % lead)
               + " %s requires %d day(s) notice, so the earliest start is %s." % (
                   lt["name"], lt["notice_days"], earliest.isoformat()))
    checks.append(_check("notice", "5b", "Notice Period", "Deck: Rule Agent", ok, msg,
                         {"earliest_start": earliest.isoformat()}))

    # 5c - Max consecutive days
    mc = lt["max_consecutive"]
    ok = (mc <= 0) or days <= mc
    checks.append(_check("max_consecutive", "5c", "Max Consecutive Days", "Deck: leave_type.max_consecutive", ok,
                         ("%g day(s) is within the %d-day limit for %s." % (days, mc, lt["name"])) if ok else
                         "%g day(s) exceeds the %d consecutive-day limit for %s." % (days, mc, lt["name"])))

    # 5d - Blackout windows
    if lt["blackout_applies"]:
        hits = rows(conn.execute(
            "SELECT * FROM blackout WHERE start_date<=? AND end_date>=? AND (department='All' OR department=?)",
            (end.isoformat(), start.isoformat(), emp["department"])))
        checks.append(_check("blackout", "5d", "Blackout Window", "Deck: Rule Agent", not hits,
                             "No blackout window applies." if not hits else
                             "Falls in blackout: " + "; ".join("%s (%s to %s, %s)" % (h["name"], h["start_date"], h["end_date"], h["department"])
                                                               for h in hits) + ".", {"blackouts": hits}))
    else:
        checks.append(_check("blackout", "5d", "Blackout Window", "Deck: Rule Agent", True,
                             "%s is exempt from blackout windows." % lt["name"]))
    return days, checks


def route(conn, employee, leave_type_row):
    """Approval routing: standard leave goes to the direct manager; leave flagged requires_hrbp
    goes to the manager, then the HRBP. Employees without a manager route straight to the HRBP."""
    hrbp = get_setting(conn, "hrbp_id", "HRB001")
    if employee["manager_id"]:
        chain = [("Manager", employee["manager_id"])]
        if leave_type_row["requires_hrbp"]:
            chain.append(("HRBP", hrbp))
    else:
        chain = [("HRBP", hrbp)]
    return chain
