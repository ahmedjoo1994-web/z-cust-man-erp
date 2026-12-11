"""Hotels Phases 3+4 (isolated): outlet orders (restaurant/laundry) posted
to guest folio and straight to corporate AR 1160, consolidated company
invoice generation (no duplicate GL) + payment, double-post guards; direct
booking portal (public, tentative), online deposit recording with reference,
channel import with dedupe by external_ref and per-row errors."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_hotels_p34_"))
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

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def acct_net(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)  # debit-positive raw

# --- Setup ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق مراحل", "tourism_license": "LIC-34",
                "tax_number": "3000000003", "tourism_fee_percent": 5, "free_cancel_days": 1})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة", "capacity": 2,
             "standard_price": 200, "extra_person_price": 50})
type_id = rt["id"]
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": "301"})
room_id = rm["id"]
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, outlet = api("post", "/api/hotels/outlets", {"property_id": prop_id, "name_ar": "مطعم رئيسي",
                         "outlet_type": "restaurant", "revenue_account_code": "4112"})
check("create outlet", s == 200 and outlet.get("success"), (s, outlet))
outlet_id = outlet["id"]
s, bad_outlet = api("post", "/api/hotels/outlets", {"property_id": prop_id, "name_ar": "x", "outlet_type": "rocket"})
check("invalid outlet type rejected", s == 400 and bad_outlet.get("success") is False, (s, bad_outlet))

s, cust = api("post", "/api/customers", {"name_ar": "TEST شركة سياحة", "credit_limit": 100000})
cust_id = cust["id"]; check("company customer created", bool(cust_id), cust)

s, res = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "نزيل منافذ", "room_type_id": type_id,
    "checkin_date": "2026-03-10", "checkout_date": "2026-03-12", "adults": 2})
rid = res["id"]
s, ci = api("post", f"/api/hotels/reservations/{rid}/check-in", {"room_id": room_id, "actual_checkin": "2026-03-10"})
folio_id = ci["folio_id"]
check("check-in (first night 240)", s == 200 and close(ci.get("folio_balance"), 240), (s, ci))

# --- Phase 3: outlet order to folio (140 نت +21 ضريبة =161) ---
s, order = api("post", "/api/hotels/outlet-orders", {
    "outlet_id": outlet_id, "folio_id": folio_id, "entry_date": "2026-03-10",
    "items": [{"description": "TEST عشاء", "quantity": 1, "unit_price": 100},
              {"description": "TEST غسيل", "quantity": 2, "unit_price": 20}]})
check("outlet order draft totals 140/21/161", s == 200 and close(order.get("total_net"), 140)
      and close(order.get("vat_amount"), 21) and close(order.get("total_gross"), 161), (s, order))
oid = order["id"]
check("draft does not move GL yet", close(acct_net("4112"), 0), acct_net("4112"))
s, posted = api("post", f"/api/hotels/outlet-orders/{oid}/post", {})
check("outlet order posted -> folio 240+161=401", s == 200 and posted.get("status") == "posted"
      and close(posted.get("folio_balance"), 401), (s, posted))
check("GL 4112 credit 140", close(acct_net("4112"), -140), acct_net("4112"))
check("GL 2130 credit 30(first night)+21=51", close(acct_net("2130"), -51), acct_net("2130"))
s, again = api("post", f"/api/hotels/outlet-orders/{oid}/post", {})
check("double post rejected", s == 400 and again.get("success") is False, (s, again))
s, cxposted = api("post", f"/api/hotels/outlet-orders/{oid}/cancel", {})
check("cancel posted rejected", s == 400 and cxposted.get("success") is False, (s, cxposted))

# --- Phase 3: company-direct outlet order -> 1160, consolidated invoice, payment ---
s, corder = api("post", "/api/hotels/outlet-orders", {
    "outlet_id": outlet_id, "customer_id": cust_id, "entry_date": "2026-03-11",
    "items": [{"description": "TEST بوفيه شركة", "quantity": 1, "unit_price": 200}]})
coid = corder["id"]
s, cpost = api("post", f"/api/hotels/outlet-orders/{coid}/post", {})
check("company outlet posted gross 230", s == 200 and close(cpost.get("total_gross"), 230), (s, cpost))
check("GL 1160 debit 230 (company AR)", close(acct_net("1160"), 230), acct_net("1160"))
s, inv = api("post", "/api/hotels/company-invoices/generate",
             {"customer_id": cust_id, "from": "2026-03-01", "to": "2026-03-31"})
check("consolidated invoice generated (230, 1 line)", s == 200 and inv.get("success")
      and close(inv.get("total_gross"), 230) and inv.get("lines_count") == 1, (s, inv))
check("invoice generation posts NO duplicate GL (1160 still 230)", close(acct_net("1160"), 230), acct_net("1160"))
s, inv2 = api("post", "/api/hotels/company-invoices/generate",
              {"customer_id": cust_id, "from": "2026-03-01", "to": "2026-03-31"})
check("second generate finds nothing uninvoiced", s == 400 and inv2.get("success") is False, (s, inv2))
s, pay = api("post", f"/api/hotels/company-invoices/{inv['id']}/payments",
             {"amount": 230, "payment_method": "bank", "payment_date": today})
check("invoice paid in full", s == 200 and pay.get("status") == "paid" and close(pay.get("outstanding"), 0), (s, pay))
check("GL 1160 back to 0 after payment", close(acct_net("1160"), 0), acct_net("1160"))
s, pay2 = api("post", f"/api/hotels/company-invoices/{inv['id']}/payments",
              {"amount": 10, "payment_method": "cash", "payment_date": today})
check("overpay paid invoice rejected", s == 400 and pay2.get("success") is False, (s, pay2))
s, inv_detail = api("get", f"/api/hotels/company-invoices/{inv['id']}")
check("invoice detail lines+payments", inv_detail.get("invoice", {}).get("lines") and inv_detail.get("invoice", {}).get("payments"), inv_detail.get("invoice", {}).keys())

# --- Phase 4: public portal ---
r = c.get("/api/hotels/public/properties")
pubprops = (r.get_json() or {}).get("properties", [])
check("public properties listed (no auth)", r.status_code == 200 and any(x.get("id") == prop_id and "tax_number" not in x for x in pubprops), pubprops)
r = c.get(f"/api/hotels/public/room-types?property_id={prop_id}")
check("public room types", r.status_code == 200 and any(x.get("id") == type_id for x in (r.get_json() or {}).get("room_types", [])), r.status_code)
r = c.post("/api/hotels/public/bookings", json={"property_id": prop_id, "room_type_id": type_id,
             "guest_name": "TEST بوابة", "guest_phone": "0560000000", "guest_id_type": "جواز سفر",
             "guest_id_number": "TEST-PP-9", "checkin_date": "2026-04-01", "checkout_date": "2026-04-03", "adults": 2})
pd = r.get_json() or {}
check("portal booking creates tentative (net400 vat60 fee20)", r.status_code == 200 and pd.get("status") == "tentative"
      and close(pd.get("total_net"), 400) and close(pd.get("vat_amount"), 60) and close(pd.get("tourism_fee_amount"), 20), (r.status_code, pd))
r = c.post("/api/hotels/public/bookings", json={"property_id": prop_id, "room_type_id": type_id,
             "guest_name": "x", "checkin_date": "2026-04-03", "checkout_date": "2026-04-01"})
check("portal bad dates rejected", r.status_code == 400, (r.status_code, r.get_json()))
r = c.get("/hotels-portal")
check("portal page served", r.status_code == 200 and "حجز مباشر".encode("utf-8") in r.data, r.status_code)

# --- Phase 4: online deposit recording ---
s, chan_res = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "TEST قناة أولى", "room_type_id": type_id,
    "checkin_date": "2026-05-01", "checkout_date": "2026-05-02", "adults": 1, "status": "tentative"})
chan_rid = chan_res["id"]
s, opay = api("post", f"/api/hotels/reservations/{chan_rid}/online-pay",
              {"amount": 50, "payment_method": "online", "reference": "TEST-PAY-REF-1", "payment_date": today})
check("online pay recorded with reference", s == 200 and opay.get("success") and opay.get("reference") == "TEST-PAY-REF-1"
      and close(opay.get("deposit_paid"), 50), (s, opay))
s, opay2 = api("post", f"/api/hotels/reservations/{chan_rid}/online-pay", {"amount": 10, "payment_date": today})
check("online pay without reference rejected", s == 400 and opay2.get("success") is False, (s, opay2))
check("GL 2140 deposits credit includes 50", acct_net("2140") <= -50, acct_net("2140"))

# --- Phase 4: channel import (create 1, duplicate 1, errors 2) ---
s, imp = api("post", "/api/hotels/channel-import", {
    "source_name": "TEST Booking", "property_id": prop_id,
    "rows": [
        {"guest_name": "TEST ضيف قناة", "guest_phone": "0570000000", "room_type_id": type_id,
         "checkin_date": "2026-06-01", "checkout_date": "2026-06-03", "adults": 2, "external_ref": "BK-TEST-1"},
        {"guest_name": "TEST مكرر", "room_type_id": type_id,
         "checkin_date": "2026-06-01", "checkout_date": "2026-06-02", "external_ref": "BK-TEST-1"},
        {"guest_name": "TEST تاريخ خاطئ", "room_type_id": type_id,
         "checkin_date": "2026-06-03", "checkout_date": "2026-06-01"},
        {"guest_name": "TEST نوع مجهول", "room_type_name": "نوع غير موجود إطلاقًا",
         "checkin_date": "2026-06-01", "checkout_date": "2026-06-02"},
    ]})
check("channel import created=1 skipped=1 errors=2", s == 200 and imp.get("created_count") == 1
      and imp.get("skipped_count") == 1 and imp.get("error_count") == 2, (s, imp))
s, imp2 = api("post", "/api/hotels/channel-import", {
    "source_name": "TEST Booking", "property_id": prop_id,
    "rows": [{"guest_name": "TEST مكرر ثانٍ", "room_type_id": type_id,
              "checkin_date": "2026-07-01", "checkout_date": "2026-07-02", "external_ref": "BK-TEST-1"}]})
check("re-import same ref skipped (idempotent)", s == 200 and imp2.get("created_count") == 0 and imp2.get("skipped_count") == 1, (s, imp2))
s, reslist = api("get", "/api/hotels/reservations")
crow = next((x for x in reslist.get("reservations", []) if x.get("guest_name") == "TEST ضيف قناة"), {})
check("imported reservation persisted tentative/channel", crow.get("status") == "tentative" and crow.get("source") == "channel", crow)

# --- Trial balance + tenant isolation ---
tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))
r = c.post("/api/auth/register-public", json={"username": "hoteltenant34", "password": "secret123",
             "full_name_ar": "مالك", "company_name": "فندق آخر", "email": "ht34@test.com", "country_code": "SA"})
TH = {"Authorization": "Bearer " + str((r.get_json() or {}).get("token"))}
s, outs = api("get", "/api/hotels/outlets", headers=TH)
check("tenant sees no outlets", s == 200 and outs.get("outlets") == [], (s, outs))
s, ords = api("get", "/api/hotels/outlet-orders", headers=TH)
check("tenant sees no outlet orders", s == 200 and ords.get("orders") == [], (s, ords))
s, invs = api("get", "/api/hotels/company-invoices", headers=TH)
check("tenant sees no company invoices", s == 200 and invs.get("invoices") == [], (s, invs))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL HOTELS PHASE3+4 TESTS PASSED")
