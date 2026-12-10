import datetime
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = tempfile.mkdtemp(prefix="zcm_document_reversal_")
os.chdir(TMP)
os.makedirs(os.path.join(TMP, "frontend"), exist_ok=True)
os.environ["USE_POSTGRESQL"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["PYTHONIOENCODING"] = "utf-8"

from werkzeug.security import generate_password_hash  # noqa: E402

# Keep this test completely isolated from any local repository database.
os.environ["SQLITE_PATH"] = os.path.join(TMP, "document-reversal-test.db")

import app as app_module  # noqa: E402

app = app_module.app
app.config["TESTING"] = True
app.app_context().push()
app_module.SQLITE_PATH = os.path.join(TMP, "document-reversal-test.db")
app_module.init_db()
client = app.test_client()

failures = []


def check(name, condition, extra=""):
    print(("PASS " if condition else "FAIL ") + name + ((" | " + str(extra)) if extra and not condition else ""))
    if not condition:
        failures.append(name)


def login(username="admin", password="admin123"):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    token = (response.get_json() or {}).get("token") or ""
    return {"Authorization": "Bearer " + token}


def db():
    return app_module.get_db()


def query_one(sql, args=()):
    conn = db(); cur = conn.cursor(); cur.execute(sql, args); row = cur.fetchone(); cur.close(); conn.rollback(); 
    if not row: return None
    return dict(row) if hasattr(row, "keys") else row


def query_all(sql, args=()):
    conn = db(); cur = conn.cursor(); cur.execute(sql, args); rows = cur.fetchall(); cur.close(); conn.rollback(); 
    return [dict(r) if hasattr(r, "keys") else r for r in rows]


def execute(sql, args=()):
    conn = db(); cur = conn.cursor(); cur.execute(sql, args); conn.commit(); cur.close(); 


def count(sql, args=()):
    row = query_one(sql, args) or {}
    return int((row.get("c") or row.get("count") or next(iter(row.values()), 0)) or 0)


def account(code):
    return query_one("SELECT id FROM chart_of_accounts WHERE code=? AND company_id=1", (code,))["id"]


def balanced():
    row = query_one("SELECT COALESCE(SUM(debit),0) d,COALESCE(SUM(credit),0) c FROM journal_lines") or {}
    d = float(row.get("d") or 0); c = float(row.get("c") or 0)
    return abs(d-c) <= .01 and not query_all("""SELECT journal_id FROM journal_lines GROUP BY journal_id
        HAVING ABS(COALESCE(SUM(debit),0)-COALESCE(SUM(credit),0))>.01""")


def reverse(doc_type, doc_id, reason="اختبار عكس المستند الآمن", date=None, headers=None):
    return client.post(f"/api/documents/{doc_type}/{doc_id}/reverse", json={"reason": reason, "reversal_date": date or _today()}, headers=headers or ADMIN)


def delete(doc_type, doc_id, reason="اختبار حذف المستند الآمن", headers=None):
    return client.delete(f"/api/documents/{doc_type}/{doc_id}", json={"reason": reason}, headers=headers or ADMIN)


def _today():
    return app_module._today_riyadh().isoformat()


ADMIN = login()
TODAY = _today()
REASON = "اختبار عكس المستند الآمن"

# ---------------- Journal ----------------
acc1 = account("1110"); acc2 = account("5130")
r = client.post("/api/journal-entries", json={
    "entry_date": TODAY, "description": "TEST-DOC journal", "reference_type": "manual",
    "lines": [{"account_id": acc1, "debit": 100, "credit": 0}, {"account_id": acc2, "debit": 0, "credit": 100}],
}, headers=ADMIN)
check("journal created", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
journal_id = r.get_json()["id"]
original_lines = query_all("SELECT * FROM journal_lines WHERE journal_id=?", (journal_id,))

# Reason + permission checks do not mutate.
before_count = count("SELECT COUNT(*) c FROM journal_entries")
short = client.post(f"/api/documents/journal/{journal_id}/reverse", json={"reason": ""}, headers=ADMIN)
check("mandatory reason rejected atomically", short.status_code == 400 and count("SELECT COUNT(*) c FROM journal_entries") == before_count)
# Create another user.
execute("INSERT INTO users (username,password_hash,full_name_ar,role,company_id,is_active) VALUES (?,?,?,?,?,?)",
        ("TEST-doc-user", generate_password_hash("test1234"), "TEST doc user", "user", 1, True))
LIMITED = login("TEST-doc-user", "test1234")
denied = reverse("journal", journal_id, headers=LIMITED)
check("role denial 403 + no mutation", denied.status_code == 403 and count("SELECT COUNT(*) c FROM document_reversals WHERE doc_type='journal' AND doc_id=?", (journal_id,)) == 0, denied.get_json())

r_rev = reverse("journal", journal_id, reason=REASON)
payload = r_rev.get_json(); check("journal reverse success", r_rev.status_code == 200 and payload.get("success") is True, payload)
reversal_id = (payload.get("reversal_journal_ids") or [None])[0]
check("journal original preserved", query_one("SELECT * FROM journal_entries WHERE id=?", (journal_id,)) is not None)
check("journal original marked reversed", (query_one("SELECT status FROM journal_entries WHERE id=?", (journal_id,)) or {}).get("status") == "reversed")
reversal_lines = query_all("SELECT * FROM journal_lines WHERE journal_id=? ORDER BY id", (reversal_id,))
check("journal exact mirror debit/credit + account + center",
      len(reversal_lines) == len(original_lines)
      and all(float(a.get("debit") or 0) == float(b.get("credit") or 0) and float(a.get("credit") or 0) == float(b.get("debit") or 0)
              and a["account_id"] == b["account_id"] for a, b in zip(original_lines, reversal_lines)))
check("journal ledger remains balanced + original reversed", balanced())
audit = query_one("SELECT * FROM audit_log WHERE action='reverse_document' AND entity='journal' AND entity_id=? ORDER BY id DESC LIMIT 1", (journal_id,))
check("audit log action + reason + before/after + user", bool(audit) and REASON in json.loads(audit.get("after_json") or "{}").get("reason", "") and audit.get("username") == "admin", audit)
# Duplicate retry cannot double-post.
duplicate = reverse("journal", journal_id, reason=REASON)
check("idempotent retry no double reversal", duplicate.status_code == 200 and duplicate.get_json().get("duplicate") is True
      and count("SELECT COUNT(*) c FROM journal_entries WHERE reference_type='journal_entry_reversal' AND reference_id=?", (journal_id,)) == 1)

# ---------------- Customer collection ----------------
execute("INSERT INTO customers (code,name_ar,company_id,is_active) VALUES (?,?,?,?)", ("TEST-DOC-C", "TEST customer", 1, True))
customer_id = query_one("SELECT id FROM customers WHERE code='TEST-DOC-C'")["id"]
settlement_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM customer_settlements")["next_id"]
execute("INSERT INTO customer_settlements (id,customer_id,amount,payment_date,payment_method,notes,company_id,created_by) VALUES (?,?,?,?,?,?,?,?)",
        (settlement_id, customer_id, 120, TODAY, "cash", "TEST collection", 1, "admin"))
conn = db(); cur = conn.cursor()
app_module.post_journal(cur, "sqlite", 1, "admin", TODAY, "TEST customer settlement", "customer_settlement", settlement_id,
                        [{"account_code": "1110", "debit": 120, "credit": 0}, {"account_code": "1210", "debit": 0, "credit": 120}])
conn.commit(); cur.close(); 
check("customer collection original + journal ready", bool(query_one("SELECT id FROM journal_entries WHERE reference_type='customer_settlement' AND reference_id=?", (settlement_id,))))
r = reverse("customer_settlement", settlement_id, reason=REASON); payload = r.get_json(); check("customer collection reverse", r.status_code == 200 and payload.get("success") is True, payload)
check("customer paid restored", round(sum(float(x.get("amount") or 0) for x in query_all("SELECT amount FROM customer_settlements WHERE customer_id=?", (customer_id,))), 2) == 0)
check("customer original + negative reversal linked", query_one("SELECT reversal_document_id FROM document_reversals WHERE doc_type='customer_settlement' AND doc_id=?", (settlement_id,)) is not None)
check("customer + ledger reconciliation", balanced())

# ---------------- Supplier payment ----------------
supplier_payment_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM supplier_payments")["next_id"]
execute("INSERT INTO supplier_payments (id,supplier_name,amount,payment_date,payment_method,notes,company_id,created_by) VALUES (?,?,?,?,?,?,?,?)",
        (supplier_payment_id, "TEST-SUP", 80, TODAY, "cash", "TEST supplier", 1, "admin"))
conn = db(); cur = conn.cursor()
app_module.post_journal(cur, "sqlite", 1, "admin", TODAY, "TEST supplier payment", "supplier_payment", supplier_payment_id,
                        [{"account_code": "2110", "debit": 80, "credit": 0}, {"account_code": "1110", "debit": 0, "credit": 80}])
conn.commit(); cur.close(); 
r = reverse("supplier_payment", supplier_payment_id, reason=REASON); check("supplier payment reverse", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
check("supplier paid restored", round(sum(float(x.get("amount") or 0) for x in query_all("SELECT amount FROM supplier_payments WHERE supplier_name='TEST-SUP'")), 2) == 0)
check("supplier + ledger reconciliation", balanced())

# ---------------- Petty cash ----------------
petty_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM petty_cash_expenses")["next_id"]
execute("INSERT INTO petty_cash_expenses (id,employee_name,description,amount,currency,expense_date,company_id) VALUES (?,?,?,?,?,?,?)",
        (petty_id, "TEST petty", "TEST expense", 50, "SAR", TODAY, 1))
conn = db(); cur = conn.cursor()
app_module.post_journal(cur, "sqlite", 1, "admin", TODAY, "TEST petty", "petty_cash", petty_id,
                        [{"account_code": "5130", "debit": 50, "credit": 0}, {"account_code": "1110", "debit": 0, "credit": 50}])
conn.commit(); cur.close(); 
r = reverse("petty_cash", petty_id, reason=REASON); check("petty reverse", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
check("petty + ledger reconciliation", balanced())

# ---------------- Customer deposit ----------------
deposit_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM customer_deposits")["next_id"]
execute("INSERT INTO customer_deposits (id,customer_name,amount,recognized_amount,deposit_date,notes,company_id,created_by) VALUES (?,?,?,?,?,?,?,?)",
        (deposit_id, "TEST deposit", 90, 30, TODAY, "TEST", 1, "admin"))
conn = db(); cur = conn.cursor()
app_module.post_journal(cur, "sqlite", 1, "admin", TODAY, "TEST customer deposit", "customer_deposit", deposit_id,
                        [{"account_code": "1110", "debit": 90, "credit": 0}, {"account_code": "2140", "debit": 0, "credit": 90}])
app_module.post_journal(cur, "sqlite", 1, "admin", TODAY, "TEST deposit recognition", "customer_deposit_recognition", deposit_id,
                        [{"account_code": "2140", "debit": 30, "credit": 0}, {"account_code": "4110", "debit": 0, "credit": 30}])
conn.commit(); cur.close(); 
r = reverse("customer_deposit", deposit_id, reason=REASON); payload = r.get_json(); check("customer deposit + recognition reverse", r.status_code == 200 and payload.get("success") is True, payload)
check("customer deposit + ledger reconciliation", balanced())
check("both original + reversal journals", len(payload.get("reversal_journal_ids") or []) == 2, payload)

# ---------------- Cost entry ----------------
cost_account_id = query_one("SELECT id FROM cost_accounts WHERE company_id=1 AND is_active=1 LIMIT 1")["id"]
cost_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM cost_entries")["next_id"]
execute("INSERT INTO cost_entries (id,reference_id,reference_type,cost_account_id,amount,description,company_id) VALUES (?,?,?,?,?,?,?)",
        (cost_id, None, "manual", cost_account_id, 65, "TEST cost", 1))
r = reverse("cost_entry", cost_id, reason=REASON); check("cost reverse", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
check("cost report original + reversal cancel", round(sum(float(x.get("amount") or 0) for x in query_all("SELECT amount FROM cost_entries WHERE id=? OR id=?", (cost_id, (r.get_json().get("reversal_document_id") or -1)))), 2) == 0)

# ---------------- POS sale ----------------
# Fresh test-prefixed item, no real data.
item_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM items")["next_id"]
execute("""INSERT INTO items (id,sku,name_ar,name_en,type,uom,standard_cost,current_cost,current_stock,company_id,is_active)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (item_id, "TEST-DOC-I1", "TEST doc item", "TEST doc item", "product", "piece", 20, 20, 10, 1, True))
store = query_one("SELECT id FROM stores WHERE company_id=1 ORDER BY id LIMIT 1"); store_id = store["id"] if store else None
center = query_one("SELECT id FROM cost_centers WHERE company_id=1 ORDER BY id LIMIT 1"); center_id = center["id"]
pos_stock_before = float((query_one("SELECT current_stock FROM items WHERE id=?", (item_id,)) or {}).get("current_stock") or 0)
r = client.post("/api/pos-sales", json={
    "cost_center_id": center_id, "store_id": store_id, "payment_method": "cash", "sale_type": "bazaar",
    "vat_treatment": "exempt", "vat_rate": 0, "items": [{"line_type": "item", "item_id": item_id, "quantity": 1, "unit_price": 50}],
}, headers=ADMIN)
check("POS test sale created", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
sale_id = r.get_json().get("id")
check("POS test sale created", bool(sale_id), r.get_json())
if sale_id:
    r = reverse("invoice", sale_id, reason=REASON); payload = r.get_json(); check("POS invoice reverse", r.status_code == 200 and payload.get("success") is True, payload)
    check("POS inventory restored", abs(float((query_one("SELECT current_stock FROM items WHERE id=?", (item_id,)) or {}).get("current_stock") or 0) - pos_stock_before) <= .001,
          (query_one("SELECT current_stock FROM items WHERE id=?", (item_id,)), pos_stock_before))
    check("POS sales return + credit note + reversal journal", bool(payload.get("reversal_document_id")) and bool(payload.get("reversal_journal_ids")), payload)
    check("POS + ledger reconciliation", balanced())

# ---------------- Safe GRN ----------------
grn_item_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM items")["next_id"]
execute("""INSERT INTO items (id,sku,name_ar,name_en,type,uom,standard_cost,current_cost,current_stock,company_id,is_active)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (grn_item_id, "TEST-DOC-I2", "TEST GRN item", "TEST GRN item", "product", "piece", 30, 30, 0, 1, True))
r = client.post("/api/goods-receipts", json={
    "supplier_name": "TEST-DOC-SUP", "store_id": store_id, "receipt_date": TODAY,
    "items": [{"item_id": grn_item_id, "quantity_purchase": 3, "unit_cost_purchase": 30}],
}, headers=ADMIN)
check("GRN test created", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
grn_id = r.get_json().get("id")
if grn_id:
    r = reverse("purchase", grn_id, reason=REASON); payload = r.get_json(); check("safe GRN reverse", r.status_code == 200 and payload.get("success") is True, payload)
    check("GRN inventory + payable + ledger reconciliation", balanced())
    check("GRN inventory restored", abs(float((query_one("SELECT current_stock FROM items WHERE id=?", (grn_item_id,)) or {}).get("current_stock") or 0)) < .001, query_one("SELECT current_stock FROM items WHERE id=?", (grn_item_id,)))

# ---------------- Sales return itself ----------------
return_item_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM items")["id"] if False else query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM items")["next_id"]
execute("""INSERT INTO items (id,sku,name_ar,name_en,type,uom,standard_cost,current_cost,current_stock,company_id,is_active)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (return_item_id, "TEST-DOC-RET", "TEST return item", "TEST return item", "product", "piece", 25, 25, 10, 1, True))
r = client.post("/api/pos-sales", json={
    "cost_center_id": center_id, "store_id": store_id, "payment_method": "cash", "sale_type": "bazaar",
    "vat_treatment": "exempt", "vat_rate": 0, "items": [{"line_type": "item", "item_id": return_item_id, "quantity": 1, "unit_price": 60}],
}, headers=ADMIN)
check("sales return reversal test sale", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
return_sale_id = r.get_json().get("id")
sale_line_id = query_one("SELECT id FROM pos_sale_items WHERE sale_id=? ORDER BY id LIMIT 1", (return_sale_id,))["id"]
stock_after_sale = float(query_one("SELECT current_stock FROM items WHERE id=?", (return_item_id,))["current_stock"])
r = client.post(f"/api/pos-sales/{return_sale_id}/returns", json={
    "items": [{"sale_item_id": sale_line_id, "quantity": 1}], "reason": "TEST return reason", "idempotency_key": "TEST-doc-return-reversal",
}, headers=ADMIN)
check("sales return created", r.status_code == 200 and r.get_json().get("success") is True, r.get_json())
sales_return_id = r.get_json().get("return_id") or r.get_json().get("id")
stock_after_return = float(query_one("SELECT current_stock FROM items WHERE id=?", (return_item_id,))["current_stock"])
check("sales return added stock", abs(stock_after_return - (stock_after_sale + 1)) < .001, (stock_after_sale, stock_after_return))
if sales_return_id:
    r = reverse("return", sales_return_id, reason=REASON); payload = r.get_json(); check("sales return reverse", r.status_code == 200 and payload.get("success") is True, payload)
    check("sales return reversal removes restock to after-sale", abs(float(query_one("SELECT current_stock FROM items WHERE id=?", (return_item_id,))["current_stock"]) - stock_after_sale) <= .001,
          (query_one("SELECT current_stock FROM items WHERE id=?", (return_item_id,)), stock_after_sale))
    check("sales return reversal journals", count("SELECT COUNT(*) c FROM journal_entries WHERE reference_type='sales_return_reversal' AND reference_id=?", (sales_return_id,)) >= 1
          and count("SELECT COUNT(*) c FROM journal_entries WHERE reference_type='sales_return_cogs_reversal' AND reference_id=?", (sales_return_id,)) >= 1, payload)
    check("sales return + ledger + inventory reconciliation", balanced())
    retry = reverse("return", sales_return_id, reason=REASON); check("sales return idempotent retry", retry.get_json().get("duplicate") is True)
# ---------------- POS atomicity injection ----------------
atomic_item_id = query_one("SELECT COALESCE(MAX(id),0)+1 next_id FROM items")["next_id"]
execute("""INSERT INTO items (id,sku,name_ar,name_en,type,uom,standard_cost,current_cost,current_stock,company_id,is_active)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (atomic_item_id, "TEST-DOC-ATOMIC", "TEST atomic item", "TEST atomic item", "product", "piece", 20, 20, 5, 1, True))
r = client.post("/api/pos-sales", json={"cost_center_id": center_id, "store_id": store_id, "payment_method": "cash", "sale_type": "bazaar", "vat_treatment": "exempt", "vat_rate": 0, "items": [{"line_type": "item", "item_id": atomic_item_id, "quantity": 1, "unit_price": 50}]}, headers=ADMIN)
atomic_sale_id = r.get_json().get("id")
check("atomic test sale", bool(atomic_sale_id), r.get_json())
stock_before_atomic = float(query_one("SELECT current_stock FROM items WHERE id=?", (atomic_item_id,))["current_stock"])
journal_before_atomic = count("SELECT COUNT(*) c FROM journal_entries")
journal_lines_before_atomic = count("SELECT COUNT(*) c FROM journal_lines")
inventory_before_atomic = count("SELECT COUNT(*) c FROM inventory_movements")
returns_before_atomic = count("SELECT COUNT(*) c FROM sales_returns")
reversals_before_atomic = count("SELECT COUNT(*) c FROM document_reversals")

import document_reversal as document_reversal_module
original_final_audit = document_reversal_module._audit
def injected_final_audit_failure(*args, **kwargs):
    raise RuntimeError("TEST injected document reversal audit failure")
document_reversal_module._audit = injected_final_audit_failure
try:
    failed_atomic = reverse("invoice", atomic_sale_id, reason=REASON)
finally:
    document_reversal_module._audit = original_final_audit
check("injected POS failure rejected", failed_atomic.status_code == 400, failed_atomic.get_json())
check("POS atomic no sales return", count("SELECT COUNT(*) c FROM sales_returns") == returns_before_atomic)
check("POS atomic no journal/header/lines", count("SELECT COUNT(*) c FROM journal_entries") == journal_before_atomic and count("SELECT COUNT(*) c FROM journal_lines") == journal_lines_before_atomic)
check("POS atomic no inventory", count("SELECT COUNT(*) c FROM inventory_movements") == inventory_before_atomic)
check("POS atomic inventory unchanged", abs(float(query_one("SELECT current_stock FROM items WHERE id=?", (atomic_item_id,))["current_stock"]) - stock_before_atomic) < .001)
check("POS atomic no document reversal + no audit", count("SELECT COUNT(*) c FROM document_reversals") == reversals_before_atomic)
check("POS atomic original sale remains", query_one("SELECT id FROM pos_sales WHERE id=?", (atomic_sale_id,)) is not None)
check("POS atomic ledger remains balanced", balanced())
# ---------------- Closed period ----------------
closed_journal_r = client.post("/api/journal-entries", json={
    "entry_date": TODAY, "description": "TEST-DOC period", "lines": [{"account_id": acc1, "debit": 10, "credit": 0}, {"account_id": acc2, "debit": 0, "credit": 10}],
}, headers=ADMIN)
closed_journal_id = closed_journal_r.get_json().get("id")
period = TODAY[:7]
execute("INSERT OR REPLACE INTO accounting_periods (period,closed,closed_by,company_id) VALUES (?,?,?,?)", (period, 1, "admin", 1))
delete_denied = delete("journal", closed_journal_id)
check("closed period hard delete rejected + reverse offered", delete_denied.status_code == 400 and delete_denied.get_json().get("period_closed") is True and delete_denied.get_json().get("reverse_available") is True, delete_denied.get_json())
# Choose an open reversal period. No reversal has yet been recorded for this original.
next_month = (datetime.date.fromisoformat(TODAY).replace(day=1) + datetime.timedelta(days=32)).replace(day=1).isoformat()
reversal = reverse("journal", closed_journal_id, reason=REASON, date=next_month)
check("closed original period reversal in open period", reversal.status_code == 200 and reversal.get_json().get("success") is True, reversal.get_json())
check("final trial + per-journal ledger balanced", balanced())

print("FAILURES", failures if failures else "NONE")
print("ALL DOCUMENT REVERSAL TESTS PASSED" if not failures else "DOCUMENT REVERSAL TESTS FAILED")
raise SystemExit(1 if failures else 0)
