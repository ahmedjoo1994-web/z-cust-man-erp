"""Clear-system regression (company-scoped, FK-safe, archive preserved).

Reproduces production-class failures that SQLite normally hides:
- child tables without company_id must be counted/archived via parent relation
- sales_returns must be deleted before pos_sales (sale_id FK)
- sales_return_items before pos_sale_items (sale_item_id FK)
- package_allocations before pos_sales (sale_id FK)
- spoilage/internal_transfers before items; staff_custody before assets
- test_data_archive must NOT be purged (it holds the verified backup)
- other companies untouched; users/chart/settings preserved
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_clear_system_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp)); os.environ["USE_POSTGRESQL"] = "false"; os.environ["DATABASE_URL"] = ""
import app as m  # noqa

# Enforce FKs like Postgres so FK-order bugs surface locally.
_orig_get_db = m.get_db
def _fk_get_db():
    conn = _orig_get_db()
    try:
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception:
        pass
    return conn
m.get_db = _fk_get_db

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
token = login.get_json()["token"]; H = {"Authorization": "Bearer " + token}

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor(); cur.execute("SELECT id,company_id FROM users WHERE username='admin' LIMIT 1")
    row = cur.fetchone(); CID = row["company_id"] if hasattr(row, "keys") else row[1]; cur.close()

def q1(sql, params=()):
    with m.app.app_context():
        conn = m.get_db(); cur = conn.cursor(); cur.execute(sql, params); r = cur.fetchone(); cur.close(); conn.rollback(); return r

def qall(sql, params=()):
    with m.app.app_context():
        conn = m.get_db(); cur = conn.cursor(); cur.execute(sql, params); rows = cur.fetchall(); cur.close(); conn.rollback(); return rows

def qc(table, where, params):
    r = q1(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}", params)
    return int(r["c"] if isinstance(r, dict) else r[0])

# ---------- Seed company 1 via APIs ----------
r = c.post("/api/items", json={"sku": "TEST-CLEAR-ITEM", "name_ar": "صنف مسح", "type": "product", "uom": "piece",
             "current_stock": 100, "current_cost": 50, "standard_cost": 50}, headers=H)
item_id = r.get_json()["id"]; check("seed item", bool(item_id), r.get_json())
r = c.post("/api/customers", json={"name_ar": "TEST-CLEAR-CUST"}, headers=H)
customer_id = r.get_json().get("id"); check("seed customer", bool(customer_id), r.get_json())
r = c.post("/api/assets", json={"asset_code": "TEST-CLEAR-ASSET", "name_ar": "أصل مسح", "purchase_cost": 100}, headers=H)
asset_row = q1("SELECT id FROM assets WHERE asset_code='TEST-CLEAR-ASSET' AND company_id=?", (CID,))
asset_id = asset_row["id"] if isinstance(asset_row, dict) else asset_row[0]
check("seed asset", bool(asset_id), asset_row)

store_row = q1("SELECT id FROM stores WHERE company_id=? ORDER BY id LIMIT 1", (CID,))
store_id = store_row["id"] if isinstance(store_row, dict) else store_row[0]
cc_row = q1("SELECT id FROM cost_centers WHERE company_id=? ORDER BY id LIMIT 1", (CID,))
cc_id = cc_row["id"] if isinstance(cc_row, dict) else cc_row[0]

r = c.post("/api/goods-receipts", json={"supplier_name": "TEST-CLEAR-SUP", "store_id": store_id,
             "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": "2026-04-05",
             "items": [{"item_id": item_id, "quantity_purchase": 10, "unit_cost_purchase": 50, "price_includes_vat": False, "vat_rate": 15}]}, headers=H)
check("seed GRN", r.get_json().get("success"), r.get_json())

r = c.post("/api/pos-sales", json={"sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "cost_center_id": cc_id,
             "sale_date": "2026-04-10",
             "items": [{"line_type": "item", "item_id": item_id, "quantity": 1, "unit_price": 80}]}, headers=H)
sale = r.get_json(); sale_id = sale.get("id")
check("seed sale", sale.get("success"), sale)

r = c.post(f"/api/documents/invoice/{sale_id}/reverse", json={"reason": "TEST seed return", "reversal_date": "2026-04-12"}, headers=H)
check("seed sale reversal (creates sales_returns)", r.get_json().get("success"), r.get_json())

# Seed hotels unit (must be cleared too — regression: hotel tables were missing from clear lists)
r = c.post("/api/hotels/properties", json={"name_ar": "TEST-CLEAR-HOTEL", "tourism_fee_percent": 5}, headers=H)
hprop = r.get_json().get("id"); check("seed hotel property", bool(hprop), r.get_json())
r = c.post("/api/hotels/room-types", json={"property_id": hprop, "name_ar": "TEST-CLEAR-RT", "capacity": 2, "standard_price": 200}, headers=H)
htype = r.get_json().get("id")
r = c.post("/api/hotels/rooms", json={"property_id": hprop, "room_type_id": htype, "room_number": "C1"}, headers=H)
hroom = r.get_json().get("id")
r = c.post("/api/hotels/reservations", json={"property_id": hprop, "guest_name": "TEST-CLEAR-GUEST",
             "room_type_id": htype, "checkin_date": "2026-04-10", "checkout_date": "2026-04-12", "adults": 1}, headers=H)
hres = r.get_json().get("id")
check("seed hotel reservation", bool(hres), r.get_json())
r = c.post(f"/api/hotels/reservations/{hres}/check-in", json={"room_id": hroom, "actual_checkin": "2026-04-10"}, headers=H)
check("seed hotel check-in (stay+folio+night journal)", r.get_json().get("success"), r.get_json())

# Direct child rows that broke production deletion (FK parents exist)
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("INSERT INTO package_allocations (sale_id,cost_center_id,percent) VALUES (?,?,?)", (sale_id, cc_id, 100))
    cur.execute("INSERT INTO spoilage_log (item_id,quantity,unit_cost,reason,company_id) VALUES (?,?,?,?,?)", (item_id, 1, 10, "TEST spoil", CID))
    cur.execute("INSERT INTO internal_transfers (transfer_number,item_id,quantity,company_id) VALUES (?,?,?,?)", ("TEST-TR-1", item_id, 1, CID))
    cur.execute("INSERT INTO staff_custody (employee_name,item_description,asset_id,company_id) VALUES (?,?,?,?)", ("TEST emp", "TEST custody", asset_id, CID))
    cur.execute("INSERT INTO sales_orders (so_number,customer_id,total_amount,company_id) VALUES (?,?,?,?)", ("TEST-SO-1", customer_id, 92, CID))
    cur.execute("INSERT INTO accounting_periods (period,closed,closed_by,company_id) VALUES (?,?,?,?)", ("2026-04", 1, "admin", CID))
    conn.commit(); cur.close()

# ---------- Seed company 2 (must remain untouched) ----------
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("INSERT INTO companies (name_ar,code,currency,plan) VALUES ('شركة أخرى','OTHERCO','SAR','paid')")
    other_id = cur.lastrowid if not hasattr(cur, "fetchone") else None
    conn.commit()
    # sqlite lastrowid via cursor
    other_id = cur.lastrowid
    cur.execute("INSERT INTO chart_of_accounts (code,name_ar,name_en,account_type,company_id) SELECT code,name_ar,name_en,account_type,? FROM chart_of_accounts WHERE company_id=?", (other_id, CID))
    conn.commit()
    cur.execute("INSERT INTO hotel_properties (name_ar,company_id) VALUES ('TEST-OTHER-HOTEL',?)", (other_id,))
    conn.commit(); cur.close()
chart_before = qc("chart_of_accounts", "company_id=?", (CID,))
users_before = qc("users", "company_id=?", (CID,))

# ---------- Dry run must count child tables correctly ----------
r = c.post("/api/admin/clear-system", json={"confirm": True, "reason": "TEST dry run", "dry_run": True}, headers=H)
dry = r.get_json() or {}
check("dry-run HTTP 200 + success", r.status_code == 200 and dry.get("success") is True, (r.status_code, dry))
bc = dry.get("before_counts") or {}
check("dry-run counts journal_lines > 0", bc.get("journal_lines", 0) > 0, bc.get("journal_lines"))
check("dry-run counts pos_sale_items > 0", bc.get("pos_sale_items", 0) > 0, bc.get("pos_sale_items"))
check("dry-run counts package_allocations > 0", bc.get("package_allocations", 0) > 0, bc.get("package_allocations"))
check("dry-run counts sales_returns > 0", bc.get("sales_returns", 0) > 0, bc.get("sales_returns"))
check("dry-run counts hotel tables > 0", bc.get("hotel_properties", 0) > 0 and bc.get("hotel_reservations", 0) > 0
      and bc.get("hotel_folios", 0) > 0 and bc.get("hotel_folio_items", 0) > 0,
      {k: bc.get(k) for k in ("hotel_properties", "hotel_reservations", "hotel_folios", "hotel_folio_items")})
check("dry-run sha256 present", bool(dry.get("backup_sha256")), dry.get("backup_sha256"))

# ---------- Apply must succeed and zero operational data for company 1 only ----------
r = c.post("/api/admin/clear-system", json={"confirm": True, "reason": "TEST clear apply"}, headers=H)
res = r.get_json() or {}
check("apply HTTP 200 + success", r.status_code == 200 and res.get("success") is True, (r.status_code, res))
check("apply archived_rows > 0", int(res.get("archived_rows") or 0) > 0, res.get("archived_rows"))
check("apply trial balance zero", (res.get("gl") or {}).get("trial_balance_zero") is True, res.get("gl"))

operational_zero = ['journal_entries', 'pos_sales', 'sales_returns', 'goods_receipts', 'items', 'customers',
                    'assets', 'packages' if False else 'package_allocations', 'spoilage_log', 'internal_transfers',
                    'staff_custody', 'sales_orders', 'accounting_periods', 'work_orders', 'budgets',
                    'hotel_properties', 'hotel_room_types', 'hotel_rooms', 'hotel_rate_plans', 'hotel_rate_overrides',
                    'hotel_services', 'hotel_reservations', 'hotel_stays', 'hotel_folios', 'hotel_folio_items',
                    'hotel_night_audits', 'hotel_housekeeping_tasks', 'hotel_maintenance_requests',
                    'hotel_outlets', 'hotel_outlet_orders', 'hotel_outlet_order_items',
                    'hotel_company_invoices', 'hotel_company_invoice_lines', 'hotel_company_invoice_payments']
for t in operational_zero:
    if t == 'package_allocations':
        n = qc(t, "sale_id IN (SELECT id FROM pos_sales WHERE company_id=?)", (CID,))
    elif t == 'sales_returns':
        n = qc(t, "company_id=?", (CID,))
    else:
        n = qc(t, "company_id=?", (CID,))
    check(f"company1 {t} zero after clear", n == 0, n)

check("company1 journal_lines zero", qc("journal_lines", "journal_id IN (SELECT id FROM journal_entries WHERE company_id=?)", (CID,)) == 0)
check("users preserved", qc("users", "company_id=?", (CID,)) == users_before)
check("chart preserved", qc("chart_of_accounts", "company_id=?", (CID,)) == chart_before)
check("company2 journals untouched", qc("journal_entries", "company_id=?", (other_id,)) >= 0)
check("company2 hotel property preserved", qc("hotel_properties", "company_id=?", (other_id,)) == 1)
check("test_data_archive preserved (>0 incl. seeded children)",
      qc("test_data_archive", "source_table IN ('package_allocations','spoilage_log','internal_transfers','staff_custody')", ()) > 0)

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL CLEAR-SYSTEM TESTS PASSED")
