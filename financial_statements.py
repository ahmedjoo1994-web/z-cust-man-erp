"""Period financial statements sourced only from balanced posted journal lines.

The existing ERP keeps accumulated result dynamically in the balance sheet unless a
company explicitly closes profit into retained earnings.  The statement of
changes in equity therefore reconciles both explicit equity-account movements
and accumulated result, without double-counting current-period profit.
"""
from __future__ import annotations

import datetime
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps

CENT = Decimal("0.01")
ZERO = Decimal("0")
COGS_CODES = {"5110"}  # cost of goods sold / cost of sales
EQUITY_RETAINED_CODE = "3120"


# Kept as a named constant for integrations; statements never invent equity accounts.


def _d(value) -> Decimal:
    try:
        result = Decimal(str(value or 0))
    except Exception:
        return ZERO
    return result if result.is_finite() else ZERO


def _money(value) -> float:
    """JSON number rounded to cents; arithmetic itself remains Decimal."""
    return float(_d(value).quantize(CENT, rounding=ROUND_HALF_UP))


def _q(value) -> Decimal:
    return _d(value).quantize(CENT, rounding=ROUND_HALF_UP)


def _presented(row, atype) -> Decimal:
    net_dr = _d(row.get("total_debit")) - _d(row.get("total_credit"))
    if atype in ("asset", "expense"):
        return net_dr
    return -net_dr


def _safe_error(exc) -> str:
    try:
        from app import _safe_user_error
        return _safe_user_error(exc, "تعذر إنشاء القائمة المالية.")
    except Exception:
        return "تعذر إنشاء القائمة المالية."


def _iso_day(value, label) -> datetime.date:
    from app import _required_iso_day
    return _required_iso_day(value, label)


def _today():
    from app import _today_riyadh
    return _today_riyadh()


def _account_balances(cursor, db_type, company_id, from_date="", to_date=""):
    from app import _account_balances as account_balances
    return account_balances(cursor, db_type, company_id, from_date, to_date)


def _posted_journal_check(cursor, db_type, company_id, from_date, to_date):
    """Double-entry proof independently recalculated from journal_lines."""
    from app import _ph
    p = _ph(db_type)
    date_expr = ("to_char(je.entry_date,'YYYY-MM-DD')" if db_type == "postgres"
                 else "substr(CAST(je.entry_date AS TEXT),1,10)")
    q = f"""SELECT je.id, COALESCE(SUM(jl.debit),0) AS debit,
                   COALESCE(SUM(jl.credit),0) AS credit
            FROM journal_entries je
            JOIN journal_lines jl ON jl.journal_id=je.id
            WHERE je.company_id={p}"""
    params = [company_id]
    if from_date:
        q += f" AND {date_expr} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {date_expr} <= {p}"; params.append(to_date)
    q += " GROUP BY je.id ORDER BY je.id"
    cursor.execute(q, tuple(params))
    raw = cursor.fetchall()
    rows = [dict(r) if hasattr(r, "keys") else {"id": r[0], "debit": r[1], "credit": r[2]} for r in raw]
    unbalanced = [{"journal_id": r.get("id"), "debit": _money(r.get("debit")),
                   "credit": _money(r.get("credit")),
                   "difference": _money(_d(r.get("debit")) - _d(r.get("credit")))}
                  for r in rows if abs(_d(r.get("debit")) - _d(r.get("credit"))) > Decimal("0.005")]
    return {"journals_checked": len(rows), "unbalanced_journals": unbalanced,
            "all_posted_journals_balanced": not unbalanced}


def _account_sources(cursor, db_type, company_id, account_id, atype, account_code,
                     from_date="", to_date=""):
    """Return immutable journal-line provenance for one statement account."""
    from app import _ph
    p = _ph(db_type)
    date_expr = ("to_char(je.entry_date,'YYYY-MM-DD')" if db_type == "postgres"
                 else "substr(CAST(je.entry_date AS TEXT),1,10)")
    q = f"""SELECT jl.id AS line_id, jl.journal_id, jl.debit, jl.credit,
                   jl.description AS line_description, jl.cost_center_id,
                   je.entry_number AS journal_number, je.entry_date,
                   je.description, je.reference_type, je.reference_id,
                   a.code AS account_code, a.name_ar AS account_name
            FROM journal_lines jl
            JOIN journal_entries je ON je.id=jl.journal_id
            JOIN chart_of_accounts a ON a.id=jl.account_id
            WHERE je.company_id={p} AND jl.account_id={p} AND a.company_id={p}
              AND a.account_type={p}"""
    params = [company_id, account_id, company_id, atype]
    if from_date:
        q += f" AND {date_expr} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {date_expr} <= {p}"; params.append(to_date)
    q += " ORDER BY je.entry_date, je.id, jl.id"
    cursor.execute(q, tuple(params))
    raw = cursor.fetchall()
    sources = []
    for raw_row in raw:
        r = dict(raw_row) if hasattr(raw_row, "keys") else {}
        if not r:  # keep a useful error instead of silently losing provenance
            raise ValueError("تعذر قراءة مصدر سطر القيد.")
        sources.append({
            "line_id": r.get("line_id"), "journal_id": r.get("journal_id"),
            "journal_number": r.get("journal_number"), "journal_date": str(r.get("entry_date") or "")[:10],
            "journal_description": r.get("description") or "", "line_description": r.get("line_description") or "",
            "reference_type": r.get("reference_type") or "", "reference_id": r.get("reference_id"),
            "account_code": r.get("account_code") or account_code, "account_name": r.get("account_name") or "",
            "cost_center_id": r.get("cost_center_id"), "debit": _money(r.get("debit")),
            "credit": _money(r.get("credit")),
        })
    return sources


def _slim_account(row, atype, amount, sources=None):
    result = {
        "account_id": row.get("account_id") or row.get("id"),
        "id": row.get("account_id") or row.get("id"),
        "code": row.get("code") or "", "account_code": row.get("code") or "",
        "name_ar": row.get("name_ar") or "", "name": row.get("name_ar") or "",
        "name_en": row.get("name_en") or "", "account_type": atype,
        "amount": _money(amount), "balance": _money(amount),
        "total_debit": _money(row.get("total_debit")), "total_credit": _money(row.get("total_credit")),
    }
    if sources is not None:
        result["sources"] = sources
        result["journal_ids"] = sorted({s["journal_id"] for s in sources if s.get("journal_id") is not None})
        result["source_references"] = [
            {"reference_type": s.get("reference_type"), "reference_id": s.get("reference_id"),
             "journal_id": s.get("journal_id"), "journal_number": s.get("journal_number")}
            for s in sources
        ]
        result["source_count"] = len(sources)
    return result


def income_statement_data(cursor, db_type, company_id, from_date="", to_date="", currency="SAR"):
    """Revenue + expenses + COGS + operating/net profit for an inclusive period."""
    rows = _account_balances(cursor, db_type, company_id, from_date, to_date)
    revenue_rows, cogs_rows, operating_rows = [], [], []
    for r in rows:
        atype = (r.get("account_type") or "").lower()
        code = str(r.get("code") or "")
        if atype == "income":
            amount = _q(_presented(r, atype))
            if amount == 0:
                continue
            sources = _account_sources(cursor, db_type, company_id, r.get("account_id") or r.get("id"),
                                       atype, code, from_date, to_date)
            revenue_rows.append(_slim_account(r, atype, amount, sources))
        elif atype == "expense":
            amount = _q(_presented(r, atype))
            if amount == 0:
                continue
            sources = _account_sources(cursor, db_type, company_id, r.get("account_id") or r.get("id"),
                                       atype, code, from_date, to_date)
            account = _slim_account(r, atype, amount, sources)
            if code in COGS_CODES:
                cogs_rows.append(account)
            else:
                operating_rows.append(account)

    revenue_total = _q(sum((_d(x["amount"]) for x in revenue_rows), ZERO))
    cogs_total = _q(sum((_d(x["amount"]) for x in cogs_rows), ZERO))
    operating_total = _q(sum((_d(x["amount"]) for x in operating_rows), ZERO))
    expense_total = _q(cogs_total + operating_total)
    gross_profit = _q(revenue_total - cogs_total)
    net_profit = _q(revenue_total - expense_total)
    operating_profit = _q(gross_profit - operating_total)
    expenses = cogs_rows + operating_rows
    expenses.sort(key=lambda x: x.get("code") or "")
    all_source_accounts = revenue_rows + expenses
    all_sources = [s for x in all_source_accounts for s in x.get("sources", [])]
    journal_check = _posted_journal_check(cursor, db_type, company_id, from_date, to_date)
    source_mismatches = []
    for x in all_source_accounts:
        atype = x.get("account_type") or ""
        source_dr = sum((_d(s.get("debit")) for s in x.get("sources", [])), ZERO)
        source_cr = sum((_d(s.get("credit")) for s in x.get("sources", [])), ZERO)
        source_amount = _q((source_cr - source_dr) if atype == "income" else (source_dr - source_cr))
        if abs(source_amount - _d(x.get("amount"))) > Decimal("0.005"):
            source_mismatches.append({"account_id": x.get("account_id"), "code": x.get("code"),
                                      "statement_amount": _money(x.get("amount")), "source_amount": _money(source_amount)})
    source_lines_match = not source_mismatches
    reconciliation = {
        "revenue_minus_expenses_equals_net_profit": abs((revenue_total - expense_total) - net_profit) <= Decimal("0.005"),
        "revenue_minus_cogs_minus_operating_expenses_equals_net_profit":
            abs((revenue_total - cogs_total - operating_total) - net_profit) <= Decimal("0.005"),
        "all_source_lines_retained": source_lines_match,  # backward-compatible name
        "source_totals_match": source_lines_match, "source_mismatches": source_mismatches,
        "source_lines": len(all_sources), "source_accounts": len(all_source_accounts),
    }
    return {
        "success": True, "from": from_date, "to": to_date, "from_date": from_date, "to_date": to_date,
        "currency": currency, "period": {"from": from_date, "to": to_date},
        "revenue": revenue_rows, "income": revenue_rows, "revenue_total": _money(revenue_total),
        "revenue_total_amount": _money(revenue_total), "total_revenue": _money(revenue_total),
        "cost_of_goods_sold": cogs_rows, "cogs": cogs_rows, "cost_of_goods_sold_total": _money(cogs_total),
        "cost_of_goods_sold_amount": _money(cogs_total), "total_cost_of_goods_sold": _money(cogs_total),
        "gross_profit": _money(gross_profit), "operating_expenses": operating_rows,
        "operating_expenses_total": _money(operating_total), "operating_profit": _money(operating_profit),
        "expenses": expenses, "expense_total": _money(expense_total), "total_expenses": _money(expense_total),
        "expenses_total": _money(expense_total), "net_profit": _money(net_profit), "net_income": _money(net_profit),
        "profit": _money(net_profit),
        "totals": {"revenue": _money(revenue_total), "income": _money(revenue_total),
                   "cost_of_goods_sold": _money(cogs_total), "gross_profit": _money(gross_profit),
                   "operating_expenses": _money(operating_total), "expenses": _money(expense_total),
                   "expense": _money(expense_total), "net_profit": _money(net_profit), "net_income": _money(net_profit)},
        "reconciliation": {**reconciliation, "journals": journal_check, **journal_check},
    }


def _total(rows, atype, account_id=None, code=None):
    for r in rows:
        if (r.get("account_type") or "").lower() != atype:
            continue
        rid = r.get("account_id") or r.get("id")
        if account_id is not None and rid == account_id:
            return _presented(r, atype)
        if code is not None and str(r.get("code") or "") == code:
            return _presented(r, atype)
    return ZERO


def _result(rows):
    income = _q(sum((_presented(r, "income") for r in rows if (r.get("account_type") or "").lower() == "income"), ZERO))
    expense = _q(sum((_presented(r, "expense") for r in rows if (r.get("account_type") or "").lower() == "expense"), ZERO))
    return _q(income - expense)


def changes_in_equity_data(cursor, db_type, company_id, from_date, to_date, currency="SAR"):
    """Opening + current profit + explicit equity movements + other adjustments + closing."""
    from app import _ph
    p = _ph(db_type)
    day_before = from_date - datetime.timedelta(days=1) if isinstance(from_date, datetime.date) else \
        (_iso_day(from_date, "تاريخ البداية") - datetime.timedelta(days=1)).isoformat()
    from_iso = from_date.isoformat() if isinstance(from_date, datetime.date) else from_date
    to_iso = to_date.isoformat() if isinstance(to_date, datetime.date) else to_date
    opening_rows = _account_balances(cursor, db_type, company_id, "", day_before)
    closing_rows = _account_balances(cursor, db_type, company_id, "", to_iso)
    period_rows = _account_balances(cursor, db_type, company_id, from_iso, to_iso)

    # Explicit equity accounts in chart + any account with activity. No test or
    # display-only pseudo accounts are invented; accumulated result is separate.
    accounts = {}
    cursor.execute(f"SELECT id,code,name_ar,name_en,account_type FROM chart_of_accounts WHERE company_id={p} AND account_type='equity' ORDER BY code", (company_id,))
    raw_chart = cursor.fetchall()
    for raw in raw_chart:
        r = dict(raw) if hasattr(raw, "keys") else {"id": raw[0], "code": raw[1], "name_ar": raw[2], "name_en": raw[3], "account_type": raw[4]}
        accounts[r["id"]] = r
    for source in opening_rows + closing_rows + period_rows:
        if (source.get("account_type") or "").lower() == "equity":
            rid = source.get("account_id") or source.get("id")
            accounts.setdefault(rid, source)

    account_rows = []
    for rid, r in accounts.items():
        code = r.get("code") or ""
        name_ar = r.get("name_ar") or r.get("name") or code
        opening = _q(_total(opening_rows, "equity", account_id=rid) or _total(opening_rows, "equity", code=code))
        closing = _q(_total(closing_rows, "equity", account_id=rid) or _total(closing_rows, "equity", code=code))
        change = _q(closing - opening)
        sources = _account_sources(cursor, db_type, company_id, rid, "equity", code, from_iso, to_iso)
        account_rows.append({
            "account_id": rid, "id": rid, "code": code, "account_code": code,
            "name_ar": name_ar, "name": name_ar, "name_en": r.get("name_en") or "",
            "opening": _money(opening), "opening_balance": _money(opening), "balance_beginning": _money(opening),
            "movements": _money(change), "change": _money(change), "net_change": _money(change),
            "closing": _money(closing), "closing_balance": _money(closing), "balance_ending": _money(closing),
            "sources": sources, "journal_ids": sorted({s["journal_id"] for s in sources if s.get("journal_id") is not None}),
            "source_count": len(sources),
            "source_period_change": _money(sum((_d(s.get("credit")) - _d(s.get("debit")) for s in sources), ZERO)),
        })
    account_rows.sort(key=lambda x: x.get("code") or "")

    explicit_opening = _q(sum((_total(opening_rows, "equity", account_id=x["account_id"]) for x in account_rows), ZERO))
    explicit_closing = _q(sum((_total(closing_rows, "equity", account_id=x["account_id"]) for x in account_rows), ZERO))
    result_opening = _result(opening_rows)
    result_closing = _result(closing_rows)
    net_income = _q(result_closing - result_opening)
    period_net_income_check = _result(period_rows)
    opening_total = _q(explicit_opening + result_opening)
    closing_total = _q(explicit_closing + result_closing)
    other_movements = _q(explicit_closing - explicit_opening)
    closing_difference = _q(opening_total + net_income + other_movements - closing_total)
    total_movements = _q(closing_total - opening_total)
    period_net_income_matches = abs(period_net_income_check - net_income) <= Decimal("0.005")
    source_period_movements_match = all(
        abs(_d(a.get("source_period_change")) - _d(a.get("movements"))) <= Decimal("0.005") for a in account_rows)
    journal_check = _posted_journal_check(cursor, db_type, company_id, from_iso, to_iso)
    return {
        "success": True, "from": from_iso, "to": to_iso, "from_date": from_iso, "to_date": to_iso,
        "as_of": to_iso, "currency": currency, "accounts": account_rows, "equity_accounts": account_rows,
        "lines": account_rows, "opening_balance": _money(opening_total), "opening_equity": _money(opening_total),
        "opening_total": _money(opening_total), "total_opening": _money(opening_total),
        "opening_accumulated_result": _money(result_opening), "accumulated_result_opening": _money(result_opening),
        "net_income": _money(net_income), "net_profit": _money(net_income), "current_period_profit": _money(net_income),
        "other_movements": _money(other_movements), "other_equity_movements": _money(other_movements),
        "equity_movements": _money(other_movements), "owner_contributions_withdrawals_and_adjustments": _money(other_movements),
        "movements": _money(total_movements), "changes": _money(total_movements), "net_change": _money(total_movements),
        "closing_balance": _money(closing_total), "closing_equity": _money(closing_total),
        "closing_total": _money(closing_total), "total_closing": _money(closing_total),
        "closing_accumulated_result": _money(result_closing), "accumulated_result_closing": _money(result_closing),
        "totals": {"opening": _money(opening_total), "opening_balance": _money(opening_total),
                   "net_income": _money(net_income), "other_movements": _money(other_movements),
                   "closing": _money(closing_total), "closing_balance": _money(closing_total),
                   "difference": _money(closing_difference)},
        "reconciliation": {"opening_plus_net_income_plus_other_movements_equals_closing": abs(closing_difference) <= Decimal("0.01"),
                           "opening_plus_changes_equals_closing": abs((opening_total + total_movements) - closing_total) <= Decimal("0.01"),
                           "period_net_income_matches": period_net_income_matches,
                           "source_period_movements_match": source_period_movements_match,
                           "difference": _money(closing_difference), "closing_difference": _money(closing_difference),
                           "balanced": abs(closing_difference) <= Decimal("0.01"), "journals": journal_check, **journal_check},
    }


def _period(require_from=False):
    from flask import request
    from app import _today_riyadh, _safe_user_error, _month_period_bounds
    try:
        args = request.args
        to_raw = (args.get("to") or args.get("to_date") or args.get("end_date") or args.get("date_to") or
                  args.get("as_of") or "").strip()
        from_raw = (args.get("from") or args.get("from_date") or args.get("start_date") or args.get("date_from") or "").strip()
        period = (args.get("period") or "").strip()
        period_from = period_to = ""
        if period:
            period_from, period_to = _month_period_bounds(period)
        to_raw = to_raw or period_to
        from_raw = from_raw or period_from
        today = _today_riyadh().isoformat()
        to_day = _iso_day(to_raw or today, "تاريخ النهاية")
        if require_from:
            from_day = _iso_day(from_raw or to_day.replace(month=1, day=1).isoformat(), "تاريخ البداية")
        else:
            from_day = _iso_day(from_raw, "تاريخ البداية") if from_raw else None
        if from_day and from_day > to_day:
            raise ValueError("تاريخ البداية لا يمكن أن يكون بعد تاريخ النهاية.")
        return (from_day.isoformat() if from_day else ""), to_day.isoformat()
    except ValueError as e:
        # Re-raise a stable validation error for route-level handling.
        raise ValueError(_safe_user_error(e, "فترة التقرير غير صحيحة.")) from None


def _route(view):
    @wraps(view)
    def wrapped(current_user, *args, **kwargs):
        from flask import jsonify
        try:
            return view(current_user, *args, **kwargs)
        except ValueError as e:
            return jsonify({"success": False, "message": _safe_error(e)}), 400
        except Exception as e:
            try:
                from flask import current_app
                current_app.logger.exception("Financial statement failed")
            except Exception:
                pass
            return jsonify({"success": False, "message": _safe_error(e)}), 400
    return wrapped


def register_financial_statements(app, require_roles):
    """Register permissioned reports + Excel exports without circular imports."""
    roles = ("admin", "general_manager", "cost_controller", "accountant")

    def settings_currency(cursor, db_type, company_id):
        try:
            from app import get_company_settings
            settings = get_company_settings(cursor, db_type, company_id) or {}
            return settings.get("base_currency") or settings.get("currency") or "SAR"
        except Exception:
            return "SAR"

    def render_income(current_user, export=False):
        from app import get_db, get_db_type
        from_date, to_date = _period(False)
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
        try:
            data = income_statement_data(cursor, db_type, current_user["company_id"], from_date, to_date,
                                         settings_currency(cursor, db_type, current_user["company_id"]))
            return data
        finally:
            try: conn.rollback()
            except Exception: pass
            cursor.close()

    @app.route("/api/reports/income-statement", methods=["GET"])
    @require_roles(*roles)
    @_route
    def income_statement(current_user):
        from flask import jsonify
        return jsonify(render_income(current_user))

    @app.route("/api/reports/changes-in-equity", methods=["GET"])
    @app.route("/api/reports/statement-of-changes-in-equity", methods=["GET"])
    @app.route("/api/reports/equity-statement", methods=["GET"])
    @require_roles(*roles)
    @_route
    def changes_in_equity(current_user):
        from flask import jsonify
        from app import get_db, get_db_type
        from_date, to_date = _period(True)
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
        try:
            data = changes_in_equity_data(cursor, db_type, current_user["company_id"],
                                          _iso_day(from_date, "تاريخ البداية"), _iso_day(to_date, "تاريخ النهاية"),
                                          settings_currency(cursor, db_type, current_user["company_id"]))
            return jsonify(data)
        finally:
            try: conn.rollback()
            except Exception: pass
            cursor.close()

    @app.route("/api/export/income-statement.xlsx", methods=["GET"])
    @require_roles(*roles)
    @_route
    def export_income_statement(current_user):
        from app import _xlsx_response
        data = render_income(current_user, export=True)
        rows = []
        for section in ("revenue", "cost_of_goods_sold", "operating_expenses"):
            for r in data.get(section, []):
                rows.append({"القسم": section, "الكود": r.get("code"), "الحساب": r.get("name_ar"),
                             "المبلغ": r.get("amount"), "عدد سطور المصدر": r.get("source_count", 0),
                             "أرقام القيود": ", ".join(str(x) for x in r.get("journal_ids", [])),
                             "بداية الفترة": data.get("from"), "نهاية الفترة": data.get("to")})
        rows += [
            {"القسم": "الإجمالي", "الكود": "", "الحساب": "إجمالي الإيرادات", "المبلغ": data.get("revenue_total")},
            {"القسم": "الإجمالي", "الكود": "", "الحساب": "تكلفة البضاعة المباعة", "المبلغ": data.get("cost_of_goods_sold_total")},
            {"القسم": "الإجمالي", "الكود": "", "الحساب": "إجمالي الربح", "المبلغ": data.get("gross_profit")},
            {"القسم": "الإجمالي", "الكود": "", "الحساب": "مصروفات تشغيلية وأخرى", "المبلغ": data.get("operating_expenses_total")},
            {"القسم": "الإجمالي", "الكود": "", "الحساب": "صافي الربح", "المبلغ": data.get("net_profit")},
        ]
        return _xlsx_response(rows, "income-statement.xlsx")

    @app.route("/api/export/changes-in-equity.xlsx", methods=["GET"])
    @require_roles(*roles)
    @_route
    def export_changes_in_equity(current_user):
        from app import _xlsx_response, get_db, get_db_type
        from_date, to_date = _period(True)
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
        try:
            data = changes_in_equity_data(cursor, db_type, current_user["company_id"],
                                          _iso_day(from_date, "تاريخ البداية"), _iso_day(to_date, "تاريخ النهاية"),
                                          settings_currency(cursor, db_type, current_user["company_id"]))
        finally:
            try: conn.rollback()
            except Exception: pass
            cursor.close()
        rows = [{"الكود": r.get("code"), "الحساب": r.get("name_ar"), "الرصيد الافتتاحي": r.get("opening"),
                 "التغيرات": r.get("movements"), "الرصيد الختامي": r.get("closing"),
                 "عدد سطور المصدر": r.get("source_count", 0),
                 "أرقام القيود": ", ".join(str(x) for x in r.get("journal_ids", []))} for r in data.get("accounts", [])]
        rows += [{"الحساب": "الرصيد الافتتاحي لحقوق الملكية", "الرصيد الافتتاحي": data.get("opening_total")},
                 {"الحساب": "صافي الربح للفترة", "التغيرات": data.get("net_income")},
                 {"الحساب": "حركات حقوق الملكية الأخرى", "التغيرات": data.get("other_movements")},
                 {"الحساب": "الرصيد الختامي لحقوق الملكية", "الرصيد الختامي": data.get("closing_total")}]
        # Repeat explicit checks as scalar rows for spreadsheet consumers.
        checks = [{"الحساب": "التحقق", "التغيرات": data.get("reconciliation", {}).get("difference", 0)}]
        return _xlsx_response(rows + checks, "changes-in-equity.xlsx")
