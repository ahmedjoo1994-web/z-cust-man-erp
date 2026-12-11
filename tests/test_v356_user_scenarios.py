"""Comprehensive tests for Z Cust Man v3.4.56 - User requested scenarios.
Tests:
1. SCE on empty period
2. SCE with opening balance + capital movement + profit
3. VAT with sale + full return (net sales = 0, output VAT = 0)
4. Full cycle: GRN → POS sale → customer settlement → return
"""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_v356_user_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
from app import app, get_db, post_journal  # noqa

c = app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
token = login.get_json()["token"]; H = {"Authorization": "Bearer " + str(token)}

with app.app_context():
    conn = get_db(); cur = conn.cursor(); cur.execute("SELECT id,company_id FROM users WHERE username='admin' LIMIT 1")
    row = cur.fetchone(); company_id = row["company_id"] if hasattr(row, "keys") else row[1]; cur.close()

def post(date, description, lines):
    with app.app_context():
        conn = get_db(); cur = conn.cursor()
        try:
            ids = [{"account_code": code, "debit": debit, "credit": credit, "description": description} for code, debit, credit in lines]
            jid = post_journal(cur, "sqlite", company_id, "TEST_user", date, description, "TEST_user", None, ids)
            conn.commit(); return jid
        finally: conn.rollback(); cur.close()

def get_report(path):
    response = c.get(path, headers=H); data = response.get_json() or {}
    check("HTTP " + path.split("?")[0], response.status_code == 200 and data.get("success") is not False, (response.status_code, data))
    return data

def reverse_document(doc_type, doc_id, reason="TEST reversing", reversal_date=None):
    data = {"reason": reason}
    if reversal_date: data["reversal_date"] = reversal_date
    r = c.post(f"/api/documents/{doc_type}/{doc_id}/reverse", json=data, headers=H)
    return r

# ============================================================
# TEST 1: SCE on empty period
# ============================================================
print("\n" + "="*70)
print("TEST 1: SCE on empty period (no data at all)")
print("="*70)
sce = get_report("/api/reports/changes-in-equity?from=2027-01-01&to=2027-12-31")
check("SCE empty: HTTP 200", sce.get("success") is not False, sce)
check("SCE empty: net_income=0", close(sce.get("net_income"), 0), sce)
check("SCE empty: opening=closing=0", close(sce.get("opening_total"), 0) and close(sce.get("closing_total"), 0), sce)
check("SCE empty: balanced", sce.get("reconciliation", {}).get("balanced") is True, sce.get("reconciliation"))

# ============================================================
# TEST 2: SCE with opening balance + capital movement + profit
# ============================================================
print("\n" + "="*70)
print("TEST 2: SCE with opening balance + capital movement + profit")
print("="*70)
FROM2 = "2026-02-01"; TO2 = "2026-02-28"

post("2026-01-31", "TEST opening equity", [("1110", 1000, 0), ("3110", 0, 600), ("3120", 0, 400)])
post("2026-02-05", "TEST revenue", [("1110", 590, 0), ("4110", 0, 500), ("2130", 0, 90)])
post("2026-02-06", "TEST COGS", [("5110", 200, 0), ("1310", 0, 200)])
post("2026-02-07", "TEST operating expense", [("5130", 100, 0), ("1110", 0, 100)])
post("2026-02-08", "TEST owner contribution", [("1110", 300, 0), ("3110", 0, 300)])
post("2026-02-09", "TEST distribution", [("3120", 50, 0), ("1110", 0, 50)])

inc = get_report(f"/api/reports/income-statement?from={FROM2}&to={TO2}")
check("income revenue=500", close(inc.get("revenue_total"), 500), inc.get("revenue_total"))
check("income COGS=200", close(inc.get("cost_of_goods_sold_total"), 200), inc.get("cost_of_goods_sold_total"))
check("income net profit=200", close(inc.get("net_profit"), 200), inc.get("net_profit"))

sce = get_report(f"/api/reports/changes-in-equity?from={FROM2}&to={TO2}")
check("SCE opening=1000", close(sce.get("opening_total"), 1000), sce.get("opening_total"))
check("SCE net_income=200", close(sce.get("net_income"), 200), sce.get("net_income"))
check("SCE other_movements=250", close(sce.get("other_movements"), 250), sce.get("other_movements"))
check("SCE closing=1450", close(sce.get("closing_total"), 1450), sce.get("closing_total"))
check("SCE balanced", sce.get("reconciliation", {}).get("balanced") is True, sce.get("reconciliation"))

bs = get_report(f"/api/reports/balance-sheet?as_of={TO2}")
check("SCE closing = BS equity+profit", close(sce.get("closing_total"), bs.get("totals", {}).get("equity", 0) + bs.get("current_profit", 0)), bs)
check("BS balanced", bs.get("balanced") is True, bs)

# ============================================================
# TEST 3: VAT with sale + full return
# ============================================================
print("\n" + "="*70)
print("TEST 3: VAT with sale + full return")
print("="*70)
FROM3 = "2026-03-01"; TO3 = "2026-03-31"

# Create item with stock via GRN first
r = c.post("/api/items", json={"sku": "TEST-VAT-ITEM", "name_ar": "منتج اختبار ضريبة", "type": "product", "uom": "piece", "current_stock": 100, "current_cost": 50, "standard_cost": 50}, headers=H)
item_result = r.get_json(); item_id = item_result.get("id")
check("create item", item_id is not None, item_result)

r = c.post("/api/stores", json={"code": "TEST-STORE", "name_ar": "مخزن اختبار"}, headers=H)
store_id = r.get_json().get("id", 1)

r = c.post("/api/cost-centers", json={"code": "TEST-CC", "name_ar": "مركز اختبار", "center_type": "profit", "headcount": 0}, headers=H)
cc_result = r.get_json(); cc_id = cc_result.get("id") if cc_result.get("success") else 1
check("create cost center", cc_result.get("success"), cc_result)

r = c.post("/api/goods-receipts", json={
    "supplier_name": "TEST Supplier", "store_id": store_id,
    "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": "2026-03-05",
    "items": [{"item_id": item_id, "quantity_purchase": 100, "unit_cost_purchase": 50, "price_includes_vat": False, "vat_rate": 15}]
}, headers=H)
grn_result = r.get_json(); grn_id = grn_result.get("id")
check("create GRN", grn_result.get("success"), grn_result)

# Create POS sale: 100 + 15 VAT = 115 total
r = c.post("/api/pos-sales", json={
    "sale_type": "bazaar", "payment_method": "cash",
    "vat_treatment": "exclusive", "vat_rate": 15,
    "cost_center_id": cc_id, "sale_date": "2026-03-05",
    "items": [{"line_type": "item", "item_id": item_id, "quantity": 1, "unit_price": 100}]
}, headers=H)
sale_result = r.get_json()
check("create sale", sale_result.get("success"), sale_result)
sale_id = sale_result.get("id") or sale_result.get("sale_id")
check("sale_id exists", sale_id is not None, sale_result)

vat_before = get_report(f"/api/reports/vat?from={FROM3}&to={TO3}")
check("VAT before: output VAT=15", close((vat_before.get("output") or {}).get("vat"), 15), vat_before.get("output"))
check("VAT before: output gross=115", close((vat_before.get("output") or {}).get("gross"), 115), vat_before.get("output"))

# Reverse the sale (full return)
r = c.post(f"/api/documents/invoice/{sale_id}/reverse", json={"reason": "TEST full return", "reversal_date": "2026-03-10"}, headers=H)
rev = r.get_json()
check("reverse sale accepted", rev.get("success"), rev)

vat_after = get_report(f"/api/reports/vat?from={FROM3}&to={TO3}")
check("VAT after: output VAT=0", close((vat_after.get("output") or {}).get("vat"), 0), vat_after.get("output"))
check("VAT after: output gross=0", close((vat_after.get("output") or {}).get("gross"), 0), vat_after.get("output"))
# net_vat_payable = output_vat - input_vat = 0 - 750 (from GRN) = -750, which is correct
check("VAT after: net_vat_payable reflects input VAT", close((vat_after.get("net_vat_payable") or 0), -750), vat_after.get("net_vat_payable"))

# ============================================================
# TEST 4: Full cycle: GRN → sale → collection → return
# ============================================================
print("\n" + "="*70)
print("TEST 4: Full cycle: GRN → POS sale → settlement → return")
print("="*70)
FROM4 = "2026-04-01"; TO4 = "2026-04-30"

# Step 1: GRN (purchase)
r = c.post("/api/goods-receipts", json={
    "supplier_name": "TEST Supplier", "store_id": store_id,
    "vat_treatment": "exclusive", "vat_rate": 15,
    "receipt_date": "2026-04-05",
    "items": [{"item_id": item_id, "quantity_purchase": 10, "unit_cost_purchase": 50, "price_includes_vat": False, "vat_rate": 15}]
}, headers=H)
grn_result = r.get_json(); grn_id = grn_result.get("id")
check("create GRN", grn_result.get("success"), grn_result)

# Step 2: Customer first (needed for credit sale)
r = c.post("/api/customers", json={"name_ar": "TEST Customer", "email": "test@customer.com"}, headers=H)
cust_result = r.get_json(); customer_id = cust_result.get("id")
check("create customer", customer_id is not None, cust_result)

# Step 3: POS Sale (payment_method=credit to create receivable)
r = c.post("/api/pos-sales", json={
    "sale_type": "bazaar", "payment_method": "credit",
    "vat_treatment": "exclusive", "vat_rate": 15,
    "cost_center_id": cc_id, "sale_date": "2026-04-10", "customer_id": customer_id,
    "items": [{"line_type": "item", "item_id": item_id, "quantity": 1, "unit_price": 80}]
}, headers=H)
sale_result = r.get_json(); sale_id4 = sale_result.get("id") or sale_result.get("sale_id")
check("create sale", sale_result.get("success"), sale_result)

# Step 4: Customer settlement (collection)
r = c.post("/api/customer-settlements", json={
    "customer_id": customer_id, "amount": 92,
    "payment_date": "2026-04-12", "payment_method": "cash"
}, headers=H)
settle_result = r.get_json()
check("create settlement", settle_result.get("success"), settle_result)

# Step 4: Reverse the sale
r = c.post(f"/api/documents/invoice/{sale_id4}/reverse", json={"reason": "TEST full return", "reversal_date": "2026-04-15"}, headers=H)
rev = r.get_json()
check("reverse sale accepted", rev.get("success"), rev)

# Verify final state
vat_final = get_report(f"/api/reports/vat?from={FROM4}&to={TO4}")
check("VAT final: output VAT=0", close((vat_final.get("output") or {}).get("vat"), 0), vat_final.get("output"))
check("VAT final: output gross=0", close((vat_final.get("output") or {}).get("gross"), 0), vat_final.get("output"))

inc_final = get_report(f"/api/reports/income-statement?from={FROM4}&to={TO4}")
check("Income final: revenue=0", close(inc_final.get("revenue_total"), 0), inc_final.get("revenue_total"))
check("Income final: COGS=0", close(inc_final.get("cost_of_goods_sold_total"), 0), inc_final.get("cost_of_goods_sold_total"))
check("Income final: net profit=0", close(inc_final.get("net_profit"), 0), inc_final.get("net_profit"))

tb = get_report(f"/api/reports/trial-balance?to={TO4}")
check("Trial Balance balanced", tb.get("balanced") is True, tb)

print("\n" + "="*70)
print(f"TEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails)
    sys.exit(1)
print("ALL USER SCENARIO TESTS PASSED")
