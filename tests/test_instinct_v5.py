"""Instinct QA tracker v5 (isolated TEST):
1 room_charge POS links to the open folio (by room ref AND explicit folio_id),
  folio balance + GL1150 move once, return reverses the folio line;
2 recipe-sale cost displays == journal COGS == movement totals (one rounding);
3 inventory-value exposes GL1310 reconciliation (gl_1310 + difference);
4 remaining paths: deposit->checkout, night-audit new nights, production
  consume+complete, service-center nonzero allocation, variance/PR Excel
  cells, corporate (1160) cash-flow operating classification."""
import io
import os
import pathlib
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:400]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.02): return abs(float(a or 0) - float(b or 0)) <= eps

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_v5_"))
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
t1 = (td + m.datetime.timedelta(days=1)).isoformat()
t2 = (td + m.datetime.timedelta(days=2)).isoformat()
t3 = (td + m.datetime.timedelta(days=3)).isoformat()
CM_S = td.replace(day=1).isoformat()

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

def db_one(sql, params=()):
    with m.app.app_context():
        conn = m.get_db(); cur = conn.cursor()
        cur.execute(sql, params)
        r = m.dict_fetchone(cur, "sqlite"); cur.close()
        return r or {}

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]; REST = centers["RESTAURANT"]["id"]
SERVICE = next((x for x in centers.values() if x.get("center_type") == "service"), {})

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل v5", "TEST", None,
                   [{"account_code": "1110", "debit": 500000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 500000}])
    conn.commit(); cur.close()

def make_item(sku, name, cost=0, typ="product"):
    s, d = api("post", "/api/items", {"sku": sku, "name_ar": name, "type": typ, "uom": "piece", "current_cost": cost})
    assert d.get("id"), (s, d)
    return d["id"]

def stock_in(iid, qty, cost):
    s, d = api("post", "/api/inventory/movements", {"item_id": iid, "movement_type": "in", "quantity": qty,
                "unit_cost": cost, "store_id": MAIN, "movement_date": today})
    assert d.get("success"), (s, d)

# --- 2. Recipe cost rounding: journal == lines == movements == response ---
ingA = make_item("V5-A", "مكون أ", 1.81, "material"); stock_in(ingA, 20, 1.81)
ingB = make_item("V5-B", "مكون ب", 0.10, "material"); stock_in(ingB, 20, 0.10)
s, recipe = api("post", "/api/recipes", {"name_ar": "TEST V5 RECIPE", "selling_price": 50, "vat_treatment": "exclusive",
             "ingredients": [{"component_type": "item", "item_id": ingA, "quantity": 0.5},
                             {"component_type": "item", "item_id": ingB, "quantity": 0.5}]})
check("v5 recipe created", s == 200 and recipe.get("id"), (s, recipe))
s, rsale = api("post", "/api/pos-sales", {"cost_center_id": REST, "sale_type": "food", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "items": [{"line_type": "recipe", "recipe_id": recipe["id"], "quantity": 1, "unit_price": 50}]})
check("v5 recipe sale posted", s == 200 and rsale.get("success"), (s, rsale))
_j = db_one("""SELECT COALESCE(SUM(jl.debit),0) AS d FROM journal_lines jl
    JOIN journal_entries je ON je.id=jl.journal_id JOIN chart_of_accounts a ON a.id=jl.account_id
    WHERE je.reference_type='pos_cogs' AND je.reference_id=? AND a.code='5110'""", (rsale["id"],))
_m = db_one("""SELECT COALESCE(SUM(total_cost),0) AS t FROM inventory_movements
    WHERE reference_doc_id=? AND movement_type='out' AND reference_type IN ('pos_sale','pos_recipe')""", (rsale["id"],))
_sales = (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", [])
_srow = next((x for x in _sales if x.get("id") == rsale["id"]), {})
_lines_sum = round(sum(float(i.get("total_cost") or 0) for i in (_srow.get("items") or [])), 2)
check("FIX(2): journal COGS == movement totals == line sum == response (0.96)",
      close(_j.get("d"), _m.get("t"), 0.001) and close(_lines_sum, _m.get("t"), 0.001)
      and close(rsale.get("total_cost"), _m.get("t"), 0.001) and close(rsale.get("total_cost"), 0.96, 0.001),
      (_j, _m, _lines_sum, rsale.get("total_cost")))

# --- 1. room_charge folio linkage (by ref + explicit folio_id + return) ---
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق v5", "tourism_fee_percent": 5})
prop_id = prop["id"]
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة v5", "capacity": 2, "standard_price": 200})
api("post", "/api/hotels/rate-plans", {"property_id": prop_id, "name_ar": "قياسي", "is_default": True})
s, rm1 = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt["id"], "room_number": "901"})
s, rm2 = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt["id"], "room_number": "902"})
s, cust = api("post", "/api/customers", {"name_ar": "TEST-V5-CUST", "credit_limit": 100000})
s, hres = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST V5",
             "room_type_id": rt["id"], "checkin_date": today, "checkout_date": t2, "adults": 1})
s, hci = api("post", f"/api/hotels/reservations/{hres['id']}/check-in", {"room_id": rm1["id"], "actual_checkin": today})
folio_id = hci.get("folio_id")
check("v5 check-in folio night balance 240", hci.get("success") and close(hci.get("folio_balance"), 240), hci)

pos_item = make_item("V5-POS", "صنف غرفة", 10); stock_in(pos_item, 20, 10)
b1150 = gl("1150")
s, rcsale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "room_charge",
             "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T13:00:00", "payment_reference": "901",
             "items": [{"line_type": "item", "item_id": pos_item, "quantity": 1, "unit_price": 100}]})
s, folio = api("get", f"/api/hotels/folios/{folio_id}")
check("FIX(1): room-ref sale posts 1150 once (+115) and folio +115 (355)",
      s == 200 and rcsale.get("success") and close(gl("1150"), b1150 + 115)
      and close((folio.get("folio") or {}).get("balance"), 355), (rcsale, b1150, gl("1150"), (folio.get("folio") or {}).get("balance")))
check("FIX(1): folio shows pos_sale line net100 vat15 linked",
      any(i.get("item_type") == "pos_sale" and close(i.get("amount"), 100) and close(i.get("vat_amount"), 15)
          for i in ((folio.get("folio") or {}).get("items") or [])), (folio.get("folio") or {}).get("items"))
check("FIX(1): response reports folio link", rcsale.get("folio_linked") is True and rcsale.get("folio_id") == folio_id, rcsale)

b1150 = gl("1150")
s, rcsale2 = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "room_charge",
             "folio_id": folio_id, "customer_id": cust["id"], "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
             "sale_date": today + "T14:00:00",
             "items": [{"line_type": "item", "item_id": pos_item, "quantity": 1, "unit_price": 50}]})
s, folio = api("get", f"/api/hotels/folios/{folio_id}")
check("FIX(1): explicit folio_id sale links (+57.50, GL once)",
      s == 200 and rcsale2.get("success") and rcsale2.get("folio_id") == folio_id
      and close(gl("1150"), b1150 + 57.50) and close((folio.get("folio") or {}).get("balance"), 412.50),
      (rcsale2, b1150, gl("1150"), (folio.get("folio") or {}).get("balance")))

srow = next(x for x in (c.get("/api/pos-sales", headers=H).get_json() or {}).get("sales", []) if x["id"] == rcsale["id"])
b1150 = gl("1150")
s, ret = api("post", f"/api/pos-sales/{rcsale['id']}/returns",
             {"items": [{"sale_item_id": srow["items"][0]["id"], "quantity": 1}], "reason": "TEST مرتجع غرفة"})
s, folio = api("get", f"/api/hotels/folios/{folio_id}")
check("FIX(1): return reverses folio line (-115) and GL1150 (-115)",
      s == 200 and ret.get("success") and close(gl("1150"), b1150 - 115)
      and close((folio.get("folio") or {}).get("balance"), 297.50), (ret, b1150, gl("1150"), (folio.get("folio") or {}).get("balance")))

# --- 3. Inventory reconciliation fields ---
s, invval = api("get", "/api/reports/inventory-value")
check("FIX(3): inventory-value exposes gl_1310 + difference + movement net",
      s == 200 and "gl_1310" in invval and "inventory_gl_difference" in invval and "movement_net_value" in invval, invval)
check("FIX(3): fresh consistent chain diff bounded (<=0.05)",
      isinstance(invval.get("inventory_gl_difference"), (int, float)) and abs(float(invval.get("inventory_gl_difference"))) <= 0.05, invval.get("inventory_gl_difference"))

# frac-avg item: avg 15.015 after second receipt
frac = make_item("V5-FRAC", "صنف كسري", 10); stock_in(frac, 10, 10); stock_in(frac, 10, 20.03)
s, invval2 = api("get", "/api/reports/inventory-value")
check("FIX(3): reconciliation fields numeric after frac-avg receipts",
      isinstance(invval2.get("gl_1310"), (int, float)) and isinstance(invval2.get("movement_net_value"), (int, float)), invval2)

# --- 4a. Deposit + night audit new nights + checkout ---
b4111 = gl("4111")
s, dres = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST V5 DEP",
             "room_type_id": rt["id"], "checkin_date": today, "checkout_date": t3, "adults": 1,
             "deposit_amount": 100, "deposit_paid_now": True, "payment_method": "cash"})
check("v5 deposit reservation (2140 credit 100)", s == 200 and dres.get("success") and close(gl("2140"), -100), (dres, gl("2140")))
s, dci = api("post", f"/api/hotels/reservations/{dres['id']}/check-in", {"room_id": rm2["id"], "actual_checkin": today})
check("v5 deposit applied at check-in (balance 140, 2140 zero)",
      dci.get("success") and close(dci.get("folio_balance"), 140) and close(gl("2140"), 0), (dci, gl("2140")))
dfolio = dci["folio_id"]
s, na = api("post", "/api/hotels/night-audit/run", {"date": t1, "property_id": prop_id})
s, df = api("get", f"/api/hotels/folios/{dfolio}")
check("v5 night-audit posts NEW night (balance 380)", na.get("success") and close((df.get("folio") or {}).get("balance"), 380), (na, (df.get("folio") or {}).get("balance")))
s, na2 = api("post", "/api/hotels/night-audit/run", {"date": t1, "property_id": prop_id})
s, na3 = api("post", "/api/hotels/night-audit/run", {"date": t2, "property_id": prop_id})
s, df = api("get", f"/api/hotels/folios/{dfolio}")
check("v5 night-audit idempotent + next new night (620)", na2.get("duplicate") is True and na3.get("success") and close((df.get("folio") or {}).get("balance"), 620), (na2, na3, (df.get("folio") or {}).get("balance")))
s, dco = api("post", f"/api/hotels/reservations/{dres['id']}/check-out",
             {"actual_checkout": t3, "payments": [{"amount": 620, "payment_method": "cash"}]})
check("v5 checkout settles deposit-applied folio (4111 delta -800 = D 3 nights + A night2 audit)",
      dco.get("success") and close(dco.get("final_balance"), 0) and close(gl("4111"), b4111 - 800), (dco, b4111, gl("4111")))

# --- 4b. Production consume + complete ---
comp = make_item("V5-COMP", "مكون إنتاج", 10, "material"); stock_in(comp, 20, 10)
fg = make_item("V5-FG", "منتج تام", 0)
s, bom = api("post", "/api/boms", {"code": "V5-BOM", "name_ar": "قائمة v5", "product_item_id": fg,
               "quantity_produced": 1, "bom_items": [{"component_item_id": comp, "quantity_required": 2, "unit_cost": 10}]})
s, wo = api("post", "/api/work-orders", {"bom_id": bom["bom_id"], "quantity_planned": 3, "status": "planned"})
s, wcons = api("post", f"/api/work-orders/{wo['wo_id']}/consume", {"entry_date": today})
s, wdone = api("post", f"/api/work-orders/{wo['wo_id']}/complete", {"entry_date": today})
check("v5 production issue+complete (FG 3, comp 14, WIP 0)",
      wcons.get("success") and wdone.get("success") and close(item_row(fg)["current_stock"], 3)
      and close(item_row(comp)["current_stock"], 14) and close(gl("1330"), 0), (wcons, wdone, item_row(fg), item_row(comp), gl("1330")))

# --- 4c. Service center nonzero allocation ---
s, accs = api("get", "/api/cost-accounts")
ca_id = accs["accounts"][0]["id"]
s, ce = api("post", "/api/cost-entries", {"cost_account_id": ca_id, "amount": 1000, "description": "TEST خدمة v5",
             "cost_center_id": SERVICE["id"], "entry_date": today})
s, pl = api("get", f"/api/reports/departmental-pl?from={CM_S}&to={today}")
_alloc_sum = round(sum(float(r.get("allocated_overhead") or 0) for r in (pl.get("departmental_pl") or [])), 2)
check("v5 service pool 1000 allocated to profit centers, no service row",
      ce.get("success") and close(pl.get("service_pool"), 1000, 0.05) and close(_alloc_sum, 1000, 0.05)
      and not any(r.get("center_id") == SERVICE["id"] for r in (pl.get("departmental_pl") or []))
      and any(float(r.get("allocated_overhead") or 0) > 0 for r in (pl.get("departmental_pl") or [])),
      (ce, pl.get("service_pool"), _alloc_sum))

# --- 4d. Excel cells: variance + PR doc ---
ving = make_item("V5-VING", "مكون جرد", 10, "material"); stock_in(ving, 20, 10)
r = c.get(f"/api/export/variance.xlsx?from={today}&to={today}&counts={ving}:17", headers=H)
wb = load_workbook(io.BytesIO(r.data)); ws = wb.active
_cells = [cell.value for row in ws.iter_rows() for cell in row]
check("v5 variance Excel cells carry physical17/book20/stock_var-3",
      r.status_code == 200 and 17 in _cells and 20 in _cells and -3 in _cells, _cells[:40])

s, pr_item = api("post", "/api/items", {"sku": "V5-PR-ITEM", "name_ar": "صنف طلب v5", "type": "product",
              "uom": "piece", "standard_cost": 50, "current_cost": 50, "current_stock": 8})
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": BAZAAR,
             "items": [{"item_id": pr_item["id"], "quantity": 4}]})
r = c.get(f"/api/export/purchase-requisition.xlsx?id={pr['id']}", headers=H)
wb = load_workbook(io.BytesIO(r.data))
_all = []
for _ws in wb.worksheets:
    _all += [str(cell.value) for row in _ws.iter_rows() for cell in row if cell.value is not None]
check("v5 PR Excel cells carry PR number + item + total 200",
      r.status_code == 200 and any(pr.get("pr_number", "") and str(pr.get("pr_number")) in v for v in _all)
      and any("صنف طلب v5" in v for v in _all) and any(v in (200, 200.0, "200", "200.00") for v in _all), _all[:50])

# --- 4e. Corporate collection (1160) cash-flow operating ---
s, cf0 = api("get", f"/api/reports/cash-flow?from={today}&to={today}")
with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تحصيل شركة v5", "TEST", None,
                   [{"account_code": "1110", "debit": 777, "credit": 0}, {"account_code": "1160", "debit": 0, "credit": 777}])
    conn.commit(); cur.close()
s, cf1 = api("get", f"/api/reports/cash-flow?from={today}&to={today}")
check("v5 corporate 1160 collection classified OPERATING (+777)",
      close(float(cf1.get("operating") or 0) - float(cf0.get("operating") or 0), 777), (cf0.get("operating"), cf1.get("operating")))

tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("trial balance balanced", tb.get("balanced") is True, tb.get("balanced"))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL INSTINCT V5 TESTS PASSED")
