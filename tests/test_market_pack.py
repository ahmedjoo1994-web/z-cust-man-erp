"""Market-readiness pack (isolated): complete company backup export with
sha256 manifest (journal_lines actually exported, no password hashes,
newer tables included), restore-drill verify endpoint (checksum/counts/
balanced journals, tamper detection, legacy no-manifest rejection),
audit-log filters, system-check backup-lifecycle item, role gates."""
import copy
import hashlib
import json
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:400]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.02): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_mktpack_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}
td = m._today_riyadh(); today = td.isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل حزمة", "TEST", None,
                   [{"account_code": "1110", "debit": 1000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 1000}])
    conn.commit(); cur.close()

s, cust = api("post", "/api/customers", {"name_ar": "TEST-MKT-CUST"})

# --- health ---
r = c.get("/api/health")
check("public /api/health ok without auth", r.status_code == 200 and (r.get_json() or {}).get("status") == "ok", r.get_json())
s, hd = api("get", "/api/health/details")
check("admin health/details reports version", s == 200 and hd.get("version") == "3.4.88", hd)

# --- backup export completeness + manifest ---
r = c.get("/api/backup/export", headers=H)
check("backup export 200 json attachment", r.status_code == 200 and "application/json" in (r.content_type or ""), r.status_code)
bk = json.loads(r.data.decode("utf-8"))
tables = bk.get("tables") or {}
man = bk.get("manifest") or {}
check("backup includes journal_lines rows (not error dict)",
      isinstance(tables.get("journal_lines"), list) and len(tables.get("journal_lines") or []) >= 2, str(tables.get("journal_lines"))[:200])
check("backup includes newer tables (customers/sales_returns/hotel outlets)",
      "customers" in tables and "sales_returns" in tables and "hotel_outlets" in tables and "hotel_outlet_orders" in tables, sorted(tables.keys())[:50])
check("backup strips password_hash from users",
      all("password_hash" not in u for u in (tables.get("users") or []) if isinstance(u, dict)), (tables.get("users") or [{}])[0].keys() if tables.get("users") else None)
_sha = hashlib.sha256(json.dumps(tables, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()
check("manifest sha256 matches tables + counts match lengths",
      man.get("sha256") == _sha and man.get("company_id") == CID
      and all(man.get("table_counts", {}).get(t) == len(v) for t, v in tables.items() if isinstance(v, list)), man.get("sha256"))

# --- verify endpoint: good / tampered / legacy ---
s, good = api("post", "/api/backup/verify", {"backup": bk})
check("verify good backup valid (checksum+counts+balanced)",
      s == 200 and good.get("valid") is True and (good.get("checks") or {}).get("checksum_ok") is True
      and (good.get("checks") or {}).get("journals_balanced") is True and (good.get("checks") or {}).get("total_rows", 0) > 0, good)
bad = copy.deepcopy(bk)
if bad["tables"].get("items"):
    bad["tables"]["items"][0]["name_ar"] = "معدّل"
else:
    bad["tables"]["journal_lines"][0]["debit"] = 999999
s, vbad = api("post", "/api/backup/verify", {"backup": bad})
check("verify tampered backup rejected (checksum)", s == 200 and vbad.get("valid") is False and vbad.get("errors"), vbad)
legacy = {"tables": bk["tables"]}
s, vleg = api("post", "/api/backup/verify", {"backup": legacy})
check("verify legacy no-manifest backup rejected with guidance", s == 200 and vleg.get("valid") is False and any("بصمة" in e for e in (vleg.get("errors") or [])), vleg)
s, vempty = api("post", "/api/backup/verify", {})
check("verify empty payload is clean 400 (no 5xx)", s == 400 and vempty.get("valid") is False, (s, vempty))

# --- audit log filters + system-check lifecycle item ---
s, al = api("get", "/api/audit-log?entity=backup&limit=50")
check("audit-log entity filter returns only backup rows (export+verify audited)",
      s == 200 and len(al.get("audit_log") or []) >= 2 and all(r.get("entity") == "backup" for r in (al.get("audit_log") or [])), al)
s, al2 = api("get", "/api/audit-log?limit=2")
check("audit-log limit respected", s == 200 and len(al2.get("audit_log") or []) <= 2, al2)
s, sc = api("get", "/api/admin/system-check")
_bkchk = next((x for x in (sc.get("checks") or []) if "نسخة احتياطية" in str(x.get("name")) and "موثقة" in str(x.get("name"))), {})
check("system-check includes backup lifecycle pass after export", s == 200 and _bkchk.get("status") == "pass", _bkchk)

# --- role gates: non-admin cannot export/verify/audit ---
s, u1 = api("post", "/api/users", {"username": "mktacct", "password": "mktacct123", "role": "accountant", "full_name_ar": "محاسب اختبار"})
if not u1.get("id"):
    s, u1 = api("post", "/api/users", {"username": "mktuser", "password": "mktuser123", "role": "user", "full_name_ar": "مستخدم اختبار"})
    _uname, _upw = "mktuser", "mktuser123"
else:
    _uname, _upw = "mktacct", "mktacct123"
check("non-admin test user created", bool(u1.get("id")), u1)
_l2 = c.post("/api/auth/login", json={"username": _uname, "password": _upw})
H2 = {"Authorization": "Bearer " + _l2.get_json()["token"]}
r = c.get("/api/backup/export", headers=H2)
check("non-admin backup export denied 403", r.status_code == 403, r.status_code)
r = c.post("/api/backup/verify", json={"backup": bk}, headers=H2)
check("non-admin backup verify denied 403", r.status_code == 403, r.status_code)
r = c.get("/api/audit-log", headers=H2)
check("non-admin audit-log denied 403", r.status_code == 403, r.status_code)

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL MARKET PACK TESTS PASSED")
