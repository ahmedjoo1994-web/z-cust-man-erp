"""Help center + support requests + ZATCA readiness (isolated):
support CRUD with company/user scoping and role gates, settings CR/ZATCA
status round-trip, system-check ZATCA data-completeness item."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_help_"))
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
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل مساعدة", "TEST", None,
                   [{"account_code": "1110", "debit": 1000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 1000}])
    conn.commit(); cur.close()

s, u1 = api("post", "/api/users", {"username": "helpacct", "password": "helpacct123", "role": "accountant", "full_name_ar": "محاسب مساعدة"})
if not u1.get("id"):
    s, u1 = api("post", "/api/users", {"username": "helpuser", "password": "helpuser123", "role": "user", "full_name_ar": "مستخدم مساعدة"})
    _un, _up = "helpuser", "helpuser123"
else:
    _un, _up = "helpacct", "helpacct123"
_l2 = c.post("/api/auth/login", json={"username": _un, "password": _up})
H2 = {"Authorization": "Bearer " + _l2.get_json()["token"]}
check("support test user login", _l2.status_code == 200, _l2.get_json())

# create as accountant, list own scope
s, sup = api("post", "/api/support-requests", {"subject": "استفسار قيد", "category": "محاسبة", "message": "كيف أرحل قيد افتتاحي؟"}, headers=H2)
check("accountant creates support request", s == 200 and sup.get("success") and sup.get("id"), (s, sup))
sup_id = sup.get("id")
s, lst = api("get", "/api/support-requests", headers=H2)
check("accountant lists ONLY own requests", s == 200 and len(lst.get("support_requests") or []) == 1 and (lst.get("support_requests") or [{}])[0].get("subject") == "استفسار قيد", lst)
s, supA = api("post", "/api/support-requests", {"subject": "طلب مدير", "category": "عام", "message": "رسالة المدير"})
s, lstA = api("get", "/api/support-requests")
check("admin lists company-wide (2)", s == 200 and len(lstA.get("support_requests") or []) == 2, lstA)
s, lstA2 = api("get", "/api/support-requests", headers=H2)
check("accountant still sees only own after admin request", len(lstA2.get("support_requests") or []) == 1, lstA2)

# validation
s, bad = api("post", "/api/support-requests", {"subject": "", "message": ""}, headers=H2)
check("empty support request rejected 400", s == 400 and bad.get("success") is False, (s, bad))
s, bad2 = api("post", "/api/support-requests", {"subject": "x" * 201, "message": "نص"}, headers=H2)
check("overlong subject rejected 400", s == 400, (s, bad2))

# reply gate + flow
r = c.put(f"/api/support-requests/{sup_id}", json={"status": "resolved", "admin_reply": "x"}, headers=H2)
check("accountant cannot reply (403)", r.status_code == 403, r.status_code)
s, upd = api("put", f"/api/support-requests/{sup_id}", {"status": "bogus"})
check("invalid status rejected 400", s == 400 and upd.get("success") is False, (s, upd))
s, upd = api("put", f"/api/support-requests/{sup_id}", {"status": "in_progress", "admin_reply": "نراجع القيد الافتتاحي ونرد"})
check("admin replies + status", s == 200 and upd.get("success") and upd.get("status") == "in_progress", (s, upd))
s, lst = api("get", "/api/support-requests", headers=H2)
_row = (lst.get("support_requests") or [{}])[0]
check("requester sees admin reply", _row.get("admin_reply") == "نراجع القيد الافتتاحي ونرد" and _row.get("status") == "in_progress", _row)
s, nf = api("put", "/api/support-requests/999999", {"status": "resolved"})
check("update missing request 404", s == 404, (s, nf))

# ZATCA readiness settings round-trip
s, saved = api("put", "/api/settings", {"tax_number": "300000000000003", "commercial_register": "1010123456",
             "city": "الرياض", "zatca_status": "generation_ready"})
check("settings save CR+zatca_status", s == 200 and saved.get("success"), (s, saved))
s, got = api("get", "/api/settings")
_st = got.get("settings") or {}
check("settings round-trip CR/zatca/tax/city",
      _st.get("commercial_register") == "1010123456" and _st.get("zatca_status") == "generation_ready"
      and _st.get("tax_number") == "300000000000003" and _st.get("city") == "الرياض", _st)
s, saved2 = api("put", "/api/settings", {"zatca_status": "bogus_value"})
s, got2 = api("get", "/api/settings")
check("invalid zatca_status ignored (keeps previous)", (got2.get("settings") or {}).get("zatca_status") == "generation_ready", got2.get("settings"))

# system-check zatca item passes with complete data (honest wording about certificate)
s, sc = api("get", "/api/admin/system-check")
_z = next((x for x in (sc.get("checks") or []) if "زاتكا" in str(x.get("name"))), {})
check("system-check ZATCA data item pass when complete", s == 200 and _z.get("status") == "pass" and "شهادة" in str(_z.get("detail")), (s, _z))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL HELP/SUPPORT TESTS PASSED")
