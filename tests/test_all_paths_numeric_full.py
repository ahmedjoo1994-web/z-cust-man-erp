"""ALL-PATHS numeric mega-scenario (isolated): one continuous business
story across every section with hand-computed expectations tying to GL.

PM (prev month): opening 100000 (opening-balance endpoint) -> GRNs
1150/690/138 -> supplier pays 1150+400 -> asset 12000 -> depreciation 1000
-> close PM (backdated rejected).
CM (this month): retail sale 690 - return 230 -> credit sale 230 - settle
115 - return 115 -> recipe sale 368 + spoilage 10 + kitchen issue 30 ->
production consume/complete (WIP 100->0) + FG sale 115 -> hotel 2 nights
+ outlet 161 + checkout 641 + company outlet 230 -> invoice -> bank pay ->
tourism fee 20 -> housing CPOR 50 -> petty 25 -> manual JE 60 -> custody.
Final ties: cash1110=100064 bank1120=230, VAT-CM out249 in0, income-CM
rev1660 cogs270 opex1125 net265, SCE closing 99265, BS 112462 balanced,
inventory GL 1910, payables GL 12928, budget BAZAAR actual 1275,
variance theo8/actual3/sales8/spoil1/-50, then YEAR-CLOSE zeroes all
2026 income/expense into 3120 (net -735) and TB still balances."""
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
td = m._today_riyadh(); today = td.isoformat()
t1 = (td + m.datetime.timedelta(days=1)).isoformat(); t2 = (td + m.datetime.timedelta(days=2)).isoformat()
CM_START = td.replace(day=1)
CM_S = CM_START.isoformat(); CM_PERIOD = today[:7]
PM_START = (CM_START - m.datetime.timedelta(days=1)).replace(day=1)
PM_S = PM_START.isoformat(); PM_PERIOD = PM_S[:7]; PM_END = (CM_START - m.datetime.timedelta(days=1)).isoformat()
def pd(day):  # PM day n
    return (PM_START + m.datetime.timedelta(days=day - 1)).isoformat()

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
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]; REST = centers["RESTAURANT"]["id"]; HOUSING = centers["STAFF_HOUSING"]["id"]

def make_item(sku, name, typ, cost=0):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": name, "type": typ, "uom": "piece", "current_cost": cost})
    assert d.get("id"), (s, d)
    return d["id"]

def grn(supplier, item_id, qty, unit, day, pr_id=None):
    payload = {"supplier_name": supplier, "store_id": MAIN, "vat_treatment": "exclusive", "vat_rate": 15,
               "receipt_date": day,
               "items": [{"item_id": item_id, "quantity_purchase": qty, "unit_cost_purchase": unit,
                          "price_includes_vat": False, "vat_rate": 15}]}
    if pr_id:
        payload["pr_id"] = pr_id
    s, d = api("post", "/api/goods-receipts", payload)
    assert d.get("success"), (s, d)
    return d["id"]

def stock_in(iid, qty, cost, day):
    s, d = api("post", "/api/inventory/movements", {"item_id": iid, "movement_type": "in", "quantity": qty,
                "unit_cost": cost, "store_id": MAIN, "movement_date": day})
    assert d.get("success"), (s, d)

# ===== PM: opening + purchases + asset + depreciation, then close =====
s, ob = api("post", "/api/periods/opening-balance", {"period": PM_PERIOD, "reason": "TEST رصيد افتتاحي شامل",
             "lines": [{"account_code": "1110", "debit": 100000}, {"account_code": "3110", "credit": 100000}]})
check("PM opening 100000", s == 200 and ob.get("success") and close(gl("1110"), 100000), (s, ob, gl("1110")))

raw = make_item("ALL-RAW", "خامة شامل", "material", 50)
ret = make_item("ALL-RET", "صنف بيع شامل", "product", 30)
g_raw = grn("TEST-ALL-SUPA", raw, 20, 50, pd(3))          # 1000+150=1150
g_ret = grn("TEST-ALL-SUPB", ret, 20, 30, pd(3))          # 600+90=690
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": BAZAAR,
             "items": [{"item_id": ret, "quantity": 4}]})
check("PR created", s == 200 and pr.get("success"), (s, pr))
s, pra = api("post", f"/api/purchase-requisitions/{pr['id']}/approve", {"action": "approve"})
check("PR approved step1", s == 200 and pra.get("success"), (s, pra))
g_pr = grn("TEST-ALL-SUPB", ret, 4, 30, pd(4), pr_id=pr["id"])  # 120+18=138
s, p1 = api("post", "/api/supplier-payments", {"supplier_name": "TEST-ALL-SUPA", "grn_id": g_raw, "amount": 1150,
             "payment_date": pd(10), "payment_method": "cash"})
s, p2 = api("post", "/api/supplier-payments", {"supplier_name": "TEST-ALL-SUPB", "grn_id": g_ret, "amount": 400,
             "payment_date": pd(10), "payment_method": "cash"})
check("PM supplier pays 1150+400", p1.get("success") and p2.get("success") and close(gl("1110"), 98450), (p1, p2, gl("1110")))

s, asset = api("post", "/api/assets", {"asset_code": "ALL-A1", "name_ar": "أصل شامل", "category": "معدات",
             "purchase_cost": 12000, "purchase_date": pd(5), "useful_life_months": 12,
             "status": "available", "cost_center_id": BAZAAR})
asset_id = asset["id"]
s, dep1 = api("post", f"/api/assets/{asset_id}/depreciate", {"as_of": PM_END})
check("PM depreciation 1000", s == 200 and close(dep1.get("posted_delta"), 1000), (s, dep1))
s, inc_pm = api("get", f"/api/reports/income-statement?from={PM_S}&to={PM_END}")
check("PM income net -1000 (depreciation only)", close(inc_pm.get("net_profit"), -1000), inc_pm.get("net_profit"))
s, closed = api("post", "/api/periods/close", {"period": PM_PERIOD, "reason": "TEST إقفال الشهر السابق"})
check("PM closed", s == 200 and closed.get("success"), (s, closed))
s, late = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST رجعية", "amount": 5,
              "expense_date": pd(20), "payment_method": "cash"})
check("backdated PM petty rejected", s == 400 and late.get("success") is False, (s, late))

# ===== CM: retail sale + return =====
s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T09:00:00",
             "items": [{"line_type": "item", "item_id": ret, "quantity": 6, "unit_price": 100}]})
check("CM retail sale 690", s == 200 and close(sale.get("total_amount"), 690), (s, sale))
srow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == sale["id"])
s, ret_r = api("post", f"/api/pos-sales/{sale['id']}/returns",
               {"items": [{"sale_item_id": srow["items"][0]["id"], "quantity": 2}], "reason": "TEST مرتجع شامل"})
check("CM retail return 230", s == 200 and close(ret_r.get("total_amount"), 230), (s, ret_r))

# ===== CM: credit sale + settle + return =====
s, cust = api("post", "/api/customers", {"name_ar": "TEST-ALL-CUST", "credit_limit": 100000})
cust_id = cust["id"]
s, csale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "credit",
             "customer_id": cust_id, "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T09:30:00",
             "items": [{"line_type": "item", "item_id": ret, "quantity": 2, "unit_price": 100}]})
check("CM credit sale 230", s == 200 and close(csale.get("total_amount"), 230), (s, csale))
s, settle = api("post", "/api/customer-settlements", {"customer_id": cust_id, "amount": 115,
             "payment_method": "cash", "payment_date": today})
crow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == csale["id"])
s, cret = api("post", f"/api/pos-sales/{csale['id']}/returns",
              {"items": [{"sale_item_id": crow["items"][0]["id"], "quantity": 1}], "reason": "TEST مرتجع آجل"})
s, rec = api("get", "/api/reports/receivables")
rrow = next((x for x in (rec.get("receivables") or []) if x.get("customer_id") == cust_id), {})
check("credit AR settled to zero (230-115-115)", s == 200 and close(rrow.get("outstanding"), 0), rrow)

# ===== CM: kitchen recipe + spoilage + issue + variance =====
ing = make_item("ALL-ING", "مكون شامل", "material", 10); stock_in(ing, 30, 10, today)
s, recipe = api("post", "/api/recipes", {"name_ar": "TEST-ALL-RECIPE", "selling_price": 80, "vat_treatment": "exclusive",
             "ingredients": [{"component_type": "item", "item_id": ing, "quantity": 2}]})
s, rsale = api("post", "/api/pos-sales", {"cost_center_id": REST, "sale_type": "food", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T11:00:00",
             "items": [{"line_type": "recipe", "recipe_id": recipe["id"], "quantity": 4, "unit_price": 80}]})
check("recipe sale 368", s == 200 and close(rsale.get("total_amount"), 368), (s, rsale))
s, sp = api("post", "/api/spoilage", {"item_id": ing, "quantity": 1, "reason": "TEST هالك شامل",
             "cost_center_id": REST, "store_id": MAIN, "entry_date": today})
api("put", f"/api/spoilage/{sp['id']}/approve", {})
api("post", "/api/inventory/movements", {"item_id": ing, "movement_type": "out", "quantity": 3, "unit_cost": 10,
        "store_id": MAIN, "cost_center_id": REST, "movement_date": today, "notes": "TEST صرف مطبخ شامل"})
s, var = api("get", f"/api/reports/variance?from={today}&to={today}")
vrow = next((r for r in (var.get("variance") or []) if r.get("item_id") == ing), {})
check("variance theo8 actual3 sales8 spoil1 value-50", close(vrow.get("theoretical_qty"), 8)
      and close(vrow.get("actual_qty"), 3) and close(vrow.get("sales_deduction_qty"), 8)
      and close(vrow.get("spoilage_qty"), 1) and close(vrow.get("variance_value"), -50), vrow)

# ===== CM: production =====
comp = make_item("ALL-COMP", "خامة إنتاج شامل", "material", 10); stock_in(comp, 20, 10, today)
fg = make_item("ALL-FG", "منتج شامل", "product", 0)
s, bom = api("post", "/api/boms", {"code": "ALL-BOM", "name_ar": "قائمة شاملة", "product_item_id": fg,
              "quantity_produced": 1, "bom_items": [{"component_item_id": comp, "quantity_required": 2, "unit_cost": 10}]})
s, wo = api("post", "/api/work-orders", {"bom_id": bom["bom_id"], "quantity_planned": 5, "status": "planned"})
wo_id = wo["wo_id"]
s, cons = api("post", f"/api/work-orders/{wo_id}/consume", {"entry_date": today})
s, done = api("post", f"/api/work-orders/{wo_id}/complete", {"entry_date": today})
check("production consume100 complete5@20 WIP0", close(cons.get("consumed_cost"), 100) and close(done.get("total_cost"), 100)
      and close(gl("1330"), 0) and close(item_row(fg)["current_stock"], 5), (cons, done, gl("1330")))
s, fgsale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T12:00:00",
             "items": [{"line_type": "item", "item_id": fg, "quantity": 2, "unit_price": 50}]})
check("FG sale 115 stock3", s == 200 and close(fgsale.get("total_amount"), 115) and close(item_row(fg)["current_stock"], 3), (s, fgsale))

# ===== CM: hotels full flow =====
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق شامل", "tax_number": "3000000099", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة شامل", "capacity": 2, "standard_price": 200})
type_id = rt["id"]
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": "901"})
room_id = rm["id"]
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, outlet = api("post", "/api/hotels/outlets", {"property_id": prop_id, "name_ar": "مطعم شامل", "outlet_type": "restaurant", "revenue_account_code": "4112"})
s, hres = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST نزيل شامل",
             "guest_id_type": "هوية وطنية", "guest_id_number": "TEST-ALL-ID", "room_type_id": type_id,
             "checkin_date": today, "checkout_date": t2, "adults": 2})
hrid = hres["id"]
s, hci = api("post", f"/api/hotels/reservations/{hrid}/check-in", {"room_id": room_id, "actual_checkin": today})
hfolio = hci["folio_id"]
room_now = next((x for x in (api("get", "/api/hotels/rooms")[1].get("rooms") or []) if x.get("id") == room_id), {})
check("hotel check-in occupied + 240", s == 200 and close(hci.get("folio_balance"), 240) and room_now.get("operational_status") == "occupied", (s, hci, room_now))
s, oo = api("post", "/api/hotels/outlet-orders", {"outlet_id": outlet["id"], "folio_id": hfolio, "entry_date": today,
             "items": [{"description": "TEST عشاء شامل", "quantity": 1, "unit_price": 100},
                       {"description": "TEST غسيل شامل", "quantity": 2, "unit_price": 20}]})
api("post", f"/api/hotels/outlet-orders/{oo['id']}/post", {})
api("post", "/api/hotels/night-audit/run", {"date": t1, "property_id": prop_id})
s, fov = api("get", f"/api/hotels/folios/{hfolio}")
check("folio 641 before checkout", close(fov.get("folio", {}).get("balance"), 641), fov.get("folio", {}).get("balance"))
s, co = api("post", f"/api/hotels/reservations/{hrid}/check-out",
            {"actual_checkout": t2, "payments": [{"amount": 641, "payment_method": "cash"}]})
check("hotel checkout settled", s == 200 and close(co.get("final_balance"), 0), (s, co))
s, hk = api("get", f"/api/hotels/housekeeping?date={t2}")
hkt = next((t for t in hk.get("tasks", []) if str(t.get("room_number")) == "901"), None)
check("checkout auto hk task", hkt is not None and hkt.get("status") == "pending", hk)
api("post", "/api/hotels/outlet-orders", {"outlet_id": outlet["id"], "customer_id": cust_id, "entry_date": today,
    "items": [{"description": "TEST عشاء شركة شامل", "quantity": 1, "unit_price": 200}]})
s, olist = api("get", "/api/hotels/outlet-orders?status=draft")
co_order = next((o for o in olist.get("orders", []) if o.get("payer_type") == "company"), {})
api("post", f"/api/hotels/outlet-orders/{co_order.get('id')}/post", {})
s, inv = api("post", "/api/hotels/company-invoices/generate", {"customer_id": cust_id, "from": CM_S, "to": today})
s, ipay = api("post", f"/api/hotels/company-invoices/{inv['id']}/payments",
              {"amount": 230, "payment_method": "bank", "payment_date": today})
check("company invoice paid via bank", s == 200 and ipay.get("status") == "paid", (s, ipay))

# ===== CM: housing CPOR + petty + JE + custody + budget =====
s, unit = api("post", "/api/accommodation-units", {"code": "ALL-U1", "name_ar": "وحدة شامل", "unit_type": "suite",
             "cost_center_id": HOUSING, "capacity": 2})
api("post", "/api/occupancy", {"unit_id": unit["id"], "record_date": today, "occupied_nights": 2, "guests": 1})
s, accounts = api("get", "/api/cost-accounts")
api("post", "/api/cost-entries", {"cost_account_id": accounts["accounts"][0]["id"], "amount": 100,
        "description": "TEST سكن شامل", "cost_center_id": HOUSING, "entry_date": today})
s, cpor = api("get", f"/api/reports/cpor?from={CM_S}&to={today}")
crow = next((r for r in (cpor.get("cpor") or []) if r.get("center_id") == HOUSING), {})
check("CPOR 100/2=50", close(crow.get("total_cost"), 100) and close(crow.get("cpor"), 50), crow)
api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST نثرية شامل", "amount": 25,
        "expense_date": today, "payment_method": "cash", "cost_center_id": BAZAAR})
api("post", "/api/journal-entries", {"entry_date": today, "description": "TEST قيد شامل",
        "lines": [{"account_code": "5130", "debit": 60, "credit": 0, "cost_center_id": BAZAAR},
                  {"account_code": "1110", "debit": 0, "credit": 60, "cost_center_id": BAZAAR}]})
s, cu = api("post", "/api/custody", {"employee_name": "TEST موظف", "item_description": "TEST عهدة شامل"})
api("put", f"/api/custody/{cu['id']}/return", {"returned_date": today})
audit_rows = (c.get("/api/audit-log", headers=H).get_json() or {}).get("audit_log") or []
check("custody audit create+return rows", any(r.get("entity") == "custody" and r.get("action") == "create" for r in audit_rows)
      and any(r.get("entity") == "custody" and r.get("action") == "return" for r in audit_rows))
api("post", "/api/budgets", {"cost_center_id": BAZAAR, "period": CM_PERIOD, "budget_amount": 5000, "notes": "TEST"})
s, dep_dec = api("post", f"/api/assets/{asset_id}/depreciate", {"as_of": f"{CM_PERIOD}-31"})
check("depreciation CM delta 1000 (total 2000)", s == 200 and close(dep_dec.get("posted_total"), 2000), (s, dep_dec))
s, bva = api("get", f"/api/reports/budget-vs-actual?period={CM_PERIOD}")
brow = next((x for x in (bva.get("budget_vs_actual") or []) if x.get("center_id") == BAZAAR), {})
check("budget BAZAAR actual 1275 (petty25+JE60+depr1000+COGS190)", close(brow.get("actual"), 1275), brow)

# ===== Final coherence (before year-close) =====
check("FINAL cash1110 = 100064", close(gl("1110"), 100064), gl("1110"))
check("FINAL bank1120 = 230", close(gl("1120"), 230), gl("1120"))
s, vat = api("get", f"/api/reports/vat?period={CM_PERIOD}")
check("VAT CM output 249 payable 249 (input CM 0)", close((vat.get("output") or {}).get("vat"), 249)
      and close((vat.get("input") or {}).get("vat"), 0) and close(vat.get("net_vat_payable"), 249),
      ((vat.get("output") or {}), (vat.get("input") or {}), vat.get("net_vat_payable")))
s, inc = api("get", f"/api/reports/income-statement?from={CM_S}&to={CM_PERIOD}-31")
check("Income CM rev1660 cogs270 opex1125 net265", close(inc.get("revenue_total"), 1660)
      and close(inc.get("cost_of_goods_sold_total"), 270) and close(inc.get("operating_expenses_total"), 1125)
      and close(inc.get("net_profit"), 265),
      (inc.get("revenue_total"), inc.get("cost_of_goods_sold_total"), inc.get("operating_expenses_total"), inc.get("net_profit")))
s, sce = api("get", f"/api/reports/changes-in-equity?from={CM_S}&to={CM_PERIOD}-31")
check("SCE CM opening 99000 net 265 closing 99265 reconciled",
      close(sce.get("opening_total"), 99000) and close(sce.get("net_income"), 265) and close(sce.get("closing_total"), 99265)
      and (sce.get("reconciliation") or {}).get("balanced") is True,
      (sce.get("opening_total"), sce.get("net_income"), sce.get("closing_total")))
s, bs = api("get", f"/api/reports/balance-sheet?as_of={CM_PERIOD}-31")
check("BS assets 112462 = L+E+P (incl tourism 2141=20)", close(bs.get("assets_total"), 112462)
      and close(bs.get("liabilities_equity_profit_total"), 112462) and close(gl("2141"), -20),
      (bs.get("assets_total"), bs.get("liabilities_equity_profit_total"), gl("2141")))
s, invval = api("get", "/api/reports/inventory-value")
check("Inventory GL1310 ties report 1910", close(gl("1310"), invval.get("total_value")) and close(invval.get("total_value"), 1910),
      (gl("1310"), invval.get("total_value")))
s, pay = api("get", "/api/reports/payables")
check("Payables GL2110 credit 12928 = report total", close(pay.get("total_outstanding"), 12928) and close(-gl("2110"), 12928),
      (pay.get("total_outstanding"), gl("2110")))
s, cf = api("get", f"/api/reports/cash-flow?from={CM_S}&to={CM_PERIOD}-31")
check("CF CM opening 98450 (PM closing) closing 100294 (1110+1120)", close(cf.get("opening_cash"), 98450) and close(cf.get("closing_cash"), 100294), cf)
s, tf = api("get", f"/api/hotels/reports/tourism-fee?from={CM_S}&to={CM_PERIOD}-31")
check("tourism fee CM 20 = GL2141", close((tf.get("totals") or {}).get("tourism_fee"), 20) and close(tf.get("gl_2141_payable"), 20), tf)
tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("TB balanced before year-close", tb.get("balanced") is True, tb.get("balanced"))

# ===== Year-close =====
year = int(CM_PERIOD[:4])
s, yc = api("post", "/api/periods/year-close", {"year": year, "reason": "TEST إقفال سنوي شامل"})
check("year-close posted (net -735 all-year)", s == 200 and yc.get("success") and close(yc.get("net_profit"), -735), (s, yc))
check("income/expense zero after year-close, 3120 debit 735", close(gl("4110"), 0) and close(gl("5110"), 0)
      and close(gl("5120"), 0) and close(gl("5130"), 0) and close(gl("3120"), 735),
      (gl("4110"), gl("5110"), gl("5120"), gl("5130"), gl("3120")))
s, yc2 = api("post", "/api/periods/year-close", {"year": year, "reason": "TEST تكرار سنوي"})
check("duplicate year-close rejected", s == 400 and yc2.get("success") is False, (s, yc2))
tb2 = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("TB balanced after year-close", tb2.get("balanced") is True and close(tb2.get("total_debit"), tb2.get("total_credit")), tb2.get("balanced"))
s, bs2 = api("get", f"/api/reports/balance-sheet?as_of={CM_PERIOD}-31")
check("BS balances after year-close (equity carries result)", close(bs2.get("assets_total"), bs2.get("liabilities_equity_profit_total")),
      (bs2.get("assets_total"), bs2.get("liabilities_equity_profit_total")))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL PATHS NUMERIC TESTS PASSED")
