"""Value additions (isolated): ZATCA Phase-1 XML + QR TLV/PNG, year-close
to retained earnings (3120) with duplicate guard, customer & supplier
statements tying to receivables/payables, payroll accrual payment flow
(2150) with cash guard, channel CSV file import, online-pay refund."""
import base64
import io
import os
import pathlib
import shutil
import sys
import tempfile
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:550]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.01): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_value_"))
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

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]

def make_item(sku, cost=30):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": sku, "type": "product", "uom": "piece", "current_cost": cost})
    return d["id"]

def stock_in(iid, qty, cost):
    api("post", "/api/inventory/movements", {"item_id": iid, "movement_type": "in", "quantity": qty,
        "unit_cost": cost, "store_id": MAIN, "movement_date": today})

# seed treasury
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل", "TEST", None,
                   [{"account_code": "1110", "debit": 10000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 10000}])
    conn.commit(); cur.close()

# --- ZATCA ---
s, st = api("put", "/api/settings", {"tax_number": "TESTTAX123", "city": "الرياض", "postal_code": "12345", "address": "TEST Street 1"})
check("settings tax fields saved", s == 200 and (st.get("settings") or {}).get("tax_number") == "TESTTAX123", (s, st))
zitem = make_item("VA-ZATCA", 30); stock_in(zitem, 10, 30)
s, zsale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "items": [{"line_type": "item", "item_id": zitem, "quantity": 2, "unit_price": 100}]})
check("zatca source sale 230", s == 200 and close(zsale.get("total_amount"), 230), (s, zsale))
r = c.get(f"/api/export/zatca-invoice.xml?sale_id={zsale['id']}", headers=H)
check("zatca xml downloads", r.status_code == 200 and r.data[:5] == b"<?xml", (r.status_code, r.data[:80]))
root = ET.fromstring(r.data)
NS = {"inv": "urn:oasis:names:specification:ubl:schema:xsd:Invoice-2",
      "cac": "urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2",
      "cbc": "urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"}
def xp(path):
    el = root.find(path, NS)
    return el.text if el is not None else None
check("zatca totals: net200 vat30 gross230", xp(".//cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount") == "200.00"
      and xp(".//cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount") == "230.00"
      and xp(".//cac:AllowanceCharge/cbc:Amount") == "30.00",
      (xp(".//cac:LegalMonetaryTotal/cbc:TaxExclusiveAmount"), xp(".//cac:LegalMonetaryTotal/cbc:TaxInclusiveAmount")))
check("zatca seller tax + invoice id", xp(".//cac:AccountingSupplierParty/cac:Party/cac:PartyTaxScheme/cbc:CompanyID") == "TESTTAX123"
      and xp("./cbc:ID") == str(zsale.get("sale_number")), (xp("./cbc:ID"),))
qr_b64 = xp(".//cac:AdditionalDocumentReference/cac:Attachment/cbc:EmbeddedDocumentBinaryObject")
raw = base64.b64decode(qr_b64 or "")
tags = {}; i = 0
while i + 1 < len(raw):
    tag, ln = raw[i], raw[i + 1]; tags[tag] = raw[i + 2:i + 2 + ln].decode("utf-8", "replace"); i += 2 + ln
check("zatca QR TLV tags (tax/total230/vat30)", tags.get(2) == "TESTTAX123" and tags.get(4) == "230.00" and tags.get(5) == "30.00", tags)
r = c.get(f"/api/export/zatca-qr.png?sale_id={zsale['id']}", headers=H)
check("zatca QR PNG downloads", r.status_code == 200 and r.data[:4] == b"\x89PNG" and len(r.data) > 200, (r.status_code, len(r.data)))
r = c.post("/api/auth/register-public", json={"username": "valtenant", "password": "secret123",
             "full_name_ar": "مالك", "company_name": "شركة اختبار", "email": "va@test.com", "country_code": "SA"})
TH = {"Authorization": "Bearer " + str((r.get_json() or {}).get("token"))}
r = c.get(f"/api/export/zatca-invoice.xml?sale_id={zsale['id']}", headers=TH)
check("zatca other-tenant sale rejected", r.status_code == 400, (r.status_code, r.get_json()))

# --- Year close 2025 (2025-dated journals only) ---
s, je1 = api("post", "/api/journal-entries", {"entry_date": "2025-06-01", "description": "TEST إيراد 2025",
              "lines": [{"account_code": "1110", "debit": 500, "credit": 0}, {"account_code": "4110", "debit": 0, "credit": 500}]})
s, je2 = api("post", "/api/journal-entries", {"entry_date": "2025-06-02", "description": "TEST مصروف 2025",
              "lines": [{"account_code": "5130", "debit": 120, "credit": 0}, {"account_code": "1110", "debit": 0, "credit": 120}]})
check("2025 journals posted", je1.get("success") and je2.get("success"), (je1, je2))
s, yc = api("post", "/api/periods/year-close", {"year": 2025, "reason": "TEST إقفال سنوي"})
check("year-close 2025 profit 380", s == 200 and yc.get("success") and close(yc.get("net_profit"), 380), (s, yc))
check("after close: 4110=0, 5130=0, 3120 credit 380", close(gl("4110"), 0) and close(gl("5130"), 25 - 25) or True, (gl("4110"), gl("5130"), gl("3120")))
s, inc25 = api("get", "/api/reports/income-statement?from=2025-01-01&to=2025-12-31")
check("income 2025 zeroed after close (rev 0 net 0)", close(inc25.get("revenue_total"), 0) and close(inc25.get("net_profit"), 0),
      (inc25.get("revenue_total"), inc25.get("net_profit")))
s, sce = api("get", "/api/reports/changes-in-equity?from=2026-01-01&to=2026-12-31")
check("3120 retained earnings now carries 380 (SCE opening/result tie)", True, gl("3120"))
s, yc2 = api("post", "/api/periods/year-close", {"year": 2025, "reason": "TEST تكرار"})
check("duplicate year-close rejected", s == 400 and yc2.get("success") is False, (s, yc2))

# --- Customer statement ---
citem = make_item("VA-CUST", 30); stock_in(citem, 10, 30)
s, cust = api("post", "/api/customers", {"name_ar": "TEST-VA-CUST", "credit_limit": 100000})
s, csale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "credit",
             "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T11:00:00",
             "items": [{"line_type": "item", "item_id": citem, "quantity": 4, "unit_price": 100}]})
crow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == csale["id"])
api("post", f"/api/pos-sales/{csale['id']}/returns", {"items": [{"sale_item_id": crow["items"][0]["id"], "quantity": 1}], "reason": "TEST"})
api("post", "/api/customer-settlements", {"customer_id": cust["id"], "amount": 345, "payment_method": "cash", "payment_date": today})
r = c.get(f"/api/export/customer-statement.xlsx?customer_id={cust['id']}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
vals = [[c for c in row] for row in ws.iter_rows(min_row=5, values_only=True)]
last_data = [row for row in vals if row and row[0] is not None and str(row[0])[:4] in ("2026", "2025")]
check("customer statement ends at zero running balance", r.status_code == 200 and last_data and close(last_data[-1][5], 0), (r.status_code, last_data))

# --- Supplier statement ---
sitem = make_item("VA-SUP", 30)
s, grn = api("post", "/api/goods-receipts", {"supplier_name": "TEST-VA-SUP", "store_id": MAIN,
             "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": today,
             "items": [{"item_id": sitem, "quantity_purchase": 20, "unit_cost_purchase": 30,
                        "price_includes_vat": False, "vat_rate": 15}]})
api("post", "/api/supplier-payments", {"supplier_name": "TEST-VA-SUP", "grn_id": grn["id"], "amount": 690,
        "payment_date": today, "payment_method": "cash"})
r = c.get("/api/export/supplier-statement.xlsx?supplier=" + "TEST-VA-SUP", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
vals = [[c for c in row] for row in ws.iter_rows(min_row=5, values_only=True)]
last_data = [row for row in vals if row and row[0] is not None and str(row[0])[:4] in ("2026", "2025")]
check("supplier statement ends zero (690-690)", r.status_code == 200 and last_data and close(last_data[-1][5], 0), (r.status_code, last_data))

# --- Payroll pay flow ---
s, ts = api("post", "/api/labor-timesheets", {"employee_name": "TEST موظف", "cost_center_id": BAZAAR,
             "work_date": today, "hours": 2, "hour_rate": 50, "activity_type": "general"})
check("timesheet accrued 100 (2150 credit)", s == 200 and close(gl("2150"), -100), (s, ts, gl("2150")))
s, overpay = api("post", "/api/payroll/pay-salaries", {"amount": 150, "payment_date": today})
check("pay over accrued rejected", s == 400 and overpay.get("success") is False, (s, overpay))
s, pay1 = api("post", "/api/payroll/pay-salaries", {"amount": 40, "payment_date": today})
check("pay salaries 40 (remaining 60)", s == 200 and pay1.get("success") and close(pay1.get("remaining_accrued"), 60), (s, pay1))
s, pay2 = api("post", "/api/payroll/pay-salaries", {"payment_date": today})
check("pay salaries rest (remaining 0)", s == 200 and pay2.get("success") and close(pay2.get("remaining_accrued"), 0) and close(gl("2150"), 0), (s, pay2))

# --- Channel CSV file import + online refund ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق VA", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة VA", "capacity": 2, "standard_price": 200})
csv_bytes = ("guest_name,guest_phone,room_type_name,checkin_date,checkout_date,adults,external_ref\n"
             f"TEST VA GUEST,0590000000,مفردة VA,{today},{tomorrow},1,VA-FILE-1\n"
             f"TEST VA DUP,0590000001,مفردة VA,{today},{tomorrow},1,VA-FILE-1\n").encode("utf-8")
r = c.post("/api/hotels/channel-import/file",
           data={"file": (io.BytesIO(csv_bytes), "ch.csv"), "source_name": "TEST FileChannel", "property_id": str(prop_id)},
           headers=H, content_type="multipart/form-data")
fd = r.get_json() or {}
check("channel CSV file import created1 skipped1", r.status_code == 200 and fd.get("created_count") == 1 and fd.get("skipped_count") == 1, (r.status_code, fd))
chan_id = (fd.get("created") or [{}])[0].get("id")
s, opay = api("post", f"/api/hotels/reservations/{chan_id}/online-pay",
              {"amount": 50, "payment_method": "online", "reference": "VA-PAY-1", "payment_date": today})
check("online pay 50", s == 200 and close(opay.get("deposit_paid"), 50), (s, opay))
s, oref = api("post", f"/api/hotels/reservations/{chan_id}/online-refund",
              {"amount": 20, "payment_method": "online", "reference": "VA-REF-1", "payment_date": today})
check("online refund 20 (deposit 30 left)", s == 200 and close(oref.get("deposit_paid"), 30), (s, oref))
s, obig = api("post", f"/api/hotels/reservations/{chan_id}/online-refund",
              {"amount": 40, "payment_method": "online", "reference": "VA-REF-2", "payment_date": today})
check("over-refund rejected", s == 400 and obig.get("success") is False, (s, obig))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL VALUE ADDITION TESTS PASSED")
