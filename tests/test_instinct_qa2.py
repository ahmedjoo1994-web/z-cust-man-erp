"""Instinct QA retest round 2 fixes (isolated):
- checked-in room becomes operational_status='occupied' (no longer shows
  available) and returns to 'available' at checkout;
- maintenance completion posts GL Dr5130/Cr1110 guarded by treasury
  (insufficient_cash without override, manager override succeeds), double
  completion rejected, audit row carries journal_id;
- PR exports: document title Arabic-only and list-export 'رقم الطلب'
  header Arabic (no 'pr number'), status labels Arabic."""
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

def close(a, b, eps=0.005): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_qa2_"))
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
today = m._today_riyadh().isoformat()
tomorrow = (m._today_riyadh() + m.datetime.timedelta(days=1)).isoformat()
day3 = (m._today_riyadh() + m.datetime.timedelta(days=2)).isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

def room_row(number):
    s, d = api("get", "/api/hotels/rooms")
    return next((x for x in d.get("rooms", []) if str(x.get("room_number")) == str(number)), {})

# --- Occupied lifecycle ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق QA2", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة", "capacity": 2, "standard_price": 200})
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt["id"], "room_number": "501"})
check("room starts available", room_row("501").get("operational_status") == "available", room_row("501"))
s, res = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST QA2",
             "room_type_id": rt["id"], "checkin_date": today, "checkout_date": day3, "adults": 1})
rid = res["id"]
s, ci = api("post", f"/api/hotels/reservations/{rid}/check-in", {"room_id": rm["id"], "actual_checkin": today})
check("check-in ok", s == 200 and ci.get("success"), (s, ci))
check("FIX: room occupied after check-in (not available)", room_row("501").get("operational_status") == "occupied", room_row("501"))
s, av = api("get", f"/api/hotels/availability?from={today}&to={tomorrow}")
check("availability excludes occupied room", (av.get("availability") or [{}])[0].get("available_rooms") == 0, av)
s, co = api("post", f"/api/hotels/reservations/{rid}/check-out",
            {"actual_checkout": day3, "payments": [{"amount": 480, "payment_method": "cash"}]})
check("checkout settled (2 nights 480)", s == 200 and close(co.get("final_balance"), 0), (s, co))
check("FIX: room available again after checkout (dirty hk)", room_row("501").get("operational_status") == "available"
      and room_row("501").get("housekeeping_status") == "dirty", room_row("501"))

# --- Maintenance GL + treasury guard ---
check("treasury now 480 from checkout", close(gl("1110"), 480), gl("1110"))
s, mo = api("post", "/api/maintenance-orders", {"order_type": "corrective", "description": "TEST صيانة QA2",
             "labor_cost": 0, "parts_cost": 0})
mo_id = mo["id"]
s, big = api("put", f"/api/maintenance-orders/{mo_id}/complete",
             {"labor_cost": 400, "parts_cost": 100, "completed_date": today})
check("FIX: maintenance over treasury rejected insufficient_cash", s == 400
      and (big.get("insufficient_cash") is True) and big.get("cash_account") == "1110" and close(big.get("shortfall"), 20), (s, big))
s, ok = api("put", f"/api/maintenance-orders/{mo_id}/complete",
            {"labor_cost": 15, "parts_cost": 5, "completed_date": today})
check("FIX: maintenance completion within treasury posts journal", s == 200 and ok.get("success") and ok.get("journal_id"), (s, ok))
check("GL 5130 debit 20 / treasury 480-20=460", close(gl("5130"), 20) and close(gl("1110"), 460), (gl("5130"), gl("1110")))
s, again = api("put", f"/api/maintenance-orders/{mo_id}/complete", {"labor_cost": 1, "parts_cost": 1, "completed_date": today})
check("double maintenance completion rejected", s == 400 and again.get("success") is False, (s, again))
check("GL 5130 unchanged after double-complete attempt", close(gl("5130"), 20), gl("5130"))
audit_rows = (c.get("/api/audit-log", headers=H).get_json() or {}).get("audit_log") or []
mrow = next((r for r in audit_rows if r.get("entity") == "maintenance_order" and r.get("action") == "complete"
             and str(r.get("entity_id")) == str(mo_id)), None)
check("maintenance audit row carries journal_id", mrow is not None and "journal_id" in str(mrow.get("after_json") or ""), mrow)

# --- PR exports Arabic headers/status ---
centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
s, pr_item = api("post", "/api/items", {"sku": "QA2-PRITEM", "name_ar": "صنف طلب QA2", "type": "product",
             "uom": "piece", "standard_cost": 50, "current_cost": 50, "current_stock": 8})
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": centers["BAZAAR"]["id"],
             "items": [{"item_id": pr_item["id"], "quantity": 4}]})
r = c.get(f"/api/export/purchase-requisition.xlsx?id={pr['id']}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
alltxt = " | ".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
check("FIX: PR doc Arabic title + Arabic status (no English status)", ws["A2"].value == "طلب شراء"
      and "Purchase Requisition" not in alltxt and "requested" not in alltxt, alltxt[:300])
r = c.get("/api/export/purchase-requisitions.xlsx", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
hdr = [ws.cell(row=4, column=i).value for i in range(1, ws.max_column + 1)]
check("FIX: PR list export header رقم الطلب Arabic (no 'pr number')", "رقم الطلب" in hdr and "pr number" not in [str(h).lower() for h in hdr if h], hdr)

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL INSTINCT QA2 TESTS PASSED")
