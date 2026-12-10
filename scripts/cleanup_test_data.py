"""Direct-DB test-data cleanup (Tour 25 owner decision, 2026-12-08).

Mirrors POST /api/admin/cleanup-test-data in app.py but runs in GitHub
Actions against the direct Neon connection, avoiding HTTP/function timeouts:
every row is archived into test_data_archive (JSON + timestamp) in the same
transaction before deletion. Scope = records whose identifying fields start
with TEST (case-insensitive) plus their dependent sales/GRN/movements and
the GL journals they produced. Users, settings and the chart of accounts
are never touched. Dry-run (default) only reports scope.

Usage: python scripts/cleanup_test_data.py --mode inventory|apply
Apply requires CONFIRM_DELETE_TEST_DATA=DELETE_TEST_DATA.
"""
import argparse
import datetime
import decimal
import json
import os
import re
import sys


def _json_safe(v):
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (bytes, bytearray)):
        return "<binary>"
    return v


def _is_test(v):
    return isinstance(v, str) and v.strip().upper().startswith("TEST")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["inventory", "apply"], default="inventory")
    args = ap.parse_args()
    dry_run = args.mode != "apply"
    if not dry_run and (os.environ.get("CONFIRM_DELETE_TEST_DATA") or "").strip() != "DELETE_TEST_DATA":
        print("ERROR: apply mode requires CONFIRM_DELETE_TEST_DATA=DELETE_TEST_DATA", flush=True)
        sys.exit(3)

    import psycopg2
    import psycopg2.extras

    url = (os.environ.get("CLEANUP_DATABASE_URL") or os.environ.get("DATABASE_URL")
           or os.environ.get("BACKUP_DATABASE_URL") or "").strip()
    if not url:
        print("ERROR: no database URL configured", flush=True)
        sys.exit(2)
    conn = psycopg2.connect(url, cursor_factory=psycopg2.extras.RealDictCursor)
    cur = conn.cursor()
    cur.execute("SET SESSION idle_in_transaction_session_timeout = 0")
    cur.execute("SET SESSION statement_timeout = 0")
    cur.execute("SET SESSION lock_timeout = 0")

    def _all(table):
        started = datetime.datetime.now()
        print(f"cleanup-scan [{table}]: start", flush=True)
        try:
            cur.execute(f'SELECT * FROM "{table}"')
            rows = [dict(r) for r in cur.fetchall()]
            conn.rollback()  # scans are read-only; don't hold idle transactions during full scans
            print(f"cleanup-scan [{table}]: {len(rows)} row(s) in {(datetime.datetime.now() - started).total_seconds():.1f}s", flush=True)
            return rows
        except Exception as e:
            conn.rollback()
            print(f"cleanup-scan [{table}]: skipped type={type(e).__name__}", flush=True)
            return []

    def _ids(rows, fields):
        return [r["id"] for r in rows if any(_is_test(r.get(f)) for f in fields)]

    def _uncertain(table, rows, fields):
        out = []
        for r in rows:
            vals = [str(r.get(f) or "") for f in fields]
            if any("TEST" in v.upper() for v in vals) and not any(_is_test(r.get(f)) for f in fields):
                out.append({"table": table, "id": r.get("id"), "label": " / ".join(v for v in vals if v)[:120]})
        return out

    items = _all("items"); item_ids = _ids(items, ("sku", "name_ar", "name_en"))
    recipes = _all("recipes"); recipe_ids = _ids(recipes, ("code", "name_ar", "name_en"))
    assets = _all("assets"); asset_ids = _ids(assets, ("asset_code", "name_ar"))
    units = _all("accommodation_units"); unit_ids = _ids(units, ("code", "name_ar"))
    customers = _all("customers"); customer_ids = _ids(customers, ("code", "name_ar", "name_en"))
    customer_names = {r.get("name_ar") for r in customers if r.get("id") in customer_ids}
    custody = _all("staff_custody")
    custody_ids = [r["id"] for r in custody if _is_test(r.get("employee_name")) or r.get("asset_id") in asset_ids]
    petty = _all("petty_cash_expenses"); petty_ids = _ids(petty, ("employee_name", "description"))
    supplier_payments_all = _all("supplier_payments")
    supplier_payment_ids = _ids(supplier_payments_all, ("supplier_name", "notes"))
    cost_entries = _all("cost_entries"); cost_entry_ids = _ids(cost_entries, ("description",))
    boms = _all("production_boms"); bom_ids = _ids(boms, ("code", "name_ar"))
    work_orders_all = _all("work_orders")
    work_order_ids = [r["id"] for r in work_orders_all
                      if any(_is_test(r.get(f)) for f in ("wo_number", "product_name_ar", "product_sku")) or r.get("bom_id") in bom_ids]
    sale_items = _all("pos_sale_items")
    sale_ids = sorted({r["sale_id"] for r in sale_items if r.get("item_id") in item_ids or r.get("recipe_id") in recipe_ids})
    sales_all = _all("pos_sales")
    sale_ids += [r["id"] for r in sales_all if (_is_test(r.get("sale_number")) or r.get("customer_id") in customer_ids) and r["id"] not in sale_ids]
    spoilage = _all("spoilage_log")
    spoilage_ids = [r["id"] for r in spoilage if r.get("item_id") in item_ids or _is_test(r.get("reason"))]
    movements = _all("inventory_movements")
    movement_ids = [r["id"] for r in movements if r.get("item_id") in item_ids]
    layers = _all("inventory_layers")
    occupancy = _all("occupancy_records"); occupancy_ids = [r["id"] for r in occupancy if r.get("unit_id") in unit_ids]
    maintenance = _all("maintenance_orders"); maintenance_ids = [r["id"] for r in maintenance if r.get("asset_id") in asset_ids]
    grn_items = _all("grn_items"); grn_ids = sorted({r["grn_id"] for r in grn_items if r.get("item_id") in item_ids and r.get("grn_id") is not None})
    pr_items_all = _all("pr_items")
    pr_ids = sorted({r["pr_id"] for r in pr_items_all if r.get("item_id") in item_ids and r.get("pr_id") is not None})
    prs_all = _all("purchase_requisitions")
    pr_ids += [r["id"] for r in prs_all if _is_test(r.get("pr_number")) and r["id"] not in pr_ids]
    deposits = _all("customer_deposits")
    deposit_ids = [r["id"] for r in deposits
                   if r.get("customer_name") in customer_names or _is_test(r.get("customer_name")) or _is_test(r.get("notes"))]
    settlements = _all("customer_settlements")
    settlement_ids = [r["id"] for r in settlements if r.get("customer_id") in set(customer_ids)]
    transfers = _all("internal_transfers")
    transfer_ids = [r["id"] for r in transfers if r.get("item_id") in set(item_ids)]
    goods_all = _all("goods_receipts")
    grn_ids += [r["id"] for r in goods_all
                if (_is_test(r.get("grn_number")) or _is_test(r.get("supplier_name")) or _is_test(r.get("notes"))) and r["id"] not in grn_ids]
    supplier_payment_ids += [r["id"] for r in supplier_payments_all if r.get("grn_id") in grn_ids and r["id"] not in supplier_payment_ids]
    pr_approvals_all = _all("pr_approvals")
    bom_items_all = _all("production_bom_items")
    journal_lines_all = _all("journal_lines")
    ing_all = _all("recipe_ingredients")
    journals = _all("journal_entries")
    sales_returns_all = _all("sales_returns")
    sales_return_items_all = _all("sales_return_items")
    sales_return_ids = _ids(sales_returns_all, ("return_number", "reason"))
    for _sr in sales_returns_all:
        if _sr.get("sale_id") in set(sale_ids) or _sr.get("customer_id") in set(customer_ids):
            if _sr.get("id") not in sales_return_ids: sales_return_ids.append(_sr["id"])
    for _sri in sales_return_items_all:
        if (_sri.get("item_id") in set(item_ids) or _sri.get("recipe_id") in set(recipe_ids)) and _sri.get("return_id") not in sales_return_ids:
            sales_return_ids.append(_sri["return_id"])
    _ref_map = {"pos_sale": sale_ids, "pos_cogs": sale_ids, "spoilage": spoilage_ids, "petty_cash": petty_ids,
                "asset_purchase": asset_ids, "depreciation": asset_ids, "inventory_movement": movement_ids,
                "goods_receipt": grn_ids, "item_writeoff": item_ids,
                "sales_return": sales_return_ids, "sales_return_cogs": sales_return_ids,
                "supplier_payment": supplier_payment_ids, "supplier_payment_reversal": supplier_payment_ids,
                "customer_settlement": settlement_ids, "customer_settlement_reversal": settlement_ids,
                "customer_deposit": deposit_ids, "customer_deposit_recognition": deposit_ids,
                "opening_inventory": list(item_ids) + list(movement_ids)}
    journal_ids = [r["id"] for r in journals
                   if _is_test(r.get("description")) or r.get("reference_id") in _ref_map.get(r.get("reference_type"), [])]
    uncertain = []
    uncertain += _uncertain("items", items, ("sku", "name_ar", "name_en"))
    uncertain += _uncertain("recipes", recipes, ("code", "name_ar", "name_en"))
    uncertain += _uncertain("assets", assets, ("asset_code", "name_ar"))
    uncertain += _uncertain("accommodation_units", units, ("code", "name_ar"))
    uncertain += _uncertain("customers", customers, ("code", "name_ar", "name_en"))

    counts = {}

    if not dry_run:
        cur.execute("CREATE TABLE IF NOT EXISTS test_data_archive (id SERIAL PRIMARY KEY, source_table VARCHAR(100) NOT NULL, row_json TEXT NOT NULL, archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        conn.commit()

    def _by_ids(rows, ids):
        idset = set(ids)
        return [r for r in rows if r.get("id") in idset]

    def _purge(label, rows, delete_sql, delete_params):
        counts[label] = len(rows)
        if dry_run or not rows:
            return
        chunk_size = 250
        archive_rows = [(label, json.dumps({k: _json_safe(v) for k, v in r.items()}, default=str)) for r in rows]
        psycopg2.extras.execute_values(
            cur,
            "INSERT INTO test_data_archive (source_table, row_json) VALUES %s",
            archive_rows,
            page_size=chunk_size,
        )
        match = re.fullmatch(r"DELETE FROM (\w+) WHERE (\w+) = %s", delete_sql)
        if match and delete_params and all(len(p) == 1 for p in delete_params):
            table, column = match.groups()
            values = [p[0] for p in delete_params]
            cur.execute(f"DELETE FROM {table} WHERE {column} = ANY(%s)", (values,))
        else:
            for start in range(0, len(delete_params), chunk_size):
                cur.executemany(delete_sql, delete_params[start:start + chunk_size])
        conn.commit()
        print(f"cleanup-test-data [{label}]: {len(rows)} row(s) archived and deleted", flush=True)

    journal_lines = [r for r in journal_lines_all if r.get("journal_id") in set(journal_ids)]
    _purge("journal_lines", journal_lines, "DELETE FROM journal_lines WHERE journal_id = %s", [(j,) for j in journal_ids])
    _purge("journal_entries", _by_ids(journals, journal_ids), "DELETE FROM journal_entries WHERE id = %s", [(i,) for i in journal_ids])
    _purge("sales_return_items", [r for r in sales_return_items_all if r.get("return_id") in set(sales_return_ids)], "DELETE FROM sales_return_items WHERE id = %s", [(r["id"],) for r in sales_return_items_all if r.get("return_id") in set(sales_return_ids)])
    _purge("sales_returns", _by_ids(sales_returns_all, sales_return_ids), "DELETE FROM sales_returns WHERE id = %s", [(i,) for i in sales_return_ids])
    _purge("pos_sale_items", [r for r in sale_items if r.get("sale_id") in set(sale_ids)], "DELETE FROM pos_sale_items WHERE sale_id = %s", [(i,) for i in sale_ids])
    _psi_ref_rows = [r for r in sale_items if r.get("sale_id") not in set(sale_ids) and (r.get("item_id") in set(item_ids) or r.get("recipe_id") in set(recipe_ids))]
    _purge("pos_sale_items_by_ref", _psi_ref_rows, "DELETE FROM pos_sale_items WHERE id = %s", [(r["id"],) for r in _psi_ref_rows])
    _purge("pos_sales", _by_ids(sales_all, sale_ids), "DELETE FROM pos_sales WHERE id = %s", [(i,) for i in sale_ids])
    _purge("spoilage_log", _by_ids(spoilage, spoilage_ids), "DELETE FROM spoilage_log WHERE id = %s", [(i,) for i in spoilage_ids])
    _purge("supplier_payments", _by_ids(supplier_payments_all, supplier_payment_ids), "DELETE FROM supplier_payments WHERE id = %s", [(i,) for i in supplier_payment_ids])
    _purge("inventory_layers", [r for r in layers if r.get("item_id") in set(item_ids)], "DELETE FROM inventory_layers WHERE item_id = %s", [(i,) for i in item_ids])
    _purge("inventory_movements", _by_ids(movements, movement_ids), "DELETE FROM inventory_movements WHERE id = %s", [(i,) for i in movement_ids])
    _purge("grn_items", [r for r in grn_items if r.get("item_id") in set(item_ids) or r.get("grn_id") in set(grn_ids)], "DELETE FROM grn_items WHERE id = %s", [(r["id"],) for r in grn_items if r.get("item_id") in set(item_ids) or r.get("grn_id") in set(grn_ids)])
    _purge("goods_receipts", _by_ids(goods_all, grn_ids), "DELETE FROM goods_receipts WHERE id = %s", [(i,) for i in grn_ids])
    _purge("pr_items", [r for r in pr_items_all if r.get("item_id") in set(item_ids) or r.get("pr_id") in set(pr_ids)],
           "DELETE FROM pr_items WHERE id = %s", [(r["id"],) for r in pr_items_all if r.get("item_id") in set(item_ids) or r.get("pr_id") in set(pr_ids)])
    _purge("pr_approvals", [r for r in pr_approvals_all if r.get("pr_id") in set(pr_ids)], "DELETE FROM pr_approvals WHERE pr_id = %s", [(i,) for i in pr_ids])
    _purge("purchase_requisitions", _by_ids(prs_all, pr_ids), "DELETE FROM purchase_requisitions WHERE id = %s", [(i,) for i in pr_ids])
    ing_recipe_rows = [r for r in ing_all if r.get("recipe_id") in set(recipe_ids)]
    ing_sub_rows = [r for r in ing_all if r.get("recipe_id") not in set(recipe_ids) and r.get("sub_recipe_id") in set(recipe_ids)]
    _purge("recipe_ingredients", ing_recipe_rows, "DELETE FROM recipe_ingredients WHERE recipe_id = %s", [(i,) for i in recipe_ids])
    _purge("recipe_ingredients_sub", ing_sub_rows, "DELETE FROM recipe_ingredients WHERE sub_recipe_id = %s", [(i,) for i in recipe_ids])
    _purge("recipes", _by_ids(recipes, recipe_ids), "DELETE FROM recipes WHERE id = %s", [(i,) for i in recipe_ids])
    _purge("work_orders", _by_ids(work_orders_all, work_order_ids), "DELETE FROM work_orders WHERE id = %s", [(i,) for i in work_order_ids])
    _wo_item_rows = [r for r in work_orders_all if r.get("id") not in set(work_order_ids) and r.get("product_item_id") in set(item_ids)]
    _purge("work_orders_by_item", _wo_item_rows, "DELETE FROM work_orders WHERE id = %s", [(r["id"],) for r in _wo_item_rows])
    _purge("production_bom_items", [r for r in bom_items_all if r.get("bom_id") in set(bom_ids)], "DELETE FROM production_bom_items WHERE bom_id = %s", [(i,) for i in bom_ids])
    _bom_item_rows = [r for r in bom_items_all if r.get("bom_id") not in set(bom_ids) and r.get("item_id") in set(item_ids)]
    _purge("production_bom_items_by_item", _bom_item_rows, "DELETE FROM production_bom_items WHERE id = %s", [(r["id"],) for r in _bom_item_rows])
    _purge("production_boms", _by_ids(boms, bom_ids), "DELETE FROM production_boms WHERE id = %s", [(i,) for i in bom_ids])
    _purge("occupancy_records", _by_ids(occupancy, occupancy_ids), "DELETE FROM occupancy_records WHERE id = %s", [(i,) for i in occupancy_ids])
    _purge("accommodation_units", _by_ids(units, unit_ids), "DELETE FROM accommodation_units WHERE id = %s", [(i,) for i in unit_ids])
    _purge("staff_custody", _by_ids(custody, custody_ids), "DELETE FROM staff_custody WHERE id = %s", [(i,) for i in custody_ids])
    _purge("petty_cash_expenses", _by_ids(petty, petty_ids), "DELETE FROM petty_cash_expenses WHERE id = %s", [(i,) for i in petty_ids])
    _purge("cost_entries", _by_ids(cost_entries, cost_entry_ids), "DELETE FROM cost_entries WHERE id = %s", [(i,) for i in cost_entry_ids])
    _purge("maintenance_orders", _by_ids(maintenance, maintenance_ids), "DELETE FROM maintenance_orders WHERE id = %s", [(i,) for i in maintenance_ids])
    _purge("assets", _by_ids(assets, asset_ids), "DELETE FROM assets WHERE id = %s", [(i,) for i in asset_ids])
    _purge("customer_deposits", _by_ids(deposits, deposit_ids), "DELETE FROM customer_deposits WHERE id = %s", [(i,) for i in deposit_ids])
    _purge("customer_settlements", _by_ids(settlements, settlement_ids), "DELETE FROM customer_settlements WHERE id = %s", [(i,) for i in settlement_ids])
    _purge("customers", _by_ids(customers, customer_ids), "DELETE FROM customers WHERE id = %s", [(i,) for i in customer_ids])
    _purge("internal_transfers", _by_ids(transfers, transfer_ids), "DELETE FROM internal_transfers WHERE id = %s", [(i,) for i in transfer_ids])
    _ing_item_rows = [r for r in ing_all if r.get("recipe_id") not in set(recipe_ids) and r.get("item_id") in set(item_ids)]
    _purge("recipe_ingredients_by_item", _ing_item_rows, "DELETE FROM recipe_ingredients WHERE id = %s", [(r["id"],) for r in _ing_item_rows])
    _purge("items", _by_ids(items, item_ids), "DELETE FROM items WHERE id = %s", [(i,) for i in item_ids])

    cur.execute("SELECT COALESCE(SUM(debit),0) AS d, COALESCE(SUM(credit),0) AS c FROM journal_lines")
    _gltot = cur.fetchone() or {}
    _gl_d = float(_gltot.get("d") or 0); _gl_c = float(_gltot.get("c") or 0)
    archived_total = sum(counts.values())
    print(f"cleanup-test-data {'(dry run)' if dry_run else 'done'}: archived={archived_total} counts={counts} uncertain={uncertain} gl_debit={_gl_d} gl_credit={_gl_c}", flush=True)
    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    cur.close(); conn.close()
    print(json.dumps({"success": True, "dry_run": dry_run, "counts": counts, "archived_total": archived_total,
                      "uncertain": uncertain,
                      "gl": {"total_debit": round(_gl_d, 2), "total_credit": round(_gl_c, 2), "balanced": abs(_gl_d - _gl_c) <= 0.01}}), flush=True)


if __name__ == "__main__":
    main()
