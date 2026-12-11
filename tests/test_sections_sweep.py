"""Section-by-section sweep of under-covered areas (isolated):
auth failures, tenant isolation, chart guards, JE into closed period,
POS oversell guard, customer credit limit, PR approval tenant isolation,
budget vs actual, backup admin-only, alerts/settings shapes, item
deactivation write-off idempotency."""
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

def close(a, b, eps=0.01): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_sections_"))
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
today = m._today_riyadh().isoformat(); period = today[:7]

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]

# --- S1 auth ---
s, d = login("admin", "wrong-password")
check("wrong password rejected 401", s == 401, (s, d))
r = c.get("/api/items")
check("unauthenticated items 401", r.status_code == 401, r.status_code)
r = c.get("/api/export/items.xlsx")
check("unauthenticated export 401", r.status_code == 401, r.status_code)

# --- S2 tenant isolation ---
s, item1 = api("post", "/api/items", {"sku": "SWEEP-ISO", "name_ar": "صنف عزل", "type": "product", "uom": "piece", "current_cost": 10})
r = c.post("/api/auth/register-public", json={"username": "sweeptenant", "password": "secret123",
             "full_name_ar": "مالك", "company_name": "شركة اختبار", "email": "sw@test.com", "country_code": "SA"})
TH = {"Authorization": "Bearer " + str((r.get_json() or {}).get("token"))}
s, titems = api("get", "/api/items", headers=TH)
check("tenant2 cannot see company1 item", s == 200 and not any(x.get("sku") == "SWEEP-ISO" for x in titems.get("items", [])), titems)
s, taccs = api("get", "/api/accounts", headers=TH)
check("tenant2 has own chart (1110 present)", s == 200 and any(x.get("code") == "1110" for x in taccs.get("accounts", [])), s)

# --- S3 chart guards ---
s, bad1 = api("post", "/api/accounts", {"code": "5131", "name_ar": "TEST خطأ", "name_en": "x", "account_type": "asset"})
check("wrong-section account rejected", s == 400 and "تعارض" in str(bad1.get("message", "")), (s, bad1))
s, bad2 = api("post", "/api/accounts", {"code": "999", "name_ar": "TEST قصير", "account_type": "asset"})
check("short code rejected", s == 400, (s, bad2))
s, good = api("post", "/api/accounts", {"code": "5199", "name_ar": "TEST مصروف آخر", "name_en": "Other", "account_type": "expense"})
check("valid expense account accepted", s == 200 and good.get("success"), (s, good))

# --- S4 PR approval tenant isolation ---
s, pr_item = api("post", "/api/items", {"sku": "SWEEP-PR", "name_ar": "صنف طلب", "type": "material",
             "uom": "piece", "standard_cost": 10, "current_cost": 10, "current_stock": 5})
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": BAZAAR,
             "items": [{"item_id": pr_item["id"], "quantity": 2}]})
check("PR created", s == 200 and pr.get("success"), (s, pr))
pr_id = pr["id"]
s, cross = api("post", f"/api/purchase-requisitions/{pr_id}/approve", {"action": "approve"}, headers=TH)
check("FIX: cross-tenant PR approval rejected 404", s == 404 and cross.get("success") is False, (s, cross))
s, own = api("post", f"/api/purchase-requisitions/{pr_id}/approve", {"action": "approve"})
check("own-company PR approval works", s == 200 and own.get("success"), (s, own))
s, grn = api("post", "/api/goods-receipts", {"supplier_name": "TEST-SWEEP-SUP", "store_id": MAIN, "pr_id": pr_id,
             "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": today,
             "items": [{"item_id": pr_item["id"], "quantity_purchase": 2, "unit_cost_purchase": 10,
                        "price_includes_vat": False, "vat_rate": 15}]})
check("GRN linked to approved PR", s == 200 and grn.get("success"), (s, grn))

# --- S5 JE into closed (empty past) period ---
s, closed = api("post", "/api/periods/close", {"period": "2026-10", "reason": "TEST إقفال فترة فارغة"})
check("empty past period closed", s == 200 and closed.get("success"), (s, closed))
s, je_late = api("post", "/api/journal-entries", {"entry_date": "2026-10-15", "description": "TEST رجعي",
                    "lines": [{"account_code": "5130", "debit": 5, "credit": 0}, {"account_code": "1110", "debit": 0, "credit": 5}]})
check("JE into closed period rejected", s == 400 and je_late.get("success") is False, (s, je_late))

# --- S6 POS oversell + S7 credit limit ---
s, it = api("post", "/api/items", {"sku": "SWEEP-SELL", "name_ar": "صنف بيع", "type": "product", "uom": "piece", "current_cost": 30})
api("post", "/api/inventory/movements", {"item_id": it["id"], "movement_type": "in", "quantity": 1, "unit_cost": 30,
        "store_id": MAIN, "movement_date": today})
s, over = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "items": [{"line_type": "item", "item_id": it["id"], "quantity": 5, "unit_price": 100}]})
check("POS oversell beyond stock rejected", s == 400 and "غير كافٍ" in str(over.get("message", "")), (s, over))
s, cust = api("post", "/api/customers", {"name_ar": "TEST-SWEEP-CUST", "credit_limit": 100})
s, lim = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "credit",
             "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "items": [{"line_type": "item", "item_id": it["id"], "quantity": 1, "unit_price": 100}]})
check("credit sale over limit 100 rejected (gross115)", s == 400 and "ائتمان" in str(lim.get("message", "")), (s, lim))
s, ok_sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "credit",
             "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "items": [{"line_type": "item", "item_id": it["id"], "quantity": 1, "unit_price": 10}]})
check("credit sale within limit accepted", s == 200 and ok_sale.get("success"), (s, ok_sale))

# --- S8 budget vs actual ---
s, bud = api("post", "/api/budgets", {"cost_center_id": BAZAAR, "period": period, "budget_amount": 1000, "notes": "TEST"})
check("budget posted", s == 200 and bud.get("success"), (s, bud))
# seed treasury for petty guard then petty with center (JE expense counts as actual via cost_center on journal lines? petty posts 5130 with cost_center_id)
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل", "TEST", None,
                   [{"account_code": "1110", "debit": 5000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 5000}])
    conn.commit(); cur.close()
s, petty = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST موازنة", "amount": 25,
              "expense_date": today, "payment_method": "cash", "cost_center_id": BAZAAR})
check("petty with center posted", s == 200 and petty.get("success"), (s, petty))
s, bva = api("get", f"/api/reports/budget-vs-actual?period={period}")
brow = next((x for x in (bva.get("budget_vs_actual") or []) if x.get("center_id") == BAZAAR), {})
check("budget vs actual: budget1000 actual>=25 variance<1000", close(brow.get("budget"), 1000)
      and float(brow.get("actual") or 0) >= 25 and close(brow.get("variance"), 1000 - float(brow.get("actual") or 0)), brow)

# --- S9 backup admin-only ---
r = c.get("/api/backup/export", headers=H)
check("backup export admin ok", r.status_code == 200, r.status_code)
s2, d2 = login("costcontroller")
r = c.get("/api/backup/export", headers={"Authorization": "Bearer " + str(d2.get("token"))})
check("backup export non-admin 403", r.status_code == 403, r.status_code)

# --- S10 alerts + settings shapes ---
s, alerts = api("get", "/api/alerts")
check("alerts endpoint shape", s == 200 and isinstance(alerts.get("alerts") or alerts.get("items") or [], list), (s, list(alerts.keys())))
s, settings = api("get", "/api/settings")
vat_rate = (settings.get("settings") or {}).get("vat_rate")
check("settings has numeric vat_rate", s == 200 and vat_rate is not None and float(vat_rate) >= 0, (s, vat_rate))

# --- S11 item deactivation write-off (once only) ---
s, wit = api("post", "/api/items", {"sku": "SWEEP-WO", "name_ar": "صنف حذف", "type": "product", "uom": "piece", "current_cost": 10})
api("post", "/api/inventory/movements", {"item_id": wit["id"], "movement_type": "in", "quantity": 5, "unit_cost": 10,
        "store_id": MAIN, "movement_date": today})
before1310 = gl("1310"); before5130 = gl("5130")
s, del1 = api("delete", f"/api/items/{wit['id']}")
check("item deactivated", s == 200 and del1.get("success"), (s, del1))
check("write-off 50: 1310 -50, 5130 +50", close(gl("1310"), before1310 - 50) and close(gl("5130"), before5130 + 50),
      (before1310, gl("1310"), before5130, gl("5130")))
s, del2 = api("delete", f"/api/items/{wit['id']}")
check("second delete idempotent (no double write-off)", s == 200 and close(gl("1310"), before1310 - 50) and close(gl("5130"), before5130 + 50),
      (s, del2, gl("1310"), gl("5130")))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL SECTIONS SWEEP TESTS PASSED")
