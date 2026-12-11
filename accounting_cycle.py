"""Period lifecycle + per-account ledger + opening balances; tenant-safe + audited.

Does not close/reopen or alter any existing period automatically. Opening entries
are normal balanced posted journals; nothing is rewritten retroactively.
"""
from __future__ import annotations

import json
from flask import jsonify, request


def _p(db_type): return "%s" if db_type == "postgres" else "?"


def _one(cursor, db_type, row=None):
    return row


def _dict_fetchone(app_helpers, cursor, db_type): return app_helpers.dict_fetchone(cursor, db_type)
def _dict_fetchall(app_helpers, cursor, db_type): return app_helpers.dict_fetchall(cursor, db_type)


def _period_closed(app_helpers, cursor, db_type, company_id, day):
    return app_helpers.is_period_closed(cursor, db_type, day, company_id) if _accepts_company(app_helpers.is_period_closed) else app_helpers.is_period_closed(cursor, db_type, day)


def _accepts_company(fn):
    try:
        import inspect
        return len(inspect.signature(fn).parameters) >= 4
    except Exception:
        return False


def _audit(app_helpers, cursor, db_type, current_user, action, entity, entity_id, before=None, after=None):
    p = _p(db_type)
    cursor.execute(
        f"INSERT INTO audit_log (user_id,username,action,entity,entity_id,before_json,after_json,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
        (current_user.get("id"), current_user.get("username"), action, entity, entity_id,
         json.dumps(before, default=str) if before is not None else None,
         json.dumps(after, default=str) if after is not None else None, current_user["company_id"]))


def _error(exc):
    try:
        from app import _safe_user_error
        return _safe_user_error(exc, "تعذر إنشاء القائمة المالية.")
    except Exception:
        return "تعذر إنشاء القائمة المالية."


def register_accounting_cycle(app, require_roles):
    import app as app_helpers
    roles = ("admin", "general_manager", "cost_controller", "accountant")
    period_roles = ("admin", "general_manager", "cost_controller")
    p_name = "%s"

    def conn_cursor(): return app_helpers.get_db(), app_helpers.get_db_type(), app_helpers.get_db().cursor()

    @app.route("/api/reports/ledger", methods=["GET"])
    @app.route("/api/reports/general-ledger", methods=["GET"])
    @app.route("/api/reports/account-ledger", methods=["GET"])
    @app.route("/api/ledger", methods=["GET"])
    @require_roles(*roles)
    def general_ledger(current_user):
        try:
            from app import _required_iso_day
            args = request.args
            from_date = (args.get("from") or args.get("from_date") or args.get("start_date") or "").strip()
            to_date = (args.get("to") or args.get("to_date") or args.get("end_date") or args.get("as_of") or "").strip()
            if from_date: _required_iso_day(from_date, "تاريخ البداية")
            if to_date: _required_iso_day(to_date, "تاريخ النهاية")
            if from_date and to_date and from_date > to_date: raise ValueError("تاريخ البداية لا يمكن أن يكون بعد تاريخ النهاية.")
            account_id_raw = (args.get("account_id") or "").strip(); account_code = (args.get("account_code") or args.get("code") or "").strip()
            try: account_id = int(account_id_raw) if account_id_raw else None
            except ValueError: raise ValueError("رقم الحساب غير صحيح.")
            conn, db_type, cursor = conn_cursor(); p = _p(db_type); cid = current_user["company_id"]
            date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == "postgres" else "substr(CAST(je.entry_date AS TEXT),1,10)"
            source = """FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id JOIN chart_of_accounts a ON a.id=jl.account_id
                        WHERE je.company_id=P AND a.company_id=P""".replace("P", p)
            base_params = [cid, cid]
            account_conditions = ""
            if account_id is not None: account_conditions += f" AND jl.account_id={p}"; base_params.append(account_id)
            if account_code: account_conditions += f" AND a.code={p}"; base_params.append(account_code)
            chart_q = f"SELECT a.id AS account_id,a.code,a.name_ar,a.name_en,a.account_type FROM chart_of_accounts a WHERE a.company_id={p}"
            chart_params = [cid]; chart_conditions = ""
            if account_id is not None: chart_conditions += f" AND a.id={p}"; chart_params.append(account_id)
            if account_code: chart_conditions += f" AND a.code={p}"; chart_params.append(account_code)
            cursor.execute(chart_q + chart_conditions + " ORDER BY a.code", tuple(chart_params)); chart_rows = _dict_fetchall(app_helpers, cursor, db_type)
            ledger = []
            for account in chart_rows:
                aid = account["account_id"]; code = account.get("code") or ""; atype = (account.get("account_type") or "").lower()
                # Opening = all periods before from_date; period = inclusive from/to; closing = all periods through to_date.
                if from_date:
                    cursor.execute(f"""SELECT COALESCE(SUM(jl.debit),0) AS d,COALESCE(SUM(jl.credit),0) AS c
                        FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id JOIN chart_of_accounts a ON a.id=jl.account_id
                        WHERE je.company_id={p} AND a.company_id={p} AND jl.account_id={p} AND {date_expr} < {p}""", (cid, cid, aid, from_date))
                    opened = _dict_fetchone(app_helpers, cursor, db_type) or {}
                else: opened = {"d": 0, "c": 0}
                period_conditions = [f"je.company_id={p}", f"a.company_id={p}", f"jl.account_id={p}"]; period_params = [cid, cid, aid]
                if from_date: period_conditions.append(f"{date_expr} >= {p}"); period_params.append(from_date)
                if to_date: period_conditions.append(f"{date_expr} <= {p}"); period_params.append(to_date)
                cursor.execute(f"""SELECT jl.id AS line_id,jl.journal_id,jl.debit,jl.credit,jl.description AS line_description,jl.cost_center_id,
                    je.entry_number,je.entry_date,je.description,je.reference_type,je.reference_id,a.code AS account_code,a.name_ar AS account_name
                    FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id JOIN chart_of_accounts a ON a.id=jl.account_id
                    WHERE {' AND '.join(period_conditions)} ORDER BY je.entry_date,je.id,jl.id""", tuple(period_params))
                raw_lines = _dict_fetchall(app_helpers, cursor, db_type)
                period_dr = sum(float(x.get("debit") or 0) for x in raw_lines); period_cr = sum(float(x.get("credit") or 0) for x in raw_lines)
                open_dr = float(opened.get("d") or 0); open_cr = float(opened.get("c") or 0); running = open_dr - open_cr
                # Running balance in each account's normal balance direction; raw running + signed raw retained.
                raw_opening = running; raw_running = running
                opening = -raw_opening if atype in ("liability", "equity", "income") else raw_opening
                lines = []
                for x in raw_lines:
                    dr = float(x.get("debit") or 0); cr = float(x.get("credit") or 0); raw_running += dr - cr
                    normal_running = -raw_running if atype in ("liability", "equity", "income") else raw_running
                    lines.append({**x, "journal_number": x.get("entry_number"), "journal_date": str(x.get("entry_date") or "")[:10],
                                  "journal_description": x.get("description") or "", "account_id": aid, "debit": round(dr, 2), "credit": round(cr, 2),
                                  "running_balance_raw": round(raw_running, 2), "running_balance": round(normal_running, 2),
                                  "running_balance_signed": round(raw_running, 2), "running_balance_credit": round(max(-raw_running, 0), 2),
                                  "running_balance_debit": round(max(raw_running, 0), 2)})
                close_dr = open_dr; close_cr = open_cr
                closing_conditions = [f"je.company_id={p}", f"a.company_id={p}", f"jl.account_id={p}"]; closing_params = [cid, cid, aid]
                if to_date: closing_conditions.append(f"{date_expr} <= {p}"); closing_params.append(to_date)
                cursor.execute(f"""SELECT COALESCE(SUM(jl.debit),0) AS d,COALESCE(SUM(jl.credit),0) AS c
                    FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id JOIN chart_of_accounts a ON a.id=jl.account_id
                    WHERE {' AND '.join(closing_conditions)}""", tuple(closing_params)); closed_raw = _dict_fetchone(app_helpers, cursor, db_type) or {}
                closed_dr = float(closed_raw.get("d") or 0); closed_cr = float(closed_raw.get("c") or 0); raw_closing = closed_dr - closed_cr
                closing = -raw_closing if atype in ("liability", "equity", "income") else raw_closing
                ledger.append({**account, "code": code, "account_code": code, "name": account.get("name_ar") or "", "account_type": atype,
                    "opening_balance": round(opening, 2), "opening": round(opening, 2), "opening_raw": round(raw_opening, 2),
                    "opening_debit": round(open_dr, 2), "opening_credit": round(open_cr, 2),
                    "period_debit": round(period_dr, 2), "period_credit": round(period_cr, 2), "debit": round(period_dr, 2), "credit": round(period_cr, 2),
                    "movement_debit": round(period_dr, 2), "movement_credit": round(period_cr, 2), "movements": lines, "lines": lines, "sources": lines,
                    "closing_balance": round(closing, 2), "closing": round(closing, 2), "closing_raw": round(raw_closing, 2),
                    "closing_debit": round(max(raw_closing, 0), 2), "closing_credit": round(max(-raw_closing, 0), 2),
                    "source_count": len(lines), "reconciliation": abs((raw_opening + period_dr - period_cr) - raw_closing) <= 0.01 if to_date else True})
            cursor.close(); conn.rollback()
            return jsonify({"success": True, "from": from_date, "to": to_date, "from_date": from_date, "to_date": to_date,
                            "accounts": ledger, "ledger": ledger, "account": ledger[0] if len(ledger) == 1 else None,
                            "totals": {"debit": round(sum(x.get("period_debit", 0) for x in ledger), 2),
                                       "credit": round(sum(x.get("period_credit", 0) for x in ledger), 2),
                                       "opening": round(sum(x.get("opening_balance", 0) for x in ledger), 2),
                                       "closing": round(sum(x.get("closing_balance", 0) for x in ledger), 2)}})
        except ValueError as e: return jsonify({"success": False, "message": str(e)}), 400
        except Exception as e: return jsonify({"success": False, "message": _error(e)}), 400

    @app.route("/api/export/ledger.xlsx", methods=["GET"])
    @app.route("/api/export/general-ledger.xlsx", methods=["GET"])
    @require_roles(*roles)
    def export_ledger(current_user):
        from app import _xlsx_response
        inner = general_ledger.__wrapped__  # require_roles exposes original view; token_required is already bypassed here
        result = inner(current_user); status = 200
        if isinstance(result, tuple): result, status = result[0], result[1]
        payload = result.get_json() or {}
        if status != 200 or payload.get("success") is False: return jsonify(payload), status
        rows = []
        for account in payload.get("accounts", []):
            base = {"الكود": account.get("code"), "الحساب": account.get("name_ar"), "النوع": account.get("account_type"),
                    "الرصيد الافتتاحي": account.get("opening_balance"), "مدين الفترة": account.get("period_debit"),
                    "دائن الفترة": account.get("period_credit"), "الرصيد الختامي": account.get("closing_balance"), "العملة": "SAR"}
            if not account.get("lines"):
                rows.append(base); continue
            for line in account.get("lines", []):
                rows.append({**base, "رقم القيد": line.get("journal_number"), "رقم السطر": line.get("line_id"),
                             "التاريخ": line.get("journal_date"), "البيان": line.get("journal_description"), "تفصيل السطر": line.get("line_description"),
                             "مرجع": str(line.get("reference_type") or "") + ":" + str(line.get("reference_id") or ""),
                             "مدين السطر": line.get("debit"), "دائن السطر": line.get("credit"), "الرصيد الجاري": line.get("running_balance"),
                             "مركز التكلفة": line.get("cost_center_id")})
        return _xlsx_response(rows, "general-ledger.xlsx")

    @app.route("/api/periods/opening-balance", methods=["POST"])
    @app.route("/api/periods/opening", methods=["POST"])
    @require_roles(*period_roles)
    def opening_balance(current_user):
        conn = None; cursor = None
        try:
            from app import _required_iso_day, post_journal, _unique_number
            data = request.get_json(silent=True) or {}; if_not_dict = not isinstance(data, dict)
            if if_not_dict: raise ValueError("الطلب غير صالح.")
            period = str(data.get("period") or "").strip()[:7]; entry_date_raw = str(data.get("entry_date") or data.get("date") or "").strip()
            if period:
                _required_iso_day(period + "-01", "الفترة"); entry_date_raw = entry_date_raw or period + "-01"
            elif entry_date_raw:
                entry_date_raw = _required_iso_day(entry_date_raw, "تاريخ الرصيد الافتتاحي").isoformat(); period = entry_date_raw[:7]
            else: raise ValueError("الفترة YYYY-MM أو تاريخ الرصيد الافتتاحي إلزامي.")
            entry_day = _required_iso_day(entry_date_raw, "تاريخ الرصيد الافتتاحي"); period = period or entry_day.isoformat()[:7]
            if len(period) != 7 or period[:4] != entry_day.isoformat()[:4] or period[5:7] != entry_day.isoformat()[5:7]:
                raise ValueError("التاريخ يجب أن يكون داخل الفترة المحددة.")
            reason = str(data.get("reason") or "Opening balances").strip();
            if len(reason) < 3 or len(reason) > 500: raise ValueError("سبب الرصيد الافتتاحي إلزامي (3–500 حرف).")
            raw_lines = data.get("lines") or data.get("entries") or data.get("balances") or []
            if not isinstance(raw_lines, list) or len(raw_lines) < 2: raise ValueError("أضف سطرين على الأقل للرصيد الافتتاحي.")
            lines = []
            for i, line in enumerate(raw_lines, 1):
                if not isinstance(line, dict): raise ValueError(f"السطر {i} غير صالح.")
                account_id = line.get("account_id"); account_code = line.get("account_code") or line.get("code")
                if not account_id and not account_code: raise ValueError(f"السطر {i}: الحساب إلزامي.")
                out = {"debit": float(line.get("debit", 0) or 0), "credit": float(line.get("credit", 0) or 0)}
                if not (out["debit"] > 0 or out["credit"] > 0) or (out["debit"] > 0 and out["credit"] > 0): raise ValueError(f"السطر {i}: مدين أو دائن أحدهما فقط.")
                if out["debit"] < 0 or out["credit"] < 0 or out["debit"] != out["debit"] or out["credit"] != out["credit"]: raise ValueError(f"السطر {i}: مبلغ غير صالح.")
                if account_id: out["account_id"] = int(account_id)
                else: out["account_code"] = account_code
                out["description"] = str(line.get("description") or "Opening balance"); lines.append(out)
            conn = app_helpers.get_db(); db_type = app_helpers.get_db_type(); cursor = conn.cursor(); p = _p(db_type); cid = current_user["company_id"]
            if app_helpers.is_period_closed(cursor, db_type, entry_day.isoformat()): raise ValueError("الفترة المحاسبية مغلقة.")
            cursor.execute(f"SELECT id FROM journal_entries WHERE company_id={p} AND reference_type='opening_balance' AND description LIKE {p} LIMIT 1", (cid, "Opening balances " + period + "%"))
            if cursor.fetchone(): raise ValueError("يوجد رصيد افتتاحي لهذه الفترة.")
            jid = post_journal(cursor, db_type, cid, current_user.get("username"), entry_day.isoformat(), "Opening balances " + period + " — " + reason,
                               "opening_balance", None, lines)
            _audit(app_helpers, cursor, db_type, current_user, "opening_balance", "accounting_period", period, None,
                   {"period": period, "entry_date": entry_day.isoformat(), "journal_id": jid, "reason": reason, "lines": lines})
            conn.commit(); return jsonify({"success": True, "period": period, "entry_date": entry_day.isoformat(), "journal_id": jid, "id": jid})
        except Exception as e:
            if conn: conn.rollback()
            return jsonify({"success": False, "message": _error(e)}), 400
        finally:
            if cursor: cursor.close()

    @app.route("/api/periods/year-close", methods=["POST"])
    @require_roles(*period_roles)
    def year_close(current_user):
        """Zero the year's income/expense balances into retained earnings
        (3120) with one balanced journal dated Dec 31. Runs once per year;
        deliberately allowed even if December is already closed (it is the
        closing entry for that year)."""
        conn = None; cursor = None
        try:
            from app import post_journal
            data = request.get_json(silent=True) or {}
            if not isinstance(data, dict):
                raise ValueError("الطلب غير صالح.")
            year_raw = str(data.get("year") or "")[:4]
            if not (len(year_raw) == 4 and year_raw.isdigit()):
                raise ValueError("السنة مطلوبة بصيغة YYYY.")
            year = int(year_raw)
            if year < 2000 or year > 2100:
                raise ValueError("السنة غير صالحة.")
            reason = str(data.get("reason") or "").strip()
            if len(reason) < 3 or len(reason) > 500:
                raise ValueError("سبب الإقفال السنوي إلزامي (3–500 حرف).")
            conn, db_type, cursor = conn_cursor(); p = _p(db_type); cid = current_user["company_id"]
            cursor.execute(f"SELECT id FROM journal_entries WHERE company_id={p} AND reference_type='year_close' AND reference_id={p} LIMIT 1", (cid, year))
            if cursor.fetchone():
                raise ValueError("يوجد إقفال سنوي مسجل لهذه السنة.")
            rows = app_helpers._account_balances(cursor, db_type, cid, f"{year}-01-01", f"{year}-12-31")
            lines = []; profit = 0.0
            for r in rows or []:
                atype = (r.get("account_type") or "").lower(); code = r.get("code")
                if not code:
                    continue
                net_debit = round(float(r.get("total_debit") or 0) - float(r.get("total_credit") or 0), 2)
                if atype == "income" and net_debit < -0.005:
                    lines.append({"account_code": code, "debit": round(-net_debit, 2), "credit": 0, "description": "إقفال سنوي — إيرادات"})
                    profit += -net_debit
                elif atype == "expense" and net_debit > 0.005:
                    lines.append({"account_code": code, "debit": 0, "credit": net_debit, "description": "إقفال سنوي — مصروفات"})
                    profit -= net_debit
            if not lines:
                raise ValueError("لا توجد أرصدة دخل أو مصروفات في هذه السنة لإقفالها.")
            profit = round(profit, 2)
            if profit > 0.005:
                lines.append({"account_code": "3120", "debit": 0, "credit": profit, "description": "صافي ربح السنة المرحّل"})
            elif profit < -0.005:
                lines.append({"account_code": "3120", "debit": round(-profit, 2), "credit": 0, "description": "صافي خسارة السنة المرحّلة"})
            jid = post_journal(cursor, db_type, cid, current_user.get("username"), f"{year}-12-31",
                               f"إقفال سنوي {year} — {reason}", "year_close", year, lines)
            _audit(app_helpers, cursor, db_type, current_user, "year_close", "accounting_period", year, None,
                   {"year": year, "journal_id": jid, "net_profit": profit, "reason": reason, "lines_count": len(lines)})
            conn.commit()
            return jsonify({"success": True, "year": year, "journal_id": jid, "id": jid,
                            "net_profit": profit, "lines_count": len(lines)})
        except Exception as e:
            if conn: conn.rollback()
            return jsonify({"success": False, "message": _error(e)}), 400
        finally:
            if cursor: cursor.close()
