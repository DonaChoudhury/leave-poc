# Agentic ERP-Independent Framework — Employee Leave Management POC

A working, end-to-end proof of concept of the leave workflow described in
**Agentic_Leave_Management_POC.pptx** and **Leave_Request_Process_Flow_and_Flat_File.xlsx**:

- SQLite persistence, with no ERP or Workday dependency
- Modular single-responsibility agents
- A business rules engine with Manager / Manager + HRBP approval routing
- An immutable audit ledger
- A flat-file mirror of the Leave Log

Everything runs on the Python standard library: nothing to install, no internet needed.

## Run it

Requires **Python 3.8+** (from python.org or the Microsoft Store).

```
Windows : double-click run.bat        (or:  python run.py)
Mac/Linux: ./run.sh                    (or:  python3 run.py)
```

The browser opens at http://127.0.0.1:8000. Other options:

- `python run.py --port 9000` serves on another port.
- `python run.py --reset` reloads the demo data from the workbook seed.
- `python run.py --no-browser` starts without opening a browser.

Run the tests (34 end-to-end tests covering every branch of the process):

```
python -m unittest discover -s tests -v
```

## Deploy on Render (free)

The repo contains everything Render needs:

- `render.yaml`: free web service in Singapore, health check at `/healthz`, `TZ=Asia/Kolkata`.
- `requirements.txt`: no packages, just a standard build step.
- `.python-version`: Python 3.13.

To deploy:

1. Push this folder to GitHub.
2. On render.com, choose **New + → Blueprint**, select the repo, and enter a value for `APP_PASSWORD` when asked.
3. Open `https://<service-name>.onrender.com`. The browser asks for a username and password: type anything as the username, plus the `APP_PASSWORD` value.

Free-plan behaviour to expect:

- The app sleeps after 15 minutes without visitors and takes about a minute to wake.
- The SQLite data is rebuilt from `data/seed` whenever the service sleeps, restarts or redeploys, so each session starts with clean demo data.

Locally, the password gate is off unless you set `APP_PASSWORD` yourself.

## Personas

Use the **Signed in as** menu (top right) to switch persona. There is no login; this is a POC.

| Persona | Who | What they do |
|---|---|---|
| Employee | EMP001–EMP020 (from the Employee_Database sheet) | View balances, apply with a live rule pre-check, cancel, see notifications and their own agent runs |
| Manager | Sarah Connor, Clark Kent, Tony Stark, Bruce Wayne (managers named in the sheet) | Approval queue, team balances, team calendar, team reports. Their own leave routes to the HRBP |
| HRBP | Priya Nair | Second-stage approval for special leave (Sabbatical), org-wide requests, calendar, reports, ledger |
| HR Admin | Leave System Admin | Employee status, balance adjustments (Accrual Agent), leave policies, blackout windows, engine settings, demo reset |

The **Leave Assistant** button opens a chat that routes plain-English requests to the same agents. Examples:

- "apply casual leave on Dec 24"
- "book vacation from Jan 5 to Jan 9 for family trip"
- "I'm sick today"
- "what's my balance"
- "cancel REQ005"
- "approve REQ006" / "reject REQ006 because …"
- "pending approvals"
- "who is off this month?"

It uses deterministic rules, so no API key is needed.

## Suggested 10-minute demo

1. **Alice (EMP001)** — on *Apply & balances*, choose Casual for 4 days. The live pre-check fails on *Max consecutive days*. Submit anyway: the Rules Validation Agent stops it (Process Log step 6) and the trace opens.
2. Change it to Vacation for 3 days and submit. The trace shows steps 1 → 2 → 3/4/5 (+5a–5d) → 7 → 8, and the request lands in the flat file as `Pending / Processing`.
3. **Sarah Connor** — open the request in the *Approval queue*. You'll see the live re-check, team overlap and approval chain. Approve it: steps 9 → 10 → 11 → 12, the flat file row becomes `Approved / Saved to Flat File`, and Alice is notified.
4. **Hannah Wilson (EMP008)** — apply for Sabbatical from 2027-01-25 to 2027-02-05 (needs 3+ years' service and 30 days' notice). **Tony Stark** approves, and the request moves to the HRBP stage (8H). **Priya Nair (HRBP)** gives final approval.
5. **Nina White (EMP014, Finance)** — try vacation on 29–30 Dec. The Finance year-end blackout blocks it, while an IT Support employee can book the same dates.
6. **HR Admin** — deactivate an employee who has a pending request. When their manager tries to approve, re-validation blocks it (step R) and the blocked attempt is still traced.
7. Show the *Agent monitor*, *Audit ledger*, *Reports*, *Team calendar* and *Flat file & exports* pages.

## How the documents map to the build

| Source requirement | Where it lives |
|---|---|
| Swimlane: Employee → Leave Request Agent → Rules Validation Agent → Manager Approval Agent → Audit/File Agent → sqlite db | `leave_poc/agents.py`. Every hand-off is written to `agent_event` with the Process Log step number and replayed as a swimlane in the UI |
| Process Log steps 3–5 (active employee, leave balance, date overlap) | `leave_poc/rules.py`, checks `3`, `4` and `5` |
| Alt 1: validation error goes back to the employee and the process ends | No request is created; the employee gets an error and a notification; ledger records `VALIDATION_FAILED` |
| Alt 2.A / 2.B: approve or reject, save to flat file, "Saved", notify | `ApprovalAgent` + `AuditFileAgent.persist` (steps 9–12 / 13–16) |
| Leave Log_Audit sheet (columns, values Pending/Approved/Rejected, Processing/Saved to Flat File) | `data/leave_flat_file.csv`, rewritten after every change with exactly those columns |
| Employee_Database sheet with SUMIFS for Used/Remaining | `v_leave_balance` SQL view. Same logic: used = sum of *Approved* days by employee and type. Exported to `data/employee_database.csv` |
| Deck: SQLite owns transactional and master data, no ERP | `leave_poc/db.py`, data in `data/leave_poc.sqlite` |
| Deck: data model employee / leave_type / leave_balance / leave_request | Same table names and columns (plus `audit_ledger`, `agent_run`, `agent_event`, `notification`, `blackout`, `setting`) |
| Deck: rules for eligibility, notice period, blackout windows, balance sufficiency, overlap | Checks `5a`–`5d` plus `4`/`5`, all evaluated before any write commits |
| Deck: standard leave → Manager; special leave (`requires_hrbp`) → Manager + HRBP | `rules.route()`; two-stage approval with step `8H` |
| Deck: immutable ledger | `audit_ledger` with SQLite triggers that reject UPDATE and DELETE |
| Deck: read agents (balance, status, team calendar) and write agents (apply, approve, cancel, accrual) | `BalanceAgent`, `StatusAgent`, `TeamCalendarAgent`, `ReportingAgent` / `LeaveRequestAgent`, `ApprovalAgent`, `CancelAgent`, `AccrualAgent` |
| Deck: reporting via SQL on the schema | `ReportingAgent` and the *Reports* page; CSV exports |

## Business rules

| Step | Rule | Behaviour |
|---|---|---|
| 3 | Check Active Employee | Employee must exist and be `Active` |
| 4 | Check Leave Balance | Days ≤ entitlement − approved − *other pending* (pending days are held so the balance can't be double-booked) |
| 5 | Check Date Overlap | No overlap with the employee's own Pending/Approved requests |
| 5a | Eligibility | Service ≥ `min_service_months` (Sabbatical: 36) |
| 5b | Notice period | Start ≥ today + `notice_days`; Sick can be back-dated up to `backdate_days` (7) |
| 5c | Max consecutive | Days ≤ `max_consecutive` |
| 5d | Blackout window | No overlap with a blackout for *All* or the employee's department (Sick is exempt) |
| R | Re-validation at approval | Checks 3–5 run again right before an approval commits |

All failures are reported together, so the employee sees every issue at once.

## Assumptions made to fill gaps (all editable)

- **Days counted as calendar days.** This matches the reference log: REQ001 runs Sat 10 – Sun 11 Oct and counts as 2 days. Admin can switch to working days under *Policies & blackouts → Engine settings*.
- **Leave types.** Vacation and Casual entitlements are per employee, from the workbook. Sick (10 days) and Sabbatical (30 days, special, Manager + HRBP) come from the deck's examples. Their policy values are in `data/seed/poc_supplement.json`.
- **Seeded master data.** Join dates, manager IDs (MGR001–004), the HRBP, the admin and three sample blackout windows aren't in the workbook. They're seeded from `poc_supplement.json`.
- **Cancellation.** Pending requests, and approved leave that hasn't started, can be cancelled. The flat file records `Cancelled` (a value the deck's cancel flow needs, beyond the sheet's list).
- **Managers' own leave** routes to the HRBP, since no one sits above them in the sheet.
- **Pending stays pending.** The seeded REQ003 (pending since November) stays in Clark Kent's queue, exactly as in the sheet.
- **Flat file is a current-state mirror** of the Leave Log, matching the sheet. The full history is in the immutable ledger. If the CSV is open in Excel (locked), the decision still commits and the row stays `Processing`; the next write retries the sync.
- **Business date is the system date.** HR admin can pin an "as of" date to rehearse a demo.
- **No login.** Personas are switched from a menu, and the server enforces each role's permissions on every call.

## Project structure

```
run.py / run.bat / run.sh   start the server
leave_poc/
  db.py          persistence layer: schema, seed, ledger
  rules.py       business rules engine and approval routing
  agents.py      action agents, agent tracer, flat-file writer
  assistant.py   natural-language routing (Leave Assistant)
  server.py      UI/routing layer: JSON API + static files
static/          web UI (index.html, app.js, styles.css; no build step)
data/seed/       extracts of the workbook sheets + POC supplement
data/            created at runtime: leave_poc.sqlite, leave_flat_file.csv, employee_database.csv
tests/           end-to-end tests
```

## API (JSON; persona in the `X-Actor-Id` header)

- `GET /api/meta`, `/api/me`, `/api/employees`, `/api/statement/{emp}`
- `GET /api/requests?scope=mine|queue|team|all`, `/api/requests/{id}`
- `POST /api/requests/precheck`, `/api/requests`, `/api/requests/{id}/decision`, `/api/requests/{id}/cancel`
- `GET /api/calendar?month=YYYY-MM`, `/api/reports/summary`, `/api/ledger`, `/api/agents/runs[/{run}]`, `/api/notifications`, `/api/flatfile`
- `POST /api/assistant`
- Admin: `POST /api/admin/employees/{id}/status`, `PUT /api/admin/leave-types/{code}`, `POST|DELETE /api/admin/blackouts`, `POST /api/admin/accrual`, `PUT /api/admin/settings`, `POST /api/admin/reset`
- Exports: `GET /api/export/{leave-log|employee-database|audit-ledger}.csv?as={persona}`
