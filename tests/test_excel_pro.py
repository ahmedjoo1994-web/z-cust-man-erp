"""Professional Excel export: title/subtitle, styled header, banded bordered
rows, number formats, freeze panes, auto-filter, column widths, RTL,
print setup, grand-total rows where safe, Arabic labels for English keys."""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="TEST_excel_pro_"))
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
today = m._today_riyadh().isoformat()

def api(method, path, payload=None, headers=None):
    r = getattr(c, method)(path, json=payload, headers=headers or H)
    return r.status_code, r.get_json() or {}

def get_wb(path):
    r = c.get(path, headers=H)
    assert r.status_code == 200 and r.data[:2] == b"PK", (path, r.status_code)
    return load_workbook(io.BytesIO(r.data))

def header_row(ws, row=4):
    return [ws.cell(row=row, column=ci).value for ci in range(1, ws.max_column + 1)]

centers = {x["code"]: x for x in c.get("/api/cost-centers", headers=H).get_json()["centers"]}
stores = {x["code"]: x for x in c.get("/api/stores", headers=H).get_json()["stores"]}
MAIN = stores["MAIN_STORE"]["id"]; REST = centers["RESTAURANT"]["id"]

# Seed: ingredient + recipe + POS sale (gives PL / variance / POS data)
s, ing = api("post", "/api/items", {"sku": "TEST-XL-ING", "name_ar": "مكون اكسيل", "type": "material", "uom": "piece", "current_cost": 10})
ing_id = ing["id"]
api("post", "/api/inventory/movements", {"item_id": ing_id, "movement_type": "in", "quantity": 10, "unit_cost": 10,
        "store_id": MAIN, "movement_date": today})
s, rec = api("post", "/api/recipes", {"name_ar": "TEST-XL-RECIPE", "selling_price": 20, "vat_treatment": "exclusive",
             "ingredients": [{"component_type": "item", "item_id": ing_id, "quantity": 1}]})
api("post", "/api/pos-sales", {"cost_center_id": REST, "sale_type": "food", "payment_method": "cash",
        "vat_treatment": "exclusive", "vat_rate": 15, "store_id": MAIN,
        "items": [{"line_type": "recipe", "recipe_id": rec["id"], "quantity": 1, "unit_price": 20}]})

# ---- items.xlsx: generic polish over English DB keys ----
wb = get_wb("/api/export/items.xlsx"); ws = wb.active
check("items: Arabic sheet title from report map", ws.title == "الأصناف والمخزون", ws.title)
check("items: title in A1", ws["A1"].value == "الأصناف والمخزون" and ws["A1"].font.bold and ws["A1"].font.size == 16, ws["A1"].value)
check("items: subtitle has record count", "عدد السجلات" in str(ws["A2"].value), ws["A2"].value)
hdr = header_row(ws)
check("items: English keys mapped to Arabic labels", "كود الصنف" in hdr and "الرصيد الحالي" in hdr and "sku" not in hdr, hdr)
hcell = ws.cell(row=4, column=1)
check("items: header fill dark blue + white bold", str(hcell.fill.fgColor.rgb or "").endswith("1F3864")
      and hcell.font.bold and str(hcell.font.color.rgb or "").endswith("FFFFFF"), (hcell.fill, hcell.font))
check("items: freeze panes below header", ws.freeze_panes == "A5", ws.freeze_panes)
check("items: auto-filter set", bool(ws.auto_filter.ref) and ws.auto_filter.ref.startswith("A4:"), ws.auto_filter.ref)
check("items: RTL sheet", ws.sheet_view.rightToLeft is True, ws.sheet_view.rightToLeft)
check("items: print titles + fit", str(ws.print_title_rows).replace("$", "").endswith("1:4") and ws.page_setup.fitToWidth == 1,
      (ws.print_title_rows, ws.page_setup.fitToWidth, ws.page_setup.paperSize))
check("items: landscape for wide sheet", ws.page_setup.orientation == "landscape", ws.page_setup.orientation)
check("items: column widths fitted (>11)", ws.column_dimensions["B"].width > 11, ws.column_dimensions["B"].width)
stock_ci = hdr.index("الرصيد الحالي") + 1
fmt = ws.cell(row=5, column=stock_ci).number_format
check("items: qty number format", "#,##0" in fmt, fmt)

# ---- trial-balance: totals row balances ----
wb = get_wb("/api/export/trial-balance.xlsx"); ws = wb.active
hdr = header_row(ws)
last = ws.max_row
check("TB: title", ws["A1"].value == "ميزان المراجعة", ws["A1"].value)
check("TB: grand total label + debit==credit", ws.cell(row=last, column=1).value == "الإجمالي"
      and abs(float(ws.cell(row=last, column=hdr.index("إجمالي مدين") + 1).value or 0)
              - float(ws.cell(row=last, column=hdr.index("إجمالي دائن") + 1).value or 0)) < 0.01,
      [ws.cell(row=last, column=ci).value for ci in range(1, len(hdr) + 1)])
check("TB: totals row bold", ws.cell(row=last, column=1).font.bold is True)

# ---- departmental-pl + variance + pos-sales with seeded sale ----
wb = get_wb(f"/api/export/departmental-pl.xlsx?from={today}&to={today}"); ws = wb.active
hdr = header_row(ws); last = ws.max_row
check("PL: Arabic headers", hdr[:2] == ["المركز", "الإيراد"], hdr)
check("PL: totals row present (revenue 20)", ws.cell(row=last, column=1).value == "الإجمالي"
      and abs(float(ws.cell(row=last, column=2).value or 0) - 20) < 0.01,
      [ws.cell(row=last, column=ci).value for ci in range(1, len(hdr) + 1)])

wb = get_wb(f"/api/export/variance.xlsx?from={today}&to={today}"); ws = wb.active
hdr = header_row(ws)
check("Variance export: source columns included", "خصم مبيعات POS" in hdr and "هالك" in hdr, hdr)

wb = get_wb("/api/export/pos-sales.xlsx"); ws = wb.active
hdr = header_row(ws)
date_ci = hdr.index("التاريخ") + 1
check("POS: date cells are real dates", ws.cell(row=5, column=date_ci).value is not None
      and not isinstance(ws.cell(row=5, column=date_ci).value, str), ws.cell(row=5, column=date_ci).value)

# ---- VAT: period in subtitle ----
wb = get_wb(f"/api/export/vat.xlsx?period={today[:7]}"); ws = wb.active
check("VAT: title + period subtitle", "ضريبة" in str(ws["A1"].value) and today[:7] in str(ws["A2"].value), (ws["A1"].value, ws["A2"].value))

# ---- Empty export stays professional ----
wb = get_wb("/api/export/receivables.xlsx"); ws = wb.active
check("Empty export: header + لا توجد بيانات", ws.cell(row=4, column=1).value == "العميل"
      and any("لا توجد بيانات" == str(ws.cell(row=r, column=1).value or "") for r in range(4, 8)),
      [ws.cell(row=r, column=1).value for r in range(1, 8)])

# ---- PR document: header fill + freeze ----
s, pr_item = api("post", "/api/items", {"sku": "TEST-XL-PR", "name_ar": "صنف طلب اكسيل", "type": "product",
             "uom": "piece", "standard_cost": 50, "current_cost": 50, "current_stock": 8})
s, pr = api("post", "/api/purchase-requisitions", {"beneficiary_center_id": centers["BAZAAR"]["id"],
             "items": [{"item_id": pr_item["id"], "quantity": 4}]})
wb = get_wb(f"/api/export/purchase-requisition.xlsx?id={pr['id']}"); ws = wb.active
check("PR doc: sheet + approvals sheet", ws.title == "طلب الشراء" and "الاعتمادات" in wb.sheetnames, wb.sheetnames)
# find the styled header row by fill color
found = None
for row in ws.iter_rows(min_row=1, max_row=25, max_col=9):
    for cell in row:
        if str(cell.fill.fgColor.rgb or "").endswith("1F3864"):
            found = cell.row; break
    if found: break
check("PR doc: dark header row + freeze below it", found is not None and ws.freeze_panes == f"A{found + 1}", (found, ws.freeze_panes))

print(f"\nTEST_DB: {tmp / 'erp_taklif.db'}")
if fails:
    print("FAILURES:", len(fails), fails); sys.exit(1)
print("ALL EXCEL PRO TESTS PASSED")
