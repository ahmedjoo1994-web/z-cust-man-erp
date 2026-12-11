"""Hotel unit Phase 1 (isolated): property/rooms/rates, reservation pricing +
availability + double-booking guard, deposit, check-in journals, night audit
idempotency, folio service/payment, checkout settlement, cancellation fees,
daily KPIs, tenant isolation. All money traced to balanced journals."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_hotels_p1_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def acct_balance(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), None)
    return float(a["balance"]) if a else None  # debit-positive raw

_today_d = m._today_riyadh()
D0 = _today_d.isoformat()
D1 = (_today_d + m.datetime.timedelta(days=1)).isoformat()
D2 = (_today_d + m.datetime.timedelta(days=2)).isoformat()
D3 = (_today_d + m.datetime.timedelta(days=3)).isoformat()
DPAST = (_today_d - m.datetime.timedelta(days=9)).isoformat()
DF1 = (_today_d + m.datetime.timedelta(days=40)).isoformat()
DF2 = (_today_d + m.datetime.timedelta(days=41)).isoformat()

# --- Setup: property (tourism fee 5%), room type, rooms, plan, service ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق اختبار", "tourism_license": "LIC-1",
                "tax_number": "3000000001", "tourism_fee_percent": 5, "free_cancel_days": 1})
check("create property", s == 200 and prop.get("success"), (s, prop)); prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "غرفة مفردة", "capacity": 2,
             "standard_price": 200, "extra_person_price": 50})
check("create room type", s == 200 and rt.get("success"), (s, rt)); type_id = rt["id"]
rooms = {}
for num in ("101", "102"):
    s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": num, "floor": "1"})
    check(f"create room {num}", s == 200 and rm.get("success"), (s, rm)); rooms[num] = rm["id"]
s, plan = api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
check("create rate plan", s == 200 and plan.get("success"), (s, plan))
s, svc = api("post", "/api/hotels/services", {"name_ar": "غسيل", "price": 20})
check("create service", s == 200 and svc.get("success"), (s, svc)); service_id = svc["id"]

# --- Reservation with pricing snapshot + deposit ---
s, res = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "نزيل اختبار", "guest_phone": "0500000000",
    "room_type_id": type_id, "checkin_date": D0, "checkout_date": D3,
    "adults": 2, "source": "direct", "deposit_amount": 100, "deposit_paid_now": True, "payment_method": "cash"})
check("create reservation", s == 200 and res.get("success"), (s, res))
check("pricing: net=600 vat=90 fee=30", close(res.get("total_net"), 600) and close(res.get("vat_amount"), 90)
      and close(res.get("tourism_fee_amount"), 30), res)
check("deposit journal Dr1110/Cr2140=100", close(acct_balance("2140"), -100), acct_balance("2140"))
rid = res["id"]

s, av = api("get", f"/api/hotels/availability?from={D0}&to={D3}")
row = (av.get("availability") or [{}])[0]
check("availability after booking = 1 of 2", row.get("available_rooms") == 1 and row.get("total_rooms") == 2, row)

# Assign room 101 to a second overlapping booking, then a third must be rejected
s2, r2b = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "ثانٍ", "room_type_id": type_id, "room_id": rooms["101"],
    "checkin_date": D1, "checkout_date": D2, "adults": 1})
check("second booking room 101 ok", s2 == 200 and r2b.get("success"), (s2, r2b))
s, dup = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "متعارض", "room_type_id": type_id, "room_id": rooms["101"],
    "checkin_date": D1, "checkout_date": D2, "adults": 1})
check("overlapping same-room booking rejected", s == 400 and dup.get("success") is False, (s, dup))
# Cancel the second booking cleanly (free window: cancel date default today 2026-12-10... use entry_date before deadline)
s, cx = api("post", f"/api/hotels/reservations/{r2b['id']}/cancel", {"entry_date": DPAST})
check("cancel second booking (free)", s == 200 and cx.get("success") and close(cx.get("cancellation_fee_net"), 0), (s, cx))

# --- Check-in guards + first night journal ---
s, rooms_now = api("get", "/api/hotels/rooms")
api("put", f"/api/hotels/rooms/{rooms['101']}", {"housekeeping_status": "dirty"})
s, bad = api("post", f"/api/hotels/reservations/{rid}/check-in", {"room_id": rooms["101"]})
check("check-in to dirty room rejected (accountant-level force off)", s == 400 and bad.get("success") is False, (s, bad))
s, ci = api("post", f"/api/hotels/reservations/{rid}/check-in", {"room_id": rooms["101"], "force": True, "actual_checkin": D0})
check("check-in with manager force", s == 200 and ci.get("success"), (s, ci))
check("first night + deposit applied: balance=140", close(ci.get("folio_balance"), 140), ci)
folio_id = ci["folio_id"]
check("GL: room revenue 4111 credit 200", close(acct_balance("4111"), -200), acct_balance("4111"))
check("GL: tourism fee payable 2141 credit 10", close(acct_balance("2141"), -10), acct_balance("2141"))
check("GL: deposits 2140 back to 0 after application", close(acct_balance("2140"), 0), acct_balance("2140"))

# --- Night audit: posts night 2 once, idempotent ---
s, na = api("post", "/api/hotels/night-audit/run", {"date": D1, "property_id": prop_id})
check("night audit run", s == 200 and na.get("success"), (s, na))
s, na2 = api("post", "/api/hotels/night-audit/run", {"date": D1, "property_id": prop_id})
check("night audit idempotent", na2.get("duplicate") is True, na2)
s, folio = api("get", f"/api/hotels/folios/{folio_id}")
check("balance after night audit = 380", close(folio.get("folio", {}).get("balance"), 380), folio.get("folio", {}).get("balance"))

# --- Service charge + payment via folio ---
s, item = api("post", f"/api/hotels/folios/{folio_id}/items", {"item_type": "service", "service_id": service_id, "quantity": 2, "entry_date": D1})
check("service charge 2x20+VAT", s == 200 and item.get("success"), (s, item))
check("balance after service = 380+46=426", close(item.get("balance"), 426), item)
s, pay = api("post", f"/api/hotels/folios/{folio_id}/payments", {"amount": 100, "payment_method": "cash", "payment_date": D1})
check("folio payment", s == 200 and pay.get("success") and close(pay.get("balance"), 326), (s, pay))

# --- Checkout early (Mar 12): posts night Mar 12, settles balance ---
s, co = api("post", f"/api/hotels/reservations/{rid}/check-out",
            {"actual_checkout": D2, "payments": [{"amount": 240, "payment_method": "cash"}]})
# balance pre-checkout: 326 + night3 240 = 566; after payment 326 -> must fail unless amount right; we sent 240 (wrong) -> expect 400
check("checkout with insufficient payment rejected atomically", s == 400 and co.get("success") is False, (s, co))
s, co = api("post", f"/api/hotels/reservations/{rid}/check-out",
            {"actual_checkout": D2, "payments": [{"amount": 566, "payment_method": "cash"}]})
check("checkout settles + closes", s == 200 and co.get("success") and close(co.get("final_balance"), 0), (s, co))
s, rooms_now = api("get", "/api/hotels/rooms")
r101 = next((x for x in rooms_now.get("rooms", []) if x.get("room_number") == "101"), {})
check("room dirty after checkout", r101.get("housekeeping_status") == "dirty", r101)

# --- Cancellation fee after free window ---
s, res2 = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "ملغي متأخر", "room_type_id": type_id,
    "checkin_date": DF1, "checkout_date": DF2, "adults": 1,
    "deposit_amount": 50, "deposit_paid_now": True, "payment_method": "cash"})
check("create late-cancel reservation", s == 200 and res2.get("success"), (s, res2))
s, cx = api("post", f"/api/hotels/reservations/{res2['id']}/cancel", {"entry_date": DF1, "payment_method": "cash"})
check("late cancel fee net=200 vat=30 refund=0", s == 200 and close(cx.get("cancellation_fee_net"), 200)
      and close(cx.get("cancellation_fee_vat"), 30) and close(cx.get("refund"), 0), (s, cx))
check("GL: other hotel revenue 4113 credit 200", close(acct_balance("4113"), -200), acct_balance("4113"))

# --- Daily KPIs ---
s, rep = api("get", f"/api/hotels/reports/daily?from={D0}&to={D2}")
check("daily report HTTP 200", s == 200 and rep.get("success"), (s, rep))
check("sold nights=3 (Mar 10,11,12)", rep.get("room_nights_sold") == 3, rep)
check("ADR=200", close(rep.get("adr"), 200), rep.get("adr"))
check("RevPAR=100 (3 sold / 6 available)", close(rep.get("revpar"), 100), rep.get("revpar"))

# --- Trial balance overall ---
tb = (c.get("/api/reports/trial-balance", headers=H).get_json() or {})
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

# --- Tenant isolation ---
r = c.post("/api/auth/register-public", json={"username": "hoteltenant", "password": "secret123",
             "full_name_ar": "مالك", "company_name": "فندق آخر", "email": "ht@test.com", "country_code": "SA"})
tcid = (r.get_json() or {}).get("company_id"); ttoken = (r.get_json() or {}).get("token")
TH = {"Authorization": "Bearer " + str(ttoken)}
s, props = api("get", "/api/hotels/properties", headers=TH)
check("tenant sees no properties of company 1", s == 200 and props.get("properties") == [], (s, props))
s, one_res = api("get", f"/api/hotels/reservations/{rid}", headers=TH)
check("tenant cannot read company1 reservation (404)", s == 404, (s, one_res))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL HOTELS PHASE1 TESTS PASSED")
