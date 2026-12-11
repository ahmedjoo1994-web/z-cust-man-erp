"""Instinct QA repair-tracker round (isolated): departmental allocation
with non-package sale_type, return journals inheriting original allocation,
hotel KPI capacity by creation date, internal booking with occupied sibling
room, official items/occupancy templates round-tripping through preview +
confirm (max_stock preserved), trial-balance Excel honoring date filter."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_qa4_"))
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
day3 = (today_d + m.datetime.timedelta(days=2)).isoformat()
yesterday = (today_d - m.datetime.timedelta(days=1)).isoformat()
period = today[:7]

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]; REST = centers["RESTAURANT"]["id"]

def make_item(sku, cost=30):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": sku, "type": "product", "uom": "piece", "current_cost": cost})
    return d["id"]

def stock_in(iid, qty, cost):
    api("post", "/api/inventory/movements", {"item_id": iid, "movement_type": "in", "quantity": qty,
        "unit_cost": cost, "store_id": MAIN, "movement_date": today})

def ledger_by_center(code):
    s, led = api("get", f"/api/reports/ledger?account_code={code}&from={today}&to={today}")
    acct = led.get("account") or ((led.get("accounts") or [{}])[0])
    out = {}
    for l in (acct.get("lines") or []):
        cc = l.get("cost_center_id")
        out[cc] = out.get(cc, 0) + float(l.get("debit") or 0) - float(l.get("credit") or 0)
    return out

# --- 1+3. Allocated sale (sale_type bazaar + allocations) + return inherits ---
item = make_item("QA4-ALLOC", 30); stock_in(item, 20, 30)
s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "allocations": [{"cost_center_id": BAZAAR, "percent": 60}, {"cost_center_id": REST, "percent": 40}],
             "items": [{"line_type": "item", "item_id": item, "quantity": 2, "unit_price": 100}]})
check("allocated bazaar sale created", s == 200 and sale.get("success"), (s, sale))
s, pl = api("get", f"/api/reports/departmental-pl?from={today}&to={today}")
prow = {r.get("center_id"): r for r in (pl.get("departmental_pl") or [])}
check("FIX: PL splits allocated bazaar sale revenue 120/80 cogs 36/24",
      close((prow.get(BAZAAR) or {}).get("revenue"), 120) and close((prow.get(REST) or {}).get("revenue"), 80)
      and close((prow.get(BAZAAR) or {}).get("cogs_costs"), 36) and close((prow.get(REST) or {}).get("cogs_costs"), 24),
      (prow.get(BAZAAR), prow.get(REST)))
srow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == sale["id"])
s, ret = api("post", f"/api/pos-sales/{sale['id']}/returns",
             {"items": [{"sale_item_id": srow["items"][0]["id"], "quantity": 1}], "reason": "TEST مرتجع موزع"})
check("allocated sale return posted", s == 200 and ret.get("success"), (s, ret))
rev4110 = ledger_by_center("4110")
check("FIX: return revenue reversal split (debit 60@BAZAAR 40@REST netted with sale credits)",
      close(rev4110.get(BAZAAR), -60) and close(rev4110.get(REST), -40), rev4110)
s, pl2 = api("get", f"/api/reports/departmental-pl?from={today}&to={today}")
prow2 = {r.get("center_id"): r for r in (pl2.get("departmental_pl") or [])}
check("FIX: PL after return revenue 60/40 cogs 18/12 remain",
      close((prow2.get(BAZAAR) or {}).get("revenue"), 60) and close((prow2.get(REST) or {}).get("revenue"), 40)
      and close((prow2.get(BAZAAR) or {}).get("cogs_costs"), 18) and close((prow2.get(REST) or {}).get("cogs_costs"), 12),
      (prow2.get(BAZAAR), prow2.get(REST)))

# --- 4+5. Hotel KPI capacity by creation + internal booking beside occupied room ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق QA4", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة", "capacity": 2, "standard_price": 200})
type_id = rt["id"]
s, rm1 = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": "701"})
s, rm2 = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": "702"})
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, rep_y = api("get", f"/api/hotels/reports/daily?from={yesterday}&to={yesterday}")
check("KPI: yesterday capacity 0 (rooms created today)", s == 200 and rep_y.get("available_nights") == 0, rep_y)
s, rep_t = api("get", f"/api/hotels/reports/daily?from={today}&to={tomorrow}")
check("KPI: 2-day capacity = 4 room-nights (2 rooms existing both days)", s == 200 and rep_t.get("available_nights") == 4, rep_t)
s, res1 = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST QA4 A",
             "room_type_id": type_id, "checkin_date": today, "checkout_date": day3, "adults": 1})
s, ci1 = api("post", f"/api/hotels/reservations/{res1['id']}/check-in", {"room_id": rm1["id"], "actual_checkin": today})
check("check-in room 701 (occupied)", s == 200 and ci1.get("success"), (s, ci1))
s, av = api("get", f"/api/hotels/availability?from={today}&to={tomorrow}")
arow = (av.get("availability") or [{}])[0]
check("availability shows exactly 1 free of 2 capacity (before 2nd booking)", arow.get("available_rooms") == 1 and arow.get("total_rooms") == 2, arow)
s, res2 = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST QA4 B",
             "room_type_id": type_id, "checkin_date": today, "checkout_date": day3, "adults": 1})
check("FIX: internal booking accepted beside occupied sibling room", s == 200 and res2.get("success"), (s, res2))

# --- 6+8. Official templates round-trip through preview+confirm ---
r = c.get("/api/export/template-items.xlsx", headers=H)
check("items template downloads", r.status_code == 200 and r.data[:2] == b"PK", r.status_code)
tmpl = io.BytesIO(r.data); tmpl.name = "template-items.xlsx"
r = c.post("/api/import/preview", data={"kind": "items", "file": (tmpl, "template-items.xlsx")}, headers=H, content_type="multipart/form-data")
pv = r.get_json() or {}
check("FIX: official items template passes preview (0 errors, 1 row)", r.status_code == 200 and pv.get("errors_count") == 0 and pv.get("total") == 1, pv)
sample = (pv.get("rows") or [{}])[0]
s, conf = api("post", "/api/import/items/confirm", {"rows": [sample]})
items_now = (c.get("/api/items", headers=H).get_json() or {}).get("items", [])
fb = next((x for x in items_now if x.get("sku") == "FB-001"), {})
check("FIX: template confirm inserts with max_stock 100 preserved", s == 200 and conf.get("inserted") == 1 and close(fb.get("max_stock"), 100), (s, conf, fb))

r = c.get("/api/export/template-occupancy.xlsx", headers=H)
tmpl = io.BytesIO(r.data); tmpl.name = "template-occupancy.xlsx"
r = c.post("/api/import/preview", data={"kind": "occupancy", "file": (tmpl, "template-occupancy.xlsx")}, headers=H, content_type="multipart/form-data")
pv = r.get_json() or {}
check("FIX: official occupancy template passes preview (0 errors, 1 row)", r.status_code == 200 and pv.get("errors_count") == 0 and pv.get("total") == 1, pv)

# --- 7. Trial balance Excel honors same-date filter as screen ---
s, scr = api("get", f"/api/reports/trial-balance?from={today}&to={today}")
r = c.get(f"/api/export/trial-balance.xlsx?from={today}&to={today}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
last = ws.max_row
tb_total_debit = ws.cell(row=last, column=4).value
check("FIX: TB Excel with date filter matches screen totals",
      r.status_code == 200 and close(tb_total_debit, scr.get("total_debit")),
      (tb_total_debit, scr.get("total_debit"), scr.get("total_credit")))
r2 = c.get("/api/export/trial-balance.xlsx", headers=H)
ws2 = load_workbook(io.BytesIO(r2.data)).active
check("TB Excel without filter is all-periods (superset differs or equal by construction)",
      r2.status_code == 200 and float(ws2.cell(row=ws2.max_row, column=4).value or 0) >= float(tb_total_debit or 0),
      (ws2.cell(row=ws2.max_row, column=4).value, tb_total_debit))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL INSTINCT ROUND4 TESTS PASSED")
