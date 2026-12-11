"""Comprehensive tests for all v3.4.55 confirmed fixes reported via Instinct."""
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:500]) if extra else ""))
    if not cond:
        fails.append(name)

def close(a, b, eps=0.005):
    return abs(float(a or 0) - float(b or 0)) <= eps

# Fresh copy + fresh SQLite
tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_v355_fixes_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp)); os.environ["USE_POSTGRESQL"] = "false"; os.environ["DATABASE_URL"] = ""
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
token = login.get_json()["token"]; H = {"Authorization": "Bearer " + token}
today = m._today_riyadh().isoformat(); FROM = today[:8] + "01"; TO = today

# ---- Setup: company settings (SAR, 15% VAT) ----
c.put("/api/settings", json={"country_code": "SA", "base_currency": "SAR", "vat_rate": 15}, headers=H)

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
CENTER = centers[next(iter(centers))]["id"]
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
STORE = stores[next(iter(stores))]["id"]

# Create test item
r = c.post("/api/items", json={"sku": "TEST-V355-ITEM", "name_ar": "اختبار V355", "type": "product",
             "uom": "piece", "current_stock": 10, "current_cost": 90, "standard_cost": 90}, headers=H)
check("create test item", r.status_code == 200 and r.get_json().get("success"), r.get_json())
item_id = r.get_json()["id"]

# ---- Test 1: POS Sale + Reversal + Income Statement ----
sale_payload = {
    "sale_type": "bazaar", "payment_method": "cash", "vat_treatment": "exclusive",
    "vat_rate": 15, "cost_center_id": CENTER, "sale_date": today,
    "items": [{"line_type": "item", "item_id": item_id, "quantity": 1, "unit_price": 200}]
}
r = c.post("/api/pos-sales", json=sale_payload, headers=H)
check("create POS sale", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
sale_id = r.get_json()["id"]
# Debug: check raw DB row
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute(f"SELECT sale_number,total_amount,vat_amount,vat_rate,sale_date FROM pos_sales WHERE id = {m._ph(m.get_db_type())}", (sale_id,))
    row = m.dict_fetchone(cur, m.get_db_type()); cur.close()
    print(f"DEBUG pos_sales row: {row}")

# Check income BEFORE reversal
inc_before = c.get(f"/api/reports/income-statement?from={FROM}&to={TO}", headers=H).get_json()
check("income before: revenue=200", close(inc_before.get("revenue_total"), 200), inc_before.get("revenue_total"))
check("income before: COGS=90", close(inc_before.get("cost_of_goods_sold_total"), 90), inc_before.get("cost_of_goods_sold_total"))
check("income before: net=110", close(inc_before.get("net_profit"), 110), inc_before.get("net_profit"))

# Reverse the sale
r = c.post(f"/api/documents/invoice/{sale_id}/reverse", json={"reason": "TEST逆转", "reversal_date": today}, headers=H)
check("reverse POS sale", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))

# Check income AFTER reversal
inc_after = c.get(f"/api/reports/income-statement?from={FROM}&to={TO}", headers=H).get_json()
check("income after reversal: revenue=0", close(inc_after.get("revenue_total"), 0), inc_after.get("revenue_total"))
check("income after reversal: COGS=0", close(inc_after.get("cost_of_goods_sold_total"), 0), inc_after.get("cost_of_goods_sold_total"))
check("income after reversal: net=0", close(inc_after.get("net_profit"), 0), inc_after.get("net_profit"))
check("income after reversal: reconciliation", inc_after.get("reconciliation", {}).get("all_posted_journals_balanced") is True, inc_after.get("reconciliation"))

# ---- Test 2: VAT Report (fresh sale so earlier reversal can't contaminate "before") ----
vat_zero = c.get(f"/api/reports/vat?from={FROM}&to={TO}", headers=H).get_json()
base_out = float((vat_zero.get("output") or {}).get("vat") or 0)
r = c.post("/api/pos-sales", json=sale_payload, headers=H)
check("VAT sale created", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
vat_sale_id = r.get_json()["id"]
vat_before = c.get(f"/api/reports/vat?from={FROM}&to={TO}", headers=H).get_json()
check("VAT before: output VAT increases by sale VAT",
      close(float((vat_before.get("output") or {}).get("vat") or 0), base_out + 30), vat_before.get("output"))

r = c.post(f"/api/documents/invoice/{vat_sale_id}/reverse", json={"reason": "TEST VAT逆转", "reversal_date": today}, headers=H)
check("VAT reverse accepted", r.get_json().get("success") is True, r.get_json())
r2 = c.post(f"/api/documents/invoice/{vat_sale_id}/reverse", json={"reason": "TEST VAT逆转", "reversal_date": today}, headers=H)
# Note: second reverse should return duplicate
check("reverse duplicate returns duplicate", r2.get_json().get("duplicate") is True, r2.get_json())

vat_after = c.get(f"/api/reports/vat?from={FROM}&to={TO}", headers=H).get_json()
check("VAT after: output VAT back to base", close((vat_after.get("output") or {}).get("vat"), base_out), vat_after.get("output"))
check("VAT after: net VAT back to base", close((vat_after.get("net_vat_payable") or 0), float((vat_zero.get("net_vat_payable") or 0)), 0.01), vat_after.get("net_vat_payable"))

# ---- Test 3: Statement of Changes in Equity ----
sce_before = c.get(f"/api/reports/changes-in-equity?from={FROM}&to={TO}", headers=H)
check("SCE HTTP 200", sce_before.status_code == 200, (sce_before.status_code, sce_before.get_json()))
sce_before_data = sce_before.get_json() or {}
check("SCE has reconciliation", "reconciliation" in sce_before_data, sce_before_data)
check("SCE balanced", sce_before_data.get("reconciliation", {}).get("balanced") is True, sce_before_data.get("reconciliation"))

# ---- Test 4: Ledger Report ----
ledger = c.get(f"/api/reports/ledger?from={FROM}&to={TO}", headers=H)
check("Ledger HTTP 200", ledger.status_code == 200, (ledger.status_code, ledger.get_json()))
ledger_data = ledger.get_json() or {}
check("Ledger has accounts", isinstance(ledger_data.get("accounts"), list), ledger_data)

# ---- Test 5: Supplier Payment Overpayment Rejection ----
# Create GRN first
r = c.post("/api/goods-receipts", json={"supplier_name": "TEST-V355-SUP", "store_id": STORE, "vat_treatment": "exclusive",
             "vat_rate": 15, "receipt_date": today, "items": [{"item_id": item_id, "quantity_purchase": 1,
             "unit_cost_purchase": 100, "price_includes_vat": False, "vat_rate": 15}]}, headers=H)
check("create GRN", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
grn_id = r.get_json()["id"]

# Check payables
payables = c.get("/api/reports/payables", headers=H).get_json()
payable_rows = payables.get("payables", [])
supplier_row = next((x for x in payable_rows if str(x.get("supplier") or "").casefold() == "test-v355-sup"), {})
outstanding = float(supplier_row.get("outstanding") or 0)
check("supplier outstanding = 115", close(outstanding, 115), supplier_row)

# Try overpayment
r = c.post("/api/supplier-payments", json={"supplier_name": "TEST-V355-SUP", "grn_id": grn_id,
             "amount": 200, "payment_date": today, "payment_method": "cash"}, headers=H)
check("overpayment rejected", r.status_code == 400 and r.get_json().get("success") is False, (r.status_code, r.get_json()))

# Exact payment (admin override: this fixture does not seed treasury cash)
r = c.post("/api/supplier-payments", json={"supplier_name": "TEST-V355-SUP", "grn_id": grn_id,
             "amount": outstanding, "payment_date": today, "payment_method": "cash", "allow_cash_overdraft": True}, headers=H)
check("exact payment accepted", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))

# ---- Test 6: Petty Cash Negative/Zero Rejection ----
for amt in [-1, 0, "0", "-1"]:
    r = c.post("/api/petty-cash", json={"employee_name": "TEST", "description": "TEST petty", "amount": amt,
                                         "expense_date": today}, headers=H)
    check(f"petty rejects {amt!r}", r.status_code == 400 and r.get_json().get("success") is False, (r.status_code, r.get_json()))

# Positive petty
r = c.post("/api/petty-cash", json={"employee_name": "TEST", "description": "TEST petty", "amount": 50,
                                     "expense_date": today, "allow_cash_overdraft": True}, headers=H)
check("positive petty accepted", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
petty_id = r.get_json()["id"]

# Petty reversal
r = c.post(f"/api/documents/petty_cash/{petty_id}/reverse", json={"reason": "TEST petty reverse", "reversal_date": today}, headers=H)
check("petty reversal accepted", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))

# ---- Test 7: Clear System (dry run) ----
r = c.post("/api/admin/clear-system", json={"confirm": True, "reason": "TEST dry run", "dry_run": True}, headers=H)
check("clear system dry run accepted", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))

# ---- Test 9: Work Order Deletion (BEFORE closing period) ----
r = c.post("/api/boms", json={"code": "TEST-V355-BOM", "name_ar": "اختبار BOM", "product_item_id": item_id,
             "quantity_produced": 1}, headers=H)
check("create BOM", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
bom_id = r.get_json()["bom_id"]

r = c.post("/api/work-orders", json={"wo_number": "TEST-V355-WO", "bom_id": bom_id, "status": "planned",
             "quantity_planned": 1}, headers=H)
check("create work order", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))
wo_id = r.get_json()["wo_id"]

# Delete work order (should succeed - unposted, no effects, period still open)
r = c.delete(f"/api/documents/work_order/{wo_id}", json={"reason": "TEST WO delete"}, headers=H)
check("work order delete accepted", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))

# ---- Test 10: Period Close (after work order deletion) ----
r = c.post("/api/periods/close", json={"period": today[:7], "reason": "TEST close period"}, headers=H)
check("period close accepted after WO deletion", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails)
    sys.exit(1)
print("ALL V3.55 FIX TESTS PASSED")
