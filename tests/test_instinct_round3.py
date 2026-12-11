"""Instinct QA numeric round on v3.4.69 (isolated):
1 GRN price-variance warning basis (no false +15% at matching price),
2 package allocation 60/40 reflected in GL journal lines + dept P&L COGS,
3 receivables export returns column (460-345-115=0),
4 flash screen == flash Excel (net of returns),
5 VAT per-rate detail reconciles to GL total via explicit residual row
  (hotel folio VAT) + Excel gross label/is-detail rows,
6 room-board endpoint returns rooms with guest (param-order bug fixed),
7 maintenance modal prefill is frontend (asserted in regressions)."""
import io
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:550]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.01): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_qa3_"))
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
today_d = m._today_riyadh(); today = today_d.isoformat()
tomorrow = (today_d + m.datetime.timedelta(days=1)).isoformat()
period = today[:7]

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]; REST = centers["RESTAURANT"]["id"]; CAFE = centers["CAFETERIA"]["id"]

def make_item(sku, cost=0, typ="product"):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": sku, "type": typ, "uom": "piece", "current_cost": cost})
    return d["id"]

def stock_in(item_id, qty, cost):
    return api("post", "/api/inventory/movements", {"item_id": item_id, "movement_type": "in", "quantity": qty,
                "unit_cost": cost, "store_id": MAIN, "movement_date": today})

def grn(supplier, item_id, qty, unit):
    return api("post", "/api/goods-receipts", {"supplier_name": supplier, "store_id": MAIN,
                "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": today,
                "items": [{"item_id": item_id, "quantity_purchase": qty, "unit_cost_purchase": unit,
                           "price_includes_vat": False, "vat_rate": 15}]})

# --- 1. GRN variance basis: matching price 2.00 must not warn ---
price_item = make_item("QA3-PRICE", cost=2)
s, g1 = grn("TEST-QA3-SUP", price_item, 10, 2)
check("GRN#1 at seeded cost 2.00: no false variance warning", s == 200 and (g1.get("price_variance_warnings") or []) == [], (s, g1))
s, g2 = grn("TEST-QA3-SUP", price_item, 10, 2)
check("GRN#2 at same 2.00 (gross280 basis): still no warning", s == 200 and (g2.get("price_variance_warnings") or []) == [], (s, g2))
s, g3 = grn("TEST-QA3-SUP", price_item, 10, 3)
w = g3.get("price_variance_warnings") or []
check("GRN#3 at 3.00 vs 2.00: warns +50%", s == 200 and len(w) == 1 and close(w[0].get("variance_pct"), 50), (s, g3))

# --- 2. Package allocation 60/40 in journals + departmental P&L ---
pkg_item = make_item("QA3-PKG", cost=30)
stock_in(pkg_item, 10, 30)
s, psale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "package", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "allocations": [{"cost_center_id": BAZAAR, "percent": 60}, {"cost_center_id": REST, "percent": 40}],
             "items": [{"line_type": "item", "item_id": pkg_item, "quantity": 1, "unit_price": 100}]})
check("package sale created", s == 200 and psale.get("success"), (s, psale))
def ledger_lines(code):
    s, led = api("get", f"/api/reports/ledger?account_code={code}&from={today}&to={today}")
    acct = led.get("account") or ((led.get("accounts") or [{}])[0])
    return acct.get("lines") or []
rev_lines = [l for l in ledger_lines("4110") if abs(float(l.get("credit") or 0)) > 0]
by_cc = {}
for l in rev_lines:
    by_cc[l.get("cost_center_id")] = by_cc.get(l.get("cost_center_id"), 0) + float(l.get("credit") or 0)
check("FIX: revenue journal split 60 BAZAAR / 40 RESTAURANT", close(by_cc.get(BAZAAR), 60) and close(by_cc.get(REST), 40), by_cc)
cogs_lines = [l for l in ledger_lines("5110") if abs(float(l.get("debit") or 0)) > 0]
by_cc_c = {}
for l in cogs_lines:
    by_cc_c[l.get("cost_center_id")] = by_cc_c.get(l.get("cost_center_id"), 0) + float(l.get("debit") or 0)
check("FIX: COGS journal split 18/12", close(by_cc_c.get(BAZAAR), 18) and close(by_cc_c.get(REST), 12), by_cc_c)
vat_lines = [l for l in ledger_lines("2130") if abs(float(l.get("credit") or 0)) > 0]
by_cc_v = {}
for l in vat_lines:
    by_cc_v[l.get("cost_center_id")] = by_cc_v.get(l.get("cost_center_id"), 0) + float(l.get("credit") or 0)
check("FIX: VAT journal split 9/6", close(by_cc_v.get(BAZAAR), 9) and close(by_cc_v.get(REST), 6), by_cc_v)
s, pl = api("get", f"/api/reports/departmental-pl?from={today}&to={today}")
prow = {r.get("center_id"): r for r in (pl.get("departmental_pl") or [])}
check("PL package revenue 60/40 + COGS 18/12 split", close((prow.get(BAZAAR) or {}).get("revenue"), 60)
      and close((prow.get(REST) or {}).get("revenue"), 40)
      and close((prow.get(BAZAAR) or {}).get("cogs_costs"), 18) and close((prow.get(REST) or {}).get("cogs_costs"), 12),
      (prow.get(BAZAAR), prow.get(REST)))

# --- 3. Receivables export returns column: 460-345-115=0 ---
s, cust = api("post", "/api/customers", {"name_ar": "TEST-QA3-CUST", "credit_limit": 100000})
cust_id = cust["id"]
s, csale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "credit",
             "customer_id": cust_id, "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T11:00:00",
             "items": [{"line_type": "item", "item_id": pkg_item, "quantity": 4, "unit_price": 100}]})
check("credit sale 460", s == 200 and close(csale.get("total_amount"), 460), (s, csale))
sales_now = (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", [])
csrow = next(x for x in sales_now if x["id"] == csale["id"])
s, cret = api("post", f"/api/pos-sales/{csale['id']}/returns",
              {"items": [{"sale_item_id": csrow["items"][0]["id"], "quantity": 1}], "reason": "TEST مرتجع"})
check("credit return 115", s == 200 and cret.get("success"), (s, cret))
s, settle = api("post", "/api/customer-settlements", {"customer_id": cust_id, "amount": 345,
             "payment_method": "cash", "payment_date": today})
check("settlement 345", s == 200 and settle.get("success"), (s, settle))
r = c.get("/api/export/receivables.xlsx", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
hdr = [ws.cell(row=4, column=i).value for i in range(1, ws.max_column + 1)]
rowvals = None
for row in ws.iter_rows(min_row=5, values_only=True):
    if row and "TEST-QA3-CUST" in str(row[0] or ""):
        rowvals = row; break
check("FIX: receivables export has returns col 460/345/115/0", "المرتجعات" in hdr and rowvals is not None
      and close(rowvals[1], 460) and close(rowvals[2], 345) and close(rowvals[3], 115) and close(rowvals[4], 0),
      (hdr, rowvals))

# --- 4. Flash screen == Excel (CAFETERIA sale 460 - return 115) ---
flash_item = make_item("QA3-FLASH", cost=30)
stock_in(flash_item, 10, 30)
s, fsale = api("post", "/api/pos-sales", {"cost_center_id": CAFE, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T12:00:00",
             "items": [{"line_type": "item", "item_id": flash_item, "quantity": 4, "unit_price": 100}]})
frow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == fsale["id"])
api("post", f"/api/pos-sales/{fsale['id']}/returns",
    {"items": [{"sale_item_id": frow["items"][0]["id"], "quantity": 1}], "reason": "TEST مرتجع فلاش"})
s, flash = api("get", f"/api/reports/flash?date={today}")
fcenter = next((x for x in (flash.get("by_center") or []) if x.get("center") and "كاف" in str(x.get("center"))), None)
r = c.get(f"/api/export/flash.xlsx?date={today}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
xlrow = None
for row in ws.iter_rows(min_row=5, values_only=True):
    if row and row[1] and fcenter and str(row[1]) == str(fcenter.get("center")):
        xlrow = row; break
check("FIX: flash Excel == screen (net revenue + net cost)",
      fcenter is not None and close(fcenter.get("revenue"), 300) and close(fcenter.get("cost"), 90)
      and xlrow is not None and close(xlrow[2], 300) and close(xlrow[3], 90),
      (fcenter, xlrow))

# --- 5+6. Hotel check-in -> VAT residual + room board actually lists rooms ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق QA3", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة", "capacity": 2, "standard_price": 200})
s, rm1 = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt["id"], "room_number": "601"})
s, rm2 = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt["id"], "room_number": "602"})
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, hres = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST QA3",
             "room_type_id": rt["id"], "checkin_date": today, "checkout_date": tomorrow, "adults": 1})
s, hci = api("post", f"/api/hotels/reservations/{hres['id']}/check-in", {"room_id": rm1["id"], "actual_checkin": today})
check("hotel check-in (VAT 30 journal)", s == 200 and hci.get("success"), (s, hci))
s, board = api("get", f"/api/hotels/room-board?date={today}")
brow602 = next((x for x in board.get("rooms", []) if str(x.get("room_number")) == "602"), None)
brow601 = next((x for x in board.get("rooms", []) if str(x.get("room_number")) == "601"), None)
check("FIX: room board returns both rooms (not empty/error)", s == 200 and board.get("success") is True
      and brow602 is not None and brow601 is not None and brow601.get("guest_name") == "TEST QA3"
      and brow601.get("operational_status") == "occupied", (s, board))
s, vat = api("get", f"/api/reports/vat?period={period}")
by_rate = (vat.get("output") or {}).get("by_rate") or []
detail_vat = round(sum(float(x.get("vat") or 0) for x in by_rate), 2)
res_rows = [x for x in by_rate if x.get("residual")]
check("FIX: VAT detail reconciles to GL total (hotel folded into 15% row, no residual)",
      close(detail_vat, (vat.get("output") or {}).get("vat")) and len(res_rows) == 0
      and any(close(x.get("vat_rate"), 15) and close(x.get("vat"), 135) for x in by_rate),
      (detail_vat, (vat.get("output") or {}).get("vat"), by_rate))
r = c.get(f"/api/export/vat.xlsx?period={period}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
hdr = [ws.cell(row=4, column=i).value for i in range(1, ws.max_column + 1)]
alltxt = " | ".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
check("FIX: VAT Excel gross label شامل الضريبة + detail rows incl hotel under 15%",
      "الإجمالي شامل الضريبة" in hdr and "تفصيل مخرجات" in alltxt, (hdr, alltxt[:300]))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL INSTINCT ROUND3 TESTS PASSED")
