"""v3.4.57 regressions: SCE must work when route passes date objects
(Production Postgres compares to_char(text) <= date -> operator error);
ledger lines must be date-ordered with correct running balances."""
import datetime
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:500]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.005): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_v357_sce_ledger_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
from app import app, get_db, post_journal, _account_balances  # noqa
from financial_statements import changes_in_equity_data  # noqa

c = app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
token = login.get_json()["token"]; H = {"Authorization": "Bearer " + token}
with app.app_context():
    conn = get_db(); cur = conn.cursor(); cur.execute("SELECT id,company_id FROM users WHERE username='admin' LIMIT 1")
    row = cur.fetchone(); CID = row["company_id"] if hasattr(row, "keys") else row[1]; cur.close()

def post(date, desc, lines):
    with app.app_context():
        conn = get_db(); cur = conn.cursor()
        try:
            jid = post_journal(cur, "sqlite", CID, "TEST", date, desc, "TEST", None,
                               [{"account_code": code, "debit": d, "credit": cr, "description": desc} for code, d, cr in lines])
            conn.commit(); return jid
        finally:
            conn.rollback(); cur.close()

# Seed: opening equity + period activity (out-of-order dates to prove ledger sorting)
post("2026-01-31", "TEST opening", [("1110", 1000, 0), ("3110", 0, 1000)])
post("2026-02-10", "TEST later cash in", [("1110", 50, 0), ("4110", 0, 50)])
post("2026-02-02", "TEST earlier cash in", [("1110", 30, 0), ("4110", 0, 30)])
post("2026-02-05", "TEST cash out", [("5130", 10, 0), ("1110", 0, 10)])

# 1) SCE via API (strings) — baseline
r = c.get("/api/reports/changes-in-equity?from=2026-02-01&to=2026-02-28", headers=H)
sce = r.get_json() or {}
check("SCE API 200", r.status_code == 200 and sce.get("success") is not False, (r.status_code, sce.get("message")))
check("SCE opening=1000", close(sce.get("opening_total"), 1000), sce.get("opening_total"))
check("SCE net_income=70", close(sce.get("net_income"), 70), sce.get("net_income"))
check("SCE closing=1070", close(sce.get("closing_total"), 1070), sce.get("closing_total"))

# 2) SCE data function with datetime.date OBJECTS (the production route path)
with app.app_context():
    conn = get_db(); cur = conn.cursor()
    try:
        data = changes_in_equity_data(cur, "sqlite", CID, datetime.date(2026, 2, 1), datetime.date(2026, 2, 28), "SAR")
        check("SCE with date objects works", close(data.get("closing_total"), 1070), data.get("closing_total"))
    except Exception as e:
        check("SCE with date objects works", False, repr(e))
    finally:
        conn.rollback(); cur.close()

# 3) _account_balances must normalize date objects to ISO strings (PG text<=date fix)
src = (ROOT / "app.py").read_text(encoding="utf-8-sig")
check("_account_balances normalizes date params", "isinstance(from_date, (datetime.date, datetime.datetime))" in src and "from_date.isoformat()[:10]" in src)

# 4) Ledger: lines sorted by (date, journal, line); running balance math correct
r = c.get("/api/reports/ledger?from=2026-02-01&to=2026-02-28", headers=H)
led = r.get_json() or {}
check("ledger HTTP 200", r.status_code == 200 and led.get("success") is not False, (r.status_code, led.get("message")))
cash = next((a for a in led.get("accounts", []) if a.get("code") == "1110"), {})
lines = cash.get("lines") or []
check("ledger cash lines sorted by date", [l["journal_date"] for l in lines] == sorted(l["journal_date"] for l in lines), [l["journal_date"] for l in lines])
check("ledger cash opening=1000", close(cash.get("opening_balance"), 1000), cash.get("opening_balance"))
ok_running = True
for l in lines:
    expected_raw = 1000 + sum(float(x["debit"]) - float(x["credit"]) for x in lines[: lines.index(l) + 1])
    if not close(l.get("running_balance_raw"), expected_raw):
        ok_running = False
check("ledger running balance (raw) correct per line", ok_running, [(l.get("journal_date"), l.get("running_balance_raw")) for l in lines])
check("ledger cash closing=1070", close(cash.get("closing_balance"), 1070), cash.get("closing_balance"))
check("ledger reconciliation flag", cash.get("reconciliation") is True, cash.get("reconciliation"))

# 5) Frontend markers for professional ledger rendering
html = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8-sig")
for marker in ("الرصيد الجاري", "إجمالي ", "ledger-table-body"):
    check("frontend ledger marker " + marker, marker in html)
check("ledger no longer crams sources into one blob cell", "sourceLines.join" not in html)

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL V357 SCE+LEDGER TESTS PASSED")
