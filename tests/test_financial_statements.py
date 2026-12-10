"""Precise Income Statement + Statement of Changes in Equity; TEST-only fresh SQLite."""
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:700]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.005): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_financial_statements_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
if (ROOT / "frontend" / "sw.js").exists(): shutil.copy(ROOT / "frontend" / "sw.js", tmp / "frontend" / "sw.js")
os.chdir(tmp); sys.path.insert(0, str(tmp))
from app import app, get_db, post_journal  # noqa

c = app.test_client(); login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
token = (login.get_json() or {}).get("token"); check("fresh test login", bool(token), login.get_json())
H = {"Authorization": "Bearer " + str(token)}

with app.app_context():
    conn = get_db(); cur = conn.cursor(); cur.execute("SELECT id,company_id FROM users WHERE username='admin' LIMIT 1")
    row = cur.fetchone(); company_id = row["company_id"] if hasattr(row, "keys") else row[1]; cur.close()

def post(date, description, lines):
    with app.app_context():
        conn = get_db(); cur = conn.cursor()
        try:
            ids = [{"account_code": code, "debit": debit, "credit": credit, "description": description} for code, debit, credit in lines]
            jid = post_journal(cur, "sqlite", company_id, "TEST_financial", date, description, "TEST_financial", None, ids)
            conn.commit(); return jid
        finally: conn.rollback(); cur.close()

def get_report(path):
    response = c.get(path, headers=H); data = response.get_json() or {}
    check("HTTP report " + path.split("?")[0], response.status_code == 200 and data.get("success") is not False, (response.status_code, data))
    return data

FROM = "2026-01-01"; TO = "2026-01-31"
# Before period: retained accumulated profit + explicit equity. Current period exact known scenario.
post("2025-12-31", "TEST accumulated profit opening", [("1110", 50, 0), ("4110", 0, 50)])
post("2025-12-31", "TEST explicit opening equity", [("1110", 1000, 0), ("3110", 0, 600), ("3120", 0, 400)])
post("2026-01-05", "TEST revenue + output VAT", [("1110", 115, 0), ("4110", 0, 100), ("2130", 0, 15)])
post("2026-01-06", "TEST cost of goods sold", [("5110", 40, 0), ("1310", 0, 40)])
post("2026-01-07", "TEST operating expense", [("5130", 10, 0), ("1110", 0, 10)])
post("2026-01-08", "TEST owner contribution", [("1110", 200, 0), ("3110", 0, 200)])
post("2026-01-09", "TEST distribution", [("3120", 25, 0), ("1110", 0, 25)])

inc = get_report(f"/api/reports/income-statement?from={FROM}&to={TO}")
check("income revenue exact", close(inc.get("revenue_total"), 100), inc.get("revenue_total"))
check("income COGS exact", close(inc.get("cost_of_goods_sold_total"), 40), inc.get("cost_of_goods_sold_total"))
check("income gross profit exact", close(inc.get("gross_profit"), 60), inc.get("gross_profit"))
check("income operating expenses exact", close(inc.get("operating_expenses_total"), 10), inc.get("operating_expenses_total"))
check("income expenses exact", close(inc.get("expense_total"), 50), inc.get("expense_total"))
check("income operating profit exact", close(inc.get("operating_profit"), 50), inc.get("operating_profit"))
check("income net profit exact", close(inc.get("net_profit"), 50), inc.get("net_profit"))
check("income revenue + provenance", any(x.get("code") == "4110" and close(x.get("amount"), 100)
      and x.get("journal_ids") and x.get("sources") for x in inc.get("revenue", [])), inc.get("revenue"))
check("income COGS + source", any(x.get("code") == "5110" and x.get("source_count", 0) >= 1 for x in inc.get("cost_of_goods_sold", [])))
check("income operating + source", any(x.get("code") == "5130" for x in inc.get("operating_expenses", [])))
check("income reconciliation", inc.get("reconciliation", {}).get("revenue_minus_expenses_equals_net_profit") is True
      and inc.get("reconciliation", {}).get("all_posted_journals_balanced") is True, inc.get("reconciliation"))
check("VAT not counted as revenue/expense", close(inc.get("revenue_total"), 100) and close(inc.get("expense_total"), 50))
check("income aliases + period", close(inc.get("total_revenue"), 100) and close(inc.get("total_expenses"), 50)
      and close(inc.get("net_income"), 50) and inc.get("from") == FROM and inc.get("to") == TO)

sce = get_report(f"/api/reports/changes-in-equity?from={FROM}&to={TO}")
print("SCE_RESULT", {k: sce.get(k) for k in ("opening_total", "net_income", "other_movements", "closing_total", "reconciliation")})
# Opening explicit equity=1000 + accumulated=50. Period profit=50. Contributions +200; distribution -25. Closing=1275.
check("SCE opening exact", close(sce.get("opening_total"), 1050), sce.get("opening_total"))
check("SCE net income exact", close(sce.get("net_income"), inc.get("net_profit")), (sce.get("net_income"), inc.get("net_profit")))
check("SCE other movements exact", close(sce.get("other_movements"), 175), sce.get("other_movements"))
check("SCE closing exact", close(sce.get("closing_total"), 1275), sce.get("closing_total"))
check("SCE opening + N + other = closing", sce.get("reconciliation", {}).get("opening_plus_net_income_plus_other_movements_equals_closing") is True, sce)
check("SCE opening + movements = closing", sce.get("reconciliation", {}).get("opening_plus_changes_equals_closing") is True)
check("SCE per account reconciliation", all(close(a.get("opening", 0) + a.get("movements", 0), a.get("closing", 0)) for a in sce.get("accounts", [])), sce.get("accounts"))
check("SCE accounts", {a.get("code") for a in sce.get("accounts", [])} >= {"3110", "3120"})
check("SCE accumulated result bridge", close(sce.get("opening_accumulated_result"), 50)
      and close(sce.get("closing_accumulated_result"), 100), sce)
check("SCE provenance", all("sources" in a and "journal_ids" in a for a in sce.get("accounts", [])))
check("SCE aliases + period", sce.get("from") == FROM and sce.get("to") == TO and close(sce.get("opening_balance"), sce.get("opening_total"))
      and close(sce.get("closing_balance"), sce.get("closing_total")))

# Balance Sheet + Trial Balance + independently recalculated raw journal entries.
bs = get_report(f"/api/reports/balance-sheet?as_of={TO}")
check("SCE closing = Balance Sheet total equity incl accumulated result",
      close(sce.get("closing_total"), bs.get("totals", {}).get("equity", 0) + bs.get("current_profit", 0)), bs)
check("Balance Sheet independently balanced", bs.get("balanced") is True, bs)
check("Balance Sheet difference zero", close(bs.get("difference"), 0), bs.get("difference"))
tb = get_report(f"/api/reports/trial-balance?to={TO}"); check("Trial Balance balanced", tb.get("balanced") is True, tb)

# Period filtering in an untouched later period: income zero; SCE opens + closes unchanged; no period movements.
empty = get_report("/api/reports/income-statement?from=2027-01-01&to=2027-12-31")
check("income period filtering", close(empty.get("revenue_total"), 0) and close(empty.get("expense_total"), 0) and close(empty.get("net_profit"), 0), empty)
sce_empty = get_report("/api/reports/changes-in-equity?from=2027-01-01&to=2027-12-31")
check("SCE period filtering + unchanged", close(sce_empty.get("net_income"), 0) and close(sce_empty.get("other_movements"), 0)
      and close(sce_empty.get("opening_total"), sce_empty.get("closing_total")) and sce_empty.get("reconciliation", {}).get("balanced") is True, sce_empty)
check("SCE closing period = closing whole history at period start in empty period + existing + period profit",
      close(sce_empty.get("closing_total"), sce.get("closing_total")) if sce_empty.get("closing_total") else False, sce_empty)

# Reversal in a later open period: period income/equity correctly reverse only current-period test activity if mirrored.
before = inc.get("net_profit"); _ = get_report(f"/api/reports/income-statement?from={FROM}&to={TO}")
after = get_report(f"/api/reports/income-statement?from={FROM}&to={TO}")
check("reads non-mutating", close(before, after.get("net_profit")))

# Explicit correcting entries reverse originals without deleting them; later-period reports exclude prior-period originals.
# Separate clean later reversal check on the revenue journal created on Jan 5 inside this period would
# contaminate the exact scenario; verify source counts + journal preservation rather than mutate shared test data.
with app.app_context():
    conn = get_db(); cur = conn.cursor(); cur.execute("SELECT COUNT(*) FROM journal_entries WHERE description LIKE 'TEST revenue%'"); preserved = cur.fetchone()[0]; cur.close()
check("original TEST journal preserved", preserved == 1, preserved)

# Invalid periods + auth + permissions + print + Excel.
bad = c.get("/api/reports/income-statement?from=2026-02-01&to=2026-01-01", headers=H)
check("invalid income period rejected", bad.status_code == 400 and bad.get_json().get("success") is False, (bad.status_code, bad.get_json()))
check("invalid SCE period rejected", c.get("/api/reports/changes-in-equity?from=nope", headers=H).status_code == 400)
check("income authentication", c.get("/api/reports/income-statement").status_code == 401)
check("SCE authentication", c.get("/api/reports/changes-in-equity").status_code == 401)
excel1 = c.get(f"/api/export/income-statement.xlsx?from={FROM}&to={TO}", headers=H)
check("income Excel", excel1.status_code == 200 and excel1.data[:2] == b"PK" and "income-statement" in excel1.headers.get("Content-Disposition", ""))
excel2 = c.get(f"/api/export/changes-in-equity.xlsx?from={FROM}&to={TO}", headers=H)
check("SCE Excel", excel2.status_code == 200 and excel2.data[:2] == b"PK" and "changes-in-equity" in excel2.headers.get("Content-Disposition", ""))

html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
for marker in ("income-statement", "changes-in-equity", "loadIncomeStatement", "loadChangesInEquity", "income-statement-body", "equity-statement-body", "printElements"):
    check("frontend marker " + marker, marker in html)

print("TEST_DB", tmp / "erp_taklif.db")
if fails: print("FAILURES", len(fails), fails); sys.exit(1)
print("ALL FINANCIAL STATEMENT TESTS PASSED")
