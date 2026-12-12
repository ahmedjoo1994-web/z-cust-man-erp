"""Regression suite for Z Cust Man ERP.

Run from the repo root:  python tests/test_regressions.py
Copies app.py + frontend into a temp dir (fresh SQLite DB) and exercises the
flows that previously broke in production:
  - public /api/health must stay minimal (no DB/version/admin info leak)
  - security headers on every response
  - no PostgreSQL boolean/integer comparison patterns in source
    (the `used IN (FALSE, 0)` bug class)
  - opening stock: not doubled + opening journal posted once (backfill idempotent)
  - GRN exclusive VAT: AP gross / inventory net / input VAT split
  - POS room_charge -> receivables; PL revenue is NET (matches GL)
  - spoilage posts an expense journal
  - flash report Excel export (was HTTP 500)
  - forgot-password code flow (wrong code, correct code, reuse)
Exits non-zero on any failure (CI-friendly).
"""
import os
import pathlib
import shutil
import sys
import tempfile
import datetime

ROOT = pathlib.Path(__file__).resolve().parent.parent

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + str(extra)[:160] if extra else ""))
    if not cond:
        fails.append(name)

# --- Static guards (run against the real source) ---
src = (ROOT / "app.py").read_text(encoding="utf-8")
check("no PG boolean/int mix patterns", "IN (FALSE, 0)" not in src and "IN (TRUE, 1)" not in src)
check("no falsy-value bug in _vat_treatment", "t = '' if raw is None" in src)

# --- Fresh copy + import ---
tmp = pathlib.Path(tempfile.mkdtemp(prefix="zcm_test_"))
(tmp / "frontend").mkdir(parents=True)
shutil.copy(ROOT / "app.py", tmp / "app.py")
for _extension in ("document_reversal.py", "financial_statements.py"):
    if (ROOT / _extension).exists():
        shutil.copy(ROOT / _extension, tmp / _extension)
shutil.copy(ROOT / "frontend" / "index.html", tmp / "frontend" / "index.html")
if (ROOT / "frontend" / "sw.js").exists():
    shutil.copy(ROOT / "frontend" / "sw.js", tmp / "frontend" / "sw.js")
os.chdir(tmp)
sys.path.insert(0, str(tmp))
from app import app  # noqa: E402

c = app.test_client()
def login(u, p="admin123"):
    r = c.post("/api/auth/login", json={"username": u, "password": p})
    return (r.get_json() or {}).get("token"), r
def H(u, p="admin123"):
    t, _ = login(u, p)
    return {"Authorization": "Bearer " + t}

# Health + headers
r = c.get("/api/health")
check("public health minimal", r.status_code == 200 and r.get_json() == {"status": "ok"}, r.get_json())
check("security headers present", r.headers.get("X-Content-Type-Options") == "nosniff"
      and r.headers.get("X-Frame-Options") == "SAMEORIGIN"
      and "frame-ancestors 'none'" in (r.headers.get("Content-Security-Policy") or ""))
r = c.get("/api/health/details")
check("health details blocked unauth", r.status_code == 401, r.status_code)

Hadmin = H("admin")
c.put("/api/settings", json={"country_code": "EG"}, headers=Hadmin)
centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=Hadmin).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=Hadmin).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]

def tb_by_code():
    tb = c.get("/api/reports/trial-balance", headers=Hadmin).get_json()
    return {x["code"]: x for x in tb["trial_balance"]}, tb

# Opening stock: not doubled + journal
r = c.post("/api/items", json={"sku": "RG-OPEN", "name_ar": "افتتاحي", "type": "product", "uom": "piece",
             "standard_cost": 20, "current_cost": 20, "current_stock": 5}, headers=Hadmin)
open_id = r.get_json().get("id")
items = {i["id"]: i for i in c.get("/api/items", headers=Hadmin).get_json()["items"]}
check("opening stock not doubled", float(items[open_id]["current_stock"]) == 5, items[open_id]["current_stock"])
tb, _ = tb_by_code()
check("opening journal posted (Dr Inv 100 / Cr Retained 100)",
      abs(float(tb["1310"]["balance_debit"]) - 100) < 0.01 and abs(float(tb["3120"]["balance_credit"]) - 100) < 0.01)
r = c.post("/api/accounting/backfill", json={}, headers=Hadmin)
check("backfill does not double-post opening", r.get_json().get("created", {}).get("opening_inventory", 99) == 0, r.get_json())

# GRN exclusive VAT
excl_id = c.post("/api/items", json={"sku": "RG-EXCL", "name_ar": "غير شامل", "type": "product", "uom": "piece",
                     "standard_cost": 0, "current_cost": 0, "current_stock": 0}, headers=Hadmin).get_json()["id"]
r = c.post("/api/goods-receipts", json={"supplier_name": "S", "store_id": MAIN, "vat_treatment": "exclusive", "vat_rate": 14,
             "items": [{"item_id": excl_id, "quantity_purchase": 10, "unit_cost_purchase": 100, "price_includes_vat": False, "vat_rate": 14}]},
           headers=H("storekeeper"))
check("GRN exclusive ok", r.get_json().get("success") is True, r.get_json())
tb, _ = tb_by_code()
check("exclusive split: VAT 140 / AP 1140", abs(float(tb["1130"]["balance_debit"]) - 140) < 0.01 and abs(float(tb["2110"]["balance_credit"]) - 1140) < 0.01,
      (tb.get("1130"), tb.get("2110")))

# POS room_charge + net revenue in PL (customer is required for room/credit sales)
r = c.post("/api/cost-centers", json={"code": "RGPL", "name_ar": "مركز اختبار", "center_type": "profit", "headcount": 0}, headers=Hadmin)
fxpl_id = r.get_json().get("id")
_rg_cust = c.post("/api/customers", json={"name_ar": "نزيل اختبار", "email": "guest@rg.com"}, headers=Hadmin).get_json()
rg_cust_id = _rg_cust.get("id")
check("customer created", bool(rg_cust_id), _rg_cust)
r = c.post("/api/pos-sales", json={"cost_center_id": fxpl_id, "sale_type": "bazaar", "payment_method": "room_charge",
             "vat_treatment": "inclusive", "vat_rate": 14,
             "items": [{"line_type": "item", "item_id": excl_id, "quantity": 1, "unit_price": 114}]}, headers=Hadmin)
check("room charge without customer rejected", r.status_code == 400, r.status_code)
r = c.post("/api/pos-sales", json={"cost_center_id": fxpl_id, "sale_type": "bazaar", "payment_method": "room_charge", "customer_id": rg_cust_id,
             "vat_treatment": "inclusive", "vat_rate": 14,
             "items": [{"line_type": "item", "item_id": excl_id, "quantity": 1, "unit_price": 114}]}, headers=Hadmin)
check("POS room_charge ok", r.get_json().get("success") is True, r.get_json())
tb, _ = tb_by_code()
check("room charge Dr Guest Receivables (1150) 114", abs(float(tb["1150"]["balance_debit"]) - 114) < 0.01, tb.get("1150"))
pl = c.get("/api/reports/departmental-pl", headers=Hadmin).get_json()
prow = [x for x in pl["departmental_pl"] if x["center_id"] == fxpl_id]
check("PL revenue net = 100 (matches GL)", bool(prow) and float(prow[0]["revenue"]) == 100, prow)

# Spoilage journal
r = c.post("/api/spoilage", json={"item_id": excl_id, "quantity": 1, "reason": "تلف",
             "cost_center_id": centers["RESTAURANT"]["id"]}, headers=H("chef"))
check("spoilage created", r.get_json().get("success") is True, r.get_json())
tb, _ = tb_by_code()
check("spoilage Dr expenses 5130 = 100", abs(float(tb["5130"]["balance_debit"]) - 100) < 0.01, tb.get("5130"))

# GL inventory must tie to physical stock value (seeded demo items start at zero stock)
inv_rep = c.get("/api/reports/inventory-value", headers=Hadmin).get_json()
gl_inv = float(tb["1310"]["balance_debit"]) - float(tb["1310"]["balance_credit"])
check("GL inventory ties to stock value", abs(gl_inv - float(inv_rep.get("total_value", 0))) < 1.0, (gl_inv, inv_rep.get("total_value")))

# Flash export (was 500)
r = c.get("/api/export/flash.xlsx", headers=Hadmin)
check("flash export xlsx", r.status_code == 200 and r.data[:2] == b"PK", r.status_code)

# Forgot-password code flow
r = c.post("/api/auth/register-public", json={"username": "rguser", "password": "first123", "full_name_ar": "مستخدم", "company_name": "منشأة اختبار الانحدار", "email": "rg@test.com", "country_code": "EG"})
assert r.get_json().get("success") is True, r.get_json()
fg_id = r.get_json()["user"]["id"]
# rguser is admin of its own new company - its token generates the code (same-company scope)
code = c.post(f"/api/users/{fg_id}/reset-code", json={}, headers={"Authorization": "Bearer " + r.get_json().get("token")}).get_json().get("code")
check("admin generates reset code", bool(code) and len(code) == 6, code)
r = c.post("/api/auth/reset-password", json={"username": "rguser", "code": "000000", "new_password": "second123"})
check("wrong code rejected", r.status_code == 400, r.status_code)
r = c.post("/api/auth/reset-password", json={"username": "rguser", "code": code, "new_password": "second123"})
check("correct code resets", r.get_json().get("success") is True, r.get_json())
t, r = login("rguser", "second123")
check("login with reset password", r.status_code == 200 and bool(t), r.status_code)

# Item edit / soft-delete (buttons in UI must keep working)
r = c.put(f"/api/items/{excl_id}", json={"name_ar": "صنف معدل", "current_cost": 123}, headers=Hadmin)
check("item edit ok", r.get_json().get("success") is True, r.get_json())
r = c.put(f"/api/items/{excl_id}", json={"name_ar": "صنف معدل جزئياً"}, headers=H("chef"))
check("non-privileged role cannot edit items", r.status_code == 403, r.status_code)
r = c.delete(f"/api/items/{excl_id}", headers=Hadmin)
check("item soft-delete ok", r.get_json().get("success") is True, r.get_json())
ids_after = [i["id"] for i in c.get("/api/items", headers=Hadmin).get_json()["items"]]
check("soft-deleted item leaves list", excl_id not in ids_after)
card = c.get(f"/api/inventory/stock-card/{excl_id}", headers=Hadmin)
check("stock-card history survives soft delete", card.status_code == 200 and len(card.get_json().get("stock_card", [])) >= 1, card.status_code)
# Deleting an item with remaining stock writes its value off (Dr 5130 / Cr 1310),
# so GL inventory keeps tying to the active-items stock value afterwards.
tb2, _tb_full = tb_by_code()
inv_rep2 = c.get("/api/reports/inventory-value", headers=Hadmin).get_json()
gl_inv2 = float(tb2["1310"]["balance_debit"]) - float(tb2["1310"]["balance_credit"])
check("GL ties to stock value after soft-delete write-off", abs(gl_inv2 - float(inv_rep2.get("total_value", 0))) < 1.0, (gl_inv2, inv_rep2.get("total_value")))

# Date-filtered reports (were HTTP 500 from unaliased table references)
r = c.get("/api/reports/departmental-pl?from=2020-01-01&to=2030-01-01", headers=Hadmin)
check("PL with date filter ok", r.status_code == 200 and r.get_json().get("departmental_pl") is not None, r.status_code)
r = c.get("/api/reports/cpor?from=2020-01-01&to=2030-01-01", headers=Hadmin)
check("CPOR with date filter ok", r.status_code == 200 and r.get_json().get("cpor") is not None, r.status_code)

# Spoilage appears in PL + flash (was GL-only)
pl = c.get("/api/reports/departmental-pl?from=2020-01-01&to=2030-01-01", headers=Hadmin).get_json()
spoil_total = sum(float(x.get("spoilage_cost") or 0) for x in pl.get("departmental_pl", []))
check("PL includes spoilage cost", spoil_total >= 100, spoil_total)

# Room charge requires a customer; receivable settles to zero
cust = c.post("/api/customers", json={"name_ar": "نزيل اختبار", "email": "guest@test.com"}, headers=Hadmin).get_json()
cust_id = cust.get("id")
r = c.post("/api/pos-sales", json={"cost_center_id": centers["BAZAAR"]["id"], "sale_type": "bazaar", "payment_method": "room_charge",
             "vat_treatment": "inclusive", "vat_rate": 14,
             "items": [{"line_type": "item", "item_id": excl_id, "quantity": 1, "unit_price": 114}]}, headers=Hadmin)
check("room charge without customer rejected", r.status_code == 400, r.status_code)
r = c.post("/api/pos-sales", json={"cost_center_id": centers["BAZAAR"]["id"], "sale_type": "bazaar", "payment_method": "room_charge", "customer_id": cust_id,
             "vat_treatment": "inclusive", "vat_rate": 14,
             "items": [{"line_type": "item", "item_id": excl_id, "quantity": 1, "unit_price": 114}]}, headers=Hadmin)
check("room charge with customer ok (revives soft-deleted item sale line)", r.get_json().get("success") is True, r.get_json())
rec = c.get("/api/reports/receivables", headers=Hadmin).get_json()
rrow = [x for x in rec.get("receivables", []) if x.get("customer_id") == cust_id]
check("receivable outstanding 114", bool(rrow) and float(rrow[0]["outstanding"]) == 114, rrow)
r = c.post("/api/customer-settlements", json={"customer_id": cust_id, "amount": 114, "payment_method": "bank"}, headers=Hadmin)
check("settlement recorded", r.get_json().get("success") is True, r.get_json())
rec = c.get("/api/reports/receivables", headers=Hadmin).get_json()
rrow = [x for x in rec.get("receivables", []) if x.get("customer_id") == cust_id]
check("receivable cleared after settlement", bool(rrow) and float(rrow[0]["outstanding"]) == 0, rrow)

# Recipe soft-delete endpoint
tmp_rec = c.post("/api/recipes", json={"code": "RG-DEL", "name_ar": "وصفة للحذف", "recipe_type": "food", "selling_price": 10}, headers=H("chef")).get_json()
r = c.delete(f"/api/recipes/{tmp_rec.get('id')}", headers=H("chef"))
check("recipe soft-delete ok", r.get_json().get("success") is True, r.get_json())
codes = [x["code"] for x in c.get("/api/recipes", headers=Hadmin).get_json()["recipes"]]
check("deleted recipe leaves list", "RG-DEL" not in codes, codes)

# --- v3.4.6 Export center: every screen pullable as Excel + sendable PR document ---
import io as _io
from openpyxl import load_workbook as _lw

def _xlsx_ok(r):
    if r.status_code != 200 or r.data[:2] != b"PK":
        return None
    try:
        return _lw(_io.BytesIO(r.data))
    except Exception:
        return None

def _wb_text(wb):
    parts = []
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            parts.extend(str(v) for v in row if v is not None)
    return " | ".join(parts)

pr_item_id = c.post("/api/items", json={"sku": "RG-PRITEM", "name_ar": "صنف طلب الشراء", "type": "product", "uom": "piece",
                            "standard_cost": 50, "current_cost": 50, "current_stock": 8}, headers=Hadmin).get_json()["id"]
r = c.post("/api/purchase-requisitions", json={"beneficiary_center_id": centers["BAZAAR"]["id"],
             "items": [{"item_id": pr_item_id, "quantity": 4}]}, headers=Hadmin)
prj = r.get_json()
check("PR created for export test", prj.get("success") is True and bool(prj.get("pr_number")), prj)
pr_id = prj.get("id"); pr_number = prj.get("pr_number") or ""
r = c.get(f"/api/export/purchase-requisition.xlsx?id={pr_id}", headers=Hadmin)
wb = _xlsx_ok(r)
check("single PR Excel pulls (200 xlsx)", wb is not None, r.status_code)
if wb:
    txt = _wb_text(wb)
    check("PR document contains number + grand total 200", pr_number in txt and "200" in txt, txt[:200])
    check("PR document has approvals sheet", "الاعتمادات" in wb.sheetnames, wb.sheetnames)
r = c.get("/api/export/purchase-requisition.xlsx", headers=Hadmin)
check("PR export without id rejected 400", r.status_code == 400, r.status_code)
r = c.get("/api/export/purchase-requisition.xlsx?id=999999", headers=Hadmin)
check("PR export unknown id 404", r.status_code == 404, r.status_code)
r = c.get("/api/export/purchase-requisition.xlsx?id=" + str(pr_id))
check("PR export unauth 401", r.status_code == 401, r.status_code)
r = c.get("/api/export/purchase-requisitions.xlsx", headers=Hadmin)
wb = _xlsx_ok(r)
check("all PRs Excel pulls with PR number", wb is not None and pr_number in _wb_text(wb), r.status_code)
for _kind, _qs in [
    ("departmental-pl", "?from=2026-01-01&to=2026-12-31"),
    ("cpor", "?from=2026-01-01&to=2026-12-31"),
    ("variance", "?from=2026-01-01&to=2026-12-31"),
    ("trial-balance", "?from=2026-01-01&to=2026-12-31"),
    ("balance-sheet", "?as_of=2026-12-31"),
    ("cash-flow", "?from=2026-01-01&to=2026-12-31"),
    ("cost-summary", ""), ("inventory-value", ""), ("depreciation", "?as_of=2026-12-31"),
    ("receivables", ""), ("payables", ""), ("pos-sales", ""),
    ("stock-card", f"?item_id={pr_item_id}"),
    ("items", ""), ("recipes-cost", ""), ("flash", "?date=2026-12-06"), ("vat", "?period=2026-12"),
]:
    r = c.get(f"/api/export/{_kind}.xlsx{_qs}", headers=Hadmin)
    check(f"export {_kind} pulls xlsx", r.status_code == 200 and r.data[:2] == b"PK", (r.status_code, r.data[:40]))

# --- v3.4.7 Bulk items import: >1000 rows, Arabic headers, re-import never doubles stock ---
from openpyxl import Workbook as _WB
_wb = _WB(); _ws = _wb.active
_ws.append(["كود الصنف", "اسم الصنف", "الوحدة", "الرصيد الحالي", "التكلفة", "المجموعة"])
for _i in range(1, 1201):
    _ws.append([f"BULK-{_i:05d}", f"صنف جملة {_i}", "قطعة", 2 if _i <= 100 else 0, 10, "جملة"])
_ws.append(["BULK-BAD", None, "قطعة", 0, 5, "جملة"])
_bbuf = _io.BytesIO(); _wb.save(_bbuf); _payload = _bbuf.getvalue()
def _up_file():
    return c.post("/api/import/items/file", data={"file": (_io.BytesIO(_payload), "bulk.xlsx")}, headers=Hadmin, content_type="multipart/form-data")
_r = c.post("/api/import/preview", data={"file": (_io.BytesIO(_payload), "bulk.xlsx"), "kind": "items"}, headers=Hadmin, content_type="multipart/form-data")
_pj = _r.get_json()
check("bulk preview sees all 1201 rows (no 1000 cap)", _pj.get("total") == 1201 and _pj.get("errors_count") == 1, (_pj.get("total"), _pj.get("errors_count")))
_r = _up_file(); _j = _r.get_json()
check("bulk file import inserts 1200", _r.status_code == 200 and _j.get("inserted") == 1200 and _j.get("openings") == 100, _j)
_bulk_items = [i for i in c.get("/api/items", headers=Hadmin).get_json()["items"] if str(i.get("sku", "")).startswith("BULK-")]
check("bulk items present with opening stock", len(_bulk_items) == 1200 and sum(float(i["current_stock"] or 0) for i in _bulk_items) == 200, len(_bulk_items))
_r = _up_file(); _j2 = _r.get_json()
check("bulk re-import updates only (no double stock)", _j2.get("inserted") == 0 and _j2.get("updated") == 1200, _j2)
_bulk_items = [i for i in c.get("/api/items", headers=Hadmin).get_json()["items"] if str(i.get("sku", "")).startswith("BULK-")]
check("stock sum unchanged after re-import", sum(float(i["current_stock"] or 0) for i in _bulk_items) == 200, sum(float(i["current_stock"] or 0) for i in _bulk_items))

# --- v3.4.8 Platform owner: new-company notification, 45-day trial, paid activation, suspension ---
import sqlite3 as _sq3
_fe_src = (ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
check("platform UI present (owner section + banner)", 'id="platform"' in _fe_src and "د" + "ارة المنصة (المالك)" in _fe_src and "renderTrialBanner" in _fe_src)
_r = c.post("/api/auth/register-public", json={"company_name": "منشأة المنصة اختبار", "full_name_ar": "مالك المنصة التجريبي",
             "username": "rgplat", "password": "plat1234", "email": "plat@rg.com", "country_code": "EG"})
_pj = _r.get_json()
check("new company starts on 45-day trial", _pj.get("success") is True and _pj.get("plan") == "trial" and bool(_pj.get("trial_ends_at")), _pj)
plat_company_id = _pj.get("company_id")
ptok = _pj.get("token")
PH = {"Authorization": "Bearer " + ptok} if ptok else {}
_r = c.get("/api/auth/me", headers=Hadmin)
check("main admin is platform owner", _r.get_json().get("user", {}).get("is_platform_owner") is True, _r.get_json().get("user", {}).get("is_platform_owner"))
_r = c.get("/api/auth/me", headers=PH)
check("tenant is NOT platform owner + sees trial", _r.get_json().get("user", {}).get("is_platform_owner") is False and (_r.get_json().get("user", {}).get("subscription") or {}).get("effective") == "trial", _r.get_json())
_r = c.get("/api/platform/companies", headers=Hadmin)
_pcompanies = _r.get_json().get("companies", []) if _r.status_code == 200 else []
_prow = next((x for x in _pcompanies if x.get("id") == plat_company_id), {})
check("owner lists new company with trial info", _r.status_code == 200 and _prow.get("effective") == "trial" and _prow.get("owner_email") == "plat@rg.com" and (_prow.get("days_left") or 0) >= 44, (_r.status_code, _prow))
check("owner company flagged main/owner", any(x.get("is_main") and x.get("effective") == "owner" for x in _pcompanies), _pcompanies[:1])
_r = c.get("/api/platform/companies", headers=PH)
check("tenant admin blocked from platform API", _r.status_code == 403, _r.status_code)
_r = c.get("/api/platform/companies", headers=H("gm"))
check("non-owner gm blocked from platform API", _r.status_code == 403, _r.status_code)
_r = c.get("/api/platform/notifications", headers=Hadmin)
_nlist = _r.get_json().get("notifications", [])
check("owner notified of new registration", _r.status_code == 200 and any("منشأة المنصة اختبار" in (n.get("title") or "") for n in _nlist) and (_r.get_json().get("unread_count") or 0) >= 1, _r.get_json().get("unread_count"))
_unread_id = next((n["id"] for n in _nlist if not n.get("is_read")), None)
if _unread_id:
    _before = c.get("/api/platform/notifications", headers=Hadmin).get_json().get("unread_count")
    c.post(f"/api/platform/notifications/{_unread_id}/read", json={}, headers=Hadmin)
    _after = c.get("/api/platform/notifications", headers=Hadmin).get_json().get("unread_count")
    check("mark notification read decrements unread", _after == _before - 1, (_before, _after))
_r = c.put(f"/api/platform/companies/1/subscription", json={"action": "suspend"}, headers=Hadmin)
check("owner company cannot be modified (400)", _r.status_code == 400, _r.status_code)
# Extend trial: +45 days from current trial end
_end1 = _prow.get("trial_ends_at")
_r = c.put(f"/api/platform/companies/{plat_company_id}/subscription", json={"action": "extend_trial", "days": 45}, headers=Hadmin)
check("owner extends trial", _r.get_json().get("success") is True, _r.get_json())
_row2 = next((x for x in c.get("/api/platform/companies", headers=Hadmin).get_json()["companies"] if x.get("id") == plat_company_id), {})
import datetime as _dtime
check("trial end moved +45d", _end1 and _row2.get("trial_ends_at") and (_dtime.date.fromisoformat(_row2["trial_ends_at"]) - _dtime.date.fromisoformat(_end1)).days == 45, (_end1, _row2.get("trial_ends_at")))
# Force trial expiry in DB -> login must be blocked
_dbp = str(tmp / "erp_taklif.db")
_conn = _sq3.connect(_dbp)
_conn.execute("UPDATE companies SET trial_ends_at = '2020-01-01' WHERE id = ?", (plat_company_id,))
_conn.commit(); _conn.close()
_r = c.post("/api/auth/login", json={"username": "rgplat", "password": "plat1234"})
check("expired trial blocks login (403)", _r.status_code == 403 and (_r.get_json() or {}).get("code") == "trial_expired", (_r.status_code, _r.get_json()))
# Activate paid (1 month) -> login works again
_r = c.put(f"/api/platform/companies/{plat_company_id}/subscription", json={"action": "activate_paid", "months": 1}, headers=Hadmin)
check("owner activates paid month", _r.get_json().get("success") is True, _r.get_json())
_t2, _r2 = login("rgplat", "plat1234")
check("paid company can log in", _r2.status_code == 200 and bool(_t2), _r2.status_code)
# Suspend -> blocked; unsuspend -> works
c.put(f"/api/platform/companies/{plat_company_id}/subscription", json={"action": "suspend"}, headers=Hadmin)
_r = c.post("/api/auth/login", json={"username": "rgplat", "password": "plat1234"})
check("suspended company blocked (403)", _r.status_code == 403 and (_r.get_json() or {}).get("code") == "suspended", (_r.status_code, _r.get_json()))
c.put(f"/api/platform/companies/{plat_company_id}/subscription", json={"action": "unsuspend"}, headers=Hadmin)
_t3, _r3 = login("rgplat", "plat1234")
check("unsuspended company logs in again", _r3.status_code == 200 and bool(_t3), _r3.status_code)

# v3.4.9 Trial reminders: cron-secret auth, milestone at 2 days left, same-day dedupe, owner notification
_wf = (ROOT / ".github" / "workflows" / "trial-reminders.yml").read_text(encoding="utf-8")
check("daily reminders workflow exists", "trial-reminders/run" in _wf and "CRON_SECRET" in _wf)
_conn = _sq3.connect(_dbp)
_conn.execute("UPDATE companies SET plan = 'trial', trial_ends_at = ?, paid_until = NULL, last_reminder_sent = NULL WHERE id = ?",
              ((_dtime.date.today() + _dtime.timedelta(days=2)).isoformat(), plat_company_id))
_conn.commit(); _conn.close()
os.environ["CRON_SECRET"] = "rg-test-secret"
_r = c.post("/api/platform/trial-reminders/run", json={})
check("reminders without secret rejected", _r.status_code == 403, _r.status_code)
_r = c.post("/api/platform/trial-reminders/run", json={}, headers={"X-Cron-Secret": "wrong"})
check("reminders with wrong secret rejected", _r.status_code == 403, _r.status_code)
_r = c.post("/api/platform/trial-reminders/run", json={}, headers={"X-Cron-Secret": "rg-test-secret"})
check("reminders run with cron secret", _r.status_code == 200 and (_r.get_json().get("reminded") or 0) >= 1, _r.get_json())
_r = c.post("/api/platform/trial-reminders/run", json={}, headers={"X-Cron-Secret": "rg-test-secret"})
check("reminders deduped same day", _r.get_json().get("reminded") == 0, _r.get_json())
_r = c.post("/api/platform/trial-reminders/run", json={}, headers=Hadmin)
check("reminders also allowed for platform owner token", _r.status_code == 200, _r.status_code)
_nl = c.get("/api/platform/notifications", headers=Hadmin).get_json().get("notifications", [])
check("trial reminder notification recorded", any((n.get("type") == "trial_reminder") for n in _nl), len(_nl))
_r = c.get("/api/platform/companies", headers=Hadmin)
check("companies response reports smtp state", "smtp_configured" in (_r.get_json() or {}), list((_r.get_json() or {}).keys())[:8])
_r = c.post("/api/platform/test-email", json={"to": "owner@test.com"}, headers=H("gm"))
check("test-email blocked for non-owner (403)", _r.status_code == 403, _r.status_code)
_r = c.post("/api/platform/test-email", json={"to": "owner@test.com"}, headers=Hadmin)
check("test-email owner path reports unsent without SMTP", _r.status_code == 200 and _r.get_json().get("sent") is False and _r.get_json().get("smtp_configured") is False and "error" in (_r.get_json() or {}), _r.get_json())
check("test-email UI present", "plat-test-email-to" in _fe_src)
check("brevo https transport present (Render blocks SMTP ports)", "api.brevo.com" in (ROOT / "app.py").read_text(encoding="utf-8"))
del os.environ["CRON_SECRET"]

# v3.4.18 review fixes
check("danger toast uses red X not green check", "fa-circle-xmark text-red-500" in _fe_src)
check("PL clears stale + shows loading + spoilage totals", "جارٍ التحميل..." in _fe_src and "spoilage_total" in _fe_src and "spoilage_not_in_profit_centers" in _fe_src)
check("flash auto opens current day", "loadFlash(true)" in _fe_src)
check("customer save waits for meta ready", 'id="cust-save-btn" type="submit" disabled' in _fe_src and "_metaOk" in _fe_src)
_r = c.post("/api/goods-receipts", json={"supplier_name": "ZERO-S", "store_id": MAIN, "vat_treatment": "exempt",
             "items": [{"item_id": excl_id, "quantity_purchase": 0, "unit_cost_purchase": 100}]}, headers=H("storekeeper"))
check("GRN rejects zero quantity server-side (Arabic message)", _r.status_code == 400 and "الكمية يجب أن تكون أكبر من صفر" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.post("/api/goods-receipts", json={"supplier_name": "ZERO-S", "store_id": MAIN, "vat_treatment": "exempt",
             "items": [{"item_id": excl_id, "quantity_purchase": -1, "unit_cost_purchase": 100}]}, headers=H("storekeeper"))
check("GRN rejects negative quantity server-side (Arabic message)", _r.status_code == 400 and "الكمية يجب أن تكون أكبر من صفر" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))

# Multi-tenant isolation: a newly registered company starts CLEAN and cannot see main data
r = c.post("/api/auth/register-public", json={"company_name": "منشأة اختبار العزل", "full_name_ar": "مالك مستقل",
             "username": "rgtenant", "password": "tenant123", "email": "tenant@rg.com", "country_code": "EG"})
tj = r.get_json()
check("tenant registration creates own company", tj.get("success") is True and (tj.get("user") or {}).get("role") == "admin" and tj.get("company_id") not in (None, 1), tj)
ttok = tj.get("token")
TH = {"Authorization": "Bearer " + ttok}
t_items = c.get("/api/items", headers=TH).get_json().get("items", [])
check("tenant starts with zero items", t_items == [], len(t_items))
t_centers = c.get("/api/cost-centers", headers=TH).get_json().get("centers", [])
check("tenant gets standard centers", len(t_centers) == 13, len(t_centers))
r = c.post("/api/items", json={"sku": "RG-EXCL", "name_ar": "نفس كود الشركة الرئيسية", "type": "product", "uom": "piece",
             "standard_cost": 100, "current_cost": 100, "current_stock": 0}, headers=TH)
check("same SKU allowed in tenant (per-company unique)", r.get_json().get("success") is True, r.get_json())
r = c.post("/api/items", json={"sku": "TEN-ONLY", "name_ar": "صنف خاص بالمستأجر", "type": "product", "uom": "piece",
             "standard_cost": 5, "current_cost": 5, "current_stock": 0}, headers=TH)
check("tenant creates own item", r.get_json().get("success") is True, r.get_json())
main_skus = [i.get("sku") for i in c.get("/api/items", headers=Hadmin).get_json()["items"]]
check("main company cannot see tenant item", "TEN-ONLY" not in main_skus, main_skus[:5])
r = c.get(f"/api/export/purchase-requisition.xlsx?id={pr_id}", headers=TH)
check("tenant cannot export another company's PR (404)", r.status_code == 404, r.status_code)

# Credit limit enforced at sale time
lim = c.post("/api/customers", json={"name_ar": "عميل حد", "email": "lim@test.com", "credit_limit": 100}, headers=Hadmin).get_json()
lim_id = lim.get("id")
def _credit_sale(amount):
    return c.post("/api/pos-sales", json={"cost_center_id": centers["BAZAAR"]["id"], "sale_type": "bazaar", "payment_method": "credit", "customer_id": lim_id,
                  "vat_treatment": "exempt", "items": [{"line_type": "item", "item_id": excl_id, "quantity": 1, "unit_price": amount}]}, headers=Hadmin)
check("credit sale within limit ok", _credit_sale(60).get_json().get("success") is True)
r = _credit_sale(60)
check("credit sale over limit rejected", r.status_code == 400, r.get_json())
c.post("/api/customer-settlements", json={"customer_id": lim_id, "amount": 60, "payment_method": "bank"}, headers=Hadmin)
check("credit sale ok again after settlement", _credit_sale(60).get_json().get("success") is True)

# Spoilage: flash and P&L use the same GL source (incl. deleted-item write-offs)
import datetime as _dt
_today = _dt.date.today().isoformat()
_pl = c.get(f"/api/reports/departmental-pl?from={_today}&to={_today}", headers=Hadmin).get_json()
_pl_sp = round(float(_pl.get("spoilage_total") or 0), 2)
_fl = c.get(f"/api/reports/flash?date={_today}", headers=Hadmin).get_json()
check("flash spoilage equals P&L spoilage", abs(float(_fl.get("spoilage_cost") or 0) - _pl_sp) < 0.01, (_fl.get("spoilage_cost"), _pl_sp))

# Dashboard stats: one light aggregates call (no full-list downloads), all date inputs ar-EG
import re as _re2
_date_tags = _re2.findall(r'<input[^>]*type="date"[^>]*>', _fe_src)
check("all date inputs have ar-EG lang", len(_date_tags) >= 19 and all('lang="ar-EG"' in t for t in _date_tags), len(_date_tags))
_r = c.get("/api/dashboard/stats", headers=Hadmin)
_sj = _r.get_json() or {}
_items_now = c.get("/api/items", headers=Hadmin).get_json().get("items", [])
check("dashboard stats ok + counts match items list", _r.status_code == 200 and _sj.get("items_count") == len(_items_now) and isinstance(_sj.get("orders_count"), int) and isinstance(_sj.get("recent_movements"), list) and len(_sj.get("recent_movements", [])) <= 5, {k: _sj.get(k) for k in ("items_count", "orders_count")})
_r = c.get("/api/ping-db")
check("ping-db public ok", _r.status_code == 200 and _r.get_json() == {"status": "ok"}, (_r.status_code, _r.get_json()))
_r = c.get("/sw.js")
check("service worker served with root scope", _r.status_code == 200 and "zcm-shell" in _r.get_data(as_text=True) and _r.headers.get("Service-Worker-Allowed") == "/", _r.status_code)
check("service worker cache version bumped for updated shell", "zcm-shell-v76" in _r.get_data(as_text=True))
check("no tailwind CDN runtime or jsPDF in frontend", "cdn.tailwindcss.com" not in _fe_src and "jspdf.umd" not in _fe_src)
_sw_src = (ROOT / "frontend" / "sw.js").read_text(encoding="utf-8")
check("SW same-origin only (CDN loads unaffected)", "url.origin !== self.location.origin" in _sw_src and "startsWith('/api/')" in _sw_src)
check("SW serves HTML network-first so new UI appears immediately", "mode === 'navigate'" in _sw_src and "text/html" in _sw_src and "cache.put(url.href" in _sw_src)

# --- Login review regression checks (v3.4.19) ---
check("registration email labeled required + placeholder corrected", "البريد الإلكتروني (مطلوب)" in _fe_src and "(اختياري)</label>\n                        <input id=\"reg-email\"" not in _fe_src)
check("fetchAPI preserves auth + custom headers", "...options,\n                headers" in _fe_src)
check("subscription expiry returns to login with reason", "subscriptionBlocked" in _fe_src and "logout(true);" in _fe_src and "blockedMessage" in _fe_src)

# Malformed login requests must be clean JSON 400, never 415/500
_r = c.post("/api/auth/login")
check("login no JSON -> JSON 400", _r.status_code == 400 and (_r.get_json() or {}).get("success") is False, (_r.status_code, _r.get_data(as_text=True)[:120]))
_r = c.post("/api/auth/login", data="not-json", content_type="application/json")
check("login malformed JSON -> JSON 400", _r.status_code == 400 and (_r.get_json() or {}).get("success") is False, (_r.status_code, _r.get_data(as_text=True)[:120]))
_r = c.post("/api/auth/login", json=[])
check("login wrong JSON type -> JSON 400", _r.status_code == 400 and (_r.get_json() or {}).get("success") is False, (_r.status_code, _r.get_json()))
_r = c.post("/api/auth/login", json={"username": "admin", "password": None})
check("login invalid field types -> JSON 400", _r.status_code == 400, (_r.status_code, _r.get_json()))

# Existing tokens are re-checked against current DB state
_suffix = "loginsec"
_r = c.post("/api/auth/register-public", json={"company_name": "شركة فحص الدخول", "full_name_ar": "مالك الدخول",
             "username": _suffix, "password": "secret123", "email": "loginsec@test.com", "country_code": "EG"})
assert _r.get_json().get("success") is True, _r.get_json()
_login_company = _r.get_json()["company_id"]
_login_user = _r.get_json()["user"]["id"]
_login_tok = _r.get_json()["token"]
LH = {"Authorization": "Bearer " + _login_tok}
check("fresh registered user can use token", c.get("/api/items", headers=LH).status_code == 200)

_db_file = tmp / "erp_taklif.db"
def _login_sql(stmt, params=()):
    _conn = sqlite3.connect(_db_file); _conn.execute(stmt, params); _conn.commit(); _conn.close()

import sqlite3
_login_sql("UPDATE users SET is_active = 0 WHERE id = ?", (_login_user,))
check("inactive user's existing token blocked", c.get("/api/items", headers=LH).status_code == 401)
check("inactive user cannot login again", c.post("/api/auth/login", json={"username": _suffix, "password": "secret123"}).status_code == 401)
_login_sql("UPDATE users SET is_active = 1 WHERE id = ?", (_login_user,))
check("re-activated user can login again", c.post("/api/auth/login", json={"username": _suffix, "password": "secret123"}).status_code == 200)

_login_sql("UPDATE users SET role = 'user' WHERE id = ?", (_login_user,))
check("demoted role takes effect immediately", c.get("/api/users", headers=LH).status_code == 403)
_login_sql("UPDATE users SET role = 'admin' WHERE id = ?", (_login_user,))
check("restored role takes effect immediately", c.get("/api/users", headers=LH).status_code == 200)

_login_sql("UPDATE companies SET suspended = 1 WHERE id = ?", (_login_company,))
check("suspended company existing token blocked", c.get("/api/items", headers=LH).status_code == 403)
check("suspended company re-login blocked", c.post("/api/auth/login", json={"username": _suffix, "password": "secret123"}).status_code == 403)
_login_sql("UPDATE companies SET suspended = 0 WHERE id = ?", (_login_company,))

# --- v3.4.20 Platform Owner cross-company user reset (every tenant user) ---
check("platform user reset UI present", 'id="plat-users-body"' in _fe_src and 'id="plat-user-search"' in _fe_src
      and "platResetUserPassword" in _fe_src and "platGenerateResetCode" in _fe_src)
_r = c.get("/api/platform/users", headers=LH)
check("platform users blocked for tenant admin", _r.status_code == 403, _r.status_code)
_r = c.post(f"/api/platform/users/{_login_user}/reset-password", json={"new_password": "temp1234"}, headers=LH)
check("platform reset-password blocked for tenant admin", _r.status_code == 403, _r.status_code)
_r = c.post(f"/api/platform/users/{_login_user}/reset-code", json={}, headers=LH)
check("platform reset-code blocked for tenant admin", _r.status_code == 403, _r.status_code)

_r = c.get("/api/platform/users", headers=Hadmin)
check("platform owner lists users across companies", _r.status_code == 200 and any(u.get("id") == _login_user for u in _r.get_json().get("users", [])), _r.status_code)
if _r.status_code == 200:
    _pu = next(u for u in _r.get_json()["users"] if u["id"] == _login_user)
    check("platform listing shows company + role + no secrets", _pu.get("company_id") == _login_company and _pu.get("role") == "admin" and "password_hash" not in _pu, _pu)
    check("platform listing includes main + tenant users", any(u.get("is_main") for u in _r.get_json()["users"]) and any(not u.get("is_main") for u in _r.get_json()["users"]))

_r = c.post(f"/api/platform/users/{_login_user}/reset-password", json={"new_password": "short"}, headers=Hadmin)
check("platform reset-password validates length", _r.status_code == 400, _r.status_code)
_r = c.post(f"/api/platform/users/999999/reset-password", json={"new_password": "temp1234"}, headers=Hadmin)
check("platform reset-password unknown user 404", _r.status_code == 404, _r.status_code)
_r = c.post(f"/api/platform/users/{_login_user}/reset-password", json={"new_password": "temp1234"}, headers=Hadmin)
check("platform owner reset-password cross-company", _r.get_json().get("success") is True and _r.get_json().get("must_change_password") is True, _r.get_json())
_r = c.post("/api/auth/login", json={"username": _suffix, "password": "temp1234"})
check("temporary password can login + must_change flag", _r.status_code == 200 and (_r.get_json().get("user") or {}).get("must_change_password") is True, (_r.status_code, _r.get_json()))
_r = c.post("/api/auth/login", json={"username": _suffix, "password": "secret123"})
check("old password no longer works", _r.status_code == 401, _r.status_code)

_r = c.post(f"/api/platform/users/{_login_user}/reset-code", json={}, headers=Hadmin)
check("platform owner generated 6-digit reset code", _r.status_code == 200 and len(str(_r.get_json().get("code", ""))) == 6 and str(_r.get_json().get("code", "")).isdigit() and _r.get_json().get("expires_minutes") == 30, _r.get_json())
_code = _r.get_json().get("code")
_r = c.post("/api/auth/reset-password", json={"username": _suffix, "code": _code, "new_password": "newsecret123"})
check("generated code resets password without old password", _r.get_json().get("success") is True, _r.get_json())
_r = c.post("/api/auth/login", json={"username": _suffix, "password": "newsecret123"})
check("login after platform reset code", _r.status_code == 200, _r.status_code)

# --- v3.4.28 Platform-owner delete (soft) / restore user ---
check("platform delete-user UI present", "platDeleteUser" in _fe_src and "platRestoreUser" in _fe_src and "fa-trash" in _fe_src)
_r = c.post(f"/api/platform/users/{_login_user}/delete", json={}, headers=LH)
check("platform delete blocked for tenant admin", _r.status_code == 403, _r.status_code)
_r = c.post(f"/api/platform/users/{_login_user}/restore", json={}, headers=LH)
check("platform restore blocked for tenant admin", _r.status_code == 403, _r.status_code)
_owner_id = (c.get("/api/auth/me", headers=Hadmin).get_json() or {}).get("user", {}).get("id")
_r = c.post(f"/api/platform/users/{_owner_id}/delete", json={}, headers=Hadmin)
check("platform sole owner cannot delete own account", _r.status_code == 400 and "مالك المنصة الوحيد" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.post("/api/platform/users/999999/delete", json={}, headers=Hadmin)
check("platform delete unknown user 404", _r.status_code == 404, _r.status_code)
_r = c.post("/api/users", json={"username": "delmeuser", "password": "delme123", "role": "user", "full_name_ar": "مستخدم للحذف"}, headers=LH)
_del_uid = (_r.get_json() or {}).get("user_id") or (_r.get_json() or {}).get("id")
check("tenant admin creates deletable user", _r.get_json().get("success") is True and bool(_del_uid), (_r.status_code, _r.get_json()))
_dt, _dr = login("delmeuser", "delme123")
check("deletable user can login before delete", _dr.status_code == 200 and bool(_dt), _dr.status_code)
_r = c.post(f"/api/platform/users/{_del_uid}/delete", json={}, headers=Hadmin)
check("platform owner soft-deletes user", _r.status_code == 200 and _r.get_json().get("success") is True and _r.get_json().get("is_active") is False, (_r.status_code, _r.get_json()))
_dt, _dr = login("delmeuser", "delme123")
check("deleted user cannot login", _dr.status_code == 401, _dr.status_code)
_r = c.post(f"/api/platform/users/{_del_uid}/restore", json={}, headers=Hadmin)
check("platform owner restores user", _r.status_code == 200 and _r.get_json().get("success") is True and _r.get_json().get("is_active") is True, (_r.status_code, _r.get_json()))
_dt, _dr = login("delmeuser", "delme123")
check("restored user can login again", _dr.status_code == 200 and bool(_dt), _dr.status_code)
_r = c.post(f"/api/platform/users/{_login_user}/delete", json={}, headers=Hadmin)
check("platform owner can delete any user incl. a company's only admin", _r.status_code == 200 and _r.get_json().get("is_active") is False, (_r.status_code, _r.get_json()))
_dt, _dr = login(_suffix, "newsecret123")
check("deleted sole admin cannot login", _dr.status_code == 401, _dr.status_code)
_r = c.post(f"/api/platform/users/{_login_user}/restore", json={}, headers=Hadmin)
check("platform owner restores the deleted sole admin", _r.status_code == 200 and _r.get_json().get("is_active") is True, (_r.status_code, _r.get_json()))
_dt, _dr = login(_suffix, "newsecret123")
check("restored sole admin can login again", _dr.status_code == 200 and bool(_dt), _dr.status_code)
_r = c.put(f"/api/users/{_owner_id}", json={"role": "user"}, headers=Hadmin)
check("sole platform owner cannot be demoted via users endpoint", _r.status_code == 400 and "مالك المنصة الوحيد" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.get("/api/auth/me", headers=Hadmin)
check("platform owner still active after demotion attempt", _r.status_code == 200 and (_r.get_json().get("user") or {}).get("is_platform_owner") is True, _r.status_code)

# --- v3.4.22 Platform-owner welcome messages to new users ---
check("welcome UI present", 'id="plat-welcome-panel"' in _fe_src and 'id="plat-welcome-user"' in _fe_src
      and "sendPlatWelcomeToUser" in _fe_src and "sendPlatWelcomeToNewUsers" in _fe_src
      and "preparePlatWelcome" in _fe_src and "loadPlatWelcomeMessages" in _fe_src
      and 'id="plat-welcome-save-btn"' in _fe_src and "savePlatWelcomeTemplate" in _fe_src
      and "plat-welcome-template-status" in _fe_src and "فيه تعديلات غير محفوظة" in _fe_src)
check("welcome save button is the full-width edit-save button under the message text", "حفظ التعديلات" in _fe_src and _fe_src.index('id="plat-welcome-save-btn"') > _fe_src.index('id="plat-welcome-body"')
      and _fe_src.index('id="plat-welcome-save-btn"') < _fe_src.index('id="plat-welcome-days"'))
check("welcome save button is always clickable", 'id="plat-welcome-save-btn" type="button"' in _fe_src
      and _fe_src.count('oninput="_updatePlatWelcomeTemplateStatus()"') >= 2
      and "saveBtn.disabled = true" not in _fe_src.split("function _updatePlatWelcomeTemplateStatus")[1].split("async function savePlatWelcomeTemplate")[0])
check("platform notifications live in the bell dropdown, not a page block", 'id="plat-notifications-dropdown"' in _fe_src
      and 'id="plat-notifications-list"' in _fe_src and 'id="plat-notifications-unread"' in _fe_src
      and 'onclick="togglePlatNotifications(event)"' in _fe_src and 'id="plat-notifications"' not in _fe_src
      and "function togglePlatNotifications" in _fe_src and "function closePlatNotifications" in _fe_src)
_r = c.get("/api/platform/welcome-messages", headers=LH)
check("welcome log blocked for tenant admin", _r.status_code == 403, _r.status_code)
_r = c.post("/api/platform/welcome-messages/send", json={"target_type": "user", "user_id": _login_user}, headers=LH)
check("welcome send blocked for tenant admin", _r.status_code == 403, _r.status_code)
_r = c.post("/api/platform/welcome-messages/template", json={"subject": "محاولة", "body": "محاولة"}, headers=LH)
check("welcome template save blocked for tenant admin", _r.status_code == 403, _r.status_code)
_r = c.get("/api/platform/welcome-messages", headers=Hadmin)
check("welcome log owner path + default template", _r.status_code == 200 and "smtp_configured" in (_r.get_json() or {})
      and "{name}" in (_r.get_json().get("default_body") or "") and "{company}" in (_r.get_json().get("default_body") or ""), _r.get_json())

_appmod = sys.modules["app"]
_orig_send = _appmod._send_email_diag
_sent_capture = []
def _fake_send(to_email, subject, body):
    _sent_capture.append({"to": to_email, "subject": subject, "body": body})
    if to_email == "tenant@rg.com":
        return False, "forced failure"
    return True, ""
_appmod._send_email_diag = _fake_send
try:
    _r = c.post("/api/platform/welcome-messages/send", json={
        "target_type": "user", "user_id": _login_user,
        "subject": "أهلًا {name} في {company}",
        "body": "مرحبًا {name} — الشركة: {company} — المستخدم: {username} — الدخول: {login_url}"}, headers=Hadmin)
    _wj = _r.get_json() or {}
    check("owner sends welcome to one user", _r.status_code == 200 and _wj.get("sent") is True and (_wj.get("results") or [{}])[0].get("status") == "sent", (_r.status_code, _wj))
    _cap = _sent_capture[-1] if _sent_capture else {}
    check("welcome placeholders rendered", _cap.get("to") == "loginsec@test.com" and "loginsec" in _cap.get("body", "")
          and "شركة فحص الدخول" in _cap.get("body", "") and "http://localhost" in _cap.get("body", ""), _cap)
    _r = c.get("/api/platform/welcome-messages", headers=Hadmin)
    _logs = _r.get_json().get("messages", [])
    check("welcome send recorded without secrets", any(x.get("recipient_email") == "loginsec@test.com" and x.get("status") == "sent" for x in _logs)
          and "password_hash" not in str(_logs) and "newsecret123" not in str(_logs), _logs[:2])

    _r = c.post("/api/platform/welcome-messages/template", json={"subject": "  ", "body": "نص"}, headers=Hadmin)
    check("welcome template save validates non-empty fields", _r.status_code == 400, (_r.status_code, _r.get_json()))
    _r = c.post("/api/platform/welcome-messages/template", json={
        "subject": "قالب محفوظ — {company}", "body": "نص محفوظ للمستخدم {username} في شركة {company}"}, headers=Hadmin)
    _tj = _r.get_json() or {}
    check("owner saves welcome template", _r.status_code == 200 and _tj.get("success") is True and _tj.get("template_is_custom") is True
          and _tj.get("template_subject") == "قالب محفوظ — {company}", (_r.status_code, _tj))
    _r = c.get("/api/platform/welcome-messages", headers=Hadmin)
    _tj = _r.get_json() or {}
    check("saved welcome template survives reload (next login)", _tj.get("template_is_custom") is True
          and _tj.get("template_subject") == "قالب محفوظ — {company}"
          and _tj.get("template_body") == "نص محفوظ للمستخدم {username} في شركة {company}", (_r.status_code, _tj.get("template_subject")))
    _r = c.post("/api/platform/welcome-messages/send", json={"target_type": "user", "user_id": _login_user}, headers=Hadmin)
    _cap = _sent_capture[-1] if _sent_capture else {}
    check("send without fields uses saved template", (_r.get_json() or {}).get("sent") is True
          and "نص محفوظ للمستخدم loginsec" in _cap.get("body", "") and "شركة فحص الدخول" in _cap.get("subject", ""), (_r.status_code, _cap))

    _r = c.post("/api/platform/welcome-messages/send", json={"target_type": "new_users", "days": 30, "only_without_welcome": True}, headers=Hadmin)
    _wj = _r.get_json() or {}
    _bulk_names = [x.get("username") for x in _wj.get("results", [])]
    check("bulk welcome to new users skips already-welcomed", _r.status_code == 200 and _wj.get("success") is True
          and _suffix not in _bulk_names and (_wj.get("sent_count") or 0) >= 1, (_r.status_code, _wj.get("sent_count"), _wj.get("failed_count"), _bulk_names[:8]))

    _tenant_uid = next((u.get("id") for u in c.get("/api/platform/users", headers=Hadmin).get_json().get("users", []) if u.get("username") == "rgtenant"), None)
    _r = c.post("/api/platform/welcome-messages/send", json={"target_type": "user", "user_id": _tenant_uid}, headers=Hadmin)
    _wj = _r.get_json() or {}
    check("failed welcome recorded + reported", _r.status_code == 200 and _wj.get("sent") is False and _wj.get("failed_count") == 1, (_r.status_code, _wj))
    _r = c.get("/api/platform/welcome-messages", headers=Hadmin)
    check("failed welcome in log", any(x.get("recipient_email") == "tenant@rg.com" and x.get("status") == "failed" for x in _r.get_json().get("messages", [])), _r.status_code)

    _r = c.post("/api/platform/welcome-messages/send", json={"target_type": "new_users", "days": 30, "only_without_welcome": False}, headers=Hadmin)
    check("bulk resend when only_without_welcome is false", _suffix in [x.get("username") for x in (_r.get_json() or {}).get("results", [])], _r.status_code)
finally:
    _appmod._send_email_diag = _orig_send

# --- v3.4.21 duplicate-sale protection + Riyadh business dates + speed guards ---
check("POS submit button disables while saving", 'id="pos-submit-btn" type="submit"' in _fe_src and "submitBtn.disabled = true" in _fe_src and "جاري تنفيذ البيع..." in _fe_src)
check("POS sends idempotency key and reuses it only for exact retry", "idempotency_key: window._posPendingSale.key" in _fe_src and "_pending.payloadKey !== payloadKey" in _fe_src and "expiresAt = Date.now() + 30000" in _fe_src)
check("POS idempotency enforced server-side", "def _pos_idem_existing" in src and "idempotency_keys" in src and "Idempotency-Key" in src)
check("flash defaults to Riyadh date in UI", "_riyadhToday()" in _fe_src and "Asia/Riyadh" in _fe_src and "fd.value = _riyadhToday()" in _fe_src)
check("spoilage + flash default to Riyadh date server-side", "_entry_date = str(data.get('entry_date') or _today_riyadh().isoformat())" in src and "_day = _parse_iso_date(request.args.get('date')) or _today_riyadh()" in src)
check("hot-path indexes created at startup", "idx_pos_sales_company_date" in src and "idx_pos_items_sale" in src and "idx_spoilage_company_date" in src)

_idem_item = c.post("/api/items", json={"sku": "RG-IDEM", "name_ar": "صنف منع التكرار", "type": "product", "uom": "piece",
                                         "standard_cost": 4, "current_cost": 4, "current_stock": 5}, headers=Hadmin).get_json()
_idem_item_id = _idem_item.get("id")
_idem_payload = {"cost_center_id": centers["BAZAAR"]["id"], "sale_type": "bazaar", "payment_method": "cash",
                 "vat_treatment": "exempt", "items": [{"line_type": "item", "item_id": _idem_item_id, "quantity": 1, "unit_price": 10}],
                 "idempotency_key": "rg-pos-idem-001"}
_r1 = c.post("/api/pos-sales", json=_idem_payload, headers=Hadmin)
_j1 = _r1.get_json() or {}
check("idempotent POS first sale succeeds", _r1.status_code == 200 and _j1.get("success") is True and bool(_j1.get("id")), (_r1.status_code, _j1))
_r2 = c.post("/api/pos-sales", json=_idem_payload, headers=Hadmin)
_j2 = _r2.get_json() or {}
check("idempotent POS retry returns same sale", _r2.status_code == 200 and _j2.get("success") is True and _j2.get("duplicate") is True and _j2.get("id") == _j1.get("id"), (_r2.status_code, _j2))
_idem_item_now = next((i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", []) if i.get("id") == _idem_item_id), {})
check("idempotent POS retry does not decrement stock twice", float(_idem_item_now.get("current_stock") or 0) == 4, _idem_item_now.get("current_stock"))
_payload3 = dict(_idem_payload); _payload3["idempotency_key"] = "rg-pos-idem-002"
_r3 = c.post("/api/pos-sales", json=_payload3, headers=Hadmin)
_j3 = _r3.get_json() or {}
check("identical sale with a fresh key inside the window is still a duplicate", _j3.get("success") is True and _j3.get("duplicate") is True and _j3.get("id") == _j1.get("id"), (_r3.status_code, _j3))
_idem_item_now = next((i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", []) if i.get("id") == _idem_item_id), {})
check("fingerprint duplicate does not decrement stock", float(_idem_item_now.get("current_stock") or 0) == 4, _idem_item_now.get("current_stock"))
# After the protection window expires, the same payload is a legitimate new sale.
_login_sql("UPDATE pos_sale_fingerprints SET created_at = datetime('now','-1 minute')")
_r4 = c.post("/api/pos-sales", json=_payload3, headers=Hadmin)
_j4 = _r4.get_json() or {}
check("identical sale creates a new sale after the window expires", _j4.get("success") is True and bool(_j4.get("id")) and _j4.get("id") != _j1.get("id") and not _j4.get("duplicate"), (_r4.status_code, _j4))
_idem_item_now = next((i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", []) if i.get("id") == _idem_item_id), {})
check("post-window sale decrements stock once more", float(_idem_item_now.get("current_stock") or 0) == 3, _idem_item_now.get("current_stock"))

_r = c.post("/api/spoilage", json={"item_id": _idem_item_id, "quantity": 1, "reason": "فحص تاريخ الرياض",
             "cost_center_id": centers["RESTAURANT"]["id"], "entry_date": "2026-12-08"}, headers=Hadmin)
_sp_id = (_r.get_json() or {}).get("id")
_sp_rows = c.get("/api/spoilage", headers=Hadmin).get_json().get("spoilage", [])
_sp_row = next((x for x in _sp_rows if x.get("id") == _sp_id), {})
check("spoilage stores explicit Riyadh business date", _r.get_json().get("success") is True and str(_sp_row.get("entry_date") or "").startswith("2026-12-08"), (_r.status_code, _sp_row.get("entry_date")))

# --- v3.4.23 speed (overview endpoint, parallel/cached frontend loads, indexes) ---
check("reports overview endpoint replaces the call chain in UI", _fe_src.count("/reports/overview") >= 3 and "/reports/monthly-costs" not in _fe_src and "/reports/cost-summary" not in _fe_src)
check("settings load is cached/shared instead of duplicated on login", "_settingsLoaded" in _fe_src and "loadSettings(true)" in _fe_src and "_loadSettingsFresh" in _fe_src)
check("gunicorn serves requests on 4 threads in one process", "--worker-class gthread" in (ROOT / "Procfile").read_text(encoding="utf-8") and "--threads 4" in (ROOT / "render.yaml").read_text(encoding="utf-8"))
check("date indexes for sales/journals/cost entries exist in init", "idx_journals_company_date_ref" in src and "idx_cost_entries_company_date_center" in src and "idx_pos_fp_lookup" in src)
_r = c.get("/api/reports/overview", headers=Hadmin)
_ov = _r.get_json() or {}
_items_active = c.get("/api/items", headers=Hadmin).get_json().get("items", [])
check("reports overview returns combined payload", _r.status_code == 200 and _ov.get("success") is True and isinstance(_ov.get("summary"), list)
      and isinstance(_ov.get("monthly"), list) and isinstance(_ov.get("inventory"), list)
      and _ov.get("items_count") == len(_items_active), (_r.status_code, _ov.get("items_count"), len(_items_active)))

# --- v3.4.23 login: case-insensitive username + Arabic errors ---
check("login page brand is نظام زد كوست", "منصة أعمال متكاملة" in _fe_src and "مرحبًا بعودتك" in _fe_src and "<title>نظام زد كوست" in _fe_src)
check("login page polish present (glass card, field icons, password eye)", "login-card-custom" in _fe_src and "login-field-icon" in _fe_src
      and "togglePasswordVisibility" in _fe_src and "login-submit" in _fe_src and "login-orb" in _fe_src)
check("login form shows inline Arabic errors", 'id="login-error"' in _fe_src and "showLoginError" in _fe_src and "اسم المستخدم أو كلمة المرور غير صحيحة" in _fe_src)
_r = c.post("/api/auth/register-public", json={"company_name": "شركة الأحرف", "full_name_ar": "مختبر الأحرف",
              "username": "MixedUser", "password": "mixed123", "email": "mixed@test.com", "country_code": "EG"})
check("mixed-case user registers", _r.get_json().get("success") is True, _r.status_code)
for _variant in ("mixeduser", "MIXEDUSER", "  MixedUser  "):
    _t, _lr = login(_variant, "mixed123")
    check(f"login accepts username variant {_variant!r}", _lr.status_code == 200 and bool(_t), _lr.status_code)
_r = c.post("/api/auth/login", json={"username": "MIXEDUSER", "password": "wrong-password"})
check("wrong password returns Arabic error", _r.status_code == 401 and "غير صحيحة" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.post("/api/auth/login", json={"username": "mixeduser"})
check("missing password returns Arabic error", _r.status_code == 400 and "اكتب اسم المستخدم" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))

# --- v3.4.30 movements log: server pagination + filters (no more giant page) ---
check("movements pagination UI present", 'id="mov-filter-item"' in _fe_src and 'id="mov-filter-type"' in _fe_src
      and 'id="mov-per-page"' in _fe_src and "function movementsPage" in _fe_src
      and "function applyMovementsFilter" in _fe_src and "function resetMovementsFilter" in _fe_src)
_mv_item = c.post("/api/items", json={"sku": "MV-PAGE-1", "name_ar": "صنف الترقيم", "type": "product", "uom": "piece",
                                       "standard_cost": 10, "current_cost": 10, "current_stock": 0}, headers=Hadmin).get_json()
_mv_item_id = _mv_item.get("id") or _mv_item.get("item_id")
for _i in range(5):
    _r = c.post("/api/inventory/movements", json={"item_id": _mv_item_id, "movement_type": "in", "quantity": _i + 1, "unit_cost": 10, "notes": "pagination"}, headers=Hadmin)
    assert (_r.get_json() or {}).get("success") is True, _r.get_json()
_r = c.post("/api/inventory/movements", json={"item_id": _mv_item_id, "movement_type": "out", "quantity": 1, "unit_cost": 10, "notes": "pagination"}, headers=Hadmin)
assert (_r.get_json() or {}).get("success") is True, _r.get_json()
_mv1 = c.get(f"/api/inventory/movements?item_id={_mv_item_id}&per_page=2&page=1", headers=Hadmin).get_json() or {}
check("movements page 1 is paginated + newest first", _mv1.get("total") == 6 and _mv1.get("pages") == 3 and len(_mv1.get("movements") or []) == 2
      and (_mv1.get("movements") or [{}])[0].get("id", 0) > ((_mv1.get("movements") or [{}, {}])[1].get("id", 0)), _mv1.get("total"))
_mv3 = c.get(f"/api/inventory/movements?item_id={_mv_item_id}&per_page=2&page=3", headers=Hadmin).get_json() or {}
check("movements last page returns remaining rows", len(_mv3.get("movements") or []) == 2 and _mv3.get("page") == 3, _mv3.get("page"))
_mv_in = c.get(f"/api/inventory/movements?item_id={_mv_item_id}&type=in&per_page=200", headers=Hadmin).get_json() or {}
check("movements type filter", _mv_in.get("total") == 5 and all(m.get("movement_type") == "in" for m in (_mv_in.get("movements") or [])), _mv_in.get("total"))
_mv_q = c.get("/api/inventory/movements?q=mv-page&per_page=200", headers=Hadmin).get_json() or {}
check("movements sku search filter (case-insensitive)", (_mv_q.get("total") or 0) >= 6, _mv_q.get("total"))
_mv_clamp = c.get(f"/api/inventory/movements?item_id={_mv_item_id}&per_page=9999", headers=Hadmin).get_json() or {}
check("movements per_page clamped to 200", _mv_clamp.get("per_page") == 200, _mv_clamp.get("per_page"))

# --- v3.4.32 dark/light theme ---
check("theme toggle + persistence + early apply present", 'id="theme-toggle-btn"' in _fe_src and 'id="theme-toggle-login-btn"' in _fe_src and "function toggleTheme" in _fe_src
      and "erp_theme" in _fe_src and "prefers-color-scheme: dark" in _fe_src and "html.dark .bg-white" in _fe_src
      and "html.dark body" in _fe_src and "_applyChartTheme" in _fe_src)

# --- v3.4.31 financial integrity: manual movements post GL, GRN/spoilage idempotent ---
_gi = c.post("/api/items", json={"sku": "IDEM-GRN", "name_ar": "صنف تأكيد الاستلام", "type": "product", "uom": "piece",
                                  "standard_cost": 50, "current_cost": 50, "current_stock": 0}, headers=Hadmin).get_json()
_gi_id = _gi.get("id") or _gi.get("item_id")
_grn_payload = {"supplier_name": "AUDIDEM", "store_id": MAIN, "vat_treatment": "exempt", "vat_rate": 0,
                "idempotency_key": "rg-grn-idem-1",
                "items": [{"item_id": _gi_id, "quantity_purchase": 2, "unit_cost_purchase": 50, "price_includes_vat": True, "vat_rate": 0}]}
_r1 = c.post("/api/goods-receipts", json=_grn_payload, headers=H("storekeeper"))
_j1 = _r1.get_json() or {}
check("GRN first post ok", _r1.status_code == 200 and _j1.get("success") is True and bool(_j1.get("id")), (_r1.status_code, _j1))
_r2 = c.post("/api/goods-receipts", json=_grn_payload, headers=H("storekeeper"))
_j2 = _r2.get_json() or {}
check("GRN retry with same key returns same document", _j2.get("success") is True and _j2.get("duplicate") is True and _j2.get("id") == _j1.get("id"), (_r2.status_code, _j2))
_gi_now = next((i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", []) if i.get("id") == _gi_id), {})
check("GRN retry does not double stock", float(_gi_now.get("current_stock") or 0) == 2, _gi_now.get("current_stock"))

_sp_payload = {"item_id": _gi_id, "quantity": 1, "reason": "فحص تكرار", "store_id": MAIN, "idempotency_key": "rg-sp-idem-1"}
_s1 = c.post("/api/spoilage", json=_sp_payload, headers=H("chef"))
_sj1 = _s1.get_json() or {}
_s2 = c.post("/api/spoilage", json=_sp_payload, headers=H("chef"))
_sj2 = _s2.get_json() or {}
check("spoilage retry with same key returns same document", _sj1.get("success") is True and _sj2.get("duplicate") is True and _sj2.get("id") == _sj1.get("id"), (_sj1, _sj2))
_gi_now = next((i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", []) if i.get("id") == _gi_id), {})
check("spoilage retry does not double-decrement stock", float(_gi_now.get("current_stock") or 0) == 1, _gi_now.get("current_stock"))

_tb_b, _ = tb_by_code()
_inv_b = float(c.get("/api/reports/inventory-value", headers=Hadmin).get_json().get("total_value") or 0)
_gl_b = float(_tb_b["1310"]["balance_debit"]) - float(_tb_b["1310"]["balance_credit"])
_r = c.post("/api/inventory/movements", json={"item_id": _gi_id, "movement_type": "in", "quantity": 2, "unit_cost": 50, "store_id": MAIN}, headers=Hadmin)
check("manual movement IN recorded", (_r.get_json() or {}).get("success") is True, _r.get_json())
_tb_a, _ = tb_by_code()
_inv_a = float(c.get("/api/reports/inventory-value", headers=Hadmin).get_json().get("total_value") or 0)
_gl_a = float(_tb_a["1310"]["balance_debit"]) - float(_tb_a["1310"]["balance_credit"])
check("manual IN posts GL1310 tied to stock value (+100)", abs((_gl_a - _gl_b) - 100) < 0.01 and abs((_inv_a - _inv_b) - 100) < 0.01, (_gl_a - _gl_b, _inv_a - _inv_b))
check("manual IN counterpart is AP 2110 (+100 credit)", abs((float(_tb_a["2110"]["balance_credit"]) - float(_tb_a["2110"]["balance_debit"])) - (float(_tb_b["2110"]["balance_credit"]) - float(_tb_b["2110"]["balance_debit"])) - 100) < 0.01)
_r = c.post("/api/inventory/movements", json={"item_id": _gi_id, "movement_type": "out", "quantity": 1, "unit_cost": 50, "store_id": MAIN, "cost_center_id": centers["BAZAAR"]["id"]}, headers=Hadmin)
check("manual movement OUT recorded", (_r.get_json() or {}).get("success") is True, _r.get_json())
_tb_c, _ = tb_by_code()
_inv_c = float(c.get("/api/reports/inventory-value", headers=Hadmin).get_json().get("total_value") or 0)
_gl_c = float(_tb_c["1310"]["balance_debit"]) - float(_tb_c["1310"]["balance_credit"])
check("manual OUT posts GL1310 tied to stock value (-50)", abs((_gl_c - _gl_a) + 50) < 0.01 and abs((_inv_c - _inv_a) + 50) < 0.01, (_gl_c - _gl_a, _inv_c - _inv_a))
check("manual OUT expensed via 5130 (+50)", abs((float(_tb_c["5130"]["balance_debit"]) - float(_tb_c["5130"]["balance_credit"])) - (float(_tb_a["5130"]["balance_debit"]) - float(_tb_a["5130"]["balance_credit"])) - 50) < 0.01)

# --- Tour 15 follow-ups: petty-cash + asset-purchase GL, resilient first loads ---
check("meta/costs/boms loads retry once and settle independently", "_fetchRetry" in _fe_src and "Promise.allSettled" in _fe_src
      and "_fetchRetry('/cost-entries')" in _fe_src and "_fetchRetry('/boms')" in _fe_src)
check("asset form captures purchase cost, life and date", 'id="asset-cost"' in _fe_src and 'id="asset-life"' in _fe_src
      and 'id="asset-purchase-date"' in _fe_src and "purchase_cost: parseFloat(document.getElementById('asset-cost')" in _fe_src)
check("recipe ingredient add validates selection and surfaces failures", "اختر الصنف أولًا" in _fe_src and "لم يُضف المكوّن، حاول مرة أخرى" in _fe_src)
check("manual journal lines can be removed individually", "function jeRemoveLine" in _fe_src and 'onclick="jeRemoveLine(${i})"' in _fe_src)
check("cash guard confirm wired in supplier-payment + petty forms", "_cashGuardConfirm" in _fe_src and "res.insufficient_cash" in _fe_src and "allow_cash_overdraft" in _fe_src)
check("stock views refresh immediately after operations", "async function refreshStockViews" in _fe_src and _fe_src.count("refreshStockViews()") >= 5)
check("cost accounts load failure surfaces instead of stuck loading", "تعذر تحميل حسابات التكلفة" in _fe_src)
check("work order consume/complete actions wired in UI", "async function workOrderAction" in _fe_src and "صرف الخامات" in _fe_src and "إتمام الإنتاج" in _fe_src)
check("occupancy date required before submit", "تاريخ الإشغال إلزامي — اختر التاريخ قبل التسجيل" in _fe_src and 'id="occ-date" type="date" lang="ar-EG" required' in _fe_src)
check("variance shows sales deductions + spoilage sources", "sales_deduction_qty" in _fe_src and "spoilage_qty" in _fe_src and "خصم مبيعات POS" in _fe_src)
check("departmental P&L shows direct-cost breakdown", "pl-breakdown" in _fe_src and "entry_costs" in _fe_src and "cogs_costs" in _fe_src)
check("audit log displays entity references", "a.entity_id" in _fe_src)
check("hotels phase2 housekeeping/maintenance/tourism/shams wired", "loadHotelPhase2" in _fe_src and "hotelHkAction" in _fe_src and "hotelMaintAction" in _fe_src and "تصدير شموس" in _fe_src and "رسم الإشغال" in _fe_src)
check("hotels phase34 outlets/company-invoices/channel/portal wired", "loadHotelPhase34" in _fe_src and "hotelOutletAction" in _fe_src and "hotelCiGenerate" in _fe_src and "hotelChannelImport" in _fe_src and "/hotels-portal" in _fe_src)
check("internal transfer audited + PR header Arabic + prompt-free modals + BOM form", "'internal_transfer', tid" in src and "ws['A2'] = 'طلب شراء'" in src and "mo-complete-modal" in _fe_src and "hotel-checkin-modal" in _fe_src and "bomAddLine" in _fe_src and "hotelBomCreate" in _fe_src)
check("opening-balance duplicate guard uses LIKE prefix", "opening_balance' AND description LIKE" in (ROOT / "accounting_cycle.py").read_text(encoding="utf-8"))
check("QA2 fixes: occupied rooms + maintenance GL + PR labels + BOM auto-code", "operational_status='occupied'" in (ROOT / "hotels.py").read_text(encoding="utf-8") and "'maintenance_completion'" in src and "'pr_number': 'رقم الطلب'" in src and "_pr_status_label" in src and "BOM-' + Date.now()" in _fe_src)
check("Round3 fixes: GRN prior-purchase guard + package journal split + VAT residual + board params", "_has_prior_purchase" in src and "_alloc_parts" in src and "فواليو فنادق وقيود أخرى (تسوية مع الدفتر)" in src and "(day, day, cid)" in (ROOT / "hotels.py").read_text(encoding="utf-8") and "الإيراد الصافي بعد المرتجعات" in src)
check("PR approval tenant-scoped", "purchase_requisitions WHERE id = {p} AND company_id = {p}" in src)
check("opening-balance audit uses integer journal id (Postgres-safe)", '"opening_balance", "accounting_period", jid' in (ROOT / "accounting_cycle.py").read_text(encoding="utf-8"))
check("system integrity check + login rate limit wired", "/api/admin/system-check" in src and "_login_rate_limited" in src and "loadSystemCheck" in _fe_src)
check("clear-system includes hotel tables", "'hotel_company_invoices','hotel_company_invoice_lines','hotel_company_invoice_payments'" in src and "_purge('hotel_properties'" in src and "_purge('hotel_reservations'" in src)
check("cost entries persist entry_date + ZATCA/payroll/year-close wired", "_entry_day" in src and "zatca-invoice.xml" in src and "pay-salaries" in src and "year-close" in (ROOT / "accounting_cycle.py").read_text(encoding="utf-8") and "customer-statement" in src)
check("professional print shell + sale invoice with QR", "@page{size:A4" in _fe_src and "table-header-group" in _fe_src and "print-color-adjust" in _fe_src and "printSaleInvoice" in _fe_src and "_companyMeta" in _fe_src and "فاتورة مبيعات" in _fe_src)
check("fast loaders: parallel sections + GET cache for meta endpoints", "_CACHEABLE_GET" in _fe_src and "Promise.allSettled([loadMeta(), loadInventoryItems(), loadMovements()])" in _fe_src and "Promise.allSettled([loadHotelBoard(), loadHotelFolios(), loadHotelReport(), loadHotelPhase2(), loadHotelPhase34()])" in _fe_src)
check("sidebar shell + quick search + login split wired", "buildSidebar" in _fe_src and "quickSearchInput" in _fe_src and "_SB_SECTIONS" in _fe_src and "login-side" in _fe_src and "sb-open" in _fe_src)
check("paid plans catalog + platform quick actions/search/filter wired", "PLAN_CATALOG" in src and "set_plan_tier" in src and "plat-plans-grid" in _fe_src and "platAssignPlan" in _fe_src and "renderPlatCompanies" in _fe_src and "platQuickFilter" in _fe_src and "plat-company-search" in _fe_src)
check("final fixes wired: return original-cost restock, CF 1150 operating, room_charge 1150, variance stock column", "reference_type == 'sales_return'" in src and "'1150', '1160', '1210'" in src and "if m == 'room_charge'" in src and "stock_variance" in _fe_src and "_alias_occupancy_row" in src)
check("daily journal labeled + in quick search", "الدفتر اليومي ودفتر الأستاذ" in _fe_src and "'journal', 'fa-book-open', 'الدفتر اليومي'" in _fe_src and "'accounting', 'fa-book-open', 'دفتر الأستاذ'" in _fe_src)
check("independent daily-journal tab wired (post -> GL)", "id=\"journal\"" in _fe_src and "loadJournal" in _fe_src and "djSubmit" in _fe_src and "ترحيل القيد إلى دفتر الأستاذ" in _fe_src and "if (id === 'journal') loadJournal();" in _fe_src)
check("logout always visible on mobile (topbar icon + sidebar footer)", "flex items-center gap-2 px-2.5 sm:px-3 py-2 text-gray-600 hover:bg-red-50" in _fe_src and "hidden sm:flex items-center gap-2 px-3 py-2 text-gray-600" not in _fe_src and "تسجيل الخروج</button>" in _fe_src)
check("v5 fixes wired: folio-linked room_charge, money2 cost rule, inventory reconciliation", "_insert_pos_folio_item" in src and "_resolve_pos_folio" in src and "def _money2" in src and "_inventory_reconciliation" in src and "inventory_gl_difference" in src and "pos-folio" in _fe_src and "report-inventory-recon" in _fe_src)
check("market pack wired: backup manifest+verify, audit filters, backup lifecycle check", "def backup_verify" in src and "backup['manifest']" in src and "audit-filter-entity" in _fe_src and "verifyBackupFile" in _fe_src and "backup_export', 'backup_verify" in src)
check("help+support+legal+zatsa readiness wired", "id=\"help\"" in _fe_src and "loadSupportRequests" in _fe_src and "openLegal" in _fe_src and "set-zatca-status" in _fe_src and "def create_support_request" in src and "support_requests" in src and "بيانات تهيئة زاتكا مكتملة" in src)
check("v90 pack wired: payment requests, snapshots, audit export, indexes, pw8", "def create_payment_request" in src and "def pay_payment_request" in src and "def save_readiness_snapshot" in src and "def export_audit_log_xlsx" in src and "idx_jl_journal" in src and "idx_hfi_folio" in (ROOT / "hotels.py").read_text(encoding="utf-8") and "at least 8 characters" in src and "loadPaymentRequests" in _fe_src and "saveReadinessSnapshot" in _fe_src)
check("print clones sanitized (summary flex rows become meta tables)", "_sanitizeForPrint" in _fe_src and "meta-table" in _fe_src and "_sanitizeForPrint(html)" in _fe_src)

_tb_p0, _ = tb_by_code()
_r = c.post("/api/petty-cash", json={"employee_name": "RG-PETTY", "description": "فحص ترحيل", "amount": 9,
             "cost_center_id": centers["BAZAAR"]["id"], "expense_date": "2026-12-08", "allow_cash_overdraft": True}, headers=Hadmin)
check("petty cash recorded", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))
_tb_p1, _ = tb_by_code()
check("petty cash posts GL Dr5130 / Cr1110 (+9)",
      abs(((float(_tb_p1["5130"]["balance_debit"]) - float(_tb_p1["5130"]["balance_credit"]))
           - (float(_tb_p0["5130"]["balance_debit"]) - float(_tb_p0["5130"]["balance_credit"]))) - 9) < 0.01
      and abs(((float(_tb_p1["1110"]["balance_debit"]) - float(_tb_p1["1110"]["balance_credit"]))
           - (float(_tb_p0["1110"]["balance_debit"]) - float(_tb_p0["1110"]["balance_credit"]))) + 9) < 0.01)

_tb_a0, _ = tb_by_code()
_r = c.post("/api/assets", json={"asset_code": "RG-ASSET-1", "name_ar": "أصل فحص الترحيل", "category": "أخرى",
             "purchase_cost": 500, "purchase_date": "2026-12-08", "useful_life_months": 60,
             "status": "available", "cost_center_id": centers["BAZAAR"]["id"]}, headers=Hadmin)
check("asset with purchase cost recorded", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))
_tb_a1, _ = tb_by_code()
check("asset purchase posts GL Dr1410 / Cr2110 (+500)",
      abs(((float(_tb_a1["1410"]["balance_debit"]) - float(_tb_a1["1410"]["balance_credit"]))
           - (float(_tb_a0["1410"]["balance_debit"]) - float(_tb_a0["1410"]["balance_credit"]))) - 500) < 0.01
      and abs(((float(_tb_a1["2110"]["balance_credit"]) - float(_tb_a1["2110"]["balance_debit"]))
           - (float(_tb_a0["2110"]["balance_credit"]) - float(_tb_a0["2110"]["balance_debit"]))) - 500) < 0.01)

# --- Tour 16: recipe list sync, visible version + SW bump, petty payment method, POS warning ---
check("new recipe is awaited into ingredient list and preselected", "await loadKitchen();" in _fe_src and "_sel.value = res.id" in _fe_src)
check("visible build version matches server version", ">v3.4.90<" in _fe_src and "<!-- Z Cust Man ERP v3.4.90 -->" in _fe_src and "'version': '3.4.90'" in src)
check("service worker cache bumped for this build", "zcm-shell-v76" in (ROOT / "frontend" / "sw.js").read_text(encoding="utf-8"))
check("petty cash form offers bank payment method", 'id="pc-method"' in _fe_src and "payment_method: document.getElementById('pc-method')" in _fe_src)
check("POS warns before selling below cost", "البيع أقل من التكلفة" in _fe_src and "computed_cost" in _fe_src and "below-cost-modal" in _fe_src)
check("inventory header cross-links to new item modal", "showSection('items'); openItemModal();" in _fe_src)
check("first-load loading state until meta is ready", 'id="app-loading"' in _fe_src and "window._metaReady = true" in _fe_src and "جارٍ تحميل بيانات النظام" in _fe_src)
check("trial balance scrolls into view when displayed", "tb-totals')?.closest('.bg-white')?.scrollIntoView" in _fe_src)

# --- Tour 17: manual movement single source, insufficient-stock guard, modal/report wiring ---
check("manual movements go through record_movement (stock+layers)", "movement_id = record_movement(cursor, db_type, current_user['company_id'], item_id, movement_type, quantity, unit_cost" in src)
check("modals load their dropdown data before showing", "await Promise.allSettled([loadMeta(), loadCostAccounts()])" in _fe_src and "const data = await _fetchRetry('/boms');" in _fe_src)
check("reports center has its own trial-balance viewer", 'id="rtb-table-body"' in _fe_src and "async function loadReportsTB" in _fe_src and "loadReportsTB();" in _fe_src)
check("below-cost cancel is not silent", "تم إلغاء البيع — السعر أقل من التكلفة" in _fe_src)

_stock_item = c.post("/api/items", json={"sku": "RG-STOCK1", "name_ar": "صنف فحص المخزون", "type": "product", "uom": "piece",
                                        "standard_cost": 9, "current_cost": 9, "current_stock": 0}, headers=Hadmin).get_json()
_stock_id = _stock_item.get("id") or _stock_item.get("item_id")
_r = c.post("/api/inventory/movements", json={"item_id": _stock_id, "movement_type": "in", "quantity": 5, "unit_cost": 9, "store_id": MAIN}, headers=Hadmin)
check("manual IN recorded (tour17 stock)", (_r.get_json() or {}).get("success") is True, _r.get_json())
_stock_now = next((i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", []) if i.get("id") == _stock_id), {})
check("manual IN updates actual item stock (+5)", float(_stock_now.get("current_stock") or 0) == 5, _stock_now.get("current_stock"))
_conn = sqlite3.connect(_db_file); _layer_qty = _conn.execute("SELECT COALESCE(SUM(qty_remaining),0) FROM inventory_layers WHERE item_id = ?", (_stock_id,)).fetchone()[0]; _conn.close()
check("manual IN creates FIFO layer (+5)", float(_layer_qty) == 5, _layer_qty)
_r = c.post("/api/pos-sales", json={"cost_center_id": centers["BAZAAR"]["id"], "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exempt", "items": [{"line_type": "item", "item_id": _stock_id, "quantity": 6, "unit_price": 12}],
             "idempotency_key": "rg-stock-oob-1"}, headers=Hadmin)
check("sale beyond stock is rejected", _r.status_code == 400 and "المخزون غير كافٍ" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.post("/api/pos-sales", json={"cost_center_id": centers["BAZAAR"]["id"], "sale_type": "bazaar", "payment_method": "cash",
             "vat_treatment": "exempt", "items": [{"line_type": "item", "item_id": _stock_id, "quantity": 1, "unit_price": 12}],
             "idempotency_key": "rg-stock-ok-1"}, headers=Hadmin)
check("sale within stock succeeds", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))
_stock_now = next((i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", []) if i.get("id") == _stock_id), {})
check("sale within stock decrements actual stock (4 left)", float(_stock_now.get("current_stock") or 0) == 4, _stock_now.get("current_stock"))

# --- Tour 18: occupancy requires a unit, cross-section list refresh, styled below-cost modal ---
_r = c.post("/api/occupancy", json={"record_date": "2026-12-08", "occupied_nights": 1, "guests": 1}, headers=Hadmin)
check("occupancy without unit is rejected in Arabic", _r.status_code == 400 and "اختر الوحدة السكنية" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
check("startup purges unit-less occupancy rows", "DELETE FROM occupancy_records WHERE unit_id IS NULL" in src)
check("unit create refreshes meta before housing reload", "await loadMeta(); loadHousing();" in _fe_src)
check("occupancy form guards empty unit in UI", "اختر الوحدة السكنية أولًا — لا يمكن تسجيل إشغال بدون وحدة" in _fe_src)
check("below-cost uses styled modal not native confirm", 'id="below-cost-modal"' in _fe_src and "window._bcResolve = resolve" in _fe_src and "confirm(`تحذير" not in _fe_src)
check("unbalanced journal rejection is Arabic", "القيد غير متوازن" in src)
check("margin toast labels net after tax", "الهامش الصافي بعد الضريبة" in _fe_src)
check("cost account selects show loading placeholder", "جارٍ تحميل حسابات التكلفة" in _fe_src)

# --- Tour 19: proceed button must render (compiled CSS has no bg-amber-600), costs load starts instantly ---
check("below-cost proceed button has explicit background", 'id="bc-proceed" type="button" style="background-color:#d97706"' in _fe_src and ".bg-amber-600{" not in _fe_src)
check("below-cost modal focuses the proceed button on open", "document.getElementById('bc-proceed')?.focus();" in _fe_src)
check("costs load starts accounts (placeholder) before meta", "const _acc = loadCostAccounts();" in _fe_src and "جارٍ تحميل مراكز التكلفة" in _fe_src)

# --- Tour 20: every color utility used in markup exists in the compiled sheet ---
check("emerald utilities compiled (send-to-user button visible)", ".bg-emerald-600{" in _fe_src and ".hover\\:bg-emerald-700:hover" in _fe_src and ".text-emerald-600{" in _fe_src)
check("hover/border utilities compiled", ".hover\\:bg-gray-300:hover" in _fe_src and ".hover\\:bg-white\\/20:hover" in _fe_src and ".hover\\:text-amber-600:hover" in _fe_src and ".border-brand-200{" in _fe_src)
check("movement item selects show loading placeholder", "جارٍ تحميل الأصناف..." in _fe_src)

# --- Tour 21: overlapping occupancy for the same unit is rejected (checkout day allowed) ---
_unit_r = c.post("/api/accommodation-units", json={"code": "RG-U1", "name_ar": "وحدة فحص التداخل", "unit_type": "suite",
                                                   "cost_center_id": centers["RESTAURANT"]["id"], "capacity": 2}, headers=Hadmin)
_unit_id = (_unit_r.get_json() or {}).get("id")
check("unit for overlap test created", bool(_unit_id), (_unit_r.status_code, _unit_r.get_json()))
_r = c.post("/api/occupancy", json={"unit_id": _unit_id, "record_date": "2026-12-08", "occupied_nights": 2, "guests": 1}, headers=Hadmin)
check("first occupancy accepted", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))
_r = c.post("/api/occupancy", json={"unit_id": _unit_id, "record_date": "2026-12-08", "occupied_nights": 2, "guests": 1}, headers=Hadmin)
check("double booking same unit/date rejected in Arabic", _r.status_code == 400 and "محجوزة" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.post("/api/occupancy", json={"unit_id": _unit_id, "record_date": "2026-12-09", "occupied_nights": 1, "guests": 1}, headers=Hadmin)
check("partial overlap rejected", _r.status_code == 400 and "محجوزة" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.post("/api/occupancy", json={"unit_id": _unit_id, "record_date": "2026-12-10", "occupied_nights": 1, "guests": 1}, headers=Hadmin)
check("booking on checkout day accepted", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))

# --- Tour 22: no dead-window empty selects, no English/company-currency startup flash ---
_inv_seg = _fe_src.split("async function loadInventory()")[1].split("async function loadInventoryItems")[0]
check("inventory shows item loading placeholder before meta fetch", "جارٍ تحميل الأصناف..." in _inv_seg)
check("no English company-name flash defaults in UI", ">Z Cust Man ERP<" not in _fe_src and "'Z Cust Man ERP'" not in _fe_src and ">نظام Z Cust Man ERP<" not in _fe_src)
check("currency labels stay hidden until settings arrive", ".curr-symbol,.curr-name{visibility:hidden}" in _fe_src and "el.style.visibility = 'visible'" in _fe_src)
check("failed settings fetch never reveals the dash currency", "if (!data || !data.settings) throw new Error('settings unavailable');" in _fe_src and "CURR.name === '—'" in _fe_src)
check("unit-less occupancy purge backs up before deleting", "INSERT INTO occupancy_records_backup" in src
      and src.index("INSERT INTO occupancy_records_backup") < src.index("DELETE FROM occupancy_records WHERE unit_id IS NULL")
      and "backed up and removed" in src)

# --- Tour 24: movement without an item rejects with an Arabic message (no "Item None not found") ---
_r = c.post("/api/inventory/movements", json={"movement_type": "in", "quantity": 1, "unit_cost": 9}, headers=Hadmin)
check("movement without item rejected in Arabic", _r.status_code == 400 and "اختر الصنف" in (_r.get_json() or {}).get("message", "")
      and "Item None not found" not in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
check("record_movement item errors are Arabic at the source", "Item {item_id} not found" not in src and "اختر الصنف أولًا — لم يتم تحديد صنف" in src)

# --- Instinct v3.4.50: validation, report linkage, reset-code and clean DB errors ---
_v345_item = c.post("/api/items", json={"sku": "V345-VALID", "name_ar": "صنف التحقق", "type": "product", "uom": "piece",
                                        "standard_cost": 1, "current_cost": 1, "current_stock": 0}, headers=Hadmin).get_json()
_v345_id = _v345_item.get("id") or _v345_item.get("item_id")
_r = c.post("/api/inventory/movements", json={"item_id": _v345_id, "movement_type": "in", "quantity": 5, "unit_cost": 1, "store_id": MAIN}, headers=Hadmin)
check("v345 stock fixture", (_r.get_json() or {}).get("success") is True, _r.get_json())
_v345_items = {i["id"]: i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", [])}
_v345_stock = float((_v345_items.get(_v345_id) or {}).get("current_stock") or 0)

def _v345_sale(qty, payment_method="cash", customer_id=None, item_id=None):
    return {"cost_center_id": centers["BAZAAR"]["id"], "sale_type": "bazaar", "payment_method": payment_method,
            "customer_id": customer_id, "vat_treatment": "exempt",
            "items": [{"line_type": "item", "item_id": item_id or _v345_id, "quantity": qty, "unit_price": 10}]}

_r = c.post("/api/pos-sales", json={}, headers=Hadmin)
check("empty POS rejected", _r.status_code == 400 and (_r.get_json() or {}).get("success") is False, (_r.status_code, _r.get_json()))
for _q in (-1, 0, -0.5):
    _r = c.post("/api/pos-sales", json=_v345_sale(_q), headers=Hadmin)
    check(f"POS rejects quantity {_q}", _r.status_code == 400, (_r.status_code, _r.get_json()))
_v345_items = {i["id"]: i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", [])}
check("rejected POS sales do not change stock", float((_v345_items.get(_v345_id) or {}).get("current_stock") or 0) == _v345_stock,
      (_v345_items.get(_v345_id) or {}).get("current_stock"))

_v345_cust = c.post("/api/customers", json={"name_ar": "عميل التحقق", "credit_limit": 0}, headers=Hadmin).get_json().get("id")
_v345_credit_item = c.post("/api/items", json={"sku": "V345-CREDIT", "name_ar": "صنف آجل", "type": "product", "uom": "piece"}, headers=Hadmin).get_json().get("id")
c.post("/api/inventory/movements", json={"item_id": _v345_credit_item, "movement_type": "in", "quantity": 1, "unit_cost": 1, "store_id": MAIN}, headers=Hadmin)
_r = c.post("/api/pos-sales", json=_v345_sale(2, "credit", _v345_cust, _v345_credit_item), headers=Hadmin)
check("credit POS applies same insufficient-stock guard", _r.status_code == 400 and "المخزون غير كافٍ" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))

# A customer cannot receive a settlement larger than the currently outstanding amount.
_v345_settle_item = c.post("/api/items", json={"sku": "V345-SETTLE", "name_ar": "صنف تسوية", "type": "product", "uom": "piece"}, headers=Hadmin).get_json().get("id")
c.post("/api/inventory/movements", json={"item_id": _v345_settle_item, "movement_type": "in", "quantity": 1, "unit_cost": 1, "store_id": MAIN}, headers=Hadmin)
_r = c.post("/api/pos-sales", json=_v345_sale(1, "credit", _v345_cust, _v345_settle_item), headers=Hadmin)
check("v345 credit sale for settlement", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))
_r = c.post("/api/customer-settlements", json={"customer_id": _v345_cust, "amount": 11, "payment_method": "cash"}, headers=Hadmin)
check("settlement cannot exceed outstanding", _r.status_code == 400, (_r.status_code, _r.get_json()))
_r = c.post("/api/customer-settlements", json={"customer_id": _v345_cust, "amount": 4, "payment_method": "cash"}, headers=Hadmin)
check("partial settlement accepted", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))
_r = c.post("/api/customer-settlements", json={"customer_id": _v345_cust, "amount": 7, "payment_method": "cash"}, headers=Hadmin)
check("settlement remaining cap", _r.status_code == 400, (_r.status_code, _r.get_json()))

# Spoilage: required line + positive quantity + actually available stock; rejected calls post nothing.
_v345_spoil = c.post("/api/items", json={"sku": "V345-SPOIL", "name_ar": "صنف هالك", "type": "product", "uom": "piece"}, headers=Hadmin).get_json().get("id")
_r = c.post("/api/spoilage", json={}, headers=Hadmin)
check("empty spoilage rejected", _r.status_code == 400, (_r.status_code, _r.get_json()))
_r = c.post("/api/spoilage", json={"item_id": _v345_spoil, "quantity": 1, "reason": "فحص"}, headers=Hadmin)
check("spoilage on zero stock rejected", _r.status_code == 400 and "المخزون غير كافٍ" in (_r.get_json() or {}).get("message", ""), (_r.status_code, _r.get_json()))
_r = c.post("/api/spoilage", json={"item_id": _v345_spoil, "quantity": -1, "reason": "فحص"}, headers=Hadmin)
check("negative spoilage rejected", _r.status_code == 400, (_r.status_code, _r.get_json()))
_v345_items = {i["id"]: i for i in c.get("/api/items", headers=Hadmin).get_json().get("items", [])}
check("rejected spoilage leaves stock unchanged", float((_v345_items.get(_v345_spoil) or {}).get("current_stock") or 0) == 0, _v345_items.get(_v345_spoil))

# Empty documents are not created.
_grn_before = len(c.get("/api/goods-receipts", headers=Hadmin).get_json().get("goods_receipts", []))
_r = c.post("/api/goods-receipts", json={}, headers=Hadmin)
check("empty GRN rejected", _r.status_code == 400 and (_r.get_json() or {}).get("success") is False, (_r.status_code, _r.get_json()))
_grn_after = len(c.get("/api/goods-receipts", headers=Hadmin).get_json().get("goods_receipts", []))
check("empty GRN creates no record", _grn_after == _grn_before, (_grn_before, _grn_after))
_wo_before = len(c.get("/api/work-orders", headers=Hadmin).get_json().get("work_orders", []))
_r = c.post("/api/work-orders", json={}, headers=Hadmin)
check("empty work order rejected", _r.status_code == 400, (_r.status_code, _r.get_json()))
_wo_after = len(c.get("/api/work-orders", headers=Hadmin).get_json().get("work_orders", []))
check("empty work order creates no record", _wo_after == _wo_before, (_wo_before, _wo_after))

# Clean user-facing DB validation errors.
_r = c.post("/api/items", json={"sku": "V345-VALID", "name_ar": "تكرار", "type": "product", "uom": "piece"}, headers=Hadmin)
_msg = (_r.get_json() or {}).get("message", "")
check("duplicate SKU has clean Arabic message", _r.status_code == 400 and any("\u0600" <= ch <= "\u06ff" for ch in _msg)
      and not any(x in _msg.lower() for x in ("sqlite", "postgres", "unique constraint", "violates", "insert into")), (_r.status_code, _r.get_json()))
_r = c.post("/api/items", json={}, headers=Hadmin)
check("item required fields rejected cleanly", _r.status_code == 400 and any("\u0600" <= ch <= "\u06ff" for ch in (_r.get_json() or {}).get("message", "")), (_r.status_code, _r.get_json()))
_r = c.post("/api/recipes", json={}, headers=Hadmin)
_msg = (_r.get_json() or {}).get("message", "")
check("recipe name rejected cleanly", _r.status_code == 400 and any("\u0600" <= ch <= "\u06ff" for ch in _msg)
      and not any(x in _msg.lower() for x in ("sqlite", "postgres", "not null constraint", "violates", "insert into")), (_r.status_code, _r.get_json()))

# Petty cash belongs to its cost center in departmental P&L.
from app import _today_riyadh  # noqa
_v345_period = _today_riyadh().strftime("%Y-%m")
_v345_center = c.post("/api/cost-centers", json={"code": "V345-PETTY", "name_ar": "مركز نثرية", "center_type": "profit"}, headers=Hadmin).get_json().get("id")
_r = c.post("/api/petty-cash", json={"employee_name": "فحص", "description": "مصروف", "amount": 12,
            "cost_center_id": _v345_center, "expense_date": _today_riyadh().isoformat(), "allow_cash_overdraft": True}, headers=Hadmin)
check("v345 petty cash fixture", (_r.get_json() or {}).get("success") is True, (_r.status_code, _r.get_json()))
_r = c.get(f"/api/reports/departmental-pl?from={_v345_period}-01&to={_v345_period}-31", headers=Hadmin)
_row = next((x for x in (_r.get_json() or {}).get("departmental_pl", []) if x.get("center_id") == _v345_center), None)
check("departmental P&L includes petty cash", bool(_row) and abs(float(_row.get("direct_costs") or 0) - 12) < 0.01, _row or _r.get_json())

# Invalid VAT periods are rejected instead of silently returning empty data.
for _period_bad in ("not-a-period", "2026-13", "2026-00", "2026-02-30", "2026-12-99"):
    _r = c.get("/api/reports/vat?period=" + _period_bad, headers=Hadmin)
    check("VAT rejects invalid period " + _period_bad, _r.status_code == 400 and bool((_r.get_json() or {}).get("message")), (_r.status_code, _r.get_json()))
_r = c.get("/api/reports/vat?from=2026-12-99&to=2026-12-01", headers=Hadmin)
check("VAT rejects invalid date", _r.status_code == 400, (_r.status_code, _r.get_json()))
_r = c.get("/api/reports/vat?from=2026-12-09&to=2026-12-01", headers=Hadmin)
check("VAT rejects reversed range", _r.status_code == 400, (_r.status_code, _r.get_json()))

# Generating a newer reset code does not invalidate an older unused code;
# invalid and expired are different; email can identify the user; 30-minute helper boundary.
_plat = c.get("/api/platform/users", headers=Hadmin).get_json() or {}
_plat_user = next((u for u in _plat.get("users", []) if u.get("username") == "admin"), None)
check("platform owner finds admin reset target", bool(_plat_user), _plat.get("users", [])[:1])
if _plat_user:
    _uid = _plat_user["id"]
    _rc1 = c.post(f"/api/platform/users/{_uid}/reset-code", json={}, headers=Hadmin).get_json() or {}
    _rc2 = c.post(f"/api/platform/users/{_uid}/reset-code", json={}, headers=Hadmin).get_json() or {}
    check("second reset code generated", bool(_rc1.get("code") and _rc2.get("code")), (_rc1, _rc2))
    _r = c.post("/api/auth/reset-password", json={"username": "admin", "code": _rc1.get("code"), "new_password": "newpass1"})
    check("first reset code remains valid after resend", (_r.get_json() or {}).get("success") is True, _r.get_json())
    _r = c.post("/api/auth/reset-password", json={"username": "admin", "code": "not-a-code", "new_password": "newpass2"})
    check("invalid reset code separated from expired", (_r.get_json() or {}).get("message") == "Invalid code", _r.get_json())

from app import _reset_code_expired  # noqa
check("reset code 30-minute boundary helper",
      _reset_code_expired(datetime.datetime.now() + datetime.timedelta(minutes=29)) is False
      and _reset_code_expired(datetime.datetime.now() - datetime.timedelta(minutes=1)) is True
      and _reset_code_expired(datetime.datetime.now() + datetime.timedelta(minutes=31)) is False)
check("reset query accepts email + trimmed username", "LOWER(TRIM(email))" in src and "LOWER(TRIM(username))" in src
      and "data.get('username') or data.get('email')" in src)
check("dark mode + platform owner guards verified",
      "function toggleTheme" in _fe_src and "erp_theme" in _fe_src and "html.dark" in _fe_src
      and "id === 'platform' && !window._isPlatformOwner" in _fe_src)
check("expired session explains login + saved work",
      "انتهت الجلسة أو انتهت صلاحية الدخول" in _fe_src and "عملك المحفوظ على السيرفر لم يُحذف" in _fe_src)
check("sales return empty state + disabled controls",
      'id="return-status"' in _fe_src and "لا توجد مبيعات على الإطلاق" in _fe_src
      and "submit.disabled = !hasAvailable" in _fe_src and "lineSelect.disabled = !hasAvailable" in _fe_src)
check("Saudi/SAR defaults replace Egypt/EGP assumptions",
      'id="set-currency-code" class="w-full p-2 border border-gray-300 rounded-lg bg-white" placeholder="SAR"' in _fe_src
      and 'id="set-currency-name" class="w-full p-2 border border-gray-300 rounded-lg bg-white" placeholder="ريال سعودي"' in _fe_src
      and 'placeholder="EGP"' not in _fe_src and 'placeholder="جنيه مصري"' not in _fe_src
      and "sel.value = 'SA';" in _fe_src and "DEFAULT 'EGP'" not in src)
_doc_reversal_src = (ROOT / "document_reversal.py").read_text(encoding="utf-8")
check("all document types have audited delete + reverse + mandatory reason + permission + period",
      "renderDocumentActions" in _fe_src and "document-action-reason" in _fe_src and "document-action-confirm" in _fe_src
      and "document-action-status" in _fe_src and "submitDocumentAction" in _fe_src
      and "_period_closed" in _doc_reversal_src and "_audit" in _doc_reversal_src
      and "_reason" in _doc_reversal_src)
check("document backend registers every required document type",
      all(('"' + name + '"') in _doc_reversal_src
          for name in ['journal','pos_sale','goods_receipt','purchase_request','sales_return','customer_settlement','supplier_payment','petty_cash','customer_deposit','cost_entry']))
check("document center lists every required document type + POS/GRN sources",
      all(("type:'" + name + "'") in _fe_src for name in ['journal','invoice','purchase','purchase_request','sales_return','customer_settlement','supplier_payment','petty_cash','customer_deposit','cost_entry'])
      and "api:'/pos-sales'" in _fe_src and "api:'/goods-receipts'" in _fe_src)
_financial_statements_src = (ROOT / "financial_statements.py").read_text(encoding="utf-8")
check("income statement + changes in equity period reports + sources + print + Excel",
      "/api/reports/income-statement" in _financial_statements_src
      and "/api/reports/changes-in-equity" in _financial_statements_src
      and "/api/export/income-statement.xlsx" in _financial_statements_src
      and "/api/export/changes-in-equity.xlsx" in _financial_statements_src
      and "sources" in _financial_statements_src and "reconciliation" in _financial_statements_src
      and "income-statement" in _fe_src and "changes-in-equity" in _fe_src and "printElements" in _fe_src
      and "loadIncomeStatement" in _fe_src and "loadChangesInEquity" in _fe_src)
check("document reversal backend routes + shared implementation",
      'app.add_url_rule("/api/documents/<doc_type>/<int:doc_id>/reverse"' in _doc_reversal_src
      and 'app.add_url_rule("/api/documents/<doc_type>/<int:doc_id>"' in _doc_reversal_src
      and "require_roles(*ROLES)" in _doc_reversal_src and '"admin"' in _doc_reversal_src
      and '"general_manager"' in _doc_reversal_src and '"cost_controller"' in _doc_reversal_src
      and 'DOCUMENT_ACTION_ROLES' in _fe_src)
check("dashboard shows selected currency name + symbol without extra language",
      'class="curr-name font-bold"' in _fe_src and 'class="curr-symbol"' in _fe_src
      and 'class="curr-code"' not in _fe_src and "document.querySelectorAll('.curr-code')" not in _fe_src
      and "!CURR.name || CURR.name === '—' ? (CURR.code || CURR.symbol || '—') : CURR.name" in _fe_src)

# --- Owner-authorized test-data cleanup: dry run reports, real run archives + deletes TEST only ---
_cln_item = c.post("/api/items", json={"sku": "TEST-CLN-1", "name_ar": "صنف تنظيف", "type": "product", "uom": "piece",
                                       "standard_cost": 5, "current_cost": 5, "current_stock": 0}, headers=Hadmin).get_json()
_cln_id = _cln_item.get("id") or _cln_item.get("item_id")
_cln_id = _cln_item.get("id") or _cln_item.get("item_id")
_r = c.post("/api/inventory/movements", json={"item_id": _cln_id, "movement_type": "in", "quantity": 2, "unit_cost": 5, "store_id": MAIN}, headers=Hadmin)
check("cleanup fixture movement recorded", (_r.get_json() or {}).get("success") is True, _r.get_json())
_r = c.post("/api/admin/cleanup-test-data", json={"dry_run": True}, headers=Hadmin)
check("cleanup dry run reports TEST scope without deleting", (_r.get_json() or {}).get("success") is True and (_r.get_json() or {}).get("dry_run") is True
      and ((_r.get_json() or {}).get("counts") or {}).get("items", 0) >= 1
      and any(i.get("sku") == "TEST-CLN-1" for i in c.get("/api/items", headers=Hadmin).get_json().get("items", [])), (_r.status_code, (_r.get_json() or {}).get("counts")))
_r = c.post("/api/admin/cleanup-test-data", json={}, headers=Hadmin)
_cl = _r.get_json() or {}
check("cleanup archives and deletes TEST item + movement + GL", _cl.get("success") is True and _cl.get("archived_total", 0) >= 1
      and not any(i.get("sku") == "TEST-CLN-1" for i in c.get("/api/items", headers=Hadmin).get_json().get("items", [])), (_r.status_code, _cl.get("counts")))
check("cleanup keeps GL balanced and real items intact", _cl.get("gl", {}).get("balanced") is True
      and any(i.get("sku") == "RG-STOCK1" for i in c.get("/api/items", headers=Hadmin).get_json().get("items", [])), _cl.get("gl"))
_conn = sqlite3.connect(_db_file); _arch = _conn.execute("SELECT COUNT(*) FROM test_data_archive").fetchone()[0]; _conn.close()
check("cleanup archive rows persisted", _arch >= 1 and _arch == _cl.get("archived_total"), (_arch, _cl.get("archived_total")))
_r = c.post("/api/admin/cleanup-test-data", json={"dry_run": True}, headers=Hadmin)
check("second cleanup dry run finds no TEST items", ((_r.get_json() or {}).get("counts") or {}).get("items", 0) == 0, (_r.status_code, (_r.get_json() or {}).get("counts")))

print()
if fails:
    print("FAILURES:", fails)
    sys.exit(1)
print("ALL REGRESSION TESTS PASSED")

