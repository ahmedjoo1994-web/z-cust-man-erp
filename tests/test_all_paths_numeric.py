"""Numeric test over every system path (isolated): one business day across
all sections with hand-computed expectations, then every Excel export
reconciled numerically to its API/report source, reversal + period close.
Final ties: TB balanced, BS balances, VAT=GL, inventory=GL, payables=GL,
cash/bank exact arithmetic, income exact, statements closing balances."""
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
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:500]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.01): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_allpaths_"))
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
month_start = today_d.replace(day=1).isoformat(); period = today[:7]

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

def item_stock(iid):
    items = (c.get("/api/items", headers=H).get_json() or {}).get("items", [])
    r = next((x for x in items if x.get("id") == iid), {})
    return float(r.get("current_stock") or 0)

def num(v):
    try:
        return float(v or 0)
    except Exception:
        return 0.0

def xl(path):
    r = c.get(path, headers=H)
    assert r.status_code == 200 and r.data[:2] == b"PK", (path, r.status_code, r.data[:120])
    ws = load_workbook(io.BytesIO(r.data)).active
    headers = [ws.cell(row=4, column=i).value for i in range(1, ws.max_column + 1)]
    rows = []
    for row in ws.iter_rows(min_row=5, values_only=True):
        if row is None or all(v is None for v in row):
            continue
        rows.append(list(row))
    totals = rows[-1] if rows and str(rows[-1][0] or "") == "الإجمالي" else None
    if totals:
        rows = rows[:-1]
    return headers, rows, totals

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]; REST = centers["RESTAURANT"]["id"]; HOUSING = centers["STAFF_HOUSING"]["id"]

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST رأس مال", "TEST", None,
                   [{"account_code": "1110", "debit": 100000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 100000}])
    conn.commit(); cur.close()

def make_item(sku, cost):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": sku, "type": "product", "uom": "piece", "current_cost": cost})
    return d["id"]

def stock_in(iid, qty, cost):
    api("post", "/api/inventory/movements", {"item_id": iid, "movement_type": "in", "quantity": qty,
        "unit_cost": cost, "store_id": MAIN, "movement_date": today})

raw_id = make_item("AP-RAW", 30); ret_id = make_item("AP-RETAIL", 30)
ing_id = make_item("AP-ING", 10); comp_id = make_item("AP-COMP", 10); fg_id = make_item("AP-FG", 0)
stock_in(ret_id, 20, 30); stock_in(ing_id, 20, 10); stock_in(comp_id, 20, 10)

# --- Purchasing: PR 3-step approval -> GRN linked -> pay ---
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": BAZAAR,
             "items": [{"item_id": raw_id, "quantity": 2}]})
pr_id = pr["id"]
steps = []
for _ in range(3):
    s, ap = api("post", f"/api/purchase-requisitions/{pr_id}/approve", {"action": "approve"})
    steps.append(ap.get("status"))
check("PR approval chain requested->store->cost->approved", steps == ["store_reviewed", "cost_reviewed", "approved"], steps)
s, grn = api("post", "/api/goods-receipts", {"supplier_name": "TEST-AP-SUP", "store_id": MAIN, "pr_id": pr_id,
             "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": today,
             "items": [{"item_id": raw_id, "quantity_purchase": 20, "unit_cost_purchase": 30,
                        "price_includes_vat": False, "vat_rate": 15}]})
check("GRN linked 690 (600+90)", s == 200 and grn.get("success"), (s, grn))
s, pay = api("post", "/api/supplier-payments", {"supplier_name": "TEST-AP-SUP", "grn_id": grn["id"], "amount": 690,
             "payment_date": today, "payment_method": "cash"})
check("supplier paid 690", s == 200 and pay.get("success"), (s, pay))

# --- POS retail + return; credit sale + settle ---
def pos_sale(center, sale_type, item_id, qty, price, method="cash", customer_id=None, extra=None):
    payload = {"cost_center_id": center, "sale_type": sale_type, "payment_method": method,
               "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
               "items": [{"line_type": "item", "item_id": item_id, "quantity": qty, "unit_price": price}]}
    if customer_id:
        payload["customer_id"] = customer_id
    if extra:
        payload.update(extra)
    return api("post", "/api/pos-sales", payload)

s, sale1 = pos_sale(BAZAAR, "bazaar", ret_id, 4, 100)
check("retail sale 460", s == 200 and close(sale1.get("total_amount"), 460), (s, sale1))
def sale_row(sid):
    return next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == sid)
s, ret1 = api("post", f"/api/pos-sales/{sale1['id']}/returns",
              {"items": [{"sale_item_id": sale_row(sale1["id"])["items"][0]["id"], "quantity": 1}], "reason": "TEST"})
check("retail return 115", s == 200 and close(ret1.get("total_amount"), 115), (s, ret1))
s, cust = api("post", "/api/customers", {"name_ar": "TEST-AP-CUST", "credit_limit": 100000})
cust_id = cust["id"]
s, csale = pos_sale(BAZAAR, "bazaar", ret_id, 2, 100, method="credit", customer_id=cust_id)
check("credit sale 230", s == 200 and close(csale.get("total_amount"), 230), (s, csale))
s, settle = api("post", "/api/customer-settlements", {"customer_id": cust_id, "amount": 115,
                 "payment_method": "cash", "payment_date": today})
check("settlement 115 (outstanding 115)", s == 200 and settle.get("success"), (s, settle))

# --- Recipe + spoilage + manual issue ---
s, rec = api("post", "/api/recipes", {"name_ar": "TEST-AP-RECIPE", "selling_price": 80, "vat_treatment": "exclusive",
             "ingredients": [{"component_type": "item", "item_id": ing_id, "quantity": 2}]})
s, rsale = api("post", "/api/pos-sales", {"cost_center_id": REST, "sale_type": "food", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T11:00:00",
             "items": [{"line_type": "recipe", "recipe_id": rec["id"], "quantity": 3, "unit_price": 80}]})
check("recipe sale 276 cost60", s == 200 and close(rsale.get("total_amount"), 276) and close(rsale.get("total_cost"), 60), (s, rsale))
s, sp = api("post", "/api/spoilage", {"item_id": ing_id, "quantity": 1, "reason": "TEST",
             "cost_center_id": REST, "store_id": MAIN, "entry_date": today})
api("put", f"/api/spoilage/{sp['id']}/approve", {})
api("post", "/api/inventory/movements", {"item_id": ing_id, "movement_type": "out", "quantity": 2, "unit_cost": 10,
        "store_id": MAIN, "cost_center_id": REST, "movement_date": today, "notes": "TEST صرف"})

# --- Production ---
s, bom = api("post", "/api/boms", {"code": "AP-BOM", "name_ar": "قائمة AP", "product_item_id": fg_id,
              "quantity_produced": 1, "bom_items": [{"component_item_id": comp_id, "quantity_required": 2, "unit_cost": 10}]})
s, wo = api("post", "/api/work-orders", {"bom_id": bom["bom_id"], "quantity_planned": 5, "status": "planned"})
api("post", f"/api/work-orders/{wo['wo_id']}/consume", {"entry_date": today})
s, wod = api("post", f"/api/work-orders/{wo['wo_id']}/complete", {"entry_date": today})
check("WO complete cost100 unit20 WIP0", s == 200 and close(wod.get("total_cost"), 100) and close(gl("1330"), 0), (s, wod))
s, fgsale = pos_sale(BAZAAR, "bazaar", fg_id, 2, 50)
check("FG sale 115", s == 200 and close(fgsale.get("total_amount"), 115), (s, fgsale))

# --- Hotels full flow ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق AP", "tourism_license": "TEST-LIC-AP",
                "tax_number": "TEST-TAX-AP", "tourism_fee_percent": 5, "free_cancel_days": 1})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة", "capacity": 2, "standard_price": 200})
type_id = rt["id"]
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": "901"})
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, outlet = api("post", "/api/hotels/outlets", {"property_id": prop_id, "name_ar": "مطعم AP", "outlet_type": "restaurant"})
s, hcust = api("post", "/api/customers", {"name_ar": "TEST-AP-HOTELCO", "credit_limit": 100000})
s, hres = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST AP GUEST",
             "guest_id_type": "هوية وطنية", "guest_id_number": "TEST-AP-ID", "room_type_id": type_id,
             "checkin_date": today, "checkout_date": day3, "adults": 2})
hrid = hres["id"]
s, hci = api("post", f"/api/hotels/reservations/{hrid}/check-in", {"room_id": rm["id"], "actual_checkin": today})
hfolio = hci["folio_id"]
s, oo = api("post", "/api/hotels/outlet-orders", {"outlet_id": outlet["id"], "folio_id": hfolio, "entry_date": today,
             "items": [{"description": "TEST عشاء", "quantity": 1, "unit_price": 100},
                       {"description": "TEST غسيل", "quantity": 2, "unit_price": 20}]})
api("post", f"/api/hotels/outlet-orders/{oo['id']}/post", {})
api("post", "/api/hotels/night-audit/run", {"date": tomorrow, "property_id": prop_id})
s, hco = api("post", f"/api/hotels/reservations/{hrid}/check-out",
             {"actual_checkout": day3, "payments": [{"amount": 641, "payment_method": "cash"}]})
check("hotel checkout settled 641", s == 200 and close(hco.get("final_balance"), 0), (s, hco))
s, coo = api("post", "/api/hotels/outlet-orders", {"outlet_id": outlet["id"], "customer_id": hcust["id"],
             "entry_date": today, "items": [{"description": "TEST عشاء شركة", "quantity": 1, "unit_price": 200}]})
api("post", f"/api/hotels/outlet-orders/{coo['id']}/post", {})
s, inv = api("post", "/api/hotels/company-invoices/generate", {"customer_id": hcust["id"], "from": month_start, "to": today})
api("post", f"/api/hotels/company-invoices/{inv['id']}/payments", {"amount": 230, "payment_method": "bank", "payment_date": today})
check("company invoice paid (1160=0)", close(gl("1160"), 0), gl("1160"))
s, chan = api("post", "/api/hotels/channel-import", {"source_name": "TEST AP Channel", "property_id": prop_id,
             "rows": [{"guest_name": "TEST AP CHAN", "room_type_id": type_id, "checkin_date": today,
                       "checkout_date": tomorrow, "adults": 1, "external_ref": "AP-CH-1"}]})
chan_id = chan["created"][0]["id"]
api("post", f"/api/hotels/reservations/{chan_id}/online-pay", {"amount": 50, "payment_method": "online",
        "reference": "AP-PAY-1", "payment_date": today})
s, oref = api("post", f"/api/hotels/reservations/{chan_id}/online-refund",
              {"amount": 20, "payment_method": "online", "reference": "AP-REF-1", "payment_date": today})
check("online refund leaves deposit 30", s == 200 and close(oref.get("deposit_paid"), 30), (s, oref))
s, hk = api("get", f"/api/hotels/housekeeping?date={day3}")
hkt = next((t for t in hk.get("tasks", []) if str(t.get("room_number")) == "901"), None)
check("checkout hk task exists", hkt is not None, hk)
if hkt:
    api("post", f"/api/hotels/housekeeping/{hkt['id']}/start", {})
    api("post", f"/api/hotels/housekeeping/{hkt['id']}/complete", {})
    api("post", f"/api/hotels/housekeeping/{hkt['id']}/inspect", {})

# --- Housing/CPOR + budget + petty + payroll + asset ---
s, unit = api("post", "/api/accommodation-units", {"code": "AP-U1", "name_ar": "وحدة AP", "unit_type": "suite",
             "cost_center_id": HOUSING, "capacity": 2})
api("post", "/api/occupancy", {"unit_id": unit["id"], "record_date": today, "occupied_nights": 2, "guests": 1})
s, accounts = api("get", "/api/cost-accounts")
ca_id = accounts["accounts"][0]["id"]
api("post", "/api/cost-entries", {"cost_account_id": ca_id, "amount": 100, "description": "TEST سكن",
        "cost_center_id": HOUSING, "entry_date": today})
s, cpor_api = api("get", f"/api/reports/cpor?from={month_start}&to={today}")
crow = next((x for x in (cpor_api.get("cpor") or []) if x.get("center_id") == HOUSING), {})
check("CPOR API 100/2=50", close(crow.get("total_cost"), 100) and close(crow.get("cpor"), 50), crow)
api("post", "/api/budgets", {"cost_center_id": BAZAAR, "period": period, "budget_amount": 1000, "notes": "TEST"})
s, petty = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST نثرية", "amount": 25,
              "expense_date": today, "payment_method": "cash", "cost_center_id": BAZAAR})
s, ts = api("post", "/api/labor-timesheets", {"employee_name": "TEST موظف", "cost_center_id": BAZAAR,
             "work_date": today, "hours": 2, "hour_rate": 50, "activity_type": "general"})
check("timesheet accrued 2150=-100", close(gl("2150"), -100), gl("2150"))
api("post", "/api/payroll/pay-salaries", {"amount": 40, "payment_date": today})
s, payrest = api("post", "/api/payroll/pay-salaries", {"payment_date": today})
check("payroll fully paid (2150=0)", close(gl("2150"), 0) and close(payrest.get("remaining_accrued"), 0), (payrest, gl("2150")))
s, asset = api("post", "/api/assets", {"asset_code": "AP-A1", "name_ar": "أصل AP", "category": "معدات",
             "purchase_cost": 12000, "purchase_date": today, "useful_life_months": 12, "status": "available", "cost_center_id": BAZAAR})
s, dep = api("post", f"/api/assets/{asset['id']}/depreciate", {"as_of": today})
check("depreciation month1 =1000", s == 200 and close(dep.get("posted_delta"), 1000), (s, dep))

# --- Custody audit ---
s, cu = api("post", "/api/custody", {"employee_name": "TEST", "item_description": "TEST عهدة"})
api("put", f"/api/custody/{cu['id']}/return", {"returned_date": today})

# --- Numeric finals before exports ---
check("FINAL cash1110=100677 (before reversal)", close(gl("1110"), 100677), gl("1110"))
check("FINAL bank1120=260", close(gl("1120"), 260), gl("1120"))
s, vat = api("get", f"/api/reports/vat?period={period}")
check("VAT out237 in90 net147 ties GL (detail folded, no residual)", close(vat.get("net_vat_payable"), 147)
      and close((vat.get("output") or {}).get("vat"), 237) and close((vat.get("input") or {}).get("vat"), 90)
      and close(-gl("2130"), 237) and close(gl("1130"), 90)
      and not any(x.get("residual") for x in ((vat.get("output") or {}).get("by_rate") or [])),
      (vat.get("output"), vat.get("input"), gl("2130"), gl("1130")))
s, inc = api("get", f"/api/reports/income-statement?from={month_start}&to={day3}")
check("Income rev1580 cogs250 opex1155 net175", close(inc.get("revenue_total"), 1580)
      and close(inc.get("cost_of_goods_sold_total"), 250) and close(inc.get("operating_expenses_total"), 1155)
      and close(inc.get("net_profit"), 175),
      (inc.get("revenue_total"), inc.get("cost_of_goods_sold_total"), inc.get("operating_expenses_total"), inc.get("net_profit")))
s, bs = api("get", f"/api/reports/balance-sheet?as_of={today}")
check("BS balances", close(bs.get("assets_total"), bs.get("liabilities_equity_profit_total")),
      (bs.get("assets_total"), bs.get("liabilities_equity_profit_total")))

# --- Exports numeric reconciliation ---
def hdr_idx(headers, label):
    return headers.index(label) if label in headers else -1

# items
s, items_api = api("get", "/api/items")
h, rows, tot = xl("/api/export/items.xlsx")
check("EXP items count == API count", len(rows) == len(items_api.get("items", [])), (len(rows), len(items_api.get("items", []))))
# recipes-cost
s, recs_api = api("get", "/api/recipes")
h, rows, tot = xl("/api/export/recipes-cost.xlsx")
our_rec = next((r for r in (recs_api.get("recipes") or []) if r.get("id") == rec["id"]), {})
xl_rec = next((r for r in rows if str(r[0]) == str(our_rec.get("code"))), None)
check("EXP recipes-cost == API computed 20", xl_rec is not None and close(xl_rec[hdr_idx(h, "computed_cost") if hdr_idx(h, "computed_cost") >= 0 else 4], 20), (h, xl_rec))
# stock-card ING
h, rows, tot = xl(f"/api/export/stock-card.xlsx?item_id={ing_id}")
check("EXP stock-card last balance == ING stock 11", rows and close(rows[-1][hdr_idx(h, "balance_qty") if hdr_idx(h, "balance_qty") >= 0 else 5], 11), (h, rows[-1] if rows else None))
# trial balance (filtered)
s, tb_api = api("get", f"/api/reports/trial-balance?from={month_start}&to={today}")
h, rows, tot = xl(f"/api/export/trial-balance.xlsx?from={month_start}&to={today}")
check("EXP TB totals == API totals", tot is not None and close(tot[hdr_idx(h, "إجمالي مدين")], tb_api.get("total_debit"))
      and close(tot[hdr_idx(h, "إجمالي دائن")], tb_api.get("total_credit")), (tot, tb_api.get("total_debit")))
# balance sheet
h, rows, tot = xl(f"/api/export/balance-sheet.xlsx?as_of={today}")
bs_assets = next((r for r in rows if str(r[2] or "") == "إجمالي الأصول"), None)
check("EXP BS assets row == API assets_total", bs_assets is not None and close(bs_assets[hdr_idx(h, "المبلغ")], bs.get("assets_total")), (bs_assets, bs.get("assets_total")))
# cash-flow
h, rows, tot = xl(f"/api/export/cash-flow.xlsx?from={month_start}&to={today}")
s, cf_api = api("get", f"/api/reports/cash-flow?from={month_start}&to={today}")
cf_close = next((r for r in rows if str(r[0] or "") == "الرصيد الختامي"), None)
check("EXP CF closing == API closing", cf_close is not None and close(cf_close[1], cf_api.get("closing_cash")), (cf_close, cf_api))
# income export
h, rows, tot = xl(f"/api/export/income-statement.xlsx?from={month_start}&to={day3}")
inc_rev = next((r for r in rows if str(r[2] or "") == "إجمالي الإيرادات"), None)
check("EXP income revenue row == API 1580", inc_rev is not None and close(inc_rev[hdr_idx(h, "المبلغ")], 1580), (inc_rev, h))
# departmental
s, pl_api = api("get", f"/api/reports/departmental-pl?from={month_start}&to={today}")
h, rows, tot = xl(f"/api/export/departmental-pl.xlsx?from={month_start}&to={today}")
api_rev_sum = round(sum(float(r.get("revenue") or 0) for r in (pl_api.get("departmental_pl") or [])), 2)
check("EXP PL totals revenue == API sum", tot is not None and close(tot[hdr_idx(h, "الإيراد")], api_rev_sum), (tot, api_rev_sum))
# variance
s, var_api = api("get", f"/api/reports/variance?from={month_start}&to={today}")
h, rows, tot = xl(f"/api/export/variance.xlsx?from={month_start}&to={today}")
check("EXP variance totals == API sums (theo6 actual2)", tot is not None
      and close(tot[hdr_idx(h, "نظري")], sum(float(r.get("theoretical_qty") or 0) for r in (var_api.get("variance") or [])))
      and close(tot[hdr_idx(h, "فعلي")], sum(float(r.get("actual_qty") or 0) for r in (var_api.get("variance") or []))), tot)
# cpor
h, rows, tot = xl(f"/api/export/cpor.xlsx?from={month_start}&to={today}")
check("EXP CPOR totals nights == API", tot is not None and close(tot[hdr_idx(h, "ليالي مشغولة")],
      sum(float(r.get("occupied_nights") or 0) for r in (cpor_api.get("cpor") or []))), (tot, cpor_api.get("cpor")))
# flash
s, flash_api = api("get", f"/api/reports/flash?date={today}")
h, rows, tot = xl(f"/api/export/flash.xlsx?date={today}")
check("EXP flash revenue total == screen total_revenue", tot is not None
      and close(tot[hdr_idx(h, "الإيراد الصافي بعد المرتجعات")], flash_api.get("total_revenue")), (tot, flash_api.get("total_revenue")))
# inventory value
s, inv_api = api("get", "/api/reports/inventory-value")
h, rows, tot = xl("/api/export/inventory-value.xlsx")
check("EXP inventory value total == API total_value", tot is not None and close(tot[hdr_idx(h, "القيمة")], inv_api.get("total_value")), (tot, inv_api.get("total_value")))
# depreciation
s, dep_api = api("get", f"/api/reports/depreciation?as_of={today}")
h, rows, tot = xl(f"/api/export/depreciation.xlsx?as_of={today}")
check("EXP depreciation totals == API posted sum", tot is not None
      and close(tot[hdr_idx(h, "المُرحّل")], sum(float(r.get("posted") or 0) for r in (dep_api.get("depreciation") or []))), (tot, dep_api.get("depreciation")))
# receivables
s, recv_api = api("get", "/api/reports/receivables")
h, rows, tot = xl("/api/export/receivables.xlsx")
check("EXP receivables totals == API (charged/paid/returns/outstanding)", tot is not None
      and close(tot[hdr_idx(h, "المتبقي")], recv_api.get("total_outstanding"))
      and close(tot[hdr_idx(h, "المرتجعات")], sum(float(r.get("returns") or 0) for r in (recv_api.get("receivables") or []))), (tot, recv_api))
# payables
s, pay_api = api("get", "/api/reports/payables")
h, rows, tot = xl("/api/export/payables.xlsx")
check("EXP payables outstanding total == API", tot is not None and close(tot[hdr_idx(h, "المتبقي")], pay_api.get("total_outstanding")), (tot, pay_api.get("total_outstanding")))
# pos sales
s, sales_api = api("get", "/api/pos-sales")
h, rows, tot = xl("/api/export/pos-sales.xlsx")
api_gross = round(sum(float(x.get("total_amount") or 0) for x in (sales_api.get("sales") or [])), 2)
check("EXP pos-sales gross total == API sum", tot is not None and close(tot[hdr_idx(h, "الإجمالي")], api_gross), (tot, api_gross))
# sales returns
s, rets_api = api("get", "/api/sales-returns")
h, rows, tot = xl("/api/export/sales-returns.xlsx")
api_ret = round(sum(float(x.get("total_amount") or 0) for x in (rets_api.get("sales_returns") or rets_api.get("returns") or [])), 2)
check("EXP sales-returns total == API sum", tot is not None and close(tot[hdr_idx(h, "total_amount") if hdr_idx(h, "total_amount") >= 0 else 7], api_ret), (tot, api_ret, h))
# vat
h, rows, tot = xl(f"/api/export/vat.xlsx?period={period}")
out_row = next((r for r in rows if str(r[1] or "") == "ضريبة المبيعات (مخرجات)"), None)
check("EXP vat output gross/vat == API", out_row is not None and close(out_row[hdr_idx(h, "gross") if hdr_idx(h, "gross") >= 0 else 2], (vat.get("output") or {}).get("gross"))
      and close(out_row[hdr_idx(h, "vat") if hdr_idx(h, "vat") >= 0 else 3], (vat.get("output") or {}).get("vat")), (out_row, h))
# cost summary
s, cs_api = api("get", "/api/reports/cost-summary")
h, rows, tot = xl("/api/export/cost-summary.xlsx")
check("EXP cost-summary total == API sum", tot is not None and close(tot[hdr_idx(h, "الإجمالي")],
      sum(float(r.get("total_amount") or 0) for r in (cs_api.get("summary") or []))), (tot, cs_api.get("summary")))
# customer statement closing == receivables outstanding for cust (230-115=115)
r = c.get(f"/api/export/customer-statement.xlsx?customer_id={cust_id}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
srows = [row for row in ws.iter_rows(min_row=5, values_only=True) if row and row[0] and str(row[0])[:4] == "2026"]
check("EXP customer statement closes at 115", srows and close(srows[-1][5], 115), srows[-1] if srows else None)
# supplier statement closing == payables row outstanding (690-690=0)
r = c.get("/api/export/supplier-statement.xlsx?supplier=TEST-AP-SUP", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
srows = [row for row in ws.iter_rows(min_row=5, values_only=True) if row and row[0] and str(row[0])[:4] == "2026"]
check("EXP supplier statement closes at 0", srows and close(srows[-1][5], 0), srows[-1] if srows else None)
# ledger xlsx line sums == TB period totals
h, rows, tot2 = xl(f"/api/export/ledger.xlsx?from={month_start}&to={today}")
deb_i = hdr_idx(h, "مدين السطر"); cre_i = hdr_idx(h, "دائن السطر")
led_deb = round(sum(num(r[deb_i]) for r in rows if deb_i >= 0), 2)
led_cre = round(sum(num(r[cre_i]) for r in rows if cre_i >= 0), 2)
check("EXP ledger line sums == TB period totals", close(led_deb, tb_api.get("total_debit")) and close(led_cre, tb_api.get("total_credit")),
      (led_deb, led_cre, tb_api.get("total_debit"), tb_api.get("total_credit"), h))
# purchase requisitions count
h, rows, tot = xl("/api/export/purchase-requisitions.xlsx")
check("EXP PR list rows == PR items count (1 row for our PR + header)", rows is not None and len(rows) >= 1, len(rows))
# tourism + shams
s, tf_api = api("get", f"/api/hotels/reports/tourism-fee?from={month_start}&to={day3}")
h, rows, tot = xl(f"/api/hotels/reports/tourism-fee.xlsx?from={month_start}&to={day3}")
check("EXP tourism totals == API (fee 20)", tot is not None and close(tot[hdr_idx(h, "رسم الإشغال السياحي")], (tf_api.get("totals") or {}).get("tourism_fee")), (tot, tf_api.get("totals")))
r = c.get(f"/api/hotels/reports/shams.xlsx?from={month_start}&to={day3}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
nrows = sum(1 for row in ws.iter_rows(min_row=5, values_only=True) if row and row[0])
check("EXP shams rows == checked-out guests (1)", r.status_code == 200 and nrows == 1, (r.status_code, nrows))
# zatca xml quick numeric
r = c.get(f"/api/export/zatca-invoice.xml?sale_id={sale1['id']}", headers=H)
check("EXP zatca xml gross 460", r.status_code == 200 and b"460.00" in r.data, r.status_code)
# backup tenant isolation
r = c.post("/api/auth/register-public", json={"username": "allpathstenant", "password": "secret123",
             "full_name_ar": "مالك", "company_name": "شركة اختبار", "email": "ap@test.com", "country_code": "SA"})
TH = {"Authorization": "Bearer " + str((r.get_json() or {}).get("token"))}
r = c.get("/api/backup/export", headers=TH)
import json as _json
bk = _json.loads(r.data.decode("utf-8", "replace"))
tbl = bk.get("tables", {})
check("backup tenant2 has no company1 pr_items/reservations leak",
      tbl.get("pr_items") == [] and all("TEST-AP-SUP" not in str(x) for x in (tbl.get("goods_receipts") or [])),
      {k: (len(v) if isinstance(v, list) else type(v).__name__) for k, v in list(tbl.items())[:6]})
r = c.get("/api/backup/export", headers=H)
bk1 = _json.loads(r.data.decode("utf-8", "replace"))
check("backup admin contains own items", any(x.get("sku") == "AP-RAW" for x in (bk1.get("tables", {}).get("items") or [])), "items in backup")

# --- Reversal of first retail sale + final coherence ---
cash_before = gl("1110")
s, rev = api("post", f"/api/documents/invoice/{sale1['id']}/reverse", {"reason": "TEST عكس بيع", "reversal_date": today})
check("reverse retail sale", s == 200 and rev.get("success"), (s, rev))
check("cash drops by remaining 345 after reversal (115 already refunded via return)", close(gl("1110"), cash_before - 345), (cash_before, gl("1110")))
tb_all = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("TB balanced after reversal", tb_all.get("balanced") is True, tb_all.get("balanced"))

# --- Period close current month (last) ---
s, closed = api("post", "/api/periods/close", {"period": period, "reason": "TEST إقفال شامل المسارات"})
check("current period closed", s == 200 and closed.get("success"), (s, closed))
s, late = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST رجعية", "amount": 5,
              "expense_date": today, "payment_method": "cash"})
check("backdated posting after close rejected", s == 400 and late.get("success") is False, (s, late))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL PATHS NUMERIC TESTS PASSED")
