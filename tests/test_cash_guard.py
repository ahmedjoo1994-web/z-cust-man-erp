"""Cash guard: no cash-out above treasury/bank balance unless a manager
explicitly overrides with allow_cash_overdraft. Applies to supplier payments
and petty cash. Also verifies override is manager-only and audited in payload."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_cash_guard_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
def login(u, p="admin123"):
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    return (r.get_json() or {}).get("token"), r.get_json()
token, _ = login("admin"); H = {"Authorization": "Bearer " + token}
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor(); cur.execute("SELECT id,company_id FROM users WHERE username='admin' LIMIT 1")
    row = cur.fetchone(); CID = row["company_id"] if hasattr(row, "keys") else row[1]; cur.close()

def seed_cash(amount, code="1110"):
    with m.app.app_context():
        conn = m.get_db(); cur = conn.cursor()
        try:
            m.post_journal(cur, "sqlite", CID, "TEST", "2026-05-01", "TEST تمويل خزينة", "TEST", None,
                           [{"account_code": code, "debit": amount, "credit": 0},
                            {"account_code": "3110", "debit": 0, "credit": amount}])
            conn.commit()
        finally:
            conn.rollback(); cur.close()

def cash_balance(code="1110"):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

today = m._today_riyadh().isoformat()

# Seed treasury exactly 345 (the reported scenario)
seed_cash(345)
check("treasury seeded 345", close(cash_balance("1110"), 345), cash_balance("1110"))

# Supplier payable 575 via GRN (500 + 75 VAT @15%)
r = c.post("/api/items", json={"sku": "TEST-CASH-ITEM", "name_ar": "صنف نقدية", "type": "product", "uom": "piece",
             "current_stock": 0, "current_cost": 0}, headers=H)
item_id = r.get_json()["id"]
r = c.post("/api/goods-receipts", json={"supplier_name": "TEST-CASH-SUP", "store_id": 1, "vat_treatment": "exclusive",
             "vat_rate": 15, "receipt_date": today,
             "items": [{"item_id": item_id, "quantity_purchase": 1, "unit_cost_purchase": 500, "price_includes_vat": False, "vat_rate": 15}]}, headers=H)
check("seed GRN 575 payable", r.get_json().get("success"), r.get_json()); grn_id = r.get_json()["id"]

# 1) Payment above treasury rejected with structured details, nothing mutated
r = c.post("/api/supplier-payments", json={"supplier_name": "TEST-CASH-SUP", "grn_id": grn_id, "amount": 575,
             "payment_date": today, "payment_method": "cash"}, headers=H)
d = r.get_json() or {}
check("over-treasury payment rejected 400", r.status_code == 400 and d.get("success") is False, (r.status_code, d))
check("rejection carries insufficient_cash + balances",
      d.get("insufficient_cash") is True and close(d.get("cash_balance"), 345) and close(d.get("shortfall"), 230)
      and d.get("cash_account") == "1110", d)
check("treasury unchanged after rejection", close(cash_balance("1110"), 345), cash_balance("1110"))
pays = (c.get("/api/supplier-payments", headers=H).get_json() or {}).get("payments", [])
check("no payment row created", len([p for p in pays if p.get("supplier_name") == "TEST-CASH-SUP"]) == 0, pays)

# 2) Non-manager override attempt still rejected (accountant token)
token2, _ = login("costcontroller"); H2 = {"Authorization": "Bearer " + str(token2)}
r = c.post("/api/supplier-payments", json={"supplier_name": "TEST-CASH-SUP", "grn_id": grn_id, "amount": 575,
             "payment_date": today, "payment_method": "cash", "allow_cash_overdraft": True}, headers=H2)
check("non-manager override rejected", r.status_code == 400 and (r.get_json() or {}).get("success") is False, (r.status_code, r.get_json()))

# 3) Manager override with explicit flag succeeds and is flagged in response
r = c.post("/api/supplier-payments", json={"supplier_name": "TEST-CASH-SUP", "grn_id": grn_id, "amount": 575,
             "payment_date": today, "payment_method": "cash", "allow_cash_overdraft": True,
             "notes": "TEST override"}, headers=H)
d = r.get_json() or {}
check("manager override accepted", r.status_code == 200 and d.get("success"), (r.status_code, d))
check("override flagged in response", d.get("cash_override") is True, d)
check("treasury now -230 (explicit override only)", close(cash_balance("1110"), -230), cash_balance("1110"))

# 4) Petty cash above balance rejected; manager override accepted
r = c.post("/api/petty-cash", json={"employee_name": "TEST", "description": "TEST petty over", "amount": 10,
             "expense_date": today, "payment_method": "cash"}, headers=H)
d = r.get_json() or {}
check("petty over negative treasury rejected", r.status_code == 400 and d.get("insufficient_cash") is True, (r.status_code, d))
seed_cash(1000)
r = c.post("/api/petty-cash", json={"employee_name": "TEST", "description": "TEST petty ok", "amount": 10,
             "expense_date": today, "payment_method": "cash"}, headers=H)
check("petty within balance accepted", r.status_code == 200 and r.get_json().get("success"), (r.status_code, r.get_json()))

# 5) Bank account guarded separately (1120 balance is 0 -> bank payment rejected)
r = c.post("/api/goods-receipts", json={"supplier_name": "TEST-CASH-SUP2", "store_id": 1, "vat_treatment": "exclusive",
             "vat_rate": 15, "receipt_date": today,
             "items": [{"item_id": item_id, "quantity_purchase": 1, "unit_cost_purchase": 100, "price_includes_vat": False, "vat_rate": 15}]}, headers=H)
grn2 = r.get_json()["id"]
r = c.post("/api/supplier-payments", json={"supplier_name": "TEST-CASH-SUP2", "grn_id": grn2, "amount": 115,
             "payment_date": today, "payment_method": "bank"}, headers=H)
d = r.get_json() or {}
check("bank payment over empty bank rejected (cash_account=1120)",
      r.status_code == 400 and d.get("cash_account") == "1120" and close(d.get("cash_balance"), 0), (r.status_code, d))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL CASH GUARD TESTS PASSED")
