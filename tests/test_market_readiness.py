"""Market-readiness additions (isolated): built-in system integrity check
(admin-only) detects a deliberately unbalanced journal and passes clean
books; tax-number readiness flips warn->pass after settings save; login
rate limiting locks after 10 failures (429) even with correct password."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_readiness_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
def login(u, p="admin123"):
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    return r.status_code, r.get_json() or {}
s0, d0 = login("admin"); H = {"Authorization": "Bearer " + d0["token"]}
today = m._today_riyadh().isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    jid = m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST رأس مال", "TEST", None,
                         [{"account_code": "1110", "debit": 10000, "credit": 0},
                          {"account_code": "3110", "debit": 0, "credit": 10000}])
    conn.commit()
    # keep ids for the deliberate-unbalance step below
    cur.execute("SELECT id FROM journal_lines WHERE journal_id=? ORDER BY id LIMIT 1", (jid,))
    LINE1 = cur.fetchone()[0]
    cur.close()
    globals()["_JID"] = jid; globals()["_LINE1"] = LINE1

s, item = api("post", "/api/items", {"sku": "RDY-IT", "name_ar": "صنف جاهزية", "type": "product", "uom": "piece", "current_cost": 10})
api("post", "/api/inventory/movements", {"item_id": item["id"], "movement_type": "in", "quantity": 10, "unit_cost": 10,
        "store_id": MAIN, "movement_date": today})

def by_name(data, frag):
    return next((x for x in (data.get("checks") or []) if frag in x.get("name", "")), {})

s, sc = api("get", "/api/admin/system-check")
check("system-check runs (admin)", s == 200 and sc.get("success") and (sc.get("summary") or {}).get("total", 0) >= 12, (s, sc.get("summary")))
check("clean books: TB pass + no unbalanced + inventory tie pass",
      by_name(sc, "ميزان المراجعة").get("status") == "pass"
      and by_name(sc, "غير متوازنة").get("status") == "pass"
      and by_name(sc, "مخزون").get("status") == "pass", sc.get("checks"))
check("tax readiness warns before setting", by_name(sc, "الضريبي").get("status") == "warn", by_name(sc, "الضريبي"))
s, stu = api("put", "/api/settings", {"tax_number": "TEST-READY-TAX"})
check("settings tax saved", s == 200 and (stu.get("settings") or {}).get("tax_number") == "TEST-READY-TAX", (s, stu))
s, sc2 = api("get", "/api/admin/system-check")
check("tax readiness passes after setting", by_name(sc2, "الضريبي").get("status") == "pass", by_name(sc2, "الضريبي"))

# Deliberately unbalance the seed journal directly in DB -> checker must fail it
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("UPDATE journal_lines SET debit = debit + 7 WHERE id = ?", (_LINE1,))
    conn.commit(); cur.close()
s, sc3 = api("get", "/api/admin/system-check")
chk = by_name(sc3, "غير متوازنة")
check("checker DETECTS deliberate unbalanced journal (fail)", chk.get("status") == "fail", chk)
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("UPDATE journal_lines SET debit = debit - 7 WHERE id = ?", (_LINE1,))
    conn.commit(); cur.close()
s, sc4 = api("get", "/api/admin/system-check")
check("checker passes again after repair", by_name(sc4, "غير متوازنة").get("status") == "pass" and (sc4.get("summary") or {}).get("fail", 9) == 0, sc4.get("summary"))

# Non-admin cannot run the check
s2, d2 = login("costcontroller")
r = c.get("/api/admin/system-check", headers={"Authorization": "Bearer " + str(d2.get("token"))})
check("system-check non-admin 403", r.status_code == 403, r.status_code)

# Login rate limiting (LAST: locks admin for this process only)
codes = []
for _ in range(10):
    codes.append(login("admin", "wrong-password")[0])
check("10 wrong logins all 401", codes == [401] * 10, codes)
s_lock, d_lock = login("admin")
check("11th attempt (correct password) locked 429", s_lock == 429, (s_lock, d_lock))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL MARKET READINESS TESTS PASSED")
