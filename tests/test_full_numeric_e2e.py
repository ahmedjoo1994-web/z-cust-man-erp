"""Full numeric end-to-end business day across ALL sections, then accounting
coherence reconciliation: every report figure must tie to the GL and to
hand-computed expectations. Scenario (all amounts SAR, VAT 15% exclusive):
 opening capital cash 20000 | GRNs RAW 1150 / RETAIL 345 | supplier pays
 1150 + 200 partial | retail sale 460 - return 115 | recipe sale 276 |
 spoilage 10 + kitchen issue 20 | production 5 units (WIP 100) | FG sale 115
 hotel 2 nights + outlet 161 + company outlet 230 -> invoice -> bank pay |
 housing CPOR (100/2 nights) | petty 25 | custody audit | period close.
Expected finals: cash1110=20002, bank1120=230, VAT out=207 in=195 net=12,
revenue=1380, COGS=190, opex=55, net profit=1135, inventory GL=1480,
payables GL=545, guest/corporate AR=0, tourism payable=20. (Night-2 hotel
journal is dated its night = today+1, so period queries run to checkout day.)"""
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:600]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.01): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_e2e_numeric_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}
today_d = m._today_riyadh()
today = today_d.isoformat()
d2 = (today_d + m.datetime.timedelta(days=1)).isoformat()
d3 = (today_d + m.datetime.timedelta(days=2)).isoformat()
month_start = today_d.replace(day=1).isoformat()
period = today[:7]

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)  # debit-positive

def item_row(iid):
    items = (c.get("/api/items", headers=H).get_json() or {}).get("items", [])
    return next((x for x in items if x.get("id") == iid), {})

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]
BAZAAR = centers["BAZAAR"]["id"]; REST = centers["RESTAURANT"]["id"]; HOUSING = centers["STAFF_HOUSING"]["id"]

# --- Opening capital (internal seed journal, as in cash-guard suite) ---
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST رأس مال افتتاحي", "TEST", None,
                   [{"account_code": "1110", "debit": 20000, "credit": 0},
                    {"account_code": "3110", "debit": 0, "credit": 20000}])
    conn.commit(); cur.close()
check("opening cash 20000", close(gl("1110"), 20000), gl("1110"))

def make_item(sku, name, typ, cost=0):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": name, "type": typ, "uom": "piece", "current_cost": cost})
    assert d.get("id"), (s, d)
    return d["id"]

def grn(supplier, item_id, qty, unit):
    s, d = api("post", "/api/goods-receipts", {"supplier_name": supplier, "store_id": MAIN,
                "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": today,
                "items": [{"item_id": item_id, "quantity_purchase": qty, "unit_cost_purchase": unit,
                           "price_includes_vat": False, "vat_rate": 15}]})
    assert d.get("success"), (s, d)
    return d["id"]

# --- A. Purchases ---
raw_id = make_item("E2E-RAW", "خامة E2E", "material", 50)
ret_id = make_item("E2E-RETAIL", "صنف بيع E2E", "product", 30)
g_raw = grn("TEST-E2E-SUPRAW", raw_id, 20, 50)     # 1000 + 150 = 1150
g_ret = grn("TEST-E2E-SUPRET", ret_id, 10, 30)     # 300 + 45 = 345
check("stock after GRNs", close(item_row(raw_id)["current_stock"], 20) and close(item_row(ret_id)["current_stock"], 10),
      (item_row(raw_id), item_row(ret_id)))

# --- B. Supplier payments ---
s, p1 = api("post", "/api/supplier-payments", {"supplier_name": "TEST-E2E-SUPRAW", "grn_id": g_raw, "amount": 1150,
             "payment_date": today, "payment_method": "cash"})
check("pay RAW supplier in full", s == 200 and p1.get("success"), (s, p1))
s, pover = api("post", "/api/supplier-payments", {"supplier_name": "TEST-E2E-SUPRAW", "grn_id": g_raw, "amount": 100,
              "payment_date": today, "payment_method": "cash"})
check("overpay settled supplier rejected", s == 400 and pover.get("success") is False, (s, pover))
s, p2 = api("post", "/api/supplier-payments", {"supplier_name": "TEST-E2E-SUPRET", "grn_id": g_ret, "amount": 200,
             "payment_date": today, "payment_method": "cash"})
check("pay RETAIL partial 200", s == 200 and p2.get("success"), (s, p2))
check("cash after supplier pays = 18650", close(gl("1110"), 18650), gl("1110"))

# --- C. Retail POS sale + partial return ---
s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "items": [{"line_type": "item", "item_id": ret_id, "quantity": 4, "unit_price": 100}]})
check("retail sale gross 460 (400+60)", s == 200 and close(sale.get("total_amount"), 460), (s, sale))
sale_id = sale["id"]
sales_now = (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", [])
srow = next(x for x in sales_now if x["id"] == sale_id)
line_id = srow["items"][0]["id"]
cash_before_return = gl("1110")
s, ret = api("post", f"/api/pos-sales/{sale_id}/returns",
             {"items": [{"sale_item_id": line_id, "quantity": 1}], "reason": "TEST مرتجع جزئي"})
check("partial return gross 115", s == 200 and ret.get("success") and close(ret.get("total_amount"), 115), (s, ret))
check("cash refunded on return (460 sale -115 return)", close(gl("1110"), cash_before_return - 115),
      (cash_before_return, gl("1110")))
check("retail stock 10-4+1=7", close(item_row(ret_id)["current_stock"], 7), item_row(ret_id))

# --- D. Recipe, spoilage, kitchen issue, variance ---
ing_id = make_item("E2E-ING", "مكون مطبخ E2E", "material", 10)
api("post", "/api/inventory/movements", {"item_id": ing_id, "movement_type": "in", "quantity": 20, "unit_cost": 10,
        "store_id": MAIN, "movement_date": today})
s, rec = api("post", "/api/recipes", {"name_ar": "TEST-E2E-RECIPE", "selling_price": 80, "vat_treatment": "exclusive",
             "ingredients": [{"component_type": "item", "item_id": ing_id, "quantity": 2}]})
rid_recipe = rec["id"]
s, rsale = api("post", "/api/pos-sales", {"cost_center_id": REST, "sale_type": "food", "payment_method": "cash",
              "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
              "items": [{"line_type": "recipe", "recipe_id": rid_recipe, "quantity": 3, "unit_price": 80}]})
check("recipe sale gross 276 (240+36)", s == 200 and close(rsale.get("total_amount"), 276), (s, rsale))
s, sp = api("post", "/api/spoilage", {"item_id": ing_id, "quantity": 1, "reason": "TEST هالك",
             "cost_center_id": REST, "store_id": MAIN, "entry_date": today})
api("put", f"/api/spoilage/{sp['id']}/approve", {})
api("post", "/api/inventory/movements", {"item_id": ing_id, "movement_type": "out", "quantity": 2, "unit_cost": 10,
        "store_id": MAIN, "cost_center_id": REST, "movement_date": today, "notes": "TEST صرف مطبخ"})
check("ingredient stock 20-6-1-2=11... wait recipe3x2=6 => 11", close(item_row(ing_id)["current_stock"], 11), item_row(ing_id))
s, var = api("get", f"/api/reports/variance?from={today}&to={today}")
vrow = next((r for r in (var.get("variance") or []) if r.get("item_id") == ing_id), {})
check("variance: theo6 actual2 sales6 spoil1 value-40", close(vrow.get("theoretical_qty"), 6)
      and close(vrow.get("actual_qty"), 2) and close(vrow.get("sales_deduction_qty"), 6)
      and close(vrow.get("spoilage_qty"), 1) and close(vrow.get("variance_value"), -40), vrow)

# NOTE stock expectation above: 20 -6(recipe) -1(spoilage) -2(manual) = 11

# --- E. Production: BOM consume 5 units, complete, sell 2 ---
comp_id = make_item("E2E-COMP", "خامة إنتاج E2E", "material", 10)
api("post", "/api/inventory/movements", {"item_id": comp_id, "movement_type": "in", "quantity": 20, "unit_cost": 10,
        "store_id": MAIN, "movement_date": today})
fg_id = make_item("E2E-FG", "منتج تام E2E", "product", 0)
s, bom = api("post", "/api/boms", {"code": "E2E-BOM", "name_ar": "قائمة E2E", "product_item_id": fg_id,
              "quantity_produced": 1, "bom_items": [{"component_item_id": comp_id, "quantity_required": 2, "unit_cost": 10}]})
s, wo = api("post", "/api/work-orders", {"bom_id": bom["bom_id"], "quantity_planned": 5, "status": "planned"})
wo_id = wo["wo_id"]
s, cons = api("post", f"/api/work-orders/{wo_id}/consume", {"entry_date": today})
check("WO consume 5 (comp -10, WIP 100)", s == 200 and close(cons.get("consumed_cost"), 100)
      and close(item_row(comp_id)["current_stock"], 10), (s, cons, item_row(comp_id)))
s, done = api("post", f"/api/work-orders/{wo_id}/complete", {"entry_date": today})
check("WO complete 5 @20", s == 200 and close(done.get("quantity_completed"), 5) and close(done.get("unit_cost"), 20)
      and close(item_row(fg_id)["current_stock"], 5), (s, done, item_row(fg_id)))
check("WIP 1330 zero after completion", close(gl("1330"), 0), gl("1330"))
s, fgsale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
              "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
              "items": [{"line_type": "item", "item_id": fg_id, "quantity": 2, "unit_price": 50}]})
check("FG sale gross 115 (100+15), stock 3", s == 200 and close(fgsale.get("total_amount"), 115)
      and close(item_row(fg_id)["current_stock"], 3), (s, fgsale, item_row(fg_id)))

# --- F. Hotels full flow ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق E2E", "tourism_license": "TEST-LIC-E2E",
                "tax_number": "TEST-TAX-E2E", "tourism_fee_percent": 5, "free_cancel_days": 1})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة E2E", "capacity": 2,
             "standard_price": 200, "extra_person_price": 50})
type_id = rt["id"]
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": type_id, "room_number": "401"})
room_id = rm["id"]
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, outlet = api("post", "/api/hotels/outlets", {"property_id": prop_id, "name_ar": "مطعم E2E",
                         "outlet_type": "restaurant", "revenue_account_code": "4112"})
s, cust = api("post", "/api/customers", {"name_ar": "TEST-E2E-COMPANY", "credit_limit": 100000})
cust_id = cust["id"]
s, res = api("post", "/api/hotels/reservations", {
    "property_id": prop_id, "guest_name": "TEST نزيل E2E", "guest_id_type": "هوية وطنية",
    "guest_id_number": "TEST-E2E-ID", "room_type_id": type_id,
    "checkin_date": today, "checkout_date": d3, "adults": 2})
hrid = res["id"]
s, ci = api("post", f"/api/hotels/reservations/{hrid}/check-in", {"room_id": room_id, "actual_checkin": today})
hfolio = ci["folio_id"]
check("hotel check-in night1 240", s == 200 and close(ci.get("folio_balance"), 240), (s, ci))
s, oo = api("post", "/api/hotels/outlet-orders", {"outlet_id": outlet["id"], "folio_id": hfolio, "entry_date": today,
             "items": [{"description": "TEST عشاء E2E", "quantity": 1, "unit_price": 100},
                       {"description": "TEST غسيل E2E", "quantity": 2, "unit_price": 20}]})
api("post", f"/api/hotels/outlet-orders/{oo['id']}/post", {})
s, na = api("post", "/api/hotels/night-audit/run", {"date": d2, "property_id": prop_id})
check("night audit night2 posted", s == 200 and (na.get("summary") or {}).get("nights_charged", 0) >= 1, (s, na))
s, fov = api("get", f"/api/hotels/folios/{hfolio}")
check("folio before checkout = 240+161+240=641", close(fov.get("folio", {}).get("balance"), 641), fov.get("folio", {}).get("balance"))
s, co = api("post", f"/api/hotels/reservations/{hrid}/check-out",
            {"actual_checkout": d3, "payments": [{"amount": 641, "payment_method": "cash"}]})
check("hotel checkout settled 641", s == 200 and close(co.get("final_balance"), 0), (s, co))
s, hk = api("get", f"/api/hotels/housekeeping?date={d3}")
hktask = next((t for t in hk.get("tasks", []) if str(t.get("room_number")) == "401"), None)
check("checkout created cleaning task", hktask is not None, hk)
if hktask:
    api("post", f"/api/hotels/housekeeping/{hktask['id']}/start", {})
    api("post", f"/api/hotels/housekeeping/{hktask['id']}/complete", {})
    api("post", f"/api/hotels/housekeeping/{hktask['id']}/inspect", {})
    s, rooms_now = api("get", "/api/hotels/rooms")
    r401 = next((x for x in rooms_now.get("rooms", []) if str(x.get("room_number")) == "401"), {})
    check("room inspected after hk cycle", r401.get("housekeeping_status") == "inspected", r401)
s, co_order = api("post", "/api/hotels/outlet-orders", {"outlet_id": outlet["id"], "customer_id": cust_id,
             "entry_date": today, "items": [{"description": "TEST عشاء شركة", "quantity": 1, "unit_price": 200}]})
api("post", f"/api/hotels/outlet-orders/{co_order['id']}/post", {})
check("company AR 1160 = 230 before invoice", close(gl("1160"), 230), gl("1160"))
s, inv = api("post", "/api/hotels/company-invoices/generate", {"customer_id": cust_id, "from": month_start, "to": today})
check("company invoice 230 generated", s == 200 and close(inv.get("total_gross"), 230), (s, inv))
s, ipay = api("post", f"/api/hotels/company-invoices/{inv['id']}/payments",
              {"amount": 230, "payment_method": "bank", "payment_date": today})
check("company invoice paid via bank", s == 200 and ipay.get("status") == "paid", (s, ipay))
check("1160 zero after payment", close(gl("1160"), 0), gl("1160"))
s, tf = api("get", f"/api/hotels/reports/tourism-fee?from={month_start}&to={d3}")
check("tourism fee period = 20 (2 nights; night2 dated by its night)", close((tf.get("totals") or {}).get("tourism_fee"), 20)
      and close(tf.get("gl_2141_payable"), 20), tf)

# --- G. Housing/CPOR + petty + custody ---
s, unit = api("post", "/api/accommodation-units", {"code": "E2E-U1", "name_ar": "وحدة E2E", "unit_type": "suite",
             "cost_center_id": HOUSING, "capacity": 2})
api("post", "/api/occupancy", {"unit_id": unit["id"], "record_date": today, "occupied_nights": 2, "guests": 1})
s, accounts = api("get", "/api/cost-accounts")
api("post", "/api/cost-entries", {"cost_account_id": accounts["accounts"][0]["id"], "amount": 100,
        "description": "TEST تكلفة سكن", "cost_center_id": HOUSING, "entry_date": today})
s, cpor = api("get", f"/api/reports/cpor?from={month_start}&to={today}")
crow = next((r for r in (cpor.get("cpor") or []) if r.get("center_id") == HOUSING), {})
check("CPOR = 100/2 = 50", close(crow.get("total_cost"), 100) and close(crow.get("cpor"), 50), crow)
s, petty = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST نثرية E2E", "amount": 25,
              "expense_date": today, "payment_method": "cash"})
check("petty 25 posted", s == 200 and petty.get("success"), (s, petty))
s, cu = api("post", "/api/custody", {"employee_name": "TEST موظف", "item_description": "TEST عهدة E2E"})
api("put", f"/api/custody/{cu['id']}/return", {"returned_date": today})
audit_rows = (c.get("/api/audit-log", headers=H).get_json() or {}).get("audit_log") or []
check("custody audit rows exist (create+return)", any(r.get("entity") == "custody" and r.get("action") == "create" for r in audit_rows)
      and any(r.get("entity") == "custody" and r.get("action") == "return" for r in audit_rows))

# --- Final coherence: cash/bank, VAT, inventory, payables, AR ---
check("FINAL cash 1110 = 20002", close(gl("1110"), 20002), gl("1110"))
check("FINAL bank 1120 = 230 (company invoice)", close(gl("1120"), 230), gl("1120"))
s, vat = api("get", f"/api/reports/vat?period={period}")
vout = float((vat.get("output") or {}).get("vat") or 0); vin = float((vat.get("input") or {}).get("vat") or 0)
check("VAT output 207 = GL2130", close(vout, 207) and close(-gl("2130"), vout), (vout, gl("2130")))
check("VAT input 195 = GL1130", close(vin, 195) and close(gl("1130"), vin), (vin, gl("1130")))
check("VAT net payable 12", close(vat.get("net_vat_payable"), 12), vat.get("net_vat_payable"))
s, invval = api("get", "/api/reports/inventory-value")
check("Inventory GL1310 = report total", close(gl("1310"), invval.get("total_value")), (gl("1310"), invval.get("total_value")))
check("Inventory value = 1480 (RAW1000+RET7*30+ING11*10+COMP10*10+FG3*20)",
      close(invval.get("total_value"), 1000 + 210 + 110 + 100 + 60), invval.get("total_value"))
s, pay = api("get", "/api/reports/payables")
check("Payables report total = GL2110 credit 545", close(pay.get("total_outstanding"), 545) and close(-gl("2110"), 545),
      (pay.get("total_outstanding"), gl("2110"), pay.get("gl_2110_balance")))
check("Guest AR 1150 = 0, Corporate 1160 = 0", close(gl("1150"), 0) and close(gl("1160"), 0), (gl("1150"), gl("1160")))
check("Tourism payable 2141 credit 20", close(gl("2141"), -20), gl("2141"))

# --- Income statement + balance sheet coherence ---
s, inc = api("get", f"/api/reports/income-statement?from={month_start}&to={d3}")
check("Income revenue_total = 1380", close(inc.get("revenue_total"), 1380), inc.get("revenue_total"))
check("Income COGS total = 190", close(inc.get("cost_of_goods_sold_total"), 190), inc.get("cost_of_goods_sold_total"))
check("Income opex total = 55 (spoilage10+issue20+petty25)", close(inc.get("operating_expenses_total"), 55), inc.get("operating_expenses_total"))
check("Income net profit = 1135", close(inc.get("net_profit"), 1135), inc.get("net_profit"))
s, bs = api("get", f"/api/reports/balance-sheet?as_of={today}")
check("Balance sheet balances (assets = liab+equity+profit)",
      close(bs.get("assets_total"), bs.get("liabilities_equity_profit_total")),
      (bs.get("assets_total"), bs.get("liabilities_equity_profit_total")))
tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("Trial balance balanced overall", tb.get("balanced") is True and close(tb.get("total_debit"), tb.get("total_credit")), (tb.get("balanced"), tb.get("total_debit"), tb.get("total_credit")))

# --- Period close (last): backdated posting rejected ---
s, closed = api("post", "/api/periods/close", {"period": period, "reason": "TEST إقفال شامل"})
check("period close ok", s == 200 and closed.get("success"), (s, closed))
s, late = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST متأخرة", "amount": 5,
              "expense_date": today, "payment_method": "cash"})
check("posting into closed period rejected", s == 400 and late.get("success") is False, (s, late))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL FULL NUMERIC E2E TESTS PASSED")
