"""Tour retest round 2 (isolated): expected-vs-actual for points 1-4 and 6
(point 5 treasury is covered by test_cash_guard.py, rerun separately).

P1 cost-accounts load + housing night cost (CPOR=10 for a 10 cost entry).
P2 BOM->work-order->consume->complete path with WIP 1330 journals.
P3 occupancy date required (clear 400, no generic error / no silent accept).
P4 variance actual = manual issues only (2), sales deductions + spoilage
   shown separately; departmental P&L direct costs broken down
   (entry 10 + COGS 10 = 20 explained, spoilage 10 separate).
P6 audit rows for custody create/return, spoilage approve, maintenance
   complete; maintenance complete tolerates null labor (fallback) and 404s
   unknown orders instead of silently succeeding."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_tour2_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}
today = m._today_riyadh().isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]
REST = centers["RESTAURANT"]["id"]

def items_by_id():
    return {x["id"]: x for x in c.get("/api/items", headers=H).get_json().get("items", [])}

def audit_rows(entity, action=None, entity_id=None):
    rows = (c.get("/api/audit-log", headers=H).get_json() or {}).get("audit_log") or []
    return [r for r in rows if r.get("entity") == entity
            and (action is None or r.get("action") == action)
            and (entity_id is None or str(r.get("entity_id")) == str(entity_id))]

# ---- P4 first (clean restaurant center, no cost entries yet) ----
s, ing = api("post", "/api/items", {"sku": "TEST-ING", "name_ar": "مكون اختبار", "type": "material", "uom": "piece", "current_cost": 10})
ing_id = ing["id"]
api("post", "/api/inventory/movements", {"item_id": ing_id, "movement_type": "in", "quantity": 10, "unit_cost": 10,
        "store_id": MAIN, "movement_date": today})
s, rec = api("post", "/api/recipes", {"name_ar": "TEST-RECIPE", "selling_price": 20, "vat_treatment": "exclusive",
             "ingredients": [{"component_type": "item", "item_id": ing_id, "quantity": 1}]})
rid = rec["id"]
s, sale = api("post", "/api/pos-sales", {"cost_center_id": REST, "sale_type": "food", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "items": [{"line_type": "recipe", "recipe_id": rid, "quantity": 1, "unit_price": 20}]})
check("P4 recipe sale ok (cost 10)", s == 200 and close(sale.get("total_cost"), 10), (s, sale))
s, sp = api("post", "/api/spoilage", {"item_id": ing_id, "quantity": 1, "reason": "TEST هالك", "cost_center_id": REST,
             "store_id": MAIN, "entry_date": today})
sp_id = sp["id"]
s, spa = api("put", f"/api/spoilage/{sp_id}/approve", {})
check("P6 spoilage approve ok", s == 200 and spa.get("success"), (s, spa))
api("post", "/api/inventory/movements", {"item_id": ing_id, "movement_type": "out", "quantity": 2, "unit_cost": 10,
        "store_id": MAIN, "cost_center_id": REST, "movement_date": today, "notes": "TEST صرف مطبخ"})
check("P4 ingredient stock = 6", close(items_by_id()[ing_id].get("current_stock"), 6), items_by_id()[ing_id])

s, var = api("get", f"/api/reports/variance?from={today}&to={today}")
vrow = next((r for r in (var.get("variance") or []) if r.get("item_id") == ing_id), {})
check("P4 variance theoretical=1", close(vrow.get("theoretical_qty"), 1), vrow)
check("P4 variance actual=2 (manual issues only, was 3 with pos_recipe)", close(vrow.get("actual_qty"), 2), vrow)
check("P4 variance sales_deduction_qty=1 shown separately", close(vrow.get("sales_deduction_qty"), 1), vrow)
check("P4 variance spoilage_qty=1 shown separately", close(vrow.get("spoilage_qty"), 1), vrow)
check("P4 variance value = (2-1)*10 = 10", close(vrow.get("variance_value"), 10), vrow)

# Cost entry 10 on restaurant -> PL direct becomes 20 WITH breakdown (entry 10 + COGS 10)
s, accounts = api("get", "/api/cost-accounts")
check("P1 cost-accounts API returns accounts", s == 200 and len(accounts.get("accounts") or []) >= 1, (s, accounts))
ca_id = accounts["accounts"][0]["id"]
s, ce_r = api("post", "/api/cost-entries", {"cost_account_id": ca_id, "amount": 10, "description": "TEST تكلفة مطعم",
                 "cost_center_id": REST, "entry_date": today})
check("P1 cost-entry on restaurant ok", s == 200 and ce_r.get("success"), (s, ce_r))
s, pl = api("get", f"/api/reports/departmental-pl?from={today}&to={today}")
prow = next((r for r in (pl.get("departmental_pl") or []) if r.get("center_id") == REST), {})
check("P4 PL direct=20 = entry 10 + COGS 10 (breakdown fields)", close(prow.get("direct_costs"), 20)
      and close(prow.get("entry_costs"), 10) and close(prow.get("cogs_costs"), 10), prow)
check("P4 PL spoilage=10 separate column", close(prow.get("spoilage_cost"), 10), prow)
check("P4 PL breakdown sums to direct", close(float(prow.get("entry_costs") or 0) + float(prow.get("petty_costs") or 0) + float(prow.get("cogs_costs") or 0), prow.get("direct_costs")), prow)

# ---- P1 + P3: housing unit, occupancy, night cost -> CPOR ----
s, hc = api("post", "/api/cost-centers", {"code": "TEST-HOUSE", "name_ar": "TEST سكن", "center_type": "profit"})
house_id = hc.get("id"); check("P1 housing center created", bool(house_id), (s, hc))
s, unit = api("post", "/api/accommodation-units", {"code": "TEST-U1", "name_ar": "وحدة اختبار", "unit_type": "suite",
             "cost_center_id": house_id, "capacity": 2})
unit_id = unit["id"]
s, occ = api("post", "/api/occupancy", {"unit_id": unit_id, "record_date": today, "occupied_nights": 1, "guests": 1})
check("P3 occupancy with date ok", s == 200 and occ.get("success"), (s, occ))
s, occ_empty = api("post", "/api/occupancy", {"unit_id": unit_id, "record_date": "", "occupied_nights": 1, "guests": 1})
check("P3 occupancy empty date rejected clearly (not silently accepted)", s == 400
      and "تاريخ الإشغال إلزامي" in str(occ_empty.get("message", "")), (s, occ_empty))
s, occ_bad = api("post", "/api/occupancy", {"unit_id": unit_id, "record_date": "2026-13-40", "occupied_nights": 1, "guests": 1})
check("P3 occupancy invalid date rejected clearly", s == 400 and "تاريخ الإشغال إلزامي" in str(occ_bad.get("message", "")), (s, occ_bad))
s, ce_h = api("post", "/api/cost-entries", {"cost_account_id": ca_id, "amount": 10, "description": "TEST تكلفة ليلة",
                 "cost_center_id": house_id, "entry_date": today})
check("P1 housing cost entry 10 ok", s == 200 and ce_h.get("success"), (s, ce_h))
s, cpor = api("get", f"/api/reports/cpor?from={today}&to={today}")
crow = next((r for r in (cpor.get("cpor") or []) if r.get("center_id") == house_id), {})
check("P1 CPOR night cost = 10 (not zero)", close(crow.get("total_cost"), 10) and close(crow.get("cpor"), 10)
      and close(crow.get("occupied_nights"), 1), crow)
s, cust = api("post", "/api/customers", {"name_ar": "TEST عميل جولة", "credit_limit": 0})
custs = c.get("/api/customers", headers=H).get_json().get("customers", [])
check("P3 customer created + listed immediately", s == 200 and cust.get("success")
      and any(x.get("id") == cust.get("id") for x in custs), (s, cust))

# ---- P2: BOM -> WO -> consume -> complete ----
s, prod = api("post", "/api/items", {"sku": "TEST-PROD", "name_ar": "منتج اختبار", "type": "product", "uom": "piece", "current_cost": 0})
prod_id = prod["id"]
s, comp = api("post", "/api/items", {"sku": "TEST-COMP", "name_ar": "خامة اختبار", "type": "material", "uom": "piece", "current_cost": 10})
comp_id = comp["id"]
api("post", "/api/inventory/movements", {"item_id": comp_id, "movement_type": "in", "quantity": 20, "unit_cost": 10,
        "store_id": MAIN, "movement_date": today})
s, bom = api("post", "/api/boms", {"code": "TEST-BOM1", "name_ar": "قائمة اختبار", "product_item_id": prod_id,
              "quantity_produced": 1, "bom_items": [{"component_item_id": comp_id, "quantity_required": 2, "unit_cost": 10}]})
check("P2 BOM created linked to product", s == 200 and bom.get("success") and bom.get("bom_id"), (s, bom))
s, boms = api("get", "/api/boms")
brow = next((b for b in (boms.get("boms") or []) if b.get("id") == bom["bom_id"]), {})
check("P2 BOM list carries product name/sku (UI link path)", brow.get("product_name_ar") == "منتج اختبار" and brow.get("product_sku") == "TEST-PROD", brow)
s, wo_bad = api("post", "/api/work-orders", {"quantity_planned": 1})
check("P2 WO without BOM rejected", s == 400 and wo_bad.get("success") is False, (s, wo_bad))
s, wo = api("post", "/api/work-orders", {"bom_id": bom["bom_id"], "quantity_planned": 1, "status": "planned"})
wo_id = wo.get("wo_id"); check("P2 WO created", s == 200 and wo.get("success"), (s, wo))
s, early = api("post", f"/api/work-orders/{wo_id}/complete", {"entry_date": today})
check("P2 complete before consume rejected", s == 400 and early.get("success") is False, (s, early))
s, cons = api("post", f"/api/work-orders/{wo_id}/consume", {"entry_date": today})
check("P2 consume materials ok (cost 20)", s == 200 and cons.get("success") and close(cons.get("consumed_cost"), 20)
      and cons.get("status") == "in_progress", (s, cons))
check("P2 component stock 20->18 after consume", close(items_by_id()[comp_id].get("current_stock"), 18), items_by_id()[comp_id])
s, cons2 = api("post", f"/api/work-orders/{wo_id}/consume", {"entry_date": today})
check("P2 double consume rejected", s == 400 and cons2.get("success") is False, (s, cons2))
s, done = api("post", f"/api/work-orders/{wo_id}/complete", {"entry_date": today})
check("P2 complete ok (qty1 cost20 unit20)", s == 200 and done.get("success") and close(done.get("quantity_completed"), 1)
      and close(done.get("total_cost"), 20) and close(done.get("unit_cost"), 20), (s, done))
check("P2 product stock = 1 after completion", close(items_by_id()[prod_id].get("current_stock"), 1), items_by_id()[prod_id])
s, done2 = api("post", f"/api/work-orders/{wo_id}/complete", {"entry_date": today})
check("P2 double complete rejected", s == 400 and done2.get("success") is False, (s, done2))
tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
t1330 = next((x for x in tb.get("trial_balance", []) if x.get("code") == "1330"), {})
check("P2 WIP 1330 nets to zero after completion (20 in / 20 out)", close(t1330.get("total_debit"), 20) and close(t1330.get("total_credit"), 20), t1330)
check("P2 trial balance still balanced", tb.get("balanced") is True, tb.get("balanced"))

# ---- P6: audit trail + maintenance completion robustness ----
s, cu = api("post", "/api/custody", {"employee_name": "TEST موظف", "item_description": "TEST عهدة"})
cu_id = cu["id"]
s, cur = api("put", f"/api/custody/{cu_id}/return", {"returned_date": today})
check("P6 custody create+return ok", cur.get("success") is True, (s, cu, cur))
check("P6 audit: custody create row with entity_id", len(audit_rows("custody", "create", cu_id)) == 1, audit_rows("custody", "create", cu_id))
check("P6 audit: custody return row with entity_id", len(audit_rows("custody", "return", cu_id)) == 1, audit_rows("custody", "return", cu_id))
check("P6 audit: spoilage approve row with entity_id", len(audit_rows("spoilage", "approve", sp_id)) == 1, audit_rows("spoilage", "approve", sp_id))
check("P6 audit: spoilage create row with entity_id", len(audit_rows("spoilage", "create", sp_id)) == 1, audit_rows("spoilage", "create", sp_id))
s, mo = api("post", "/api/maintenance-orders", {"order_type": "صيانة", "description": "TEST أمر صيانة", "labor_cost": 0, "parts_cost": 0})
mo_id = mo.get("id"); check("P6 maintenance order created", bool(mo_id), (s, mo))
s, moc_null = api("put", f"/api/maintenance-orders/{mo_id}/complete", {"labor_cost": None, "parts_cost": None})
check("P6 maintenance complete with null labor falls back (no generic 400)", s == 200 and moc_null.get("success"), (s, moc_null))
mos = c.get("/api/maintenance-orders", headers=H).get_json().get("maintenance_orders", [])
mrow = next((x for x in mos if x.get("id") == mo_id), {})
check("P6 maintenance order actually completed in DB", mrow.get("status") == "completed", mrow)
check("P6 audit: maintenance complete row", len(audit_rows("maintenance_order", "complete", mo_id)) == 1, audit_rows("maintenance_order", "complete", mo_id))
s, moc404 = api("put", "/api/maintenance-orders/999999/complete", {"labor_cost": 1, "parts_cost": 1})
check("P6 maintenance complete unknown order -> 404 (not silent success)", s == 404 and moc404.get("success") is False, (s, moc404))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL TOUR2 RE-TESTS PASSED")
