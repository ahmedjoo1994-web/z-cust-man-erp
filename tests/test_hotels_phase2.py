"""Hotel Phase 2 (isolated): checkout auto-creates a cleaning task, task
lifecycle start->complete->inspect drives room housekeeping status,
maintenance requests take a room out of service and restore it, tourism-fee
report + Excel reconcile to folio items and GL 2141, Shams export carries
guest identity/room data, night-audit history lists, tenant isolation."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_hotels_p2_"))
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

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def room_row(number):
    s, d = api("get", "/api/hotels/rooms")
    return next((x for x in d.get("rooms", []) if str(x.get("room_number")) == str(number)), {})

# --- Setup (same shape as Phase 1) ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق مرحلة2", "tourism_license": "LIC-2",
                "tax_number": "3000000002", "tourism_fee_percent": 5, "free_cancel_days": 1})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة", "capacity": 2,
             "standard_price": 200, "extra_person_price": 50})
type_id = rt["id"]
rooms = {}
for num in ("201", "202"):
    s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": num})
    rooms[num] = rm["id"]
check("setup rooms", len(rooms) == 2, rooms)
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})

s, res = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "نزيل شموس", "guest_phone": "0550000000",
    "guest_id_type": "هوية وطنية", "guest_id_number": "TEST-ID-123",
    "room_type_id": type_id, "checkin_date": "2026-03-10", "checkout_date": "2026-03-12",
    "adults": 2, "source": "direct"})
check("reservation created", s == 200 and res.get("success"), (s, res))
rid = res["id"]; res_number = res["reservation_number"]
s, ci = api("post", f"/api/hotels/reservations/{rid}/check-in", {"room_id": rooms["201"], "actual_checkin": "2026-03-10"})
check("check-in", s == 200 and ci.get("success"), (s, ci))
s, na = api("post", "/api/hotels/night-audit/run", {"date": "2026-03-11", "property_id": prop_id})
check("night audit Mar11", s == 200 and na.get("success"), (s, na))
s, audits = api("get", "/api/hotels/night-audits")
check("night-audit history lists Mar11 with summary", s == 200 and any(str(x.get("hotel_date"))[:10] == "2026-03-11"
      and (x.get("summary") or {}).get("nights_charged", 0) >= 1 for x in audits.get("night_audits", [])), audits)

# --- Tourism fee report + Excel (2 nights x 200, fee 5% = 20, VAT 60) ---
s, tf = api("get", "/api/hotels/reports/tourism-fee?from=2026-03-01&to=2026-03-31")
tot = tf.get("totals") or {}
check("tourism fee JSON totals", s == 200 and tot.get("nights") == 2 and close(tot.get("room_revenue"), 400)
      and close(tot.get("vat_amount"), 60) and close(tot.get("tourism_fee"), 20), (s, tf))
check("tourism fee GL 2141 payable = 20", close(tf.get("gl_2141_payable"), 20), tf.get("gl_2141_payable"))
r = c.get("/api/hotels/reports/tourism-fee.xlsx?from=2026-03-01&to=2026-03-31", headers=H)
check("tourism fee xlsx downloads", r.status_code == 200 and r.data[:2] == b"PK", r.status_code)
wb = load_workbook(io.BytesIO(r.data)); ws = wb.active
check("tourism xlsx title + totals row 20", ws["A1"].value == "تقرير رسم الإشغال السياحي"
      and ws.cell(row=ws.max_row, column=1).value == "الإجمالي"
      and abs(float(ws.cell(row=ws.max_row, column=6).value or 0) - 20) < 0.01,
      (ws["A1"].value, [ws.cell(row=ws.max_row, column=i).value for i in range(1, 7)]))

# --- Shams export carries identity + room ---
r = c.get("/api/hotels/reports/shams.xlsx?from=2026-03-01&to=2026-03-31", headers=H)
check("shams xlsx downloads", r.status_code == 200 and r.data[:2] == b"PK", r.status_code)
wb = load_workbook(io.BytesIO(r.data)); ws = wb.active
allvals = " | ".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
check("shams contains reservation + guest ID + room + license", res_number in allvals and "TEST-ID-123" in allvals
      and "201" in allvals and "LIC-2" in allvals, allvals[:400])
check("shams title", ws["A1"].value == "تصدير شموس — بيانات النزلاء", ws["A1"].value)

# --- Checkout -> dirty room + auto cleaning task -> lifecycle ---
s, co = api("post", f"/api/hotels/reservations/{rid}/check-out",
            {"actual_checkout": "2026-03-12", "payments": [{"amount": 480, "payment_method": "cash"}]})
check("checkout settles 480", s == 200 and co.get("success") and close(co.get("final_balance"), 0), (s, co))
check("room dirty after checkout", room_row("201").get("housekeeping_status") == "dirty", room_row("201"))
s, hkd = api("get", "/api/hotels/housekeeping?date=2026-03-12")
task = next((t for t in hkd.get("tasks", []) if str(t.get("room_number")) == "201"), None)
check("checkout auto-created cleaning task (pending, Mar12)", task is not None and task.get("status") == "pending"
      and task.get("task_type") == "checkout_clean", hkd)
tid = task["id"]
s, bad = api("post", f"/api/hotels/housekeeping/{tid}/inspect", {})
check("inspect before complete rejected", s == 400 and bad.get("success") is False, (s, bad))
s, st = api("post", f"/api/hotels/housekeeping/{tid}/start", {})
check("task start", s == 200 and st.get("status") == "in_progress", (s, st))
check("room cleaning while in progress", room_row("201").get("housekeeping_status") == "cleaning", room_row("201"))
s, cp = api("post", f"/api/hotels/housekeeping/{tid}/complete", {})
check("task complete", s == 200 and cp.get("status") == "done", (s, cp))
check("room clean after complete", room_row("201").get("housekeeping_status") == "clean", room_row("201"))
s, ins = api("post", f"/api/hotels/housekeeping/{tid}/inspect", {})
check("task inspect", s == 200 and ins.get("status") == "inspected", (s, ins))
check("room inspected after inspect", room_row("201").get("housekeeping_status") == "inspected", room_row("201"))
s, again = api("post", f"/api/hotels/housekeeping/{tid}/complete", {})
check("re-complete inspected task rejected", s == 400 and again.get("success") is False, (s, again))

# Manual task create + cancel
s, mt = api("post", "/api/hotels/housekeeping", {"room_id": rooms["202"], "assignee": "TEST عامل", "priority": "high",
             "task_type": "deep", "scheduled_date": "2026-03-12"})
check("manual hk task created", s == 200 and mt.get("success"), (s, mt))
s, badp = api("post", "/api/hotels/housekeeping", {"room_id": rooms["202"], "priority": "mega"})
check("invalid priority rejected", s == 400 and badp.get("success") is False, (s, badp))
s, cx = api("post", f"/api/hotels/housekeeping/{mt['id']}/cancel", {})
check("manual hk task cancelled", s == 200 and cx.get("status") == "cancelled", (s, cx))

# --- Maintenance lifecycle ---
s, mr = api("post", "/api/hotels/maintenance", {"room_id": rooms["202"], "issue": "TEST تسريب مياه",
             "priority": "urgent", "out_of_service": True})
check("maintenance request created", s == 200 and mr.get("success"), (s, mr))
check("room out of service on urgent request", room_row("202").get("operational_status") == "maintenance", room_row("202"))
s, badm = api("post", "/api/hotels/maintenance", {"room_id": rooms["202"], "issue": ""})
check("empty issue rejected", s == 400 and badm.get("success") is False, (s, badm))
s, asg = api("post", f"/api/hotels/maintenance/{mr['id']}/assign", {"assigned_to": "TEST فني"})
check("maintenance assigned -> in_progress", s == 200 and asg.get("status") == "in_progress", (s, asg))
s, done_m = api("post", f"/api/hotels/maintenance/{mr['id']}/complete", {"resolution": "TEST أُصلح التسريب"})
check("maintenance completed", s == 200 and done_m.get("status") == "done", (s, done_m))
check("room restored available after repair", room_row("202").get("operational_status") == "available", room_row("202"))
s, again_m = api("post", f"/api/hotels/maintenance/{mr['id']}/complete", {"resolution": "x"})
check("double maintenance complete rejected", s == 400 and again_m.get("success") is False, (s, again_m))
s, mlist = api("get", "/api/hotels/maintenance?status=done")
check("maintenance list filter done", s == 200 and any(x.get("id") == mr["id"] for x in mlist.get("requests", [])), mlist)

# --- Trial balance still balanced overall ---
tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

# --- Tenant isolation ---
r = c.post("/api/auth/register-public", json={"username": "hoteltenant2", "password": "secret123",
             "full_name_ar": "مالك", "company_name": "فندق آخر", "email": "ht2@test.com", "country_code": "SA"})
TH = {"Authorization": "Bearer " + str((r.get_json() or {}).get("token"))}
s, hkt = api("get", "/api/hotels/housekeeping?date=2026-03-12", headers=TH)
check("tenant sees no hk tasks", s == 200 and hkt.get("tasks") == [], (s, hkt))
s, mt2 = api("get", "/api/hotels/maintenance", headers=TH)
check("tenant sees no maintenance", s == 200 and mt2.get("requests") == [], (s, mt2))
s, tft = api("get", "/api/hotels/reports/tourism-fee?from=2026-03-01&to=2026-03-31", headers=TH)
check("tenant tourism totals zero", s == 200 and (tft.get("totals") or {}).get("nights") == 0, (s, tft))
r = c.get("/api/hotels/reports/shams.xlsx?from=2026-03-01&to=2026-03-31", headers=TH)
wb = load_workbook(io.BytesIO(r.data)); ws = wb.active
tvals = " | ".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
check("tenant shams export has no company-1 guest", res_number not in tvals and "TEST-ID-123" not in tvals, tvals[:300])

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL HOTELS PHASE2 TESTS PASSED")
