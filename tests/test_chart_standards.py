"""Chart of Accounts standards: complete default chart, strict creation
validation (code format + section/type match + uniqueness + parent rules),
no deactivation of accounts with postings, backfill for existing companies
without altering custom/renamed accounts."""
import os
import pathlib
import re
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:500]) if extra else ""))
    if not cond: fails.append(name)

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_chart_standards_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
token = login.get_json()["token"]; H = {"Authorization": "Bearer " + token}
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor(); cur.execute("SELECT id,company_id FROM users WHERE username='admin' LIMIT 1")
    row = cur.fetchone(); CID = row["company_id"] if hasattr(row, "keys") else row[1]; cur.close()

def accounts():
    return (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])

def by_code(code, cid=None):
    return next((a for a in accounts() if a.get("code") == code), None)

# ---- 1. Default chart completeness + standards format ----
accs = accounts()
check("default chart has >=45 accounts", len(accs) >= 45, len(accs))
check("all codes are 4 digits", all(re.fullmatch(r"\d{4}", str(a.get("code") or "")) for a in accs),
      [a.get("code") for a in accs if not re.fullmatch(r"\d{4}", str(a.get("code") or ""))][:5])
check("codes unique", len({a.get("code") for a in accs}) == len(accs))
prefix_type = {"1": "asset", "2": "liability", "3": "equity", "4": "income", "5": "expense"}
check("prefix matches type for every default",
      all(prefix_type.get(str(a.get("code"))[0]) == (a.get("account_type") or "").lower() for a in accs),
      [(a.get("code"), a.get("account_type")) for a in accs if prefix_type.get(str(a.get("code"))[0]) != (a.get("account_type") or "").lower()][:5])
for code in ("1110", "1120", "1130", "1210", "1290", "1310", "1410", "1420", "2110", "2130", "2140", "2160", "2180",
             "2210", "2230", "3110", "3120", "3130", "4110", "5110", "5220", "5230", "5350", "5360"):
    check(f"standard account {code} exists", by_code(code) is not None)

# ---- 2. Creation validation: every invalid shape rejected ----
def add(payload):
    r = c.post("/api/accounts", json=payload, headers=H)
    return r.status_code, r.get_json() or {}

cases = [
    ("letters code", {"code": "ABCD", "name_ar": "اختبار", "account_type": "expense"}),
    ("3-digit code", {"code": "123", "name_ar": "اختبار", "account_type": "asset"}),
    ("5-digit code", {"code": "12345", "name_ar": "اختبار", "account_type": "asset"}),
    ("empty code", {"code": "", "name_ar": "اختبار", "account_type": "asset"}),
    ("missing name", {"code": "5199", "name_ar": "", "account_type": "expense"}),
    ("bad type", {"code": "5199", "name_ar": "اختبار", "account_type": "banana"}),
    ("prefix/type mismatch (4xxx as asset)", {"code": "4119", "name_ar": "اختبار", "account_type": "asset"}),
    ("prefix/type mismatch (1xxx as expense)", {"code": "1199", "name_ar": "اختبار", "account_type": "expense"}),
    ("duplicate code 1110", {"code": "1110", "name_ar": "اختبار", "account_type": "asset"}),
    ("nonexistent parent", {"code": "5199", "name_ar": "اختبار", "account_type": "expense", "parent_id": 999999}),
]
for name, payload in cases:
    status, data = add(payload)
    check(f"reject: {name}", status == 400 and data.get("success") is False, (status, data))
check("rejected creations added nothing", len(accounts()) == len(accs), (len(accs), len(accounts())))

# ---- 3. Valid creations accepted (incl. child with same-type parent) ----
status, data = add({"code": "5199", "name_ar": "مصروفات متنوعة", "account_type": "expense"})
check("accept valid expense 5199", status == 200 and data.get("success"), (status, data))
parent_id = data.get("id")
status, data = add({"code": "5198", "name_ar": "فرعي متنوع", "account_type": "expense", "parent_id": parent_id})
check("accept child with same-type parent", status == 200 and data.get("success"), (status, data))
cash = by_code("1110")
status, data = add({"code": "5197", "name_ar": "فرع خاطئ النوع", "account_type": "expense", "parent_id": cash["id"]})
check("reject child with different-type parent", status == 400 and data.get("success") is False, (status, data))
status, data = add({"code": "5197", "name_ar": "حساب غير مستخدم", "account_type": "expense"})
check("accept unused 5197", status == 200 and data.get("success"), (status, data))
unused_id = data.get("id")

# ---- 4. Deactivation guard ----
# Post a journal touching 5130 so it has history.
opex = by_code("5130")
r = c.post("/api/journal-entries", json={"entry_date": "2026-12-01", "description": "TEST chart posting", "lines": [
    {"account_id": opex["id"], "debit": 25, "credit": 0}, {"account_id": cash["id"], "debit": 0, "credit": 25}]}, headers=H)
check("seed posting to 5130", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
r = c.delete(f"/api/accounts/{opex['id']}", headers=H)
check("deactivate account WITH postings rejected", r.status_code == 400 and r.get_json().get("success") is False, (r.status_code, r.get_json()))
r = c.delete(f"/api/accounts/{unused_id}", headers=H)
check("deactivate unused account accepted", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
inactive = next((a for a in accounts() if a.get("id") == unused_id), {})
check("unused account now inactive", str(inactive.get("is_active")) in ("0", "False", "false"), inactive.get("is_active"))
# Posting to deactivated account must be rejected by journal flow
r = c.post("/api/journal-entries", json={"entry_date": "2026-12-02", "description": "TEST inactive posting", "lines": [
    {"account_id": unused_id, "debit": 5, "credit": 0}, {"account_id": cash["id"], "debit": 0, "credit": 5}]}, headers=H)
check("posting to inactive account rejected", r.status_code == 400 and r.get_json().get("success") is False, (r.status_code, r.get_json()))

# ---- 5. Backfill for existing companies (non-destructive) ----
r = c.post("/api/auth/register-public", json={"username": "charttenant", "password": "secret123",
             "full_name_ar": "مالك", "company_name": "شركة دليل اختبار", "email": "ct@test.com", "country_code": "SA"})
tenant = r.get_json() or {}
check("tenant registered", r.status_code == 200 and tenant.get("success"), (r.status_code, tenant))
tcid = tenant.get("company_id")
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor(); p = m._ph(m.get_db_type())
    cur.execute(f"SELECT COUNT(*) AS c FROM chart_of_accounts WHERE company_id={p}", (tcid,))
    trow = cur.fetchone(); tcount = trow["c"] if isinstance(trow, dict) else trow[0]
    check("tenant chart seeded complete", tcount >= 45, tcount)
    # Simulate an old company missing one standard account + a renamed default + a custom account
    cur.execute(f"DELETE FROM chart_of_accounts WHERE code='2160' AND company_id={p}", (tcid,))
    cur.execute(f"UPDATE chart_of_accounts SET name_ar='اسم مخصص للتجربة' WHERE code='4110' AND company_id={p}", (tcid,))
    cur.execute(f"INSERT INTO chart_of_accounts (code,name_ar,account_type,company_id) VALUES ('5196','حسابي الخاص','expense',{p})", (tcid,))
    conn.commit()
    added = m._ensure_default_chart(cur, m.get_db_type(), conn)
    cur.execute(f"SELECT COUNT(*) AS c FROM chart_of_accounts WHERE code='2160' AND company_id={p}", (tcid,))
    restored = cur.fetchone(); restored = restored["c"] if isinstance(restored, dict) else restored[0]
    cur.execute(f"SELECT name_ar FROM chart_of_accounts WHERE code='4110' AND company_id={p}", (tcid,))
    nm = cur.fetchone(); nm = nm["name_ar"] if isinstance(nm, dict) else nm[0]
    cur.execute(f"SELECT COUNT(*) AS c FROM chart_of_accounts WHERE code='5196' AND company_id={p}", (tcid,))
    custom = cur.fetchone(); custom = custom["c"] if isinstance(custom, dict) else custom[0]
    cur.close(); conn.rollback()
check("backfill restored missing 2160", restored == 1, (added, restored))
check("backfill preserved renamed account", nm == "اسم مخصص للتجربة", nm)
check("backfill preserved custom account", custom == 1, custom)

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL CHART STANDARD TESTS PASSED")
