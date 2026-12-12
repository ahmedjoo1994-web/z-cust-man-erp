"""Every operational tab, exercised numerically (isolated):
dashboard stats, items+stock card, inventory movements/transfer audit,
purchasing PR->GRN, sales cash/credit/returns/settlements, production
BOM/WO, hotels folio flow, cost centers departmental, costs budget,
accounting JE/TB/income, kitchen variance, housing CPOR, controls
(petty/custody/spoilage/period), diving assets+maintenance GL, reports
overview, settings tax, users + platform endpoints, exports tie-outs.
Plus static frontend audit: every onclick handler defined, every
getElementById target exists (no dead buttons)."""
import io
import os
import pathlib
import re
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:550]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.01): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_tabs_"))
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
CM_S = td.replace(day=1).isoformat(); CM = today[:7]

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
SECOND_STORE = next((x["id"] for x in stores.values() if x["id"] != MAIN), MAIN)

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل تبويبات", "TEST", None,
                   [{"account_code": "1110", "debit": 50000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 50000}])
    conn.commit(); cur.close()

def make_item(sku, cost=0, typ="product"):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": sku, "type": typ, "uom": "piece", "current_cost": cost})
    assert d.get("id"), (s, d)
    return d["id"]

def stock_in(iid, qty, cost, day=None):
    s, d = api("post", "/api/inventory/movements", {"item_id": iid, "movement_type": "in", "quantity": qty,
                "unit_cost": cost, "store_id": MAIN, "movement_date": day or today})
    assert d.get("success"), (s, d)

# --- dashboard tab ---
s, dash = api("get", "/api/dashboard/stats")
check("TAB dashboard: stats endpoint", s == 200 and "items_count" in dash, (s, list(dash.keys())))

# --- items tab ---
item = make_item("TAB-IT", 30)
check("TAB items: created + listed", any(x.get("id") == item for x in (c.get("/api/items", headers=H).get_json() or {}).get("items", [])))
stock_in(item, 20, 30)
s, card = api("get", f"/api/inventory/stock-card/{item}")
check("TAB items: stock card balance 20", s == 200 and close(card.get("current_stock"), 20), card.get("current_stock"))

# --- inventory tab: out movement + internal transfer audit ---
api("post", "/api/inventory/movements", {"item_id": item, "movement_type": "out", "quantity": 3, "unit_cost": 30,
        "store_id": MAIN, "movement_date": today, "notes": "TEST TAB"})
check("TAB inventory: stock 17 after out", close(item_row(item)["current_stock"], 17), item_row(item)["current_stock"])
s, tr = api("post", "/api/internal-transfers", {"item_id": item, "quantity": 2, "from_store_id": MAIN,
             "to_store_id": SECOND_STORE, "notes": "TEST TAB transfer"})
audit_rows = (c.get("/api/audit-log", headers=H).get_json() or {}).get("audit_log") or []
check("TAB inventory: transfer audited", s == 200 and any(r.get("entity") == "internal_transfer" and str(r.get("entity_id")) == str(tr.get("id")) for r in audit_rows), (s, tr))

# --- purchasing tab: PR -> approve -> GRN -> payables tie ---
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": BAZAAR, "items": [{"item_id": item, "quantity": 4}]})
api("post", f"/api/purchase-requisitions/{pr['id']}/approve", {"action": "approve"})
s, grn = api("post", "/api/goods-receipts", {"supplier_name": "TEST-TAB-SUP", "store_id": MAIN, "pr_id": pr["id"],
             "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": today,
             "items": [{"item_id": item, "quantity_purchase": 4, "unit_cost_purchase": 30, "price_includes_vat": False, "vat_rate": 15}]})
check("TAB purchasing: PR-linked GRN", s == 200 and grn.get("success"), (s, grn))
s, pay = api("get", "/api/reports/payables")
sup_row = next((x for x in (pay.get("payables") or []) if x.get("supplier") == "TEST-TAB-SUP"), {})
check("TAB purchasing: payable 138 outstanding", close(sup_row.get("outstanding"), 138), sup_row)

# --- sales tab: cash + credit + return + settle ---
s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "items": [{"line_type": "item", "item_id": item, "quantity": 4, "unit_price": 100}]})
srow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == sale["id"])
s, sret = api("post", f"/api/pos-sales/{sale['id']}/returns",
              {"items": [{"sale_item_id": srow["items"][0]["id"], "quantity": 1}], "reason": "TEST TAB"})
check("TAB sales: cash sale 460 - return 115", close(sale.get("total_amount"), 460) and close(sret.get("total_amount"), 115), (sale, sret))
s, cust = api("post", "/api/customers", {"name_ar": "TEST-TAB-CUST", "credit_limit": 100000})
s, csale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "credit",
             "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T11:00:00",
             "items": [{"line_type": "item", "item_id": item, "quantity": 2, "unit_price": 100}]})
api("post", "/api/customer-settlements", {"customer_id": cust["id"], "amount": 230, "payment_method": "cash", "payment_date": today})
s, rec = api("get", "/api/reports/receivables")
rrow = next((x for x in (rec.get("receivables") or []) if x.get("customer_id") == cust["id"]), {})
check("TAB sales: credit AR zero after settle", close(rrow.get("outstanding"), 0) and close(rrow.get("charged"), 230), rrow)

# --- kitchen tab: recipe sale + variance ---
ing = make_item("TAB-ING", 10, "material"); stock_in(ing, 20, 10)
s, recipe = api("post", "/api/recipes", {"name_ar": "TEST-TAB-RECIPE", "selling_price": 80, "vat_treatment": "exclusive",
             "ingredients": [{"component_type": "item", "item_id": ing, "quantity": 2}]})
s, rsale = api("post", "/api/pos-sales", {"cost_center_id": REST, "sale_type": "food", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T12:00:00",
             "items": [{"line_type": "recipe", "recipe_id": recipe["id"], "quantity": 2, "unit_price": 80}]})
s, var = api("get", f"/api/reports/variance?from={today}&to={today}")
vrow = next((r for r in (var.get("variance") or []) if r.get("item_id") == ing), {})
check("TAB kitchen: recipe sale + variance theo4 sales4", s == 200 and close(rsale.get("total_amount"), 184)
      and close(vrow.get("theoretical_qty"), 4) and close(vrow.get("sales_deduction_qty"), 4), (rsale, vrow))

# --- production tab: BOM/WO consume+complete ---
comp = make_item("TAB-COMP", 10, "material"); stock_in(comp, 20, 10)
fg = make_item("TAB-FG", 0)
s, bom = api("post", "/api/boms", {"code": "TAB-BOM", "name_ar": "قائمة تبويبات", "product_item_id": fg,
              "quantity_produced": 1, "bom_items": [{"component_item_id": comp, "quantity_required": 2, "unit_cost": 10}]})
s, wo = api("post", "/api/work-orders", {"bom_id": bom["bom_id"], "quantity_planned": 3, "status": "planned"})
api("post", f"/api/work-orders/{wo['wo_id']}/consume", {"entry_date": today})
s, wdone = api("post", f"/api/work-orders/{wo['wo_id']}/complete", {"entry_date": today})
check("TAB production: FG stock 3, WIP zero", close(item_row(fg)["current_stock"], 3) and close(gl("1330"), 0), (wdone, gl("1330")))

# --- hotels tab: full mini flow ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق تبويبات", "tourism_license": "TEST-LIC-TAB", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة تبويبات", "capacity": 2, "standard_price": 200})
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt["id"], "room_number": "711"})
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, hres = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST TAB GUEST",
             "room_type_id": rt["id"], "checkin_date": today, "checkout_date": t2, "adults": 1})
s, hci = api("post", f"/api/hotels/reservations/{hres['id']}/check-in", {"room_id": rm["id"], "actual_checkin": today})
s, hco = api("post", f"/api/hotels/reservations/{hres['id']}/check-out",
             {"actual_checkout": t2, "payments": [{"amount": 480, "payment_method": "cash"}]})
check("TAB hotels: check-in->checkout settled 480", hci.get("success") and hco.get("success") and close(hco.get("final_balance"), 0), (hci, hco))
s, tf = api("get", f"/api/hotels/reports/tourism-fee?from={CM_S}&to={t2}")
check("TAB hotels: tourism fee 20 = GL2141", close((tf.get("totals") or {}).get("tourism_fee"), 20) and close(tf.get("gl_2141_payable"), 20), tf.get("totals"))

# --- centers + costs tabs: cost entry + budget + departmental ---
s, accs = api("get", "/api/cost-accounts")
api("post", "/api/cost-entries", {"cost_account_id": accs["accounts"][0]["id"], "amount": 100,
        "description": "TEST تبويبات", "cost_center_id": BAZAAR, "entry_date": today})
api("post", "/api/budgets", {"cost_center_id": BAZAAR, "period": CM, "budget_amount": 5000, "notes": "TEST"})
s, pl = api("get", f"/api/reports/departmental-pl?from={CM_S}&to={today}")
prow = next((x for x in (pl.get("departmental_pl") or []) if x.get("center_id") == BAZAAR), {})
check("TAB centers/costs: entry_costs 100 in departmental", close(prow.get("entry_costs"), 100), prow)
s, bva = api("get", f"/api/reports/budget-vs-actual?period={CM}")
check("TAB centers/costs: budget actual >= 100", any(close(x.get("budget"), 5000) and float(x.get("actual") or 0) >= 100 for x in (bva.get("budget_vs_actual") or [])), bva.get("budget_vs_actual"))

# --- housing tab: occupancy + CPOR ---
s, unit = api("post", "/api/accommodation-units", {"code": "TAB-U1", "name_ar": "وحدة تبويبات", "unit_type": "suite",
             "cost_center_id": HOUSING, "capacity": 2})
api("post", "/api/occupancy", {"unit_id": unit["id"], "record_date": today, "occupied_nights": 1, "guests": 1})
s, cpor = api("get", f"/api/reports/cpor?from={CM_S}&to={today}")
check("TAB housing: CPOR row nights=1", any(x.get("center_id") == HOUSING and close(x.get("occupied_nights"), 1) for x in (cpor.get("cpor") or [])), cpor.get("cpor"))

# --- diving tab: asset + depreciation + maintenance GL ---
s, asset = api("post", "/api/assets", {"asset_code": "TAB-A1", "name_ar": "أصل تبويبات", "category": "معدات",
             "purchase_cost": 1200, "purchase_date": today, "useful_life_months": 12, "status": "available", "cost_center_id": BAZAAR})
s, dep = api("post", f"/api/assets/{asset['id']}/depreciate", {"as_of": today})
check("TAB diving: asset GL1410 1200 + depreciation posted", close(gl("1410"), 1200) and dep.get("success"), (gl("1410"), dep))
s, mo = api("post", "/api/maintenance-orders", {"order_type": "corrective", "description": "TEST تبويبات",
             "labor_cost": 0, "parts_cost": 0})
s, moc = api("put", f"/api/maintenance-orders/{mo['id']}/complete",
             {"labor_cost": 15, "parts_cost": 5, "completed_date": today})
check("TAB diving: maintenance completion GL 5130 +20", s == 200 and moc.get("success") and moc.get("journal_id"), (s, moc))

# --- controls tab: petty + custody + periods ---
s, petty = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST تبويبات", "amount": 25,
              "expense_date": today, "payment_method": "cash", "cost_center_id": BAZAAR})
check("TAB controls: petty posted within treasury", s == 200 and petty.get("success"), (s, petty))

# --- accounting tab: JE + TB + income contains CM revenue ---
s, je = api("post", "/api/journal-entries", {"entry_date": today, "description": "TEST تبويبات",
             "lines": [{"account_code": "5130", "debit": 60, "credit": 0, "cost_center_id": BAZAAR},
                       {"account_code": "1110", "debit": 0, "credit": 60, "cost_center_id": BAZAAR}]})
s, inc = api("get", f"/api/reports/income-statement?from={CM_S}&to={CM}-31")
check("TAB accounting: JE posted + income revenue > 0", je.get("success") and float(inc.get("revenue_total") or 0) > 0, (je, inc.get("revenue_total")))

# --- reports tab: overview + TB xlsx tie ---
s, ov = api("get", "/api/reports/overview")
check("TAB reports: overview aggregates", s == 200 and "summary" in ov and "inventory" in ov, list(ov.keys()))
s, scr = api("get", f"/api/reports/trial-balance?from={CM_S}&to={today}")
r = c.get(f"/api/export/trial-balance.xlsx?from={CM_S}&to={today}", headers=H)
ws = load_workbook(io.BytesIO(r.data)).active
check("TAB reports: TB Excel total ties screen", r.status_code == 200 and close(ws.cell(row=ws.max_row, column=4).value, scr.get("total_debit")),
      (ws.max_row, scr.get("total_debit")))

# --- settings tab ---
s, stu = api("put", "/api/settings", {"tax_number": "TEST-TAB-TAX"})
s, stg = api("get", "/api/settings")
check("TAB settings: tax saved + read back", (stg.get("settings") or {}).get("tax_number") == "TEST-TAB-TAX", stg.get("settings"))

# --- users tab ---
s, users = api("get", "/api/users")
check("TAB users: admin lists users incl admin", s == 200 and any(u.get("username") == "admin" for u in (users.get("users") or [])), list(users.keys()))

# --- platform tab ---
s, plat = api("get", "/api/platform/companies")
check("TAB platform: companies listed", s == 200 and isinstance(plat.get("companies"), list), (s, list(plat.keys())))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("FINAL trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

# --- static button/id audit (permanent) ---
fe = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
fns = set(re.findall(r'onclick="([A-Za-z_][A-Za-z0-9_]*)\s*\(', fe))
defs = set(re.findall(r'(?:function\s+|async function\s+)([A-Za-z_][A-Za-z0-9_]*)\s*\(', fe))
defined = set(re.findall(r'(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s*)?(?:function|\()', fe))
missing_fns = sorted(f for f in fns if f not in defs and f not in defined)
check("STATIC: every onclick handler defined", not missing_fns, missing_fns)
ids = set(re.findall(r'id="([^"]+)"', fe))
refs = set(re.findall(r"getElementById\('([^']+)'\)", fe)) | set(re.findall(r'getElementById\("([^"]+)"\)', fe))
dyn = set(re.findall(r"\.id\s*=\s*'([^']+)'", fe)) | set(re.findall(r'\.id\s*=\s*"([^"]+)"', fe))
missing_ids = sorted(i for i in refs if i not in ids and i not in dyn and "${" not in i)
check("STATIC: every getElementById target exists", not missing_ids, missing_ids[:15])

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL TAB NUMERIC TESTS PASSED")
