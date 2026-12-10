"""Audited, period-aware document reversal + safe deletion for Z Cust Man.

Posted documents are retained. Reversal creates balanced correcting journals
and reverses generated inventory/payment/receivable effects where it can prove
safe restoration. Unsafe cases are rejected atomically; hard deletion is only
for safe unposted/manual documents. Reason, tenant, permissions, audit and
idempotency are mandatory.
"""
from __future__ import annotations

import json
from flask import jsonify, request

ROLES = ("admin", "general_manager", "cost_controller", "accountant")

ALIASES = {
    "journal": "journal", "journal_entry": "journal", "entry": "journal",
    "invoice": "pos_sale", "sale": "pos_sale", "pos": "pos_sale", "pos_sale": "pos_sale", "sales_invoice": "pos_sale",
    "purchase": "goods_receipt", "receipt": "goods_receipt", "grn": "goods_receipt", "goods_receipt": "goods_receipt", "purchase_receipt": "goods_receipt",
    "return": "sales_return", "sales_return": "sales_return", "credit_note": "sales_return", "return_credit_note": "sales_return",
    "collection": "customer_settlement", "customer_settlement": "customer_settlement", "customer_payment": "customer_settlement", "receipt_collection": "customer_settlement",
    "payment": "supplier_payment", "supplier_payment": "supplier_payment", "vendor_payment": "supplier_payment",
    "petty": "petty_cash", "petty_cash": "petty_cash", "petty_cash_expense": "petty_cash",
    "deposit": "customer_deposit", "customer_deposit": "customer_deposit",
    "cost": "cost_entry", "cost_entry": "cost_entry", "expense": "cost_entry",
    "purchase_request": "purchase_request", "purchase_requisition": "purchase_request", "pr": "purchase_request",
    "work_order": "work_order", "production_order": "work_order", "production_work_order": "work_order",
    "work-order": "work_order", "production": "work_order",
}
TABLES = {
    "journal": "journal_entries", "pos_sale": "pos_sales", "goods_receipt": "goods_receipts",
    "sales_return": "sales_returns", "customer_settlement": "customer_settlements", "supplier_payment": "supplier_payments",
    "petty_cash": "petty_cash_expenses", "customer_deposit": "customer_deposits", "cost_entry": "cost_entries",
    "purchase_request": "purchase_requisitions", "work_order": "work_orders",
}
DATE_FIELDS = {
    "journal": "entry_date", "pos_sale": "sale_date", "goods_receipt": "receipt_date", "sales_return": "return_date",
    "customer_settlement": "payment_date", "supplier_payment": "payment_date", "petty_cash": "expense_date",
    "customer_deposit": "deposit_date", "cost_entry": "created_at", "purchase_request": "created_at",
    "work_order": "created_at",
}


class DocumentError(ValueError):
    pass


def _type(value):
    key = str(value or "").strip().lower().replace("-", "_")
    return ALIASES.get(key, key)


def _reason(data):
    value = str((data or {}).get("reason") or (data or {}).get("notes") or "").strip()
    if len(value) < 3:
        raise DocumentError("سبب الحذف أو العكس إلزامي (3 أحرف على الأقل).")
    if len(value) > 500:
        raise DocumentError("السبب لا يتجاوز 500 حرف.")
    return value


def _reversal_date(data, app_helpers):
    raw = str((data or {}).get("reversal_date") or (data or {}).get("entry_date") or app_helpers._today_riyadh().isoformat())[:10]
    try:
        app_helpers._required_iso_day(raw, "تاريخ العكس")
    except ValueError as exc:
        raise DocumentError("تاريخ العكس غير صحيح.") from exc
    return raw


def _fetch(cursor, db_type, p, table, doc_id, company_id):
    cursor.execute(f"SELECT * FROM {table} WHERE id = {p} AND company_id = {p} LIMIT 1", (doc_id, company_id))
    return _one(cursor, db_type)


def _one(cursor, db_type, row=None):
    # `dict_fetchone` is passed separately in normal calls; this fallback keeps
    # this helper independent for simple tests.
    raise RuntimeError("_one called without app helper")


def _dict_fetchone(app_helpers, cursor, db_type):
    return app_helpers.dict_fetchone(cursor, db_type)


def _dict_fetchall(app_helpers, cursor, db_type):
    return app_helpers.dict_fetchall(cursor, db_type)


def _period_closed(app_helpers, cursor, db_type, company_id, date_str):
    if not date_str:
        return False
    period = str(date_str)[:7]; p = app_helpers._ph(db_type)
    try:
        cursor.execute(f"SELECT closed FROM accounting_periods WHERE period = {p} AND company_id = {p} LIMIT 1", (period, company_id))
        row = cursor.fetchone()
    except Exception:
        try:
            cursor.execute("ROLLBACK")
        except Exception:
            pass
        return app_helpers.is_period_closed(cursor, db_type, date_str)
    if not row:
        return False
    value = row["closed"] if isinstance(row, dict) else row[0]
    return value in (True, 1, "1", "true", "TRUE", "t")


def _audit(app_helpers, cursor, db_type, current_user, action, entity, entity_id, before=None, after=None):
    p = app_helpers._ph(db_type)
    cursor.execute(
        f"INSERT INTO audit_log (user_id,username,action,entity,entity_id,before_json,after_json,company_id) "
        f"VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
        (current_user.get("id"), current_user.get("username"), action, entity, entity_id,
         json.dumps(before, default=str) if before is not None else None,
         json.dumps(after, default=str) if after is not None else None, current_user["company_id"]))
    return True


def _reversal_exists(app_helpers, cursor, db_type, company_id, doc_type, doc_id, mode="reverse"):
    p = app_helpers._ph(db_type)
    cursor.execute(
        f"SELECT * FROM document_reversals WHERE company_id={p} AND doc_type={p} AND doc_id={p} AND mode={p} LIMIT 1",
        (company_id, doc_type, doc_id, mode))
    return app_helpers.dict_fetchone(cursor, db_type)


def _record_reversal(app_helpers, cursor, db_type, current_user, doc_type, doc_id, reason, reversal_date=None,
                     journal_ids=None, reversal_document_id=None, mode="reverse"):
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    existing = _reversal_exists(app_helpers, cursor, db_type, company_id, doc_type, doc_id, mode)
    if existing:
        return existing
    values = (company_id, doc_type, doc_id, mode, json.dumps(journal_ids or []), reversal_document_id,
              reason, reversal_date, current_user.get("username"))
    sql = (f"INSERT INTO document_reversals (company_id,doc_type,doc_id,mode,reversal_journal_ids,reversal_document_id,"
           f"reason,reversal_date,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p})")
    if db_type == "postgres":
        cursor.execute(sql + " RETURNING id", values); new_id = cursor.fetchone()["id"]
    else:
        cursor.execute(sql, values); new_id = cursor.lastrowid
    return {"id": new_id, "reversal_journal_ids": json.dumps(journal_ids or []), "reversal_document_id": reversal_document_id}


def _mirror_journal(app_helpers, cursor, db_type, current_user, original, reason, reversal_date,
                    reference_type=None, reference_id=None, description_prefix="REVERSAL"):
    p = app_helpers._ph(db_type); original_id = original["id"]
    cursor.execute(f"SELECT * FROM journal_lines WHERE journal_id = {p} ORDER BY id", (original_id,))
    original_lines = app_helpers.dict_fetchall(cursor, db_type)
    if not original_lines:
        raise DocumentError("لا توجد بنود قيد قابلة للعكس.")
    debit = round(sum(float(l.get("debit") or 0) for l in original_lines), 2)
    credit = round(sum(float(l.get("credit") or 0) for l in original_lines), 2)
    if debit <= 0 or abs(debit - credit) > 0.01:
        raise DocumentError("القيد الأصلي غير متوازن؛ لا يمكن عكسه بأمان.")
    lines = [{"account_id": l.get("account_id"), "debit": float(l.get("credit") or 0), "credit": float(l.get("debit") or 0),
              "cost_center_id": l.get("cost_center_id"), "description": "Reversal: " + str(l.get("description") or "")}
             for l in original_lines]
    original_ref = original.get("reference_type") or "manual"
    ref_type = reference_type or original_ref + "_reversal"
    ref_id = reference_id if reference_id is not None else (original.get("reference_id") if original.get("reference_id") is not None else original_id)
    return app_helpers.post_journal(cursor, db_type, current_user["company_id"], current_user.get("username"), reversal_date,
                                    f"{description_prefix}: {original.get('description') or ''} — {reason}", ref_type, ref_id, lines)


def _reference_originals(app_helpers, cursor, db_type, current_user, doc_id, reference_types):
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]; marks = ",".join([p] * len(reference_types))
    cursor.execute(f"""SELECT * FROM journal_entries WHERE company_id={p} AND reference_id={p}
        AND reference_type IN ({marks}) AND COALESCE(reference_type,'') NOT LIKE '%_reversal' ORDER BY id""",
        (company_id, doc_id, *reference_types))
    return app_helpers.dict_fetchall(cursor, db_type)


def _require_reference(app_helpers, cursor, db_type, current_user, doc_id, reference_type, what):
    originals = _reference_originals(app_helpers, cursor, db_type, current_user, doc_id, (reference_type,))
    if not originals:
        raise DocumentError("لا يمكن العكس: سند/قيد المصدر المولد غير موجود. " + what)
    return originals


def _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, reference_types, reason, reversal_date):
    originals = _reference_originals(app_helpers, cursor, db_type, current_user, doc_id, reference_types); reversal_ids = []
    for original in originals:
        if str(original.get("reference_type") or "").endswith("_reversal"):
            continue
        reversal_ids.append(_mirror_journal(app_helpers, cursor, db_type, current_user, original, reason, reversal_date,
                                            reference_type=(original.get("reference_type") or "document") + "_reversal", reference_id=doc_id))
    return reversal_ids


def _reverse_journal(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    cursor.execute(f"SELECT * FROM journal_entries WHERE id={p} AND company_id={p} LIMIT 1", (doc_id, company_id))
    original = app_helpers.dict_fetchone(cursor, db_type)
    if not original:
        raise DocumentError("القيد غير موجود.")
    if str(original.get("reference_type") or "").endswith("_reversal"):
        raise DocumentError("لا يمكن عكس قيد عكسي كمستند أصلي.")
    reversal_id = _mirror_journal(app_helpers, cursor, db_type, current_user, original, reason, reversal_date,
                                  reference_type="journal_entry_reversal", reference_id=doc_id)
    cursor.execute(f"UPDATE journal_entries SET status='reversed' WHERE id={p} AND company_id={p}", (doc_id, company_id))
    return [reversal_id]


def _reverse_customer_settlement(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    original = _fetch_doc(app_helpers, cursor, db_type, "customer_settlement", doc_id, company_id)
    amount = float(original.get("amount") or 0)
    if abs(amount) < 0.005:
        raise DocumentError("لا يوجد مبلغ يمكن عكسه.")
    _require_reference(app_helpers, cursor, db_type, current_user, doc_id, "customer_settlement", "سند التحصيل غير مرحل بالقيد المولد.")
    reversal_ids = _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, ("customer_settlement",), reason, reversal_date)
    values = (original["customer_id"], -amount, reversal_date, original.get("payment_method") or "cash", "REVERSAL: " + reason, company_id, current_user.get("username"))
    sql = f"INSERT INTO customer_settlements (customer_id,amount,payment_date,payment_method,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p})"
    if db_type == "postgres":
        cursor.execute(sql + " RETURNING id", values); reversal_doc_id = cursor.fetchone()["id"]
    else:
        cursor.execute(sql, values); reversal_doc_id = cursor.lastrowid
    return reversal_ids, reversal_doc_id


def _reverse_supplier_payment(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    original = _fetch_doc(app_helpers, cursor, db_type, "supplier_payment", doc_id, company_id)
    amount = float(original.get("amount") or 0)
    if amount <= 0.005:
        raise DocumentError("لا يوجد مبلغ موجب يمكن عكسه.")
    _require_reference(app_helpers, cursor, db_type, current_user, doc_id, "supplier_payment", "سند السداد غير مرحل بالقيد المولد.")
    reversal_ids = _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, ("supplier_payment",), reason, reversal_date)
    values = (original.get("supplier_name") or "", original.get("grn_id"), -amount, reversal_date,
              original.get("payment_method") or "cash", "REVERSAL: " + reason, company_id, current_user.get("username"))
    sql = f"INSERT INTO supplier_payments (supplier_name,grn_id,amount,payment_date,payment_method,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})"
    if db_type == "postgres":
        cursor.execute(sql + " RETURNING id", values); reversal_doc_id = cursor.fetchone()["id"]
    else:
        cursor.execute(sql, values); reversal_doc_id = cursor.lastrowid
    return reversal_ids, reversal_doc_id


def _reverse_petty(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    original = _fetch_doc(app_helpers, cursor, db_type, "petty_cash", doc_id, current_user["company_id"])
    if abs(float(original.get("amount") or 0)) <= 0.000001:
        raise DocumentError("لا يوجد مبلغ يمكن عكسه.")
    _require_reference(app_helpers, cursor, db_type, current_user, doc_id, "petty_cash", "النثرية غير مرحلة بالقيد المولد.")
    return _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, ("petty_cash",), reason, reversal_date), None


def _reverse_deposit(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    original = _fetch_doc(app_helpers, cursor, db_type, "customer_deposit", doc_id, current_user["company_id"])
    if float(original.get("amount") or 0) <= 0.005:
        raise DocumentError("لا يوجد مبلغ يمكن عكسه.")
    _require_reference(app_helpers, cursor, db_type, current_user, doc_id, "customer_deposit", "العربون غير مرحل بالقيد المولد.")
    return _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, ("customer_deposit", "customer_deposit_recognition"), reason, reversal_date), None


def _reverse_cost(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    original = _fetch_doc(app_helpers, cursor, db_type, "cost_entry", doc_id, company_id)
    amount = float(original.get("amount") or 0)
    if abs(amount) < 0.005:
        raise DocumentError("لا يوجد مبلغ يمكن عكسه.")
    reversal_ids = _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, ("cost_entry",), reason, reversal_date)
    sql = f"INSERT INTO cost_entries (reference_id,reference_type,cost_account_id,amount,description,cost_center_id,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p})"
    values = (original.get("reference_id"), original.get("reference_type"), original["cost_account_id"], -amount,
              "REVERSAL: " + reason + " " + str(original.get("description") or ""), original.get("cost_center_id"), company_id)
    if db_type == "postgres":
        cursor.execute(sql + " RETURNING id", values); reversal_doc_id = cursor.fetchone()["id"]
    else:
        cursor.execute(sql, values); reversal_doc_id = cursor.lastrowid
    return reversal_ids, reversal_doc_id


def _work_order_generated_effects(app_helpers, cursor, db_type, current_user, doc_id):
    """Return verified generated effects; never infer safe reversal from status alone."""
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    cursor.execute(f"""SELECT COUNT(*) AS c FROM inventory_movements
        WHERE company_id={p} AND reference_doc_id={p}
          AND (COALESCE(reference_type,'') LIKE 'work_order%' OR COALESCE(reference_type,'') LIKE 'production%')""",
                   (company_id, doc_id))
    inventory_row = app_helpers.dict_fetchone(cursor, db_type) or {}
    inventory_count = int(inventory_row.get("c") or inventory_row.get("count") or 0)
    cursor.execute(f"""SELECT COUNT(*) AS c FROM journal_entries
        WHERE company_id={p} AND reference_id={p}
          AND (COALESCE(reference_type,'') LIKE 'work_order%' OR COALESCE(reference_type,'') LIKE 'production%')""",
                   (company_id, doc_id))
    journal_row = app_helpers.dict_fetchone(cursor, db_type) or {}
    journal_count = int(journal_row.get("c") or journal_row.get("count") or 0)
    return {"inventory_movements": inventory_count, "journal_entries": journal_count,
            "has_generated_effects": bool(inventory_count or journal_count)}


def _reverse_work_order(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    """Safe reversal/cancellation only when production has not created inventory or GL effects.

    Current Z Cust Man work orders are scheduling records. A completed order with
    actual quantity/cost, actual dates, inventory or production journals is
    rejected atomically; actual generated effects must be corrected/reversed at
    their source before reversing the order. Nothing is silently disabled and no
    fictitious correcting journal is invented.
    """
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    original = _fetch_doc(app_helpers, cursor, db_type, "work_order", doc_id, company_id)
    status = str(original.get("status") or "planned").strip().lower()
    if status in {"reversed", "reversal", "cancelled", "canceled", "cancelled_reversal"}:
        raise DocumentError("أمر الإنتاج ملغي/معكوس سابقًا.")
    quantity_completed = float(original.get("quantity_completed") or 0)
    total_cost = float(original.get("total_cost") or 0)
    actual_work = bool(original.get("actual_start") or original.get("actual_end"))
    if abs(quantity_completed) > 0.000001 or abs(total_cost) > 0.005 or actual_work or status in {"completed", "done", "closed", "finished"}:
        raise DocumentError("أمر الإنتاج لديه منفذ/تكلفة/حركات خاصة. يلزم عكس الأثر الفعلي أولاً؛ لا يمكن الإلغاء كأمر غير مُرحّل.")
    effects = _work_order_generated_effects(app_helpers, cursor, db_type, current_user, doc_id)
    if effects["has_generated_effects"]:
        raise DocumentError("أمر الإنتاج له قيود أو مخزون مولد. يلزم عكس المصدر + المخزون + القيود أولاً.")
    cursor.execute(f"UPDATE work_orders SET status='reversed' WHERE id={p} AND company_id={p}", (doc_id, company_id))
    return [], None


def _reverse_purchase_request(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    _fetch_doc(app_helpers, cursor, db_type, "purchase_request", doc_id, company_id)
    cursor.execute(f"SELECT COUNT(*) AS c FROM goods_receipts WHERE pr_id={p} AND company_id={p}", (doc_id, company_id))
    received = app_helpers.dict_fetchone(cursor, db_type) or {}
    if int(received.get("c") or received.get("count") or 0):
        raise DocumentError("لا يمكن عكس طلب الشراء بعد استلام بضاعة؛ اعكس الاستلام أولاً.")
    cursor.execute(f"UPDATE purchase_requisitions SET status='reversed' WHERE id={p} AND company_id={p}", (doc_id, company_id))
    return [], None


def _fetch_doc(app_helpers, cursor, db_type, doc_type, doc_id, company_id):
    table = TABLES[doc_type]; p = app_helpers._ph(db_type)
    cursor.execute(f"SELECT * FROM {table} WHERE id={p} AND company_id={p} LIMIT 1", (doc_id, company_id))
    row = app_helpers.dict_fetchone(cursor, db_type)
    if not row:
        raise DocumentError("المستند غير موجود.")
    return row


def _reverse_pos(app_helpers, current_user, doc_id, reason, reversal_date):
    # One caller-owned transaction wraps full sales return + reversal link + audit.
    key = f"document-reversal-pos-{current_user['company_id']}-{doc_id}"
    conn = app_helpers.get_db(); db_type = app_helpers.get_db_type(); cursor = conn.cursor(); p = app_helpers._ph(db_type)
    try:
        response, status = _call_sales_return(current_user, doc_id, {
            "reason": reason, "return_date": reversal_date, "idempotency_key": key, "_document_reversal_transaction": True,
        })
        payload = response.get_json() if hasattr(response, "get_json") else {}
        if status != 200 or not payload.get("success"):
            raise DocumentError(payload.get("message") or "تعذر عكس الفاتورة.")
        reversal_doc_id = payload.get("return_id") or payload.get("id")
        reversal_ids = []
        for ref_type in ("sales_return", "sales_return_cogs"):
            cursor.execute(f"SELECT id FROM journal_entries WHERE company_id={p} AND reference_type={p} AND reference_id={p} ORDER BY id",
                           (current_user["company_id"], ref_type, reversal_doc_id)); rows = cursor.fetchall()
            reversal_ids += [r["id"] if isinstance(r, dict) else r[0] for r in rows]
        _record_reversal(app_helpers, cursor, db_type, current_user, "pos_sale", doc_id, reason, reversal_date, reversal_ids, reversal_doc_id)
        _audit(app_helpers, cursor, db_type, current_user, "reverse_document", "pos_sale", doc_id, None,
               {"reason": reason, "reversal_date": reversal_date, "reversal_document_id": reversal_doc_id,
                "reversal_journal_ids": reversal_ids, "mechanism": "sales_return"})
        conn.commit(); cursor.close(); return reversal_ids, reversal_doc_id
    except Exception:
        conn.rollback(); cursor.close(); raise


def _call_sales_return(current_user, doc_id, data):
    from app import _process_sales_return
    result = _process_sales_return(current_user, doc_id, data)
    if isinstance(result, tuple):
        return result[0], result[1] if len(result) > 1 else 200
    return result, 200


def _reverse_goods_receipt(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    """Safe GRN reversal only when no payments/dependents and no inventory before/after this receipt."""
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    _fetch_doc(app_helpers, cursor, db_type, "goods_receipt", doc_id, company_id)
    _require_reference(app_helpers, cursor, db_type, current_user, doc_id, "goods_receipt", "الاستلام غير مرحل بالقيد المولد.")
    cursor.execute(f"SELECT COUNT(*) AS c FROM supplier_payments WHERE grn_id={p} AND company_id={p}", (doc_id, company_id))
    payment = app_helpers.dict_fetchone(cursor, db_type) or {}
    if int(payment.get("c") or payment.get("count") or 0):
        raise DocumentError("لا يمكن عكس الاستلام بعد سداد المورد؛ اعكس السداد أولاً.")
    cursor.execute(f"""SELECT * FROM inventory_movements WHERE company_id={p} AND reference_doc_id={p}
        AND movement_type='in' AND COALESCE(reference_type,'')='goods_receipt' ORDER BY id""", (company_id, doc_id))
    inventory = app_helpers.dict_fetchall(cursor, db_type)
    if not inventory:
        raise DocumentError("لا توجد حركات مخزون مرتبطة بالاستلام.")
    first_id = min(int(m["id"]) for m in inventory); max_by_item = {}
    for movement in inventory:
        item_id = movement["item_id"]; max_by_item[item_id] = max(max_by_item.get(item_id, 0), int(movement["id"]))
    for item_id in max_by_item:
        cursor.execute(f"SELECT COUNT(*) AS c FROM inventory_movements WHERE company_id={p} AND item_id={p} AND id < {p}", (company_id, item_id, first_id))
        before = app_helpers.dict_fetchone(cursor, db_type) or {}
        if int(before.get("c") or before.get("count") or 0):
            raise DocumentError("الاستلام له رصيد/حركات سابقة؛ يلزم عكس محاسبي ومخزوني يدوي بعد التحقق.")
    for item_id, max_id in max_by_item.items():
        cursor.execute(f"SELECT COUNT(*) AS c FROM inventory_movements WHERE company_id={p} AND item_id={p} AND id > {p}", (company_id, item_id, max_id))
        after = app_helpers.dict_fetchone(cursor, db_type) or {}
        if int(after.get("c") or after.get("count") or 0):
            raise DocumentError("في حركات لاحقة على الصنف؛ اعكسها أولاً.")
    for movement in inventory:
        app_helpers.record_movement(cursor, db_type, company_id, movement["item_id"], "out", float(movement.get("quantity") or 0),
                                    float(movement.get("unit_cost") or 0), store_id=movement.get("store_id"),
                                    reference_type="goods_receipt_reversal", reference_id=doc_id, notes="REVERSAL " + reason,
                                    movement_date=reversal_date[:10], batch_no=movement.get("batch_no"), expiry_date=movement.get("expiry_date"),
                                    cost_center_id=movement.get("cost_center_id"))
    reversal_ids = _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, ("goods_receipt",), reason, reversal_date)
    return reversal_ids, None


def _reverse_sales_return(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date):
    """Reverse restored inventory + generated return journals only when no later inventory exists."""
    p = app_helpers._ph(db_type); company_id = current_user["company_id"]
    _fetch_doc(app_helpers, cursor, db_type, "sales_return", doc_id, company_id)
    _require_reference(app_helpers, cursor, db_type, current_user, doc_id, "sales_return", "المرتجع غير مرحل بالقيد المولد.")
    cursor.execute(f"""SELECT * FROM inventory_movements WHERE company_id={p} AND reference_doc_id={p}
        AND movement_type='in' AND COALESCE(reference_type,'')='sales_return' ORDER BY id""", (company_id, doc_id))
    inventory = app_helpers.dict_fetchall(cursor, db_type)
    if inventory:
        max_by_item = {}
        for movement in inventory:
            item_id = movement["item_id"]; max_by_item[item_id] = max(max_by_item.get(item_id, 0), int(movement["id"]))
        for item_id, max_id in max_by_item.items():
            cursor.execute(f"SELECT COUNT(*) AS c FROM inventory_movements WHERE company_id={p} AND item_id={p} AND id > {p}", (company_id, item_id, max_id))
            after = app_helpers.dict_fetchone(cursor, db_type) or {}
            if int(after.get("c") or after.get("count") or 0):
                raise DocumentError("في حركات مخزون لاحقة؛ اعكسها أولاً.")
        for movement in inventory:
            app_helpers.record_movement(cursor, db_type, company_id, movement["item_id"], "out", float(movement.get("quantity") or 0),
                                        float(movement.get("unit_cost") or 0), store_id=movement.get("store_id"),
                                        reference_type="sales_return_reversal", reference_id=doc_id, notes="REVERSAL " + reason,
                                        movement_date=reversal_date[:10], batch_no=movement.get("batch_no"), expiry_date=movement.get("expiry_date"),
                                        cost_center_id=movement.get("cost_center_id"))
    reversal_ids = _reverse_reference(app_helpers, cursor, db_type, current_user, doc_id, ("sales_return", "sales_return_cogs"), reason, reversal_date)
    return reversal_ids, None


def reverse_document(app_helpers, doc_type, doc_id, current_user, data):
    doc_type = _type(doc_type); reason = _reason(data); reversal_date = _reversal_date(data, app_helpers)
    if doc_type not in TABLES:
        raise DocumentError("نوع المستند غير مدعوم للعكس.")
    company_id = current_user["company_id"]; conn = app_helpers.get_db(); db_type = app_helpers.get_db_type(); cursor = conn.cursor(); p = app_helpers._ph(db_type)
    try:
        original = _fetch_doc(app_helpers, cursor, db_type, doc_type, doc_id, company_id)
        existing = _reversal_exists(app_helpers, cursor, db_type, company_id, doc_type, doc_id)
        if existing:
            raw = existing.get("reversal_journal_ids") or "[]"
            try: ids = json.loads(raw) if isinstance(raw, str) else raw
            except Exception: ids = []
            return {"success": True, "duplicate": True, "doc_type": doc_type, "doc_id": doc_id,
                    "reversal_journal_ids": ids, "reversal_document_id": existing.get("reversal_document_id"), "reason": existing.get("reason")}
        if _period_closed(app_helpers, cursor, db_type, company_id, reversal_date):
            return {"success": False, "period_closed": True, "reversal_period_closed": True,
                    "message": "فترة تاريخ العكس مقفلة؛ اختر تاريخًا في فترة مفتوحة."}, 400

        reversal_document_id = None
        if doc_type == "pos_sale":
            conn.rollback(); cursor.close(); closed = conn
            reversal_ids, reversal_document_id = _reverse_pos(app_helpers, current_user, doc_id, reason, reversal_date)
            return {"success": True, "doc_type": doc_type, "doc_id": doc_id, "mode": "reverse", "reason": reason,
                    "reversal_date": reversal_date, "reversal_journal_ids": reversal_ids, "reversal_document_id": reversal_document_id}
        elif doc_type == "journal":
            reversal_ids = _reverse_journal(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "customer_settlement":
            reversal_ids, reversal_document_id = _reverse_customer_settlement(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "supplier_payment":
            reversal_ids, reversal_document_id = _reverse_supplier_payment(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "petty_cash":
            reversal_ids, reversal_document_id = _reverse_petty(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "customer_deposit":
            reversal_ids, reversal_document_id = _reverse_deposit(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "cost_entry":
            reversal_ids, reversal_document_id = _reverse_cost(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "purchase_request":
            reversal_ids, reversal_document_id = _reverse_purchase_request(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "work_order":
            reversal_ids, reversal_document_id = _reverse_work_order(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "goods_receipt":
            reversal_ids, reversal_document_id = _reverse_goods_receipt(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        elif doc_type == "sales_return":
            reversal_ids, reversal_document_id = _reverse_sales_return(app_helpers, cursor, db_type, current_user, doc_id, reason, reversal_date)
        else:
            raise DocumentError("نوع المستند غير مدعوم للعكس.")
        _record_reversal(app_helpers, cursor, db_type, current_user, doc_type, doc_id, reason, reversal_date, reversal_ids, reversal_document_id)
        _audit(app_helpers, cursor, db_type, current_user, "reverse_document", doc_type, doc_id, original,
               {"reason": reason, "reversal_date": reversal_date, "reversal_journal_ids": reversal_ids, "reversal_document_id": reversal_document_id})
        conn.commit(); cursor.close(); return {"success": True, "doc_type": doc_type, "doc_id": doc_id, "mode": "reverse", "reason": reason,
                "reversal_date": reversal_date, "reversal_journal_ids": reversal_ids, "reversal_document_id": reversal_document_id}
    except Exception:
        conn.rollback(); cursor.close(); raise


def _original_period(row, doc_type):
    if doc_type == "work_order":
        value = ((row or {}).get("actual_start") or (row or {}).get("planned_start") or
                 (row or {}).get("created_at") or "")
    else:
        value = (row or {}).get(DATE_FIELDS.get(doc_type, "created_at")) or (row or {}).get("created_at") or ""
    return str(value)[:10]


def _archive(cursor, p, table, row):
    value = json.dumps(row, default=str)
    placeholder1, placeholder2 = ("%s", "%s") if p == "%s" else ("?", "?")
    cursor.execute(f"INSERT INTO test_data_archive (source_table,row_json) VALUES ({placeholder1},{placeholder2})", (table, value))


def delete_document(app_helpers, doc_type, doc_id, current_user, data):
    """Hard-delete only safe manual/unposted documents; posted documents require reversal."""
    doc_type = _type(doc_type); reason = _reason(data)
    if doc_type not in TABLES:
        raise DocumentError("نوع المستند غير مدعوم.")
    company_id = current_user["company_id"]; conn = app_helpers.get_db(); db_type = app_helpers.get_db_type(); cursor = conn.cursor(); p = app_helpers._ph(db_type)
    try:
        original = _fetch_doc(app_helpers, cursor, db_type, doc_type, doc_id, company_id)
        if _reversal_exists(app_helpers, cursor, db_type, company_id, doc_type, doc_id, "reverse") or _reversal_exists(app_helpers, cursor, db_type, company_id, doc_type, doc_id, "delete"):
            return {"success": False, "message": "المستند معكوس/محذوف سابقًا.", "reverse_available": False}, 409
        original_period = _original_period(original, doc_type)
        period_candidates = [original_period]
        if doc_type == "work_order":
            period_candidates += [str(original.get(field) or "")[:10] for field in ("created_at", "planned_start", "actual_start", "actual_end")]
        period_candidates = sorted({day for day in period_candidates if day})
        if any(_period_closed(app_helpers, cursor, db_type, company_id, day) for day in period_candidates):
            return {"success": False, "period_closed": True, "reverse_available": True,
                    "message": "الفترة مقفلة؛ لا يمكن الحذف. استخدم «عكس» بقيد في فترة مفتوحة."}, 400

        if doc_type == "journal":
            if original.get("reference_type") != "manual" or original.get("reference_id") is not None:
                return {"success": False, "reverse_available": True, "message": "القيود المولدة للمستندات لا تُحذف؛ اعكس المستند أو القيد."}, 400
            cursor.execute(f"SELECT COALESCE(SUM(debit),0) AS d,COALESCE(SUM(credit),0) AS c FROM journal_lines WHERE journal_id={p}", (doc_id,))
            totals = app_helpers.dict_fetchone(cursor, db_type) or {}; d = float(totals.get("d") or 0); c = float(totals.get("c") or 0)
            if d <= 0 or abs(d-c) > .01:
                return {"success": False, "reverse_available": False, "message": "القيد غير متوازن."}, 400
            cursor.execute(f"SELECT COUNT(*) AS c FROM journal_entries WHERE reference_id={p}", (doc_id,)); linked = app_helpers.dict_fetchone(cursor, db_type) or {}
            if int(linked.get("c") or linked.get("count") or 0):
                return {"success": False, "reverse_available": True, "message": "لا يمكن الحذف لوجود مستندات مرتبطة."}, 400
            _archive(cursor, p, "journal_entries", original)
            cursor.execute(f"SELECT * FROM journal_lines WHERE journal_id={p}", (doc_id,)); lines = app_helpers.dict_fetchall(cursor, db_type)
            for line in lines: _archive(cursor, p, "journal_lines", line)
            cursor.execute(f"DELETE FROM journal_lines WHERE journal_id={p}", (doc_id,)); cursor.execute(f"DELETE FROM journal_entries WHERE id={p} AND company_id={p}", (doc_id, company_id))
        elif doc_type == "cost_entry":
            cursor.execute(f"SELECT COUNT(*) AS c FROM journal_entries WHERE company_id={p} AND reference_type='cost_entry' AND reference_id={p}", (company_id, doc_id))
            linked = app_helpers.dict_fetchone(cursor, db_type) or {}
            if int(linked.get("c") or linked.get("count") or 0):
                return {"success": False, "reverse_available": True, "message": "لا يمكن الحذف لوجود قيد؛ اعكس المستند."}, 400
            _archive(cursor, p, "cost_entries", original); cursor.execute(f"DELETE FROM cost_entries WHERE id={p} AND company_id={p}", (doc_id, company_id))
        elif doc_type == "purchase_request":
            cursor.execute(f"SELECT COUNT(*) AS c FROM goods_receipts WHERE pr_id={p} AND company_id={p}", (doc_id, company_id)); receipts = app_helpers.dict_fetchone(cursor, db_type) or {}
            if int(receipts.get("c") or receipts.get("count") or 0):
                return {"success": False, "reverse_available": True, "message": "لا يمكن الحذف بعد استلام بضاعة."}, 400
            cursor.execute(f"SELECT * FROM pr_items WHERE pr_id={p}", (doc_id,)); pr_items = app_helpers.dict_fetchall(cursor, db_type)
            for item in pr_items: _archive(cursor, p, "pr_items", item)
            _archive(cursor, p, "purchase_requisitions", original)
            # Dependent approvals + items + header, after checking no GRN references.
            cursor.execute(f"DELETE FROM pr_approvals WHERE pr_id={p}", (doc_id,)); cursor.execute(f"DELETE FROM pr_items WHERE pr_id={p}", (doc_id,)); cursor.execute(f"DELETE FROM purchase_requisitions WHERE id={p} AND company_id={p}", (doc_id, company_id))
        elif doc_type == "work_order":
            status = str(original.get("status") or "planned").strip().lower()
            safe_statuses = {"planned", "draft", "requested", "approved", "released", "scheduled", "in_progress", "cancelled", "canceled"}
            if status not in safe_statuses:
                return {"success": False, "reverse_available": True, "message": "أمر الإنتاج ليس أمرًا غير مُرحّل آمنًا؛ استخدم «عكس» بعد التحقق من الأثر."}, 400
            if (abs(float(original.get("quantity_completed") or 0)) > 0.000001 or abs(float(original.get("total_cost") or 0)) > 0.005
                    or original.get("actual_start") or original.get("actual_end")):
                return {"success": False, "reverse_available": True, "message": "أمر الإنتاج لديه منفذ/تكلفة/حركات. يلزم عكس الأثر الفعلي."}, 400
            effects = _work_order_generated_effects(app_helpers, cursor, db_type, current_user, doc_id)
            if effects["has_generated_effects"]:
                return {"success": False, "reverse_available": True, "message": "أمر الإنتاج له مخزون أو قيود مولدة؛ لا يمكن الحذف."}, 400
            if db_type != "postgres":
                cursor.execute("PRAGMA foreign_key_check")
                if cursor.fetchall(): return {"success": False, "reverse_available": True, "message": "فشل فحص FK؛ لا يمكن الحذف."}, 400
            cursor.execute("SELECT COALESCE(SUM(debit),0) AS d,COALESCE(SUM(credit),0) AS c FROM journal_lines"); ledger = app_helpers.dict_fetchone(cursor, db_type) or {}
            if abs(float(ledger.get("d") or 0) - float(ledger.get("c") or 0)) > 0.01:
                return {"success": False, "reverse_available": True, "message": "الميزان غير متوازن؛ لا يمكن الحذف قبل المطابقة."}, 400
            _archive(cursor, p, "work_orders", original)
            cursor.execute(f"DELETE FROM work_orders WHERE id={p} AND company_id={p}", (doc_id, company_id))
        else:
            return {"success": False, "reverse_available": True, "period_open": True,
                    "message": "المستند مُرحّل. الحذف الصلب غير آمن؛ استخدم «عكس». في الفترة المغلقة يُرفض الحذف + تُعكس بقيد."}, 400

        _record_reversal(app_helpers, cursor, db_type, current_user, doc_type, doc_id, reason, app_helpers._today_riyadh().isoformat(), [], None, mode="delete")
        _audit(app_helpers, cursor, db_type, current_user, "delete_document", doc_type, doc_id, original,
               {"reason": reason, "mode": "delete", "original_period": original_period})
        conn.commit();  return {"success": True, "doc_type": doc_type, "doc_id": doc_id, "mode": "delete", "reason": reason, "audit": True}
    except Exception:
        conn.rollback();  raise


def register_document_reversal(app, require_roles):
    import app as app_module

    def reverse_document_action(current_user, doc_type, doc_id):
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict): return jsonify({"success": False, "message": "الطلب غير صالح."}), 400
        try:
            result = reverse_document(app_module, doc_type, doc_id, current_user, data)
        except DocumentError as exc:
            return jsonify({"success": False, "message": str(exc)}), 400
        except Exception as exc:
            return jsonify({"success": False, "message": app_module._safe_user_error(exc, "تعذر عكس المستند بدون تغيير القيود أو المخزون.")}), 400
        if isinstance(result, tuple):
            payload, status = result; return jsonify(payload), status
        return jsonify(result)

    def delete_document_action(current_user, doc_type, doc_id):
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict): return jsonify({"success": False, "message": "الطلب غير صالح."}), 400
        try:
            result = delete_document(app_module, doc_type, doc_id, current_user, data)
        except DocumentError as exc:
            return jsonify({"success": False, "message": str(exc)}), 400
        except Exception as exc:
            return jsonify({"success": False, "message": app_module._safe_user_error(exc, "تعذر الحذف بدون كسر الروابط أو الحسابات.")}), 400
        if isinstance(result, tuple):
            payload, status = result; return jsonify(payload), status
        return jsonify(result)

    protected_reverse = require_roles(*ROLES)(reverse_document_action)
    protected_delete = require_roles(*ROLES)(delete_document_action)
    app.add_url_rule("/api/documents/<doc_type>/<int:doc_id>/reverse", "reverse_document_action", protected_reverse, methods=["POST"])
    app.add_url_rule("/api/documents/<doc_type>/<int:doc_id>", "delete_document_action", protected_delete, methods=["DELETE"])
    return app
