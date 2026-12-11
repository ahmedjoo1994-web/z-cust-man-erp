"""VAT report must be GL-based (accounting standards): output VAT from 2130,
net sales from income accounts — reversal journals (incl. reversing a return)
must be reflected. Document totals alone double-count reversed returns.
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_v358_vat_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
from app import app, get_db  # noqa

c = app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
token = login.get_json()["token"]; H = {"Authorization": "Bearer " + str(token)}
with app.app_context():
    conn = get_db(); cur = conn.cursor(); cur.execute("SELECT id,company_id FROM users WHERE username='admin' LIMIT 1")
    row = cur.fetchone(); CID = row["company_id"] if hasattr(row, "keys") else row[1]; cur.close()

def vat(frm, to):
    r = c.get(f"/api/reports/vat?from={frm}&to={to}", headers=H)
    check(f"VAT HTTP 200 {frm}..{to}", r.status_code == 200 and (r.get_json() or {}).get("success") is not False, (r.status_code, r.get_json()))
    return r.get_json() or {}

def out(d): return d.get("output") or {}

# Seed item + GRN (input VAT 750 from purchase stays independent)
r = c.post("/api/items", json={"sku": "TEST-V358-ITEM", "name_ar": "صنف ضريبة", "type": "product", "uom": "piece",
             "current_stock": 100, "current_cost": 50, "standard_cost": 50}, headers=H)
item_id = r.get_json()["id"]; check("seed item", bool(item_id), r.get_json())
cc = (c.get("/api/cost-centers", headers=H).get_json()["centers"])[0]["id"]
r = c.post("/api/goods-receipts", json={"supplier_name": "TEST SUP", "store_id": 1, "vat_treatment": "exclusive",
             "vat_rate": 15, "receipt_date": "2026-05-01",
             "items": [{"item_id": item_id, "quantity_purchase": 100, "unit_cost_purchase": 50, "price_includes_vat": False, "vat_rate": 15}]}, headers=H)
check("seed GRN (input VAT 750)", r.get_json().get("success"), r.get_json())

def make_sale(date, price=200):
    r = c.post("/api/pos-sales", json={"sale_type": "bazaar", "payment_method": "cash",
                 "vat_treatment": "exclusive", "vat_rate": 15, "cost_center_id": cc,
                 "sale_date": date, "items": [{"line_type": "item", "item_id": item_id, "quantity": 1, "unit_price": price}]}, headers=H)
    d = r.get_json()
    check(f"seed sale {date}", d.get("success"), d)
    return d.get("id") or d.get("sale_id")

def reverse(doc_type, doc_id, date):
    r = c.post(f"/api/documents/{doc_type}/{doc_id}/reverse", json={"reason": "TEST VAT reversal", "reversal_date": date}, headers=H)
    return r

# --- Scenario A: sale + full return, same period -> all zero ---
print("\n== A: sale + full return same period ==")
sid = make_sale("2026-05-05", 200)
v = vat("2026-05-01", "2026-05-31")
check("A before: output net=200", close(out(v).get("net"), 200), out(v))
check("A before: output vat=30", close(out(v).get("vat"), 30), out(v))
r = reverse("invoice", sid, "2026-05-10"); check("A reverse sale", r.get_json().get("success"), r.get_json())
v = vat("2026-05-01", "2026-05-31")
check("A after: output net=0", close(out(v).get("net"), 0), out(v))
check("A after: output vat=0", close(out(v).get("vat"), 0), out(v))
check("A after: output gross=0", close(out(v).get("gross"), 0), out(v))
check("A after: input VAT untouched=750", close((v.get("input") or {}).get("vat"), 750), v.get("input"))

# --- Scenario B: sale + return + REVERSE THE RETURN (the reported -30/+30 bug) ---
print("\n== B: sale + return + reverse return ==")
sid = make_sale("2026-06-05", 200)
r = reverse("invoice", sid, "2026-06-10"); rev = r.get_json()
check("B reverse sale", rev.get("success"), rev)
return_id = rev.get("reversal_document_id")
check("B return id", bool(return_id), rev)
v = vat("2026-06-01", "2026-06-30")
check("B after return: net=0 vat=0", close(out(v).get("net"), 0) and close(out(v).get("vat"), 0), out(v))
r = reverse("sales_return", return_id, "2026-06-15")
check("B reverse the return", r.get_json().get("success"), r.get_json())
v = vat("2026-06-01", "2026-06-30")
check("B after return-reversal: net=200 (not -30)", close(out(v).get("net"), 200), out(v))
check("B after return-reversal: vat=30", close(out(v).get("vat"), 30), out(v))
check("B after return-reversal: gross=230", close(out(v).get("gross"), 230), out(v))
by_rate = (out(v).get("by_rate") or [{}])[0]
check("B by_rate reconciles: gross=230 vat=30", close(by_rate.get("gross"), 230) and close(by_rate.get("vat"), 30), out(v).get("by_rate"))

# --- Scenario C: sale reversed via journal mirror (no sales_return document) ---
print("\n== C: sale reversed via journal reversal ==")
sid = make_sale("2026-07-05", 200)
with app.app_context():
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id FROM journal_entries WHERE reference_type='pos_sale' AND reference_id=? ORDER BY id LIMIT 1", (sid,))
    jrow = cur.fetchone(); journal_id = jrow["id"] if isinstance(jrow, dict) else jrow[0]; cur.close(); conn.rollback()
r = reverse("journal", journal_id, "2026-07-10")
check("C reverse pos journal", r.get_json().get("success"), r.get_json())
v = vat("2026-07-01", "2026-07-31")
check("C after: output vat=0 (GL)", close(out(v).get("vat"), 0), out(v))
check("C after: output net=0 (GL income)", close(out(v).get("net"), 0), out(v))
check("C after: output gross=0", close(out(v).get("gross"), 0), out(v))

# --- Scenario D: partial return via sales-returns API ---
print("\n== D: partial return (half) ==")
sid = make_sale("2026-08-05", 200)
# full reverse creates return of ALL remaining; instead use sales-returns endpoint for half:
# find sale item id
with app.app_context():
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id FROM pos_sale_items WHERE sale_id=? ORDER BY id LIMIT 1", (sid,))
    srow = cur.fetchone(); sale_item_id = srow["id"] if isinstance(srow, dict) else srow[0]; cur.close(); conn.rollback()
r = c.post("/api/sales-returns", json={"sale_id": sid, "items": [{"sale_item_id": sale_item_id, "quantity": 0.5}],
             "reason": "TEST partial", "return_date": "2026-08-10"}, headers=H)
check("D partial return accepted (or endpoint shape differs)", r.status_code in (200, 201) and (r.get_json() or {}).get("success") is not False, (r.status_code, r.get_json()))
v = vat("2026-08-01", "2026-08-31")
check("D after half return: net=100 vat=15", close(out(v).get("net"), 100) and close(out(v).get("vat"), 15), out(v))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL V358 VAT GL TESTS PASSED")
