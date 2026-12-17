"""Leave Assistant: a natural-language front door to the UI / Routing layer.

Parses a typed instruction into an intent (apply, cancel, approve, reject, check balance,
status, pending queue, who's off) and routes it to the same agents the screens use.
It runs on deterministic rules, so it needs no LLM, API key or internet connection.
"""
import calendar
import re
from datetime import date, timedelta

from . import agents
from .agents import ApiError
from .db import one, today

MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_name) if m})
TYPE_WORDS = [("SAB", r"sabbatical"), ("SCK", r"sick|unwell|ill\b|medical"),
              ("CAS", r"casual|personal"), ("VAC", r"vacation|annual|holiday|vacay|pto")]
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

HELP = ("Try things like:\n"
        "• what's my leave balance?\n"
        "• apply casual leave on 2026-12-24\n"
        "• book vacation from Jan 5 to Jan 9 for family trip\n"
        "• I'm sick today\n"
        "• show my requests  /  cancel REQ005\n"
        "• (managers / HRBP) pending approvals, approve REQ005, reject REQ006 because of release week\n"
        "• who is off this month?")


def _dates(text, base):
    """Pull dates out of free text, in the order they appear."""
    found = []
    t = text.lower()
    for m in re.finditer(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t):
        found.append((m.start(), _safe(int(m.group(1)), int(m.group(2)), int(m.group(3)))))
    for m in re.finditer(r"\b(\d{1,2})[/.](\d{1,2})[/.](\d{4})\b", t):  # dd/mm/yyyy
        found.append((m.start(), _safe(int(m.group(3)), int(m.group(2)), int(m.group(1)))))
    mon = "|".join(sorted(MONTHS, key=len, reverse=True))
    for m in re.finditer(r"\b(%s)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b" % mon, t):
        found.append((m.start(), _roll(base, MONTHS[m.group(1)], int(m.group(2)), m.group(3))))
    for m in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(%s)\b\.?(?:,?\s+(\d{4}))?" % mon, t):
        found.append((m.start(), _roll(base, MONTHS[m.group(2)], int(m.group(1)), m.group(3))))
    for word, delta in (("day after tomorrow", 2), ("tomorrow", 1), ("today", 0)):
        for m in re.finditer(r"\b%s\b" % word, t):
            if not any(abs(m.start() - s) < 4 for s, _ in found):
                found.append((m.start(), base + timedelta(days=delta)))
    for m in re.finditer(r"\b(next\s+)?(%s)\b" % "|".join(WEEKDAYS), t):
        wd = WEEKDAYS.index(m.group(2))
        ahead = (wd - base.weekday()) % 7 or 7
        if m.group(1):
            ahead += 7 if ahead < 7 else 0
        found.append((m.start(), base + timedelta(days=ahead)))
    found = [(s, d) for s, d in found if d]
    found.sort(key=lambda x: x[0])
    out = []
    for _, d in found:
        if d not in out:
            out.append(d)
    return out


def _safe(y, m, d):
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _roll(base, month, day, year):
    if year:
        return _safe(int(year), month, day)
    d = _safe(base.year, month, day)
    if d and d < base - timedelta(days=7):  # "Jan 5" said in December means next January
        d = _safe(base.year + 1, month, day)
    return d


def _leave_type(t):
    for code, pat in TYPE_WORDS:
        if re.search(pat, t):
            return code
    return None


def handle(conn, actor, message):
    text = (message or "").strip()
    t = text.lower()
    base = today(conn)
    if not text or re.fullmatch(r"(help|\?|hi|hello|hey)[!. ]*", t):
        return {"reply": "Hi %s! I can apply, cancel, check balances and handle approvals.\n%s" % (
            actor["first_name"], HELP), "intent": "help"}

    req_id = re.search(r"\breq\s*-?\s*(\d+)\b", t)
    rid = "REQ%03d" % int(req_id.group(1)) if req_id else None

    # --- approvals (manager / HRBP)
    m = re.match(r"^\s*(approve|reject|decline|deny)\b", t)
    if m and rid:
        decision = "approve" if m.group(1) == "approve" else "reject"
        comment = ""
        cm = re.search(r"\b(?:because|reason|as|since|:)\s*(.+)$", text, re.I)
        if cm:
            comment = cm.group(1).strip()
        if decision == "reject" and not comment:
            return {"reply": "Please add a reason, e.g. \"reject %s because the release is that week\"." % rid,
                    "intent": "reject"}
        res = agents.ApprovalAgent.decide(conn, actor, rid, decision, comment or "Approved via assistant")
        return {"reply": res["message"], "intent": decision, "request_id": rid, "run_id": res["run_id"], "refresh": True}

    if re.search(r"\bcancel|withdraw\b", t):
        if not rid:
            return {"reply": "Which request? e.g. \"cancel REQ005\".", "intent": "cancel"}
        res = agents.CancelAgent.cancel(conn, actor, rid, "Cancelled via assistant")
        return {"reply": res["message"], "intent": "cancel", "request_id": rid, "run_id": res["run_id"], "refresh": True}

    if re.search(r"\b(pending|approvals?|queue|to approve|inbox)\b", t) and actor["role"] in ("manager", "hrbp"):
        items = agents.StatusAgent.list(conn, approver_id=actor["employee_id"], status="Pending")
        if not items:
            return {"reply": "Nothing is waiting for you right now.", "intent": "queue"}
        lines = ["%s · %s · %s %s→%s (%g d)" % (r["request_id"], r["employee_name"], r["leave_type_name"],
                                               r["start_date"], r["end_date"], r["days"]) for r in items]
        return {"reply": "%d request(s) waiting for you:\n%s\nSay \"approve REQxxx\" or \"reject REQxxx because …\"." % (
            len(items), "\n".join(lines)), "intent": "queue"}

    if re.search(r"\b(who('s| is)? (off|out|away|on leave)|team calendar|calendar)\b", t):
        mgr = actor["employee_id"] if actor["role"] == "manager" else (actor["manager_id"] or None)
        cal = agents.TeamCalendarAgent.month(conn, base.strftime("%Y-%m"), manager_id=mgr)
        names = {p["employee_id"]: p["name"] for p in cal["people"]}
        lines = ["%s · %s→%s · %s (%s)" % (names.get(r["employee_id"], r["employee_id"]), r["start_date"],
                                          r["end_date"], r["leave_type_name"], r["status"]) for r in cal["requests"]]
        return {"reply": ("Leave in your team this month:\n" + "\n".join(lines)) if lines else
                "No one in your team has leave booked this month.", "intent": "calendar"}

    apply_words = re.search(r"\b(apply|book|request|take|need|want|off|leave|sick)\b", t)
    dates = _dates(text, base)
    code = _leave_type(t)
    if dates and (apply_words or code):
        if actor["role"] not in ("employee", "manager"):
            return {"reply": "Only employees and managers apply for leave in this POC.", "intent": "apply"}
        code = code or "VAC"
        start = dates[0]
        end = dates[1] if len(dates) > 1 else start
        nd = re.search(r"\b(\d{1,2})\s*(?:days?|d)\b", t)
        if len(dates) == 1 and nd and not re.search(r"\b(on|for)\s+\d{4}", t):
            end = start + timedelta(days=int(nd.group(1)) - 1)
        reason = ""
        rm = re.search(r"\b(?:for|because|reason:?)\s+(?!\d)(.+)$", text, re.I)
        if rm and not _dates(rm.group(1), base):
            reason = rm.group(1).strip()
        res = agents.LeaveRequestAgent.submit(conn, actor, {
            "leave_type": code, "start_date": start.isoformat(), "end_date": end.isoformat(),
            "reason": reason or "Applied via Leave Assistant"}, channel="assistant")
        lt = one(conn.execute("SELECT name FROM leave_type WHERE code=?", (code,)))["name"]
        if res["ok"]:
            reply = "Done — %s for %s leave %s to %s (%g day(s)). %s" % (
                res["request_id"], lt, start, end, res["days"], res["message"])
        else:
            failed = [c for c in res["checks"] if not c["passed"]]
            reply = "I couldn't submit %s leave %s to %s. The Rules Validation Agent flagged:\n%s" % (
                lt, start, end, "\n".join("✗ %s — %s" % (c["name"], c["message"]) for c in failed))
        return {"reply": reply, "intent": "apply", "result": res, "run_id": res["run_id"],
                "request_id": res.get("request_id"), "refresh": True}

    if re.search(r"\b(balance|left|remaining|how many|entitle)", t):
        bs = agents.BalanceAgent.balances(conn, actor["employee_id"])
        if not bs:
            return {"reply": "You don't have leave balances in this POC.", "intent": "balance"}
        lines = ["%s: %g available (%g entitled, %g used, %g pending)" % (
            b["leave_type_name"], b["available"], b["entitlement"], b["used"], b["pending"]) for b in bs]
        return {"reply": "Your balances:\n" + "\n".join(lines), "intent": "balance"}

    if re.search(r"\b(status|my requests|requests|history|applied)\b", t) or rid:
        if rid:
            r = agents.request_row(conn, rid)
            if r["employee_id"] != actor["employee_id"] and actor["role"] == "employee":
                raise ApiError(403, "You can only see your own requests.")
            extra = (" — waiting on %s (%s stage)" % (r["approver_name"], r["stage"])) if r["status"] == "Pending" else ""
            return {"reply": "%s: %s leave %s→%s, %g day(s), %s%s." % (
                rid, r["leave_type_name"], r["start_date"], r["end_date"], r["days"], r["status"], extra),
                "intent": "status", "request_id": rid}
        items = agents.StatusAgent.list(conn, employee_id=actor["employee_id"])[:8]
        if not items:
            return {"reply": "You have no leave requests yet.", "intent": "status"}
        return {"reply": "Your recent requests:\n" + "\n".join(
            "%s · %s %s→%s · %s" % (r["request_id"], r["leave_type_name"], r["start_date"], r["end_date"], r["status"])
            for r in items), "intent": "status"}

    if apply_words and not dates:
        return {"reply": "Which dates? e.g. \"apply casual leave on %s\" or \"vacation from %s to %s\"." % (
            (base + timedelta(days=3)).isoformat(), (base + timedelta(days=10)).isoformat(),
            (base + timedelta(days=12)).isoformat()), "intent": "apply"}
    return {"reply": "Sorry, I didn't catch that.\n" + HELP, "intent": "unknown"}
