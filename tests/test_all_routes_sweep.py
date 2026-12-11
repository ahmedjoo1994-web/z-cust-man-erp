"""All-routes sweep: enumerate every Flask route dynamically and probe it
authenticated on an isolated DB. GET with fixture query params, POST/PUT
with empty bodies, DELETE last. Failures = HTTP 5xx or error bodies leaking
'Internal Server Error'/'Traceback'. Validation 4xx are acceptable."""
import os
import pathlib
import re
import shutil
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:700]) if extra else ""))
    if not cond: fails.append(name)

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_routes_"))
(tmp / "frontend").mkdir(parents=True)
for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
    shutil.copy(ROOT / name, tmp / name)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
os.chdir(tmp); sys.path.insert(0, str(tmp))
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}
today_d = m._today_riyadh(); today = today_d.isoformat()
period = today[:7]; month_start = today_d.replace(day=1).isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل مسح", "TEST", None,
                   [{"account_code": "1110", "debit": 100000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 100000}])
    conn.commit(); cur.close()

# Fixtures
s, item = api("post", "/api/items", {"sku": "SWEEP-IT", "name_ar": "صنف مسح", "type": "product", "uom": "piece", "current_cost": 30})
item_id = item["id"]
api("post", "/api/inventory/movements", {"item_id": item_id, "movement_type": "in", "quantity": 50, "unit_cost": 30,
        "store_id": MAIN, "movement_date": today})
s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "items": [{"line_type": "item", "item_id": item_id, "quantity": 1, "unit_price": 100}]})
sale_id = sale.get("id") or 1
s, cust = api("post", "/api/customers", {"name_ar": "TEST-SWEEP-CUST", "credit_limit": 100000})
cust_id = cust.get("id") or 1
s, asset = api("post", "/api/assets", {"asset_code": "SWEEP-A1", "name_ar": "أصل مسح", "category": "معدات",
             "purchase_cost": 1200, "purchase_date": today, "useful_life_months": 12, "status": "available", "cost_center_id": BAZAAR})
asset_id = asset.get("id") or 1
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": BAZAAR, "items": [{"item_id": item_id, "quantity": 2}]})
pr_id = pr.get("id") or 1
s, mo = api("post", "/api/maintenance-orders", {"order_type": "corrective", "description": "TEST مسح", "labor_cost": 0, "parts_cost": 0})
mo_id = mo.get("id") or 1
s, prop = api("post", "/api/hotels/properties", {"name_ar": "فندق مسح", "tourism_fee_percent": 5})
prop_id = prop.get("id") or 1
s, rt = api("post", "/api/hotels/room-types", {"property_id": prop_id, "name_ar": "مفردة", "capacity": 2, "standard_price": 200})
s, rm = api("post", "/api/hotels/rooms", {"property_id": prop_id, "room_type_id": rt.get("id"), "room_number": "801"})
room_id = rm.get("id") or 1
s, res = api("post", "/api/hotels/reservations", {"property_id": prop_id, "guest_name": "TEST SWEEP",
             "room_type_id": rt.get("id"), "checkin_date": today, "checkout_date": (today_d + m.datetime.timedelta(days=1)).isoformat(), "adults": 1})
res_id = res.get("id") or 1

FIX = {"sale": sale_id, "item": item_id, "customer": cust_id, "asset": asset_id, "pr": pr_id,
       "order": mo_id, "maint": mo_id, "reservation": res_id, "room": room_id, "folio": 1,
       "invoice": sale_id, "task": 1, "account": 1, "user": 1, "custody": 1, "spoilage": 1,
       "center": BAZAAR, "store": MAIN, "property": prop_id, "type": rt.get("id") or 1, "outlet": 1}

def build_path(rule):
    path = str(rule)
    def repl(mm):
        conv, name = mm.group(1), mm.group(2)
        if conv == "int":
            for key in FIX:
                if key in name:
                    return str(FIX[key])
            return "1"
        if name == "doc_type":
            return "invoice"
        return "1"
    return re.sub(r"<(?:(int|string|path):)?(\w+)>", repl, path)

QUERY = (f"?sale_id={sale_id}&id={pr_id}&item_id={item_id}&customer_id={cust_id}&supplier=TEST-SWEEP-SUP"
         f"&period={period}&date={today}&from={month_start}&to={today}&from_date={month_start}&to_date={today}"
         f"&property_id={prop_id}&customer_id={cust_id}&asset_id={asset_id}&folio_id=1&room_id={room_id}")

rules = [r for r in m.app.url_map.iter_rules() if r.endpoint != "static"]
by_method = {"GET": [], "POST": [], "PUT": [], "DELETE": []}
for r in rules:
    for meth in (r.methods or set()):
        if meth in by_method:
            by_method[meth].append(r)
print(f"ROUTES total={len(rules)} GET={len(by_method['GET'])} POST={len(by_method['POST'])} PUT={len(by_method['PUT'])} DELETE={len(by_method['DELETE'])}")

problems = []
def probe(method, rule):
    path = build_path(rule)
    try:
        if method == "GET":
            resp = c.get(path + QUERY, headers=H)
        elif method == "POST":
            if "/file" in path or "/import/" in path:
                resp = c.post(path, data={}, headers=H, content_type="multipart/form-data")
            else:
                resp = c.post(path, json={}, headers=H)
        elif method == "PUT":
            resp = c.put(path, json={}, headers=H)
        else:
            resp = c.delete(path, headers=H)
    except Exception as e:
        problems.append((method, path, "EXC", str(e)[:200])); return
    try:
        body = (resp.data or b"").decode("utf-8", "replace")
    except Exception:
        body = ""
    if resp.status_code >= 500 or "Internal Server Error" in body or "Traceback" in body:
        problems.append((method, path, resp.status_code, body[:220].replace("\n", " ")))
    elif method == "GET" and resp.status_code == 200:
        try:
            _j = resp.get_json(silent=True) or {}
        except Exception:
            _j = {}
        if isinstance(_j, dict) and _j.get("success") is False:
            problems.append((method, path, "200+success:false", str(_j.get("message") or "")[:220]))

for meth in ("GET", "POST", "PUT"):
    for rule in by_method[meth]:
        probe(meth, rule)
# DELETE last; skip users deletion (would kill the admin fixture)
for rule in by_method["DELETE"]:
    if "users" in str(rule):
        print("SKIP delete-users route (fixture protection):", rule)
        continue
    probe("DELETE", rule)

# Manual page probes
for pth in ("/", "/hotels-portal"):
    r = c.get(pth)
    if r.status_code != 200:
        problems.append(("GET", pth, r.status_code, (r.data or b"").decode("utf-8", "replace")[:150]))

check(f"all-routes sweep: no 5xx/leaks across {sum(len(v) for v in by_method.values())} probes", not problems,
      problems[:14])
print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails)
    for p_ in problems[:20]:
        print("PROBLEM:", p_)
    sys.exit(1)
print("ALL ROUTES SWEEP TESTS PASSED")
