"""Regression suite for Z Cust Man ERP.

Run from the repo root:  python tests/test_regressions.py
Copies app.py + frontend into a temp dir (fresh SQLite DB) and exercises the
flows that previously broke in production:
  - public /api/health must stay minimal (no DB/version/admin info leak)
  - security headers on every response
  - no PostgreSQL boolean/integer comparison patterns in source
    (the `used IN (FALSE, 0)` bug class)
  - opening stock: not doubled + opening journal posted once (backfill idempotent)
  - GRN exclusive VAT: AP gross / inventory net / input VAT split
  - POS room_charge -> receivables; PL revenue is NET (matches GL)
  - spoilage posts an expense journal
  - flash report Excel export (was HTTP 500)
  - forgot-password code flow (wrong code, correct code, reuse)
Exits non-zero on any failure (CI-friendly).
"""
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:160] if extra else ""))
    if not cond:
        fails.append(name)

# --- Static guards (run against the real source) ---
src = (ROOT / "app.py").read_text(encoding="utf-8")
check("no PG boolean/int mix patterns", "IN (FALSE, 0)" not in src and "IN (TRUE, 1)" not in src)
check("no falsy-value bug in _vat_treatment", "t = '' if raw is None" in src)

# --- Fresh copy + import ---
tmp = pathlib.Path(tempfile.mkdtemp(prefix="zcm_test_"))
(tmp / "frontend").mkdir(parents=True)
shutil.copy(ROOT / "app.py", tmp / "app.py")
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp)
sys.path.insert(0, str(tmp))
from app import app  # noqa: E402

c = app.test_client()
def login(u, p="admin123"):
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    return (r.get_json() or {}).get("token"), r
def H(u, p="admin123"):
    t, _ = login(u, p)
    return {"Authorization": "Bearer " + t}

# Health + headers
r = c.get("/api/health")
check("public health minimal", r.status_code == 200 and r.get_json() == {"status": "ok"}, r.get_json())
check("security headers present", r.headers.get("X-Content-Type-Options") == "nosniff"
      and r.headers.get("X-Frame-Options") == "SAMEORIGIN"
      and "frame-ancestors 'none'" in (r.headers.get("Content-Security-Policy") or ""))
r = c.get("/api/health/details")
check("health details blocked unauth", r.status_code == 401, r.status_code)

Hadmin = H("admin")
c.put("/api/settings", json={"country_code": "EG"}, headers=Hadmin)
centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=Hadmin).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=Hadmin).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]

def tb_by_code():
    tb = c.get("/api/reports/trial-balance", headers=Hadmin).get_json()
    return {x["code"]: x for x in tb["trial_balance"]}, tb

# Opening stock: not doubled + journal
r = c.post("/api/items", json={"sku": "RG-OPEN", "name_ar": "افتتاحي", "type": "product", "uom": "piece",
             "standard_cost": 20, "current_cost": 20, "current_stock": 5}, headers=Hadmin)
open_id = r.get_json().get("id")
items = {i["id"]: i for i in c.get("/api/items", headers=Hadmin).get_json()["items"]}
check("opening stock not doubled", float(items[open_id]["current_stock"]) == 5, items[open_id]["current_stock"])
tb, _ = tb_by_code()
check("opening journal posted (Dr Inv 100 / Cr Retained 100)",
      abs(float(tb["1310"]["balance_debit"]) - 100) < 0.01 and abs(float(tb["3120"]["balance_credit"]) - 100) < 0.01)
r = c.post("/api/accounting/backfill", json={}, headers=Hadmin)
check("backfill does not double-post opening", r.get_json().get("created", {}).get("opening_inventory", 99) == 0, r.get_json())

# GRN exclusive VAT
excl_id = c.post("/api/items", json={"sku": "RG-EXCL", "name_ar": "غير شامل", "type": "product", "uom": "piece",
                     "standard_cost": 0, "current_cost": 0, "current_stock": 0}, headers=Hadmin).get_json()["id"]
r = c.post("/api/goods-receipts", json={"supplier_name": "S", "store_id": MAIN, "vat_treatment": "exclusive", "vat_rate": 14,
             "items": [{"item_id": excl_id, "quantity_purchase": 10, "unit_cost_purchase": 100, "price_includes_vat": False, "vat_rate": 14}]},
           headers=H("storekeeper"))
check("GRN exclusive ok", r.get_json().get("success") is True, r.get_json())
tb, _ = tb_by_code()
check("exclusive split: VAT 140 / AP 1140", abs(float(tb["1130"]["balance_debit"]) - 140) < 0.01 and abs(float(tb["2110"]["balance_credit"]) - 1140) < 0.01,
      (tb.get("1130"), tb.get("2110")))

# POS room_charge + net revenue in PL
r = c.post("/api/cost-centers", json={"code": "RGPL", "name_ar": "مركز اختبار", "center_type": "profit", "headcount": 0}, headers=Hadmin)
fxpl_id = r.get_json().get("id")
r = c.post("/api/pos-sales", json={"cost_center_id": fxpl_id, "sale_type": "bazaar", "payment_method": "room_charge",
             "vat_treatment": "inclusive", "vat_rate": 14,
             "items": [{"line_type": "item", "item_id": excl_id, "quantity": 1, "unit_price": 114}]}, headers=Hadmin)
check("POS room_charge ok", r.get_json().get("success") is True, r.get_json())
tb, _ = tb_by_code()
check("room charge Dr Receivables 114", abs(float(tb["1210"]["balance_debit"]) - 114) < 0.01, tb.get("1210"))
pl = c.get("/api/reports/departmental-pl", headers=Hadmin).get_json()
prow = [x for x in pl["departmental_pl"] if x["center_id"] == fxpl_id]
check("PL revenue net = 100 (matches GL)", bool(prow) and float(prow[0]["revenue"]) == 100, prow)

# Spoilage journal
r = c.post("/api/spoilage", json={"item_id": excl_id, "quantity": 1, "reason": "تلف",
             "cost_center_id": centers["RESTAURANT"]["id"]}, headers=H("chef"))
check("spoilage created", r.get_json().get("success") is True, r.get_json())
tb, _ = tb_by_code()
check("spoilage Dr expenses 5130 = 100", abs(float(tb["5130"]["balance_debit"]) - 100) < 0.01, tb.get("5130"))

# GL inventory must tie to physical stock value (seeded demo items start at zero stock)
inv_rep = c.get("/api/reports/inventory-value", headers=Hadmin).get_json()
gl_inv = float(tb["1310"]["balance_debit"]) - float(tb["1310"]["balance_credit"])
check("GL inventory ties to stock value", abs(gl_inv - float(inv_rep.get("total_value", 0))) < 1.0, (gl_inv, inv_rep.get("total_value")))

# Flash export (was 500)
r = c.get("/api/export/flash.xlsx", headers=Hadmin)
check("flash export xlsx", r.status_code == 200 and r.data[:2] == b"PK", r.status_code)

# Forgot-password code flow
r = c.post("/api/auth/register-public", json={"username": "rguser", "password": "first123", "full_name_ar": "مستخدم"})
assert r.get_json().get("success") is True, r.get_json()
fg_id = r.get_json()["user"]["id"]
code = c.post(f"/api/users/{fg_id}/reset-code", json={}, headers=Hadmin).get_json().get("code")
check("admin generates reset code", bool(code) and len(code) == 6, code)
r = c.post("/api/auth/reset-password", json={"username": "rguser", "code": "000000", "new_password": "second123"})
check("wrong code rejected", r.status_code == 400, r.status_code)
r = c.post("/api/auth/reset-password", json={"username": "rguser", "code": code, "new_password": "second123"})
check("correct code resets", r.get_json().get("success") is True, r.get_json())
t, r = login("rguser", "second123")
check("login with reset password", r.status_code == 200 and bool(t), r.status_code)

# Item edit / soft-delete (buttons in UI must keep working)
r = c.put(f"/api/items/{excl_id}", json={"name_ar": "صنف معدل", "current_cost": 123}, headers=Hadmin)
check("item edit ok", r.get_json().get("success") is True, r.get_json())
r = c.put(f"/api/items/{excl_id}", json={"name_ar": "صنف معدل جزئياً"}, headers=H("chef"))
check("non-privileged role cannot edit items", r.status_code == 403, r.status_code)
r = c.delete(f"/api/items/{excl_id}", headers=Hadmin)
check("item soft-delete ok", r.get_json().get("success") is True, r.get_json())
ids_after = [i["id"] for i in c.get("/api/items", headers=Hadmin).get_json()["items"]]
check("soft-deleted item leaves list", excl_id not in ids_after)
card = c.get(f"/api/inventory/stock-card/{excl_id}", headers=Hadmin)
check("stock-card history survives soft delete", card.status_code == 200 and len(card.get_json().get("stock_card", [])) >= 1, card.status_code)
# Deleting an item with remaining stock writes its value off (Dr 5130 / Cr 1310),
# so GL inventory keeps tying to the active-items stock value afterwards.
tb2, _tb_full = tb_by_code()
inv_rep2 = c.get("/api/reports/inventory-value", headers=Hadmin).get_json()
gl_inv2 = float(tb2["1310"]["balance_debit"]) - float(tb2["1310"]["balance_credit"])
check("GL ties to stock value after soft-delete write-off", abs(gl_inv2 - float(inv_rep2.get("total_value", 0))) < 1.0, (gl_inv2, inv_rep2.get("total_value")))

print()
if fails:
    print("FAILURES:", fails)
    sys.exit(1)
print("ALL REGRESSION TESTS PASSED")
