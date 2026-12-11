"""Full accounting cycle (isolated, numeric): opening-balance endpoint ->
Nov transactions (GRN+pay, asset+depreciation, sale, petty, manual JE) ->
Nov trial balance & income -> period close (backdated posting rejected) ->
Dec transactions -> Dec cash-flow opening ties Nov closing, SCE opening =
49180 (50000-820) and closing 48305, balance sheet 60305=60305, ledger
Dec opening 49670 -> document reversal of Dec sale -> still balanced.
Also verifies Instinct QA fixes: internal-transfer audit row exists and
PR export header is Arabic-only."""
import io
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_acct_cycle_"))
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

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def gl(code):
    accs = (c.get("/api/accounts", headers=H).get_json() or {}).get("accounts", [])
    a = next((x for x in accs if x.get("code") == code), {})
    return float(a.get("balance") or 0)

def tb_row(code, frm="2026-11-01", to="2026-11-30"):
    tb = (c.get(f"/api/reports/trial-balance?from={frm}&to={to}", headers=H).get_json() or {})
    return next((x for x in tb.get("trial_balance", []) if x.get("code") == code), {}), tb

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; BAZAAR = centers["BAZAAR"]["id"]

# --- 1. Opening balance Nov (endpoint) + duplicate/unbalanced guards ---
s, ob = api("post", "/api/periods/opening-balance", {"period": "2026-11", "reason": "رصيد افتتاحي دورة اختبار",
             "lines": [{"account_code": "1110", "debit": 50000}, {"account_code": "3110", "credit": 50000}]})
check("opening balance Nov posted", s == 200 and ob.get("success") and ob.get("journal_id"), (s, ob))
s, ob2 = api("post", "/api/periods/opening-balance", {"period": "2026-11", "reason": "تكرار مرفوض",
              "lines": [{"account_code": "1110", "debit": 1}, {"account_code": "3110", "credit": 1}]})
check("duplicate opening rejected", s == 400 and ob2.get("success") is False, (s, ob2))
s, obu = api("post", "/api/periods/opening-balance", {"period": "2026-10", "reason": "غير متوازن",
              "lines": [{"account_code": "1110", "debit": 100}, {"account_code": "3110", "credit": 90},
                        {"account_code": "1120", "debit": 1}]})
check("unbalanced opening rejected", s == 400 and obu.get("success") is False, (s, obu))
check("opening cash 50000", close(gl("1110"), 50000), gl("1110"))

# --- 2. Nov: GRN + pay, asset + depreciation, sale, petty, manual JE ---
s, item = api("post", "/api/items", {"sku": "CYC-ITEM", "name_ar": "صنف دورة", "type": "product", "uom": "piece", "current_cost": 30})
item_id = item["id"]
s, grn = api("post", "/api/goods-receipts", {"supplier_name": "TEST-CYC-SUP", "store_id": MAIN,
             "vat_treatment": "exclusive", "vat_rate": 15, "receipt_date": "2026-11-03",
             "items": [{"item_id": item_id, "quantity_purchase": 20, "unit_cost_purchase": 30,
                        "price_includes_vat": False, "vat_rate": 15}]})
check("GRN Nov 690 gross", s == 200 and grn.get("success"), (s, grn))
s, pay = api("post", "/api/supplier-payments", {"supplier_name": "TEST-CYC-SUP", "grn_id": grn["id"], "amount": 690,
             "payment_date": "2026-11-10", "payment_method": "cash"})
check("pay supplier 690", s == 200 and pay.get("success"), (s, pay))

s, asset = api("post", "/api/assets", {"asset_code": "CYC-ASSET-1", "name_ar": "أصل دورة", "category": "معدات",
             "purchase_cost": 12000, "purchase_date": "2026-11-05", "useful_life_months": 12,
             "status": "available", "cost_center_id": BAZAAR})
asset_id = asset.get("id")
check("asset created + GL1410 Dr12000 (2110: GRN gross Cr690 - pay Dr690 - asset Cr12000 = -12000)", s == 200 and asset_id and close(gl("1410"), 12000) and close(gl("2110"), -12000), (s, asset, gl("1410"), gl("2110")))
s, dep1 = api("post", f"/api/assets/{asset_id}/depreciate", {"as_of": "2026-11-30"})
check("depreciation Nov = 1000 (12000/12)", s == 200 and close(dep1.get("posted_delta"), 1000), (s, dep1))
s, dep1b = api("post", f"/api/assets/{asset_id}/depreciate", {"as_of": "2026-11-30"})
check("depreciation re-run idempotent (already_posted)", s == 200 and dep1b.get("already_posted") is True, (s, dep1b))
check("accumulated depreciation 1420 credit 1000", close(gl("1420"), -1000), gl("1420"))

s, sale = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": "2026-11-12T10:00:00",
             "items": [{"line_type": "item", "item_id": item_id, "quantity": 4, "unit_price": 100}]})
check("Nov sale 460", s == 200 and close(sale.get("total_amount"), 460), (s, sale))
s, petty = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST نثرية نوفمبر", "amount": 40,
              "expense_date": "2026-11-15", "payment_method": "cash"})
check("petty Nov 40", s == 200 and petty.get("success"), (s, petty))
s, je = api("post", "/api/journal-entries", {"entry_date": "2026-11-16", "description": "TEST قيد يدوي",
             "reference_type": "manual", "lines": [{"account_code": "5130", "debit": 60, "credit": 0},
                                                     {"account_code": "1110", "debit": 0, "credit": 60}]})
check("manual JE posted", s == 200 and je.get("success"), (s, je))
s, jebad = api("post", "/api/journal-entries", {"entry_date": "2026-11-16", "description": "TEST غير متوازن",
              "lines": [{"account_code": "5130", "debit": 10, "credit": 0}, {"account_code": "1110", "debit": 0, "credit": 9}]})
check("unbalanced JE rejected with amounts", s == 400 and "10" in str(jebad.get("message", "")), (s, jebad))

row1110, tbnov = tb_row("1110")
check("TB Nov balanced", tbnov.get("balanced") is True, tbnov.get("balanced"))
check("TB Nov cash1110 = 49670", close(row1110.get("balance_debit"), 49670) and close(row1110.get("balance_credit"), 0), row1110)
s, inc_nov = api("get", "/api/reports/income-statement?from=2026-11-01&to=2026-11-30")
check("Income Nov: rev400 cogs120 opex1100 net-820", close(inc_nov.get("revenue_total"), 400)
      and close(inc_nov.get("cost_of_goods_sold_total"), 120) and close(inc_nov.get("operating_expenses_total"), 1100)
      and close(inc_nov.get("net_profit"), -820),
      (inc_nov.get("revenue_total"), inc_nov.get("cost_of_goods_sold_total"), inc_nov.get("operating_expenses_total"), inc_nov.get("net_profit")))

# --- 3. Close Nov; backdated rejected; Dec flows ---
s, closed = api("post", "/api/periods/close", {"period": "2026-11", "reason": "إقفال دورة اختبار نوفمبر"})
check("Nov period closed", s == 200 and closed.get("success"), (s, closed))
s, late = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST رجعية", "amount": 5,
              "expense_date": "2026-11-20", "payment_method": "cash"})
check("backdated Nov posting rejected after close", s == 400 and late.get("success") is False, (s, late))
s, petty_dec = api("post", "/api/petty-cash", {"employee_name": "TEST", "description": "TEST نثرية ديسمبر", "amount": 15,
                  "expense_date": "2026-12-02", "payment_method": "cash"})
check("Dec petty accepted (open period)", s == 200 and petty_dec.get("success"), (s, petty_dec))
s, sale_dec = api("post", "/api/pos-sales", {"cost_center_id": BAZAAR, "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN, "sale_date": "2026-12-05T10:00:00",
             "items": [{"line_type": "item", "item_id": item_id, "quantity": 2, "unit_price": 100}]})
check("Dec sale 230", s == 200 and close(sale_dec.get("total_amount"), 230), (s, sale_dec))
s, dep2 = api("post", f"/api/assets/{asset_id}/depreciate", {"as_of": "2026-12-31"})
check("depreciation Dec delta 1000 (total 2000)", s == 200 and close(dep2.get("posted_delta"), 1000) and close(dep2.get("posted_total"), 2000), (s, dep2))

# --- 4. Dec coherence: CF opening, SCE, BS, ledger ---
s, cf = api("get", "/api/reports/cash-flow?from=2026-12-01&to=2026-12-31")
check("CF Dec opening = Nov closing cash 49670", close(cf.get("opening_cash"), 49670), cf)
check("CF Dec closing = 49885 (49670-15+230)", close(cf.get("closing_cash"), 49885), cf)
s, sce = api("get", "/api/reports/changes-in-equity?from=2026-12-01&to=2026-12-31")
check("SCE Dec opening 49180 (50000-820), net -875, closing 48305",
      close(sce.get("opening_total"), 49180) and close(sce.get("net_income"), -875) and close(sce.get("closing_total"), 48305),
      (sce.get("opening_total"), sce.get("net_income"), sce.get("closing_total")))
check("SCE reconciliation balanced", (sce.get("reconciliation") or {}).get("balanced") is True, sce.get("reconciliation"))
s, bs = api("get", "/api/reports/balance-sheet?as_of=2026-12-31")
check("BS Dec31 assets 60395 = L+E+P (cash49885+inv420+PPE10000+inputVAT90)", close(bs.get("assets_total"), 60395)
      and close(bs.get("liabilities_equity_profit_total"), 60395),
      (bs.get("assets_total"), bs.get("liabilities_equity_profit_total"), bs.get("current_profit")))
s, led = api("get", "/api/reports/ledger?account_code=1110&from=2026-12-01&to=2026-12-31")
acct1110 = (led.get("account") or (led.get("accounts") or [{}])[0])
check("Ledger Dec 1110 opening 49670 closing 49885 reconciled",
      close(acct1110.get("opening_balance"), 49670) and close(acct1110.get("closing_balance"), 49885)
      and acct1110.get("reconciliation") is True, acct1110)
s, dep_rep = api("get", "/api/reports/depreciation?as_of=2026-12-31")
drow = next((r for r in (dep_rep.get("depreciation") or []) if r.get("asset_code") == "CYC-ASSET-1"), {})
check("Depreciation report: posted 2000 book 10000", close(drow.get("posted"), 2000) and close(drow.get("book_value"), 10000), drow)

# --- 5. Transfer audit fix (Instinct QA confirmed defect) ---
s, stores_now = api("get", "/api/stores")
second = next((x for x in stores_now.get("stores", []) if x.get("id") != MAIN), None)
if not second:
    s, sc = api("post", "/api/stores", {"code": "CYC-S2", "name_ar": "مخزن ثانٍ دورة"})
    second = {"id": sc.get("id")}
s, tr = api("post", "/api/internal-transfers", {"item_id": item_id, "quantity": 2, "from_store_id": MAIN,
             "to_store_id": second.get("id"), "notes": "TEST تحويل دورة"})
check("internal transfer created", s == 200 and tr.get("success") and tr.get("id"), (s, tr))
audit_rows = (c.get("/api/audit-log", headers=H).get_json() or {}).get("audit_log") or []
check("FIX: transfer appears in audit log with entity_id",
      any(r.get("entity") == "internal_transfer" and r.get("action") == "create" and str(r.get("entity_id")) == str(tr.get("id")) for r in audit_rows),
      [r for r in audit_rows if "transfer" in str(r.get("entity"))])
s, tr0 = api("post", "/api/internal-transfers", {"item_id": item_id, "quantity": 0, "from_store_id": MAIN, "to_store_id": second.get("id")})
check("zero-qty transfer rejected clearly", s == 400 and tr0.get("success") is False, (s, tr0))

# --- 6. PR export Arabic header fix ---
s, pr_item = api("post", "/api/items", {"sku": "CYC-PRITEM", "name_ar": "صنف طلب دورة", "type": "product",
             "uom": "piece", "standard_cost": 50, "current_cost": 50, "current_stock": 8})
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": BAZAAR,
             "items": [{"item_id": pr_item["id"], "quantity": 4}]})
r = c.get(f"/api/export/purchase-requisition.xlsx?id={pr['id']}", headers=H)
wb = load_workbook(io.BytesIO(r.data)); ws = wb.active
alltxt = " | ".join(str(v) for row in ws.iter_rows(values_only=True) for v in row if v is not None)
check("FIX: PR doc title Arabic-only (no Purchase Requisition English)", ws["A2"].value == "طلب شراء" and "Purchase Requisition" not in alltxt, (ws["A2"].value, alltxt[:200]))

# --- 7. Reverse Dec sale; final coherence ---
s, rev = api("post", f"/api/documents/invoice/{sale_dec['id']}/reverse",
             {"reason": "TEST عكس بيع ديسمبر", "reversal_date": "2026-12-20"})
check("Dec sale reversed via document reversal", s == 200 and rev.get("success"), (s, rev))
check("cash back to 49655 after reversal", close(gl("1110"), 49655), gl("1110"))
tb_all = c.get("/api/reports/trial-balance", headers=H).get_json() or {}
check("TB (all periods) balanced after reversal", tb_all.get("balanced") is True, tb_all.get("balanced"))
s, bs2 = api("get", "/api/reports/balance-sheet?as_of=2026-12-31")
check("BS still balances after reversal", close(bs2.get("assets_total"), bs2.get("liabilities_equity_profit_total")),
      (bs2.get("assets_total"), bs2.get("liabilities_equity_profit_total")))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL ACCOUNTING CYCLE TESTS PASSED")
