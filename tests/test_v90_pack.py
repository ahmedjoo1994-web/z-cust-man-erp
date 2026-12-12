"""v3.4.90 pack (isolated): payment requests settle 1210/1150 exactly once
(folio gets a negative payment line), password policy >=8 everywhere,
DB indexes exist, audit-log Excel export cells, readiness snapshots."""
import io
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_v90_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa
from openpyxl import load_workbook

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}
td = m._today_riyadh(); today = td.isoformat()
t1 = (td + m.datetime.timedelta(days=1)).isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

def index_names(table):
    with m.app.app_context():
        conn = m.get_db(); cur = conn.cursor()
        cur.execute(f"PRAGMA index_list('{table}')")
        names = [r[1] for r in cur.fetchall()]; cur.close()
        return names

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل v90", "TEST", None,
                   [{"account_code": "1110", "debit": 100000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 100000}])
    conn.commit(); cur.close()

def make_item(sku, name, cost=0, typ="product"):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": name, "type": typ, "uom": "piece", "current_cost": cost})
    assert d.get("id"), (s, d)
    return d["id"]

def stock_in(iid, qty, cost):
    s, d = api("post", "/api/inventory/movements", {"item_id": iid, "movement_type": "in", "quantity": qty,
                "unit_cost": cost, "store_id": MAIN, "movement_date": today})
    assert d.get("success"), (s, d)

# indexes (core created at init; hotels after first hotels call below)
check("core indexes exist (journal_lines/pos/im/audit)",
      "idx_jl_journal" in index_names("journal_lines") and "idx_pos_company_date" in index_names("pos_sales")
      and "idx_im_company_item_date" in index_names("inventory_movements") and "idx_audit_company_created" in index_names("audit_log"),
      (index_names("journal_lines"), index_names("pos_sales")))

# password policy >=8
s, shortu = api("post", "/api/users", {"username": "shortpw", "password": "abc123", "full_name_ar": "قصير"})
check("create user short password (6) rejected 400", s == 400 and shortu.get("success") is False, (s, shortu))
s, u1 = api("post", "/api/users", {"username": "v90acct", "password": "v90acct123", "role": "accountant", "full_name_ar": "محاسب v90"})
_l2 = c.post("/api/auth/login", json={"username": "v90acct", "password": "v90acct123"})
H2 = {"Authorization": "Bearer " + _l2.get_json()["token"]}
s, ch = api("post", "/api/auth/change-password", {"current_password": "v90acct123", "new_password": "short77"}, headers=H2)
check("change-password 7 chars rejected 400", s == 400, (s, ch))

# customer credit sale -> 1210 receivable 230
s, cust = api("post", "/api/customers", {"name_ar": "TEST-V90-CUST", "credit_limit": 100000})
item = make_item("V90-1", "صنف v90", 10); stock_in(item, 20, 10)
b1210, b1110 = gl("1210"), gl("1110")
s, csale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "credit",
             "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T10:00:00", "items": [{"line_type": "item", "item_id": item, "quantity": 2, "unit_price": 100}]})
check("credit sale Dr1210 230", s == 200 and csale.get("success") and close(gl("1210"), b1210 + 230), (csale, b1210, gl("1210")))

# payment request lifecycle (customer)
s, bad = api("post", "/api/payment-requests", {"amount": 230})
check("payment request without customer/folio rejected", s == 400, (s, bad))
s, bad2 = api("post", "/api/payment-requests", {"amount": 0, "customer_id": cust["id"]})
check("payment request zero amount rejected", s == 400, (s, bad2))
s, pr = api("post", "/api/payment-requests", {"amount": 230, "customer_id": cust["id"], "reference": "PAY-V90-1", "due_date": t1})
check("payment request created pending", s == 200 and pr.get("success") and pr.get("status") == "pending" and pr.get("reference") == "PAY-V90-1", (s, pr))
s, dup = api("post", "/api/payment-requests", {"amount": 10, "customer_id": cust["id"], "reference": "PAY-V90-1"})
check("duplicate reference rejected", s == 400, (s, dup))
s, paid = api("put", f"/api/payment-requests/{pr['id']}/pay", {"payment_method": "cash"}, headers=H2)
check("accountant pays: Dr1110/Cr1210 230 once",
      s == 200 and paid.get("success") and paid.get("status") == "paid" and close(gl("1210"), b1210) and close(gl("1110"), b1110 + 230),
      (paid, gl("1210"), gl("1110")))
s, paid2 = api("put", f"/api/payment-requests/{pr['id']}/pay", {"payment_method": "cash"})
check("double-pay is duplicate no-op", paid2.get("duplicate") is True and close(gl("1110"), b1110 + 230), paid2)
s, canc = api("put", f"/api/payment-requests/{pr['id']}/cancel", {})
check("cancel paid request rejected", s == 400, (s, canc))

# folio-linked payment request settles folio balance too
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق v90", "tourism_fee_percent": 5})
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop["id"], "name_ar": "مفردة", "capacity": 2, "standard_price": 200})
api("post", "/api/hotels/rate-plans", {"property_id": prop["id"], "name_ar": "قياسي", "is_default": True})
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop["id"], "room_type_id": rt["id"], "room_number": "901"})
s, hres = api("post", "/api/hotels/reservations", {"property_id": prop["id"], "guest_name": "TEST V90",
             "room_type_id": rt["id"], "checkin_date": today, "checkout_date": t1, "adults": 1})
s, hci = api("post", f"/api/hotels/reservations/{hres['id']}/check-in", {"room_id": rm["id"], "actual_checkin": today})
folio_id = hci["folio_id"]
check("hotels indexes exist after first hotels use", "idx_hfi_folio" in index_names("hotel_folio_items"), index_names("hotel_folio_items"))
b1150, b1120 = gl("1150"), gl("1120")
s, fpr = api("post", "/api/payment-requests", {"amount": 100, "folio_id": folio_id, "customer_id": cust["id"]})
s, fpaid = api("put", f"/api/payment-requests/{fpr['id']}/pay", {"payment_method": "bank"})
s, folio = api("get", f"/api/hotels/folios/{folio_id}")
check("folio payment request: GL Dr1120/Cr1150 100 and folio balance 240->140",
      fpaid.get("success") and close(gl("1150"), b1150 - 100) and close(gl("1120"), b1120 + 100)
      and close((folio.get("folio") or {}).get("balance"), 140), (fpaid, gl("1150"), gl("1120"), (folio.get("folio") or {}).get("balance")))

# cancel pending + role gate
s, pr2 = api("post", "/api/payment-requests", {"amount": 50, "customer_id": cust["id"]})
r = c.put(f"/api/payment-requests/{pr2['id']}/cancel", json={}, headers=H2)
check("accountant cannot cancel (403)", r.status_code == 403, r.status_code)
s, canc2 = api("put", f"/api/payment-requests/{pr2['id']}/cancel", {})
s, payc = api("put", f"/api/payment-requests/{pr2['id']}/pay", {"payment_method": "cash"})
check("cancel pending ok; paying cancelled rejected", canc2.get("success") and s == 400, (canc2, s, payc))

# readiness snapshots
s, snap = api("post", "/api/admin/readiness-snapshots", {})
check("snapshot saved with summary", s == 200 and snap.get("success") and (snap.get("summary") or {}).get("total", 0) >= 15, (s, snap))
s, snaps = api("get", "/api/admin/readiness-snapshots")
check("snapshot history lists latest with parsed summary", s == 200 and len(snaps.get("snapshots") or []) >= 1 and (snaps.get("snapshots") or [{}])[0].get("summary"), snaps)
r = c.get("/api/admin/readiness-snapshots", headers=H2)
check("accountant snapshots denied 403", r.status_code == 403, r.status_code)

# audit export xlsx cells + gate
r = c.get("/api/export/audit-log.xlsx?entity=payment_request", headers=H)
wb = load_workbook(io.BytesIO(r.data)); ws = wb.active
_cells = [str(cell.value) for row in ws.iter_rows() for cell in row if cell.value is not None]
check("audit-log Excel carries payment_request actions", r.status_code == 200 and any("payment_request" in v for v in _cells), _cells[:30])
r = c.get("/api/export/audit-log.xlsx", headers=H2)
check("accountant audit export denied 403", r.status_code == 403, r.status_code)

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL V90 PACK TESTS PASSED")
