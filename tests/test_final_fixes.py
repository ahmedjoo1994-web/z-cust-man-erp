"""Instinct QA final confirmed items (isolated):
1 official items template preserves name_en through preview+confirm,
2 sales-return restock keeps stock-card value == GL1310 after
  sale->receipt(avg change)->partial return chain,
3 variance stock count variance (physical vs book) exposed in API,
4 cash-flow classifies hotel guest payments (1150) as operating,
5 room_charge posts to 1150 guest AR (name-consistent),
6 old occupancy template (descriptive header rows) previews cleanly."""
import io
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

def close(a, b, eps=0.02): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_finalfix_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa
from openpyxl import load_workbook, Workbook

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}
td = m._today_riyadh(); today = td.isoformat(); CM_S = td.replace(day=1).isoformat(); CM = today[:7]

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

def item_row(iid):
    items = (c.get("/api/items", headers=H).get_json() or {}).get("items", [])
    return next((x for x in items if x.get("id") == iid), {})

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]; REST = centers["RESTAURANT"]["id"]

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل نهائي", "TEST", None,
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

# --- 1. Items template name_en round-trip ---
wb = Workbook(); ws = wb.active
ws.append(["كود الصنف", "الاسم", "الاسم (EN)", "التصنيف", "النوع", "وحدة الشراء", "وحدة الصرف", "معامل التحويل", "العائد %", "نوع التنفيذ", "حد إعادة الطلب", "الحد الأقصى للمخزون", "التكلفة الحالية", "الرصيد الحالي"])
ws.append(["FF-EN-1", "صنف نهائي", "Final Item EN", "أغذية", "material", "كرتونة", "جرام", 1000, 85, "food", 10, 100, 20, 5])
buf = io.BytesIO(); wb.save(buf); buf.name = "items.xlsx"; buf.seek(0)
r = c.post("/api/import/preview", data={"kind": "items", "file": (buf, "items.xlsx")}, headers=H, content_type="multipart/form-data")
pv = r.get_json() or {}
check("items template preview: no errors", r.status_code == 200 and pv.get("errors_count") == 0 and pv.get("total") == 1, pv)
s, conf = api("post", "/api/import/items/confirm", {"rows": pv.get("rows") or []})
row = next((x for x in (c.get("/api/items", headers=H).get_json() or {}).get("items", []) if x.get("sku") == "FF-EN-1"), {})
check("FIX(1): name_en preserved from template (Final Item EN)", s == 200 and row.get("name_en") == "Final Item EN", (s, conf, row))
check("FIX(1): max_stock from template preserved (100)", close(row.get("max_stock"), 100), row.get("max_stock"))
check("FIX(1): reorder_point from template preserved (10)", close(row.get("reorder_point"), 10), row.get("reorder_point"))

# --- 2. Return restock keeps stock card == GL ---
rit = make_item("FF-RET", "صنف مرتجع نهائي", 10)
stock_in(rit, 10, 10)  # GL1310 += 100
s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "items": [{"line_type": "item", "item_id": rit, "quantity": 2, "unit_price": 100}]})
check("return-chain sale posted (stock 8)", s == 200 and close(item_row(rit)["current_stock"], 8), (s, sale, item_row(rit)))
# receipt at a DIFFERENT cost shifts the weighted average
stock_in(rit, 10, 20)  # avg = (8*10 + 10*20)/18 = 15.555...
srow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == sale["id"])
s, ret_r = api("post", f"/api/pos-sales/{sale['id']}/returns",
               {"items": [{"sale_item_id": srow["items"][0]["id"], "quantity": 1}], "reason": "TEST مرتجع نهائي"})
check("partial return after avg shift posted", s == 200 and ret_r.get("success"), (s, ret_r))
# stock-card value (qty*current_cost) must tie to GL across ALL items
s, invval = api("get", "/api/reports/inventory-value")
check("FIX(2): GL1310 == inventory report total after return chain",
      close(gl("1310"), invval.get("total_value"), eps=0.05), (gl("1310"), invval.get("total_value")))
check("FIX(2): returned unit restocked at ORIGINAL cost (stock 19)", close(item_row(rit)["current_stock"], 19), item_row(rit)["current_stock"])

# --- 3. Variance stock_variance exposed ---
ing = make_item("FF-ING", "مكون نهائي", 10, "material"); stock_in(ing, 20, 10)
s, var = api("get", f"/api/reports/variance?from={today}&to={today}&counts={ing}:17")
vrow = next((r for r in (var.get("variance") or []) if r.get("item_id") == ing), {})
check("FIX(3): stock_variance = physical17 - book20 = -3 exposed",
      vrow and close(vrow.get("stock_variance"), -3) and close(vrow.get("physical_qty"), 17) and close(vrow.get("book_stock"), 20), vrow)

# --- 4+5. Hotels: room_charge books to 1150 + cash-flow operating ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق نهائي", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة نهائي", "capacity": 2, "standard_price": 200})
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt["id"], "room_number": "FF1"})
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, cust = api("post", "/api/customers", {"name_ar": "TEST-FF-CUST", "credit_limit": 100000})
t1 = (td + m.datetime.timedelta(days=1)).isoformat()
s, hres = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST FF",
             "room_type_id": rt["id"], "checkin_date": today, "checkout_date": t1, "adults": 1})
s, hci = api("post", f"/api/hotels/reservations/{hres['id']}/check-in", {"room_id": rm["id"], "actual_checkin": today})
before1150 = gl("1150")
s, rcsale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "room_charge",
             "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T13:00:00", "payment_reference": "901",
             "items": [{"line_type": "item", "item_id": rit, "quantity": 1, "unit_price": 100}]})
check("FIX(5): room_charge sale posts to guest AR 1150 (+115)",
      s == 200 and close(gl("1150"), before1150 + 115), (s, rcsale, before1150, gl("1150")))
s, cf_before = api("get", f"/api/reports/cash-flow?from={today}&to={today}")
s, guestpay = api("post", f"/api/hotels/folios/{hci['folio_id']}/payments",
                  {"amount": 115, "payment_method": "cash", "payment_date": today})
s, cf_after = api("get", f"/api/reports/cash-flow?from={today}&to={today}")
_ops_delta = round(float(cf_after.get("operating") or 0) - float(cf_before.get("operating") or 0), 2)
check("FIX(4): guest folio payment 115 classified OPERATING (was investing)",
      guestpay.get("success") and close(_ops_delta, 115), (guestpay, _ops_delta, cf_before.get("operating"), cf_after.get("operating")))

# --- 6. Old occupancy template (descriptive header rows) previews clean ---
wb2 = Workbook(); ws2 = wb2.active
ws2.append(["قالب استيراد الإشغال — زد كوست"])
ws2.append(["كود الوحدة", "التاريخ", "ليالي مشغولة", "النزلاء"])
ws2.append(["FF-U1", "2026-12-01", 2, 3])
buf2 = io.BytesIO(); wb2.save(buf2); buf2.name = "occ_old.xlsx"; buf2.seek(0)
r = c.post("/api/import/preview", data={"kind": "occupancy", "file": (buf2, "occ_old.xlsx")}, headers=H, content_type="multipart/form-data")
pv2 = r.get_json() or {}
check("FIX(6): old descriptive occupancy template previews 1 row 0 errors",
      r.status_code == 200 and pv2.get("total") == 1 and pv2.get("errors_count") == 0, pv2)
s, unit = api("post", "/api/accommodation-units", {"code": "FF-U1", "name_ar": "وحدة نهائية", "unit_type": "suite", "cost_center_id": BAZAAR, "capacity": 2})
s, occ_conf = api("post", "/api/import/occupancy/confirm", {"rows": pv2.get("rows") or []})
check("FIX(6): old template row confirms (inserted=1)", s == 200 and occ_conf.get("inserted") == 1, (s, occ_conf))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL FINAL FIXES TESTS PASSED")
