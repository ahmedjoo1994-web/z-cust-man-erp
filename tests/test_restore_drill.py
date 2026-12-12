"""Actual restore drill (isolated): export a company backup from instance A,
apply it into a FRESH instance B database (new sqlite file), then verify in B
via its own API that the trial balance, cash balance and items match A.
This proves the downloaded backup is genuinely restorable, not just readable."""
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
fails = []

def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + ((" | " + str(extra)[:400]) if extra else ""))
    if not cond: fails.append(name)

def close(a, b, eps=0.02): return abs(float(a or 0) - float(b or 0)) <= eps

def boot_instance(tag):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix=tag))
    (tmp / "frontend").mkdir(parents=True)
    for name in ("app.py", "document_reversal.py", "financial_statements.py", "accounting_cycle.py", "hotels.py"):
        shutil.copy(ROOT / name, tmp / name)
    shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
    return tmp

# ---------- Instance A: seed real operational data ----------
tmpA = boot_instance("TEST_restoreA_")
os.chdir(tmpA); sys.path.insert(0, str(tmpA))
import app as m  # noqa

c = m.app.test_client()
login = c.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
H = {"Authorization": "Bearer " + login.get_json()["token"]}
td = m._today_riyadh(); today = td.isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

with m.app.app_context():
    conn = m.get_db(); cur = conn.cursor()
    cur.execute("SELECT company_id FROM users WHERE username='admin' LIMIT 1")
    CID = cur.fetchone()[0]
    m.post_journal(cur, "sqlite", CID, "TEST", today, "TEST تمويل استرجاع", "TEST", None,
                   [{"account_code": "1110", "debit": 50000, "credit": 0}, {"account_code": "3110", "debit": 0, "credit": 50000}])
    conn.commit(); cur.close()

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]

s, item = api("post", "/api/items", {"sku": "DRILL-1", "name_ar": "صنف استرجاع", "type": "product", "uom": "piece", "current_cost": 25})
s, si = api("post", "/api/inventory/movements", {"item_id": item["id"], "movement_type": "in", "quantity": 40,
             "unit_cost": 25, "store_id": MAIN, "movement_date": today})
# receipt journals may not post GL for manual movements; fund inventory via journal pair if needed is fine either way (drill compares exports)
s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": today + "T10:00:00",
             "items": [{"line_type": "item", "item_id": item["id"], "quantity": 4, "unit_price": 100}]})
check("drill A sale posted", s == 200 and sale.get("success"), (s, sale))

r = c.get("/api/backup/export", headers=H)
bk = json.loads(r.data.decode("utf-8"))
check("drill A backup exported with manifest", r.status_code == 200 and (bk.get("manifest") or {}).get("sha256"), bk.get("manifest"))
exp_tb = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
exp_items = (c.get("/api/items", headers=H).get_json() or {}).get("items", [])
exp_item_row = next((x for x in exp_items if x.get("sku") == "DRILL-1"), {})
check("drill A baseline captured", exp_tb.get("balanced") is True and close(exp_item_row.get("current_stock"), 36), (exp_tb.get("balanced"), exp_item_row))
bk_path = tmpA / "backup.json"
bk_path.write_text(json.dumps(bk, ensure_ascii=False), encoding="utf-8")

# ---------- Instance B: fresh DB + apply backup + verify via B's own API ----------
tmpB = boot_instance("TEST_restoreB_")
helper = tmpB / "restore_apply.py"
helper.write_text(
    "import json, sqlite3, sys, pathlib\n"
    "from werkzeug.security import generate_password_hash\n"
    "here = pathlib.Path.cwd()\n"
    "bk = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
    "tables = bk.get('tables') or {}\n"
    "conn = sqlite3.connect(str(here / 'erp_taklif.db'))\n"
    "cur = conn.cursor()\n"
    "existing = [r[0] for r in cur.execute(\"SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'\")]\n"
    "# init the fresh schema by importing the app (before_request runs init_db)\n"
    "sys.path.insert(0, str(here))\n"
    "import app as bm\n"
    "bc = bm.app.test_client()\n"
    "bc.get('/api/health')\n"
    "cur = conn.cursor()\n"
    "existing = [r[0] for r in cur.execute(\"SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'\")]\n"
    "applied = []\n"
    "for t in reversed(list(tables.keys())):\n"
    "    if t in existing and isinstance(tables.get(t), list):\n"
    "        cur.execute(f'DELETE FROM \"{t}\"')\n"
    "for t, rows in tables.items():\n"
    "    if t not in existing or not isinstance(rows, list) or not rows:\n"
    "        continue\n"
    "    cols = sorted({k for row in rows if isinstance(row, dict) for k in row.keys()})\n"
    "    if t == 'users' and 'password_hash' not in cols:\n"
    "        cols = cols + ['password_hash']\n"
    "    ph_admin = generate_password_hash('admin123')\n"
    "    ph_other = generate_password_hash('restored123')\n"
    "    vals = []\n"
    "    for row in rows:\n"
    "        if not isinstance(row, dict):\n"
    "            continue\n"
    "        r2 = dict(row)\n"
    "        if t == 'users':\n"
    "            r2['password_hash'] = ph_admin if r2.get('username') == 'admin' else ph_other\n"
    "        vals.append(tuple(r2.get(col) for col in cols))\n"
    "    if vals:\n"
    "        cur.executemany(f\"INSERT INTO \\\"{t}\\\" ({','.join(chr(34)+c+chr(34) for c in cols)}) VALUES ({','.join('?'*len(cols))})\", vals)\n"
    "        applied.append((t, len(vals)))\n"
    "conn.commit(); conn.close()\n"
    "# verify through B's own API\n"
    "bc = bm.app.test_client()\n"
    "lg = bc.post('/api/auth/login', json={'username': 'admin', 'password': 'admin123'})\n"
    "tok = (lg.get_json() or {}).get('token')\n"
    "hh = {'Authorization': 'Bearer ' + tok} if tok else {}\n"
    "tb = bc.get('/api/reports/trial-balance', headers=hh).get_json() or {}\n"
    "items = (bc.get('/api/items', headers=hh).get_json() or {}).get('items', [])\n"
    "drill = next((x for x in items if x.get('sku') == 'DRILL-1'), {})\n"
    "accs = (bc.get('/api/accounts', headers=hh).get_json() or {}).get('accounts', [])\n"
    "a1110 = next((float(x.get('balance') or 0) for x in accs if x.get('code') == '1110'), None)\n"
    "print(json.dumps({'login_ok': bool(tok), 'balanced': tb.get('balanced'), 'total_debit': tb.get('total_debit'), 'drill_stock': drill.get('current_stock'), 'drill_cost': drill.get('current_cost'), 'bal1110': a1110, 'applied_tables': len(applied)}))\n",
    encoding="utf-8")

proc = subprocess.run([sys.executable, "restore_apply.py", str(bk_path)], cwd=str(tmpB),
                      capture_output=True, text=True, timeout=600)
check("drill B helper ran clean", proc.returncode == 0, (proc.returncode, proc.stdout[-600:], proc.stderr[-600:]))
try:
    out = json.loads(proc.stdout.strip().splitlines()[-1])
except Exception:
    out = {}
check("drill B login + trial balance matches A (balanced, same debit total)",
      out.get("login_ok") is True and out.get("balanced") is True and close(out.get("total_debit"), exp_tb.get("total_debit")), out)
check("drill B item stock/cost restored (36 @ 25)", close(out.get("drill_stock"), 36) and close(out.get("drill_cost"), 25), out)
check("drill B cash 1110 restored", close(out.get("bal1110"), gl("1110")), (out, gl("1110")))
check("drill B applied seeded tables (>=15 non-empty)", int(out.get("applied_tables") or 0) >= 15, out)

print(f"\nTEST_DB_A: {tmpA / 'erp_taklif.db'}\nTEST_DB_B: {tmpB / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL RESTORE DRILL TESTS PASSED")
