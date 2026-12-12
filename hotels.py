"""Hotel / serviced-apartments unit (Phases 1-4): properties, room types, rooms,
rate plans & seasonal overrides, services, reservations, check-in/out,
guest folios, night audit and daily KPIs; Phase 2 adds housekeeping tasks,
room maintenance requests, tourism-fee reporting and the Shams guest export;
Phase 3 adds F&B/laundry/room-service outlet orders posted to folios or
corporate receivables plus consolidated company invoices with payments;
Phase 4 adds a public direct-booking portal, external-reference online
deposit recording and channel-reservation import. All money movements post real
balanced journals (room revenue 4111, services 4112, other 4113, guest
receivables 1150, corporate receivables 1160, output VAT 2130, tourism fee
payable 2141, deposits 2140) so every figure traces document -> journal.
"""
from __future__ import annotations

import json
import re
import uuid
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps

CENT = Decimal("0.01")
ZERO = Decimal("0")
READ_ROLES = ("admin", "general_manager", "cost_controller", "accountant")
WRITE_ROLES = ("admin", "general_manager", "cost_controller", "accountant")
MANAGER_ROLES = ("admin", "general_manager")
ACTIVE_RES_STATUSES = ("confirmed", "inhouse")


def _d(v):
    try:
        r = Decimal(str(v or 0))
    except Exception:
        return ZERO
    return r.quantize(CENT, rounding=ROUND_HALF_UP) if r.is_finite() else ZERO


PORTAL_HTML = """<!doctype html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>حجز مباشر — الفنادق</title>
<style>body{font-family:system-ui,Arial,sans-serif;background:#f3f4f6;margin:0;padding:20px}
.card{max-width:560px;margin:auto;background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:20px}
input,select,button{width:100%;padding:10px;margin:6px 0;border:1px solid #d1d5db;border-radius:8px;box-sizing:border-box}
button{background:#1d4ed8;color:#fff;font-weight:700;border:0;cursor:pointer}
h1{font-size:20px;text-align:center}.note{font-size:13px;color:#6b7280;text-align:center}
#msg{white-space:pre-line;font-size:14px}</style></head>
<body><div class="card">
<h1>حجز مباشر</h1>
<p class="note">يُنشأ الحجز كحجز مبدئي — سيتواصل معك الفندق للتأكيد.</p>
<label>المنشأة</label><select id="prop"></select>
<label>نوع الغرفة</label><select id="type"></select>
<label>الاسم</label><input id="guest" placeholder="الاسم الكامل">
<label>الجوال</label><input id="phone" placeholder="01xxxxxxxxx">
<label>نوع الهوية</label><select id="idtype"><option value="">بدون</option><option>هوية وطنية</option><option>جواز سفر</option><option>إقامة</option></select>
<label>رقم الهوية</label><input id="idnum">
<label>تاريخ الوصول</label><input type="date" id="ci">
<label>تاريخ المغادرة</label><input type="date" id="co">
<label>عدد البالغين</label><input type="number" id="adults" value="1" min="1">
<button id="go">إرسال الحجز</button>
<div id="msg"></div>
</div><script>
const $=id=>document.getElementById(id);
async function j(u,o){const r=await fetch(u,o);return r.json()}
async function loadTypes(){const pid=$('prop').value;const d=await j('/api/hotels/public/room-types?property_id='+encodeURIComponent(pid));
const t=$('type');t.innerHTML='';(d.room_types||[]).forEach(x=>{const o=document.createElement('option');o.value=x.id;o.textContent=x.name_ar+' — '+x.standard_price;t.appendChild(o)})}
(async()=>{const d=await j('/api/hotels/public/properties');const p=$('prop');(d.properties||[]).forEach(x=>{const o=document.createElement('option');o.value=x.id;o.textContent=x.name_ar;p.appendChild(o)});
const today=new Date().toISOString().slice(0,10);$('ci').value=today;const nx=new Date();nx.setDate(nx.getDate()+1);$('co').value=nx.toISOString().slice(0,10);
p.onchange=loadTypes;await loadTypes();})();
$('go').onclick=async()=>{const msg=$('msg');msg.textContent='جارٍ الإرسال...';
try{const d=await j('/api/hotels/public/bookings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
property_id:+$('prop').value,room_type_id:+$('type').value,guest_name:$('guest').value,guest_phone:$('phone').value,
guest_id_type:$('idtype').value||null,guest_id_number:$('idnum').value||null,checkin_date:$('ci').value,checkout_date:$('co').value,
adults:+$('adults').value||1})});
if(d.success){msg.textContent='تم استلام الحجز '+d.reservation_number+'\\nسيتواصل معك الفندق للتأكيد خلال ساعات العمل.'}else{msg.textContent=d.message||'تعذر إرسال الحجز'}
}catch(e){msg.textContent='تعذر الاتصال — حاول مرة أخرى'}};
</script></body></html>"""


def register_hotels(app, require_roles):
    import app as m

    ready = {"done": False}

    # ---------------------------------------------------------------- DDL
    def ensure_tables(conn, db_type, cursor):
        if ready["done"]:
            return
        p = m._ph(db_type)
        pk = "SERIAL PRIMARY KEY" if db_type == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
        dec = "DECIMAL(18,2)"
        ddl = [
            f"""CREATE TABLE IF NOT EXISTS hotel_properties (
                id {pk}, name_ar VARCHAR(200) NOT NULL, tourism_license VARCHAR(100), commercial_register VARCHAR(100),
                tax_number VARCHAR(50), national_address VARCHAR(300), checkin_time VARCHAR(5) DEFAULT '15:00',
                checkout_time VARCHAR(5) DEFAULT '12:00', tourism_fee_percent DECIMAL(6,2) DEFAULT 0,
                late_checkout_percent DECIMAL(6,2) DEFAULT 50, free_cancel_days INTEGER DEFAULT 1,
                is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_room_types (
                id {pk}, property_id INTEGER REFERENCES hotel_properties(id), name_ar VARCHAR(200) NOT NULL,
                name_en VARCHAR(200), capacity INTEGER DEFAULT 2, extra_person_price {dec} DEFAULT 0,
                standard_price {dec} DEFAULT 0, is_active BOOLEAN DEFAULT TRUE,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_rooms (
                id {pk}, property_id INTEGER REFERENCES hotel_properties(id), room_type_id INTEGER REFERENCES hotel_room_types(id),
                room_number VARCHAR(50) NOT NULL, floor VARCHAR(20), operational_status VARCHAR(30) DEFAULT 'available',
                housekeeping_status VARCHAR(30) DEFAULT 'clean', is_active BOOLEAN DEFAULT TRUE, notes TEXT,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_rate_plans (
                id {pk}, property_id INTEGER REFERENCES hotel_properties(id), name_ar VARCHAR(200) NOT NULL,
                markup_percent DECIMAL(6,2) DEFAULT 0, fixed_price {dec}, cancellation_policy TEXT,
                is_default BOOLEAN DEFAULT FALSE, is_active BOOLEAN DEFAULT TRUE,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_rate_overrides (
                id {pk}, rate_plan_id INTEGER REFERENCES hotel_rate_plans(id), start_date DATE NOT NULL, end_date DATE NOT NULL,
                fixed_price {dec}, percent_delta DECIMAL(6,2) DEFAULT 0,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_services (
                id {pk}, name_ar VARCHAR(200) NOT NULL, price {dec} DEFAULT 0,
                revenue_account_code VARCHAR(20) DEFAULT '4112', is_active BOOLEAN DEFAULT TRUE,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_reservations (
                id {pk}, reservation_number VARCHAR(100) NOT NULL, property_id INTEGER REFERENCES hotel_properties(id),
                guest_name VARCHAR(200) NOT NULL, guest_phone VARCHAR(50), guest_id_type VARCHAR(30), guest_id_number VARCHAR(50),
                payer_type VARCHAR(20) DEFAULT 'individual', customer_id INTEGER,
                room_type_id INTEGER REFERENCES hotel_room_types(id), room_id INTEGER REFERENCES hotel_rooms(id),
                rate_plan_id INTEGER REFERENCES hotel_rate_plans(id), source VARCHAR(50) DEFAULT 'direct', source_name VARCHAR(100),
                checkin_date DATE NOT NULL, checkout_date DATE NOT NULL, nights INTEGER DEFAULT 1,
                adults INTEGER DEFAULT 1, children INTEGER DEFAULT 0,
                nightly_price {dec} DEFAULT 0, vat_rate DECIMAL(6,2) DEFAULT 15,
                total_net {dec} DEFAULT 0, vat_amount {dec} DEFAULT 0, tourism_fee_amount {dec} DEFAULT 0,
                deposit_amount {dec} DEFAULT 0, deposit_paid {dec} DEFAULT 0, deposit_applied {dec} DEFAULT 0,
                commission_percent DECIMAL(6,2) DEFAULT 0, cancellation_fee {dec} DEFAULT 0,
                status VARCHAR(30) DEFAULT 'confirmed', notes TEXT, created_by VARCHAR(100),
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_stays (
                id {pk}, reservation_id INTEGER REFERENCES hotel_reservations(id), room_id INTEGER REFERENCES hotel_rooms(id),
                actual_checkin DATE, actual_checkout DATE, status VARCHAR(30) DEFAULT 'inhouse',
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_folios (
                id {pk}, reservation_id INTEGER REFERENCES hotel_reservations(id), stay_id INTEGER REFERENCES hotel_stays(id),
                folio_type VARCHAR(20) DEFAULT 'guest', customer_id INTEGER, receivable_account_code VARCHAR(20) DEFAULT '1150',
                status VARCHAR(20) DEFAULT 'open', company_id INTEGER REFERENCES companies(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, closed_at TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_folio_items (
                id {pk}, folio_id INTEGER REFERENCES hotel_folios(id), item_type VARCHAR(30) DEFAULT 'service',
                description TEXT, quantity DECIMAL(18,6) DEFAULT 1, unit_price {dec} DEFAULT 0,
                amount {dec} DEFAULT 0, vat_rate DECIMAL(6,2) DEFAULT 0, vat_amount {dec} DEFAULT 0,
                tourism_fee_amount {dec} DEFAULT 0, night_date DATE, journal_id INTEGER,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_night_audits (
                id {pk}, property_id INTEGER REFERENCES hotel_properties(id), hotel_date DATE NOT NULL,
                executed_by VARCHAR(100), summary_json TEXT, company_id INTEGER REFERENCES companies(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(company_id, property_id, hotel_date))""",
            f"""CREATE TABLE IF NOT EXISTS hotel_housekeeping_tasks (
                id {pk}, room_id INTEGER REFERENCES hotel_rooms(id), property_id INTEGER REFERENCES hotel_properties(id),
                task_type VARCHAR(30) DEFAULT 'checkout_clean', assignee VARCHAR(100),
                priority VARCHAR(20) DEFAULT 'normal', status VARCHAR(20) DEFAULT 'pending',
                scheduled_date DATE, notes TEXT, reservation_id INTEGER,
                started_by VARCHAR(100), completed_by VARCHAR(100), completed_at TIMESTAMP, inspected_by VARCHAR(100),
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_maintenance_requests (
                id {pk}, room_id INTEGER REFERENCES hotel_rooms(id), property_id INTEGER REFERENCES hotel_properties(id),
                issue TEXT NOT NULL, category VARCHAR(50), priority VARCHAR(20) DEFAULT 'normal',
                status VARCHAR(20) DEFAULT 'open', reported_by VARCHAR(100), assigned_to VARCHAR(100),
                resolution TEXT, reported_date DATE, completed_at TIMESTAMP,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_outlets (
                id {pk}, property_id INTEGER REFERENCES hotel_properties(id), name_ar VARCHAR(200) NOT NULL,
                outlet_type VARCHAR(30) DEFAULT 'restaurant', revenue_account_code VARCHAR(20) DEFAULT '4112',
                is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_outlet_orders (
                id {pk}, order_number VARCHAR(100) NOT NULL, property_id INTEGER REFERENCES hotel_properties(id),
                outlet_id INTEGER REFERENCES hotel_outlets(id), reservation_id INTEGER, folio_id INTEGER, customer_id INTEGER,
                payer_type VARCHAR(20) DEFAULT 'individual', status VARCHAR(20) DEFAULT 'draft',
                total_net {dec} DEFAULT 0, vat_amount {dec} DEFAULT 0, total_gross {dec} DEFAULT 0,
                journal_id INTEGER, entry_date DATE, notes TEXT, created_by VARCHAR(100),
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, posted_at TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_outlet_order_items (
                id {pk}, order_id INTEGER REFERENCES hotel_outlet_orders(id), description TEXT,
                quantity DECIMAL(18,6) DEFAULT 1, unit_price {dec} DEFAULT 0, amount {dec} DEFAULT 0,
                vat_rate DECIMAL(6,2) DEFAULT 15, vat_amount {dec} DEFAULT 0, revenue_account_code VARCHAR(20) DEFAULT '4112',
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_company_invoices (
                id {pk}, invoice_number VARCHAR(100) NOT NULL, customer_id INTEGER, property_id INTEGER,
                period_from DATE, period_to DATE, total_net {dec} DEFAULT 0, vat_amount {dec} DEFAULT 0,
                total_gross {dec} DEFAULT 0, amount_paid {dec} DEFAULT 0, status VARCHAR(20) DEFAULT 'open',
                notes TEXT, created_by VARCHAR(100), company_id INTEGER REFERENCES companies(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_company_invoice_lines (
                id {pk}, invoice_id INTEGER REFERENCES hotel_company_invoices(id), source_type VARCHAR(40),
                source_id INTEGER, description TEXT, amount_net {dec} DEFAULT 0, vat_amount {dec} DEFAULT 0,
                amount_gross {dec} DEFAULT 0, company_id INTEGER REFERENCES companies(id),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
            f"""CREATE TABLE IF NOT EXISTS hotel_company_invoice_payments (
                id {pk}, invoice_id INTEGER REFERENCES hotel_company_invoices(id), amount {dec} DEFAULT 0,
                payment_method VARCHAR(30) DEFAULT 'cash', payment_date DATE, journal_id INTEGER,
                company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""",
        ]
        for stmt in ddl:
            cursor.execute(stmt)
        for _idx in (
            'idx_hfi_folio ON hotel_folio_items(folio_id)',
            'idx_hfi_journal ON hotel_folio_items(journal_id)',
            'idx_hres_company_status ON hotel_reservations(company_id, status)',
            'idx_hstay_res ON hotel_stays(reservation_id, status)',
            'idx_hrooms_prop_status ON hotel_rooms(company_id, operational_status)',
        ):
            try:
                cursor.execute(f"CREATE INDEX IF NOT EXISTS {_idx}")
            except Exception:
                pass
        conn.commit()
        # Phase 4 migration: channel-import dedupe key (no-op error on existing DBs).
        try:
            cursor.execute("ALTER TABLE hotel_reservations ADD COLUMN external_ref VARCHAR(100)")
            conn.commit()
        except Exception:
            conn.rollback()
        # Repair legacy room statuses: rooms with an in-house guest are occupied;
        # occupied rooms without one fall back to available (unless maintenance).
        try:
            cursor.execute("""UPDATE hotel_rooms SET operational_status='occupied'
                WHERE operational_status='available'
                AND EXISTS (SELECT 1 FROM hotel_reservations r WHERE r.company_id = hotel_rooms.company_id
                            AND r.room_id = hotel_rooms.id AND r.status = 'inhouse')""")
            cursor.execute("""UPDATE hotel_rooms SET operational_status='available'
                WHERE operational_status='occupied'
                AND NOT EXISTS (SELECT 1 FROM hotel_reservations r WHERE r.company_id = hotel_rooms.company_id
                                AND r.room_id = hotel_rooms.id AND r.status = 'inhouse')""")
            conn.commit()
        except Exception:
            conn.rollback()
        ready["done"] = True

    def ctx():
        conn = m.get_db(); db_type = m.get_db_type(); cursor = conn.cursor()
        ensure_tables(conn, db_type, cursor)
        return conn, db_type, cursor, m._ph(db_type)

    def one(cursor, db_type):
        return m.dict_fetchone(cursor, db_type)

    def allrows(cursor, db_type):
        return m.dict_fetchall(cursor, db_type)

    def err(message, status=400):
        return {"success": False, "message": message}, status

    def audit(cursor, db_type, user, action, entity, entity_id, after=None):
        p = m._ph(db_type)
        cursor.execute(
            f"INSERT INTO audit_log (user_id,username,action,entity,entity_id,before_json,after_json,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
            (user.get("id"), user.get("username"), action, entity, entity_id, None,
             json.dumps(after, default=str) if after is not None else None, user["company_id"]))

    def route(view):
        @wraps(view)
        def wrapped(current_user, *args, **kwargs):
            try:
                return view(current_user, *args, **kwargs)
            except ValueError as e:
                return m.jsonify({"success": False, "message": str(e)}), 400
            except Exception as e:
                try:
                    app.logger.exception("Hotels API failed")
                except Exception:
                    pass
                return m.jsonify({"success": False, "message": m._safe_user_error(e, "تعذر تنفيذ عملية الفندق.")}), 400
        return wrapped

    def body():
        data = m.request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            raise ValueError("الطلب غير صالح.")
        return data

    def req_day(value, label):
        return m._required_iso_day(value, label).isoformat()

    def dates_between(ci, co):
        out = []
        d = m.datetime.date.fromisoformat(ci); end = m.datetime.date.fromisoformat(co)
        while d < end:
            out.append(d.isoformat()); d += m.datetime.timedelta(days=1)
        return out

    def vat_rate_of(cursor, db_type, cid):
        try:
            settings = m.get_company_settings(cursor, db_type, cid) or {}
            return _d(settings.get("vat_rate") if settings.get("vat_rate") is not None else 15)
        except Exception:
            return Decimal("15")

    def property_of(cursor, db_type, p, cid, pid):
        if pid:
            cursor.execute(f"SELECT * FROM hotel_properties WHERE id={p} AND company_id={p} LIMIT 1", (pid, cid))
            row = one(cursor, db_type)
            if not row:
                raise ValueError("المنشأة غير موجودة.")
            return row
        cursor.execute(f"SELECT * FROM hotel_properties WHERE company_id={p} AND is_active ORDER BY id LIMIT 1", (cid,))
        row = one(cursor, db_type)
        if not row:
            raise ValueError("لا توجد منشأة فندقية. أضف منشأة أولًا من الإعدادات.")
        return row

    def nightly_price(cursor, db_type, p, cid, room_type, plan, day, adults):
        base = _d(room_type.get("standard_price"))
        if plan:
            if plan.get("fixed_price") is not None:
                base = _d(plan.get("fixed_price"))
            else:
                base = (base * (Decimal("1") + _d(plan.get("markup_percent")) / Decimal("100"))).quantize(CENT)
            cursor.execute(f"""SELECT * FROM hotel_rate_overrides WHERE rate_plan_id={p} AND company_id={p}
                AND start_date <= {p} AND end_date >= {p} ORDER BY id DESC LIMIT 1""",
                           (plan["id"], cid, day, day))
            ov = one(cursor, db_type)
            if ov:
                if ov.get("fixed_price") is not None:
                    base = _d(ov.get("fixed_price"))
                else:
                    base = (base * (Decimal("1") + _d(ov.get("percent_delta")) / Decimal("100"))).quantize(CENT)
        extra = _d(room_type.get("extra_person_price"))
        capacity = int(room_type.get("capacity") or 2)
        if extra > 0 and int(adults or 1) > capacity:
            base += extra * (int(adults) - capacity)
        return base.quantize(CENT)

    def quote(cursor, db_type, p, cid, prop, room_type, plan, ci, co, adults):
        rate = vat_rate_of(cursor, db_type, cid)
        fee_pct = _d(prop.get("tourism_fee_percent"))
        nights = dates_between(ci, co)
        total_net = total_vat = total_fee = ZERO
        first_price = ZERO
        for i, day in enumerate(nights):
            net = nightly_price(cursor, db_type, p, cid, room_type, plan, day, adults)
            if i == 0:
                first_price = net
            total_net += net
            total_vat += (net * rate / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
            total_fee += (net * fee_pct / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
        return {"nights": nights, "nightly_first": first_price, "total_net": total_net,
                "vat_amount": total_vat, "tourism_fee": total_fee, "vat_rate": rate}

    def overlaps(cursor, db_type, p, cid, ci, co, room_id=None, room_type_id=None, exclude_id=None):
        # Param order: company_id, checkout bound (co), checkin bound (ci), extras...
        conds2 = [f"company_id={p}", f"checkin_date < {p}", f"checkout_date > {p}"]
        params2 = [cid, co, ci]
        if room_id:
            conds2.append(f"room_id = {p}"); params2.append(room_id)
        elif room_type_id:
            conds2.append(f"(room_id IS NULL AND room_type_id = {p})"); params2.append(room_type_id)
        if exclude_id:
            conds2.append(f"id <> {p}"); params2.append(exclude_id)
        q = f"SELECT COUNT(*) AS c FROM hotel_reservations WHERE {' AND '.join(conds2)} AND status IN ('confirmed','inhouse')"
        cursor.execute(q, tuple(params2))
        r = one(cursor, db_type) or {}
        return int(r.get("c") or 0)

    def type_available(cursor, db_type, p, cid, room_type_id, ci, co, exclude_id=None):
        cursor.execute(f"SELECT COUNT(*) AS c FROM hotel_rooms WHERE company_id={p} AND room_type_id={p} AND is_active AND operational_status NOT IN ('maintenance','out_of_service')", (cid, room_type_id))
        total = int((one(cursor, db_type) or {}).get("c") or 0)
        for day in dates_between(ci, co):
            nxt = (m.datetime.date.fromisoformat(day) + m.datetime.timedelta(days=1)).isoformat()
            occ = overlaps(cursor, db_type, p, cid, day, nxt, room_type_id=room_type_id, exclude_id=exclude_id)
            # assigned-room reservations also occupy the type inventory:
            cursor.execute(f"""SELECT COUNT(*) AS c FROM hotel_reservations r JOIN hotel_rooms rm ON rm.id=r.room_id
                WHERE r.company_id={p} AND rm.room_type_id={p} AND r.status IN ('confirmed','inhouse')
                AND r.checkin_date < {p} AND r.checkout_date > {p} """ + (f"AND r.id <> {p}" if exclude_id else ""),
                tuple([cid, room_type_id, nxt, day] + ([exclude_id] if exclude_id else [])))
            occ += int((one(cursor, db_type) or {}).get("c") or 0)
            if occ >= total:
                return 0
            _min_avail = total - occ
            try:
                min_avail = min(min_avail, _min_avail)
            except NameError:
                min_avail = _min_avail
        return max(min_avail, 0) if dates_between(ci, co) else total

    def folio_balance(cursor, db_type, p, cid, folio_id):
        cursor.execute(f"""SELECT COALESCE(SUM(amount+vat_amount+tourism_fee_amount),0) AS bal
            FROM hotel_folio_items WHERE folio_id={p} AND company_id={p}""", (folio_id, cid))
        r = one(cursor, db_type) or {}
        return _d(r.get("bal"))

    def post_charge(cursor, db_type, user, folio, reservation, prop, item_type, description,
                    net, vat_rate, fee_pct, account_code, entry_date, night_date=None, quantity=1, unit_price=None):
        p = m._ph(db_type); cid = user["company_id"]
        net = _d(net); vat = _d(net * _d(vat_rate) / Decimal("100")) if item_type != "payment" else ZERO
        fee = _d(net * _d(fee_pct) / Decimal("100")) if item_type == "room" else ZERO
        total = net + vat + fee
        lines = [{"account_code": folio.get("receivable_account_code") or "1150", "debit": float(total), "credit": 0, "description": description}]
        lines.append({"account_code": account_code, "debit": 0, "credit": float(net), "description": description})
        if vat > 0:
            lines.append({"account_code": "2130", "debit": 0, "credit": float(vat), "description": description})
        if fee > 0:
            lines.append({"account_code": "2141", "debit": 0, "credit": float(fee), "description": description})
        jid = m.post_journal(cursor, db_type, cid, user.get("username"), entry_date, description,
                             "hotel_" + item_type, folio["id"], lines)
        cursor.execute(f"""INSERT INTO hotel_folio_items (folio_id,item_type,description,quantity,unit_price,amount,vat_rate,vat_amount,tourism_fee_amount,night_date,journal_id,company_id)
            VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
            (folio["id"], item_type, description, float(quantity or 1), float(unit_price if unit_price is not None else net),
             float(net), float(vat_rate or 0), float(vat), float(fee), night_date, jid, cid))
        return jid

    def _post_payment(cursor, db_type, user, folio, amount, method, entry_date, description):
        p = m._ph(db_type); cid = user["company_id"]
        amount = _d(amount)
        recv = folio.get("receivable_account_code") or "1150"
        if str(method).lower() in ("credit", "company", "آجل"):
            lines = [{"account_code": "1160", "debit": float(amount), "credit": 0, "description": description},
                     {"account_code": recv, "debit": 0, "credit": float(amount), "description": description}]
            jid = m.post_journal(cursor, db_type, cid, user.get("username"), entry_date, description, "hotel_credit_transfer", folio["id"], lines)
        else:
            cash_code = "1120" if str(method).lower() in ("bank", "card", "mada", "online", "بنك", "بطاقة", "شبكة") else "1110"
            lines = [{"account_code": cash_code, "debit": float(amount), "credit": 0, "description": description},
                     {"account_code": recv, "debit": 0, "credit": float(amount), "description": description}]
            jid = m.post_journal(cursor, db_type, cid, user.get("username"), entry_date, description, "hotel_payment", folio["id"], lines)
        cursor.execute(f"""INSERT INTO hotel_folio_items (folio_id,item_type,description,quantity,unit_price,amount,vat_rate,vat_amount,tourism_fee_amount,journal_id,company_id)
            VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
            (folio["id"], "payment", f"{description} ({method})", 1, float(-amount), float(-amount), 0, 0, 0, jid, cid))
        return jid

    # ---------------------------------------------------------- properties
    @app.route("/api/hotels/properties", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_properties(current_user):
        conn, db_type, cursor, p = ctx()
        try:
            cursor.execute(f"SELECT * FROM hotel_properties WHERE company_id={p} ORDER BY id", (current_user["company_id"],))
            return m.jsonify({"success": True, "properties": allrows(cursor, db_type)})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/properties", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def create_property(current_user):
        data = body(); name = str(data.get("name_ar") or "").strip()
        if not name:
            raise ValueError("اسم المنشأة إلزامي.")
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            if db_type == "postgres":
                cursor.execute(f"""INSERT INTO hotel_properties (name_ar,tourism_license,commercial_register,tax_number,national_address,
                    checkin_time,checkout_time,tourism_fee_percent,late_checkout_percent,free_cancel_days,company_id)
                    VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id""",
                    (name, data.get("tourism_license") or None, data.get("commercial_register") or None,
                     data.get("tax_number") or None, data.get("national_address") or None,
                     str(data.get("checkin_time") or "15:00")[:5], str(data.get("checkout_time") or "12:00")[:5],
                     float(data.get("tourism_fee_percent") or 0), float(data.get("late_checkout_percent") or 50),
                     int(data.get("free_cancel_days") or 1), cid))
                new_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"""INSERT INTO hotel_properties (name_ar,tourism_license,commercial_register,tax_number,national_address,
                    checkin_time,checkout_time,tourism_fee_percent,late_checkout_percent,free_cancel_days,company_id)
                    VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
                    (name, data.get("tourism_license") or None, data.get("commercial_register") or None,
                     data.get("tax_number") or None, data.get("national_address") or None,
                     str(data.get("checkin_time") or "15:00")[:5], str(data.get("checkout_time") or "12:00")[:5],
                     float(data.get("tourism_fee_percent") or 0), float(data.get("late_checkout_percent") or 50),
                     int(data.get("free_cancel_days") or 1), cid))
                new_id = cursor.lastrowid
            audit(cursor, db_type, current_user, "create", "hotel_property", new_id, {"name_ar": name})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    # ---------------------------------------------------------- room types / rooms / plans / services
    @app.route("/api/hotels/room-types", methods=["GET", "POST"])
    @require_roles(*READ_ROLES)
    @route
    def room_types(current_user):
        if m.request.method == "GET":
            if current_user.get("role") not in READ_ROLES and current_user.get("role") != "admin":
                return m.jsonify({"success": False, "message": "صلاحية غير كافية."}), 403
            conn, db_type, cursor, p = ctx()
            try:
                cursor.execute(f"SELECT * FROM hotel_room_types WHERE company_id={p} ORDER BY id", (current_user["company_id"],))
                return m.jsonify({"success": True, "room_types": allrows(cursor, db_type)})
            finally:
                conn.rollback(); cursor.close()
        if current_user.get("role") not in WRITE_ROLES and current_user.get("role") != "admin":
            return m.jsonify({"success": False, "message": "صلاحية غير كافية."}), 403
        data = body(); name = str(data.get("name_ar") or "").strip()
        if not name:
            raise ValueError("اسم نوع الغرفة إلزامي.")
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            prop = property_of(cursor, db_type, p, cid, data.get("property_id"))
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_room_types (property_id,name_ar,name_en,capacity,extra_person_price,standard_price,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                               (prop["id"], name, data.get("name_en") or "", int(data.get("capacity") or 2),
                                float(data.get("extra_person_price") or 0), float(data.get("standard_price") or 0), cid))
                new_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_room_types (property_id,name_ar,name_en,capacity,extra_person_price,standard_price,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                               (prop["id"], name, data.get("name_en") or "", int(data.get("capacity") or 2),
                                float(data.get("extra_person_price") or 0), float(data.get("standard_price") or 0), cid))
                new_id = cursor.lastrowid
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/rooms", methods=["GET", "POST"])
    @require_roles(*READ_ROLES)
    @route
    def rooms_view(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            if m.request.method == "GET":
                cursor.execute(f"""SELECT r.*, t.name_ar AS room_type_name FROM hotel_rooms r
                    LEFT JOIN hotel_room_types t ON t.id=r.room_type_id
                    WHERE r.company_id={p} ORDER BY r.property_id, r.room_number""", (cid,))
                return m.jsonify({"success": True, "rooms": allrows(cursor, db_type)})
            if current_user.get("role") not in WRITE_ROLES and current_user.get("role") != "admin":
                return m.jsonify({"success": False, "message": "صلاحية غير كافية."}), 403
            data = body(); number = str(data.get("room_number") or "").strip()
            if not number:
                raise ValueError("رقم الغرفة إلزامي.")
            prop = property_of(cursor, db_type, p, cid, data.get("property_id"))
            type_id = data.get("room_type_id")
            if not type_id:
                raise ValueError("نوع الغرفة إلزامي.")
            cursor.execute(f"SELECT id FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (int(type_id), cid))
            if not cursor.fetchone():
                raise ValueError("نوع الغرفة غير موجود.")
            cursor.execute(f"SELECT id FROM hotel_rooms WHERE company_id={p} AND property_id={p} AND room_number={p} LIMIT 1", (cid, prop["id"], number))
            if cursor.fetchone():
                raise ValueError("رقم غرفة مكرر داخل المنشأة.")
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_rooms (property_id,room_type_id,room_number,floor,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                               (prop["id"], int(type_id), number, data.get("floor") or None, data.get("notes") or None, cid))
                new_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_rooms (property_id,room_type_id,room_number,floor,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                               (prop["id"], int(type_id), number, data.get("floor") or None, data.get("notes") or None, cid))
                new_id = cursor.lastrowid
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/rooms/<int:room_id>", methods=["PUT"])
    @require_roles(*WRITE_ROLES)
    @route
    def update_room(current_user, room_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            cursor.execute(f"SELECT * FROM hotel_rooms WHERE id={p} AND company_id={p} LIMIT 1", (room_id, cid))
            room = one(cursor, db_type)
            if not room:
                return m.jsonify({"success": False, "message": "الغرفة غير موجودة."}), 404
            op = str(data.get("operational_status") or room.get("operational_status") or "available").strip()
            hk = str(data.get("housekeeping_status") or room.get("housekeeping_status") or "clean").strip()
            if op not in ("available", "maintenance", "out_of_service", "occupied"):
                raise ValueError("حالة تشغيل غير صالحة.")
            if hk not in ("clean", "dirty", "cleaning", "inspected"):
                raise ValueError("حالة نظافة غير صالحة.")
            cursor.execute(f"UPDATE hotel_rooms SET operational_status={p}, housekeeping_status={p} WHERE id={p} AND company_id={p}", (op, hk, room_id, cid))
            audit(cursor, db_type, current_user, "update", "hotel_room", room_id, {"operational_status": op, "housekeeping_status": hk})
            conn.commit()
            return m.jsonify({"success": True, "id": room_id})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/rate-plans", methods=["GET", "POST"])
    @require_roles(*READ_ROLES)
    @route
    def rate_plans_view(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            if m.request.method == "GET":
                cursor.execute(f"SELECT * FROM hotel_rate_plans WHERE company_id={p} ORDER BY id", (cid,))
                return m.jsonify({"success": True, "rate_plans": allrows(cursor, db_type)})
            if current_user.get("role") not in WRITE_ROLES and current_user.get("role") != "admin":
                return m.jsonify({"success": False, "message": "صلاحية غير كافية."}), 403
            data = body(); name = str(data.get("name_ar") or "").strip()
            if not name:
                raise ValueError("اسم خطة السعر إلزامي.")
            prop_id = data.get("property_id") or None
            if prop_id:
                property_of(cursor, db_type, p, cid, prop_id)
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_rate_plans (property_id,name_ar,markup_percent,fixed_price,cancellation_policy,is_default,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                               (int(prop_id) if prop_id else None, name, float(data.get("markup_percent") or 0),
                                float(data["fixed_price"]) if data.get("fixed_price") not in (None, "") else None,
                                data.get("cancellation_policy") or None, bool(data.get("is_default")), cid))
                new_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_rate_plans (property_id,name_ar,markup_percent,fixed_price,cancellation_policy,is_default,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                               (int(prop_id) if prop_id else None, name, float(data.get("markup_percent") or 0),
                                float(data["fixed_price"]) if data.get("fixed_price") not in (None, "") else None,
                                data.get("cancellation_policy") or None, 1 if data.get("is_default") else 0, cid))
                new_id = cursor.lastrowid
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/rate-overrides", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def create_override(current_user):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            plan_id = data.get("rate_plan_id")
            if not plan_id:
                raise ValueError("خطة السعر إلزامية.")
            cursor.execute(f"SELECT id FROM hotel_rate_plans WHERE id={p} AND company_id={p} LIMIT 1", (int(plan_id), cid))
            if not cursor.fetchone():
                raise ValueError("خطة السعر غير موجودة.")
            sd = req_day(data.get("start_date"), "تاريخ بداية الموسم"); ed = req_day(data.get("end_date"), "تاريخ نهاية الموسم")
            if ed < sd:
                raise ValueError("تاريخ نهاية الموسم قبل بدايته.")
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_rate_overrides (rate_plan_id,start_date,end_date,fixed_price,percent_delta,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                               (int(plan_id), sd, ed, float(data["fixed_price"]) if data.get("fixed_price") not in (None, "") else None,
                                float(data.get("percent_delta") or 0), cid))
                new_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_rate_overrides (rate_plan_id,start_date,end_date,fixed_price,percent_delta,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                               (int(plan_id), sd, ed, float(data["fixed_price"]) if data.get("fixed_price") not in (None, "") else None,
                                float(data.get("percent_delta") or 0), cid))
                new_id = cursor.lastrowid
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/services", methods=["GET", "POST"])
    @require_roles(*READ_ROLES)
    @route
    def services_view(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            if m.request.method == "GET":
                cursor.execute(f"SELECT * FROM hotel_services WHERE company_id={p} AND is_active ORDER BY id", (cid,))
                return m.jsonify({"success": True, "services": allrows(cursor, db_type)})
            if current_user.get("role") not in WRITE_ROLES and current_user.get("role") != "admin":
                return m.jsonify({"success": False, "message": "صلاحية غير كافية."}), 403
            data = body(); name = str(data.get("name_ar") or "").strip()
            if not name:
                raise ValueError("اسم الخدمة إلزامي.")
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_services (name_ar,price,revenue_account_code,company_id) VALUES ({p},{p},{p},{p}) RETURNING id",
                               (name, float(data.get("price") or 0), str(data.get("revenue_account_code") or "4112")[:20], cid))
                new_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_services (name_ar,price,revenue_account_code,company_id) VALUES ({p},{p},{p},{p})",
                               (name, float(data.get("price") or 0), str(data.get("revenue_account_code") or "4112")[:20], cid))
                new_id = cursor.lastrowid
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            conn.rollback(); cursor.close()

    # ---------------------------------------------------------- availability + board + reports
    @app.route("/api/hotels/availability", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def availability(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            ci = req_day(m.request.args.get("from"), "تاريخ الوصول"); co = req_day(m.request.args.get("to"), "تاريخ المغادرة")
            if co <= ci:
                raise ValueError("تاريخ المغادرة يجب أن يكون بعد الوصول.")
            type_id = m.request.args.get("room_type_id")
            cursor.execute(f"SELECT * FROM hotel_room_types WHERE company_id={p} AND is_active ORDER BY id", (cid,))
            types = allrows(cursor, db_type)
            out = []
            for t in types:
                if type_id and int(type_id) != int(t["id"]):
                    continue
                avail = type_available(cursor, db_type, p, cid, t["id"], ci, co)
                cursor.execute(f"SELECT COUNT(*) AS c FROM hotel_rooms WHERE company_id={p} AND room_type_id={p} AND is_active AND operational_status NOT IN ('maintenance','out_of_service')", (cid, t["id"]))
                total = int((one(cursor, db_type) or {}).get("c") or 0)
                out.append({**t, "available_rooms": avail, "total_rooms": total})
            return m.jsonify({"success": True, "from": ci, "to": co, "availability": out})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/room-board", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def room_board(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            day = req_day(m.request.args.get("date") or m._today_riyadh().isoformat(), "التاريخ")
            nxt = (m.datetime.date.fromisoformat(day) + m.datetime.timedelta(days=1)).isoformat()
            cursor.execute(f"""SELECT r.*, t.name_ar AS room_type_name,
                res.id AS reservation_id, res.guest_name, res.status AS reservation_status, res.checkin_date, res.checkout_date
                FROM hotel_rooms r LEFT JOIN hotel_room_types t ON t.id=r.room_type_id
                LEFT JOIN hotel_reservations res ON res.room_id=r.id AND res.status IN ('confirmed','inhouse')
                    AND res.checkin_date <= {p} AND res.checkout_date > {p}
                WHERE r.company_id={p} AND r.is_active ORDER BY r.property_id, r.room_number""", (day, day, cid))
            return m.jsonify({"success": True, "date": day, "rooms": allrows(cursor, db_type)})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/reports/daily", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def daily_report(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            frm = req_day(m.request.args.get("from") or m.request.args.get("from_date"), "تاريخ البداية") if (m.request.args.get("from") or m.request.args.get("from_date")) else m._today_riyadh().isoformat()
            to = req_day(m.request.args.get("to") or m.request.args.get("to_date"), "تاريخ النهاية") if (m.request.args.get("to") or m.request.args.get("to_date")) else frm
            if to < frm:
                raise ValueError("تاريخ النهاية قبل البداية.")
            days = (m.datetime.date.fromisoformat(to) - m.datetime.date.fromisoformat(frm)).days + 1
            # Capacity definition: room-nights = sum over each date in range of
            # active rooms EXISTING on that date (by created_at). Occupied or
            # maintenance rooms still count as capacity; adding a room mid-range
            # only adds capacity from its creation date onward.
            _created_expr = "to_char(created_at + interval '3 hours','YYYY-MM-DD')" if db_type == "postgres" else "strftime('%Y-%m-%d', created_at, '+3 hours')"
            cursor.execute(f"SELECT {_created_expr} AS d, COUNT(*) AS c FROM hotel_rooms WHERE company_id={p} AND is_active GROUP BY {_created_expr} ORDER BY d", (cid,))
            _room_creations = sorted((str(r.get("d") or "")[:10], int(r.get("c") or 0)) for r in allrows(cursor, db_type))
            cursor.execute(f"""SELECT COUNT(*) AS nights, COALESCE(SUM(amount),0) AS room_revenue
                FROM hotel_folio_items WHERE company_id={p} AND item_type='room' AND night_date >= {p} AND night_date <= {p}""",
                (cid, frm, to))
            agg = one(cursor, db_type) or {}
            sold = int(agg.get("nights") or 0); revenue = _d(agg.get("room_revenue"))
            _to_excl = (m.datetime.date.fromisoformat(to) + m.datetime.timedelta(days=1)).isoformat()
            _cum_rooms = 0; _ci = 0; available_nights = 0
            for _day in dates_between(frm, _to_excl):
                while _ci < len(_room_creations) and _room_creations[_ci][0] <= _day:
                    _cum_rooms += _room_creations[_ci][1]; _ci += 1
                available_nights += _cum_rooms
            cursor.execute(f"SELECT COUNT(*) AS c FROM hotel_stays s JOIN hotel_reservations r ON r.id=s.reservation_id WHERE s.company_id={p} AND s.actual_checkin >= {p} AND s.actual_checkin <= {p}", (cid, frm, to))
            arrivals = int((one(cursor, db_type) or {}).get("c") or 0)
            cursor.execute(f"SELECT COUNT(*) AS c FROM hotel_stays s WHERE s.company_id={p} AND s.actual_checkout >= {p} AND s.actual_checkout <= {p}", (cid, frm, to))
            departures = int((one(cursor, db_type) or {}).get("c") or 0)
            return m.jsonify({"success": True, "from": frm, "to": to,
                "room_nights_sold": sold, "available_nights": available_nights,
                "occupancy_percent": round(float(sold) / available_nights * 100, 2) if available_nights else 0,
                "room_revenue": float(revenue),
                "adr": float((revenue / sold).quantize(CENT)) if sold else 0,
                "revpar": float((revenue / available_nights).quantize(CENT)) if available_nights else 0,
                "arrivals": arrivals, "departures": departures})
        finally:
            conn.rollback(); cursor.close()

    # ---------------------------------------------------------- reservations
    def _reservation_row(cursor, db_type, p, cid, rid):
        cursor.execute(f"SELECT * FROM hotel_reservations WHERE id={p} AND company_id={p} LIMIT 1", (rid, cid))
        return one(cursor, db_type)

    def _check_period(cursor, db_type, cid, day):
        if m.is_period_closed(cursor, db_type, day, cid):
            raise ValueError("الفترة المحاسبية مغلقة.")

    def _deposit_journal(cursor, db_type, user, reservation, amount, method, entry_date, description):
        p = m._ph(db_type); cid = user["company_id"]; amount = _d(amount)
        cash_code = "1120" if str(method).lower() in ("bank", "card", "mada", "online", "بنك", "بطاقة", "شبكة") else "1110"
        return m.post_journal(cursor, db_type, cid, user.get("username"), entry_date, description,
                              "hotel_deposit", reservation["id"],
                              [{"account_code": cash_code, "debit": float(amount), "credit": 0, "description": description},
                               {"account_code": "2140", "debit": 0, "credit": float(amount), "description": description}])

    @app.route("/api/hotels/reservations", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_reservations(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            cursor.execute(f"""SELECT r.*, rm.room_number FROM hotel_reservations r
                LEFT JOIN hotel_rooms rm ON rm.id=r.room_id WHERE r.company_id={p} ORDER BY r.checkin_date DESC, r.id DESC LIMIT 200""", (cid,))
            return m.jsonify({"success": True, "reservations": allrows(cursor, db_type)})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/reservations", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def create_reservation(current_user):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            guest = str(data.get("guest_name") or "").strip()
            if not guest:
                raise ValueError("اسم النزيل إلزامي.")
            ci = req_day(data.get("checkin_date"), "تاريخ الوصول"); co = req_day(data.get("checkout_date"), "تاريخ المغادرة")
            if co <= ci:
                raise ValueError("تاريخ المغادرة يجب أن يكون بعد الوصول.")
            _check_period(cursor, db_type, cid, ci)
            prop = property_of(cursor, db_type, p, cid, data.get("property_id"))
            type_id = data.get("room_type_id")
            if not type_id:
                raise ValueError("نوع الغرفة إلزامي.")
            cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (int(type_id), cid))
            rtype = one(cursor, db_type)
            if not rtype:
                raise ValueError("نوع الغرفة غير موجود.")
            plan = None; plan_id = data.get("rate_plan_id") or None
            if plan_id:
                cursor.execute(f"SELECT * FROM hotel_rate_plans WHERE id={p} AND company_id={p} LIMIT 1", (int(plan_id), cid))
                plan = one(cursor, db_type)
                if not plan:
                    raise ValueError("خطة السعر غير موجودة.")
            else:
                cursor.execute(f"SELECT * FROM hotel_rate_plans WHERE company_id={p} AND is_default ORDER BY id LIMIT 1", (cid,))
                plan = one(cursor, db_type)
            adults = int(data.get("adults") or 1); children = int(data.get("children") or 0)
            q = quote(cursor, db_type, p, cid, prop, rtype, plan, ci, co, adults)
            status_in = str(data.get("status") or "confirmed").strip().lower()
            if status_in not in ("confirmed", "tentative", "waitlist"):
                raise ValueError("حالة الحجز غير صالحة عند الإنشاء.")
            room_id = data.get("room_id") or None
            overbook = bool(data.get("overbook"))
            if status_in == "confirmed":
                if room_id:
                    cursor.execute(f"SELECT * FROM hotel_rooms WHERE id={p} AND company_id={p} LIMIT 1", (int(room_id), cid))
                    room = one(cursor, db_type)
                    if not room:
                        raise ValueError("الغرفة غير موجودة.")
                    if int(room.get("room_type_id") or 0) != int(type_id):
                        raise ValueError("الغرفة لا تنتمي لنوع الغرفة المختار.")
                    if room.get("operational_status") != "available":
                        raise ValueError("الغرفة خارج الخدمة حاليًا.")
                    if overlaps(cursor, db_type, p, cid, ci, co, room_id=int(room_id)):
                        if not (overbook and current_user.get("role") in MANAGER_ROLES):
                            raise ValueError("تعارض حجز: الغرفة محجوزة في نفس الفترة (الحجز المزدوج ممنوع).")
                else:
                    if type_available(cursor, db_type, p, cid, int(type_id), ci, co) <= 0:
                        if not (overbook and current_user.get("role") in MANAGER_ROLES):
                            raise ValueError("لا توجد غرف متاحة من هذا النوع في الفترة المطلوبة (استخدم الحجز فوق السعة بصلاحية مدير عند الحاجة).")
            payer = "company" if str(data.get("payer_type") or "individual").lower() in ("company", "شركة") else "individual"
            deposit_amount = _d(data.get("deposit_amount"))
            deposit_paid = ZERO
            res_number = None
            for _try in range(5):
                cand = "RES-" + str(int(m.time.time() * 1000))[-8:] + "-" + uuid.uuid4().hex[:4].upper()
                cursor.execute(f"SELECT id FROM hotel_reservations WHERE reservation_number={p} AND company_id={p} LIMIT 1", (cand, cid))
                if not cursor.fetchone():
                    res_number = cand; break
            if not res_number:
                raise ValueError("تعذر تخصيص رقم حجز فريد.")
            values = (res_number, prop["id"], guest, data.get("guest_phone") or None, data.get("guest_id_type") or None,
                      data.get("guest_id_number") or None, payer, int(data["customer_id"]) if data.get("customer_id") else None,
                      int(type_id), int(room_id) if room_id else None, int(plan["id"]) if plan else None,
                      str(data.get("source") or "direct")[:50], data.get("source_name") or None, ci, co, len(q["nights"]),
                      adults, children, float(q["nightly_first"]), float(q["vat_rate"]), float(q["total_net"]),
                      float(q["vat_amount"]), float(q["tourism_fee"]), float(deposit_amount), 0.0, 0.0,
                      float(data.get("commission_percent") or 0), status_in, data.get("notes") or None,
                      current_user.get("username"), cid)
            cols = ("reservation_number,property_id,guest_name,guest_phone,guest_id_type,guest_id_number,payer_type,customer_id,"
                    "room_type_id,room_id,rate_plan_id,source,source_name,checkin_date,checkout_date,nights,adults,children,"
                    "nightly_price,vat_rate,total_net,vat_amount,tourism_fee_amount,deposit_amount,deposit_paid,deposit_applied,"
                    "commission_percent,status,notes,created_by,company_id")
            placeholders = ",".join([p] * len(values))
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_reservations ({cols}) VALUES ({placeholders}) RETURNING id", values)
                new_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_reservations ({cols}) VALUES ({placeholders})", values)
                new_id = cursor.lastrowid
            res_row = {"id": new_id}
            if deposit_amount > 0 and data.get("deposit_paid_now"):
                _deposit_journal(cursor, db_type, current_user, res_row, deposit_amount, data.get("payment_method") or "cash", ci, f"عربون حجز {res_number}")
                deposit_paid = deposit_amount
                cursor.execute(f"UPDATE hotel_reservations SET deposit_paid={p} WHERE id={p} AND company_id={p}", (float(deposit_paid), new_id, cid))
            audit(cursor, db_type, current_user, "create", "hotel_reservation", new_id,
                  {"reservation_number": res_number, "total_net": float(q["total_net"]), "status": status_in})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id, "reservation_number": res_number,
                              "nights": len(q["nights"]), "total_net": float(q["total_net"]),
                              "vat_amount": float(q["vat_amount"]), "tourism_fee_amount": float(q["tourism_fee"]),
                              "deposit_paid": float(deposit_paid)})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/reservations/<int:reservation_id>/confirm", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def confirm_reservation(current_user, reservation_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            if res.get("status") not in ("tentative", "waitlist"):
                raise ValueError("يُؤكَّد فقط الحجز المبدئي أو قائمة الانتظار.")
            ci, co = str(res["checkin_date"])[:10], str(res["checkout_date"])[:10]
            room_id = data.get("room_id") or res.get("room_id")
            if room_id:
                if overlaps(cursor, db_type, p, cid, ci, co, room_id=int(room_id), exclude_id=reservation_id):
                    raise ValueError("تعارض حجز: الغرفة محجوزة في نفس الفترة.")
                cursor.execute(f"UPDATE hotel_reservations SET status='confirmed', room_id={p} WHERE id={p} AND company_id={p}", (int(room_id), reservation_id, cid))
            else:
                if type_available(cursor, db_type, p, cid, int(res["room_type_id"]), ci, co, exclude_id=reservation_id) <= 0:
                    if not (data.get("overbook") and current_user.get("role") in MANAGER_ROLES):
                        raise ValueError("لا توجد غرف متاحة من هذا النوع في الفترة المطلوبة.")
                cursor.execute(f"UPDATE hotel_reservations SET status='confirmed' WHERE id={p} AND company_id={p}", (reservation_id, cid))
            audit(cursor, db_type, current_user, "confirm", "hotel_reservation", reservation_id, {"status": "confirmed"})
            conn.commit()
            return m.jsonify({"success": True, "id": reservation_id, "status": "confirmed"})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/reservations/<int:reservation_id>/deposit", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def reservation_deposit(current_user, reservation_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            if res.get("status") in ("cancelled", "checked_out", "no_show"):
                raise ValueError("لا يمكن استلام عربون على حجز منتهٍ.")
            amount = m._positive_float(data.get("amount"), "مبلغ العربون")
            day = req_day(data.get("payment_date") or m._today_riyadh().isoformat(), "تاريخ العربون")
            _check_period(cursor, db_type, cid, day)
            _deposit_journal(cursor, db_type, current_user, res, amount, data.get("payment_method") or "cash", day,
                             f"عربون حجز {res['reservation_number']}")
            new_paid = _d(res.get("deposit_paid")) + _d(amount)
            cursor.execute(f"UPDATE hotel_reservations SET deposit_paid={p} WHERE id={p} AND company_id={p}", (float(new_paid), reservation_id, cid))
            audit(cursor, db_type, current_user, "deposit", "hotel_reservation", reservation_id, {"amount": float(amount), "deposit_paid": float(new_paid)})
            conn.commit()
            return m.jsonify({"success": True, "id": reservation_id, "deposit_paid": float(new_paid)})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    def _folio_for_reservation(cursor, db_type, p, cid, reservation_id):
        cursor.execute(f"SELECT * FROM hotel_folios WHERE reservation_id={p} AND company_id={p} ORDER BY id DESC LIMIT 1", (reservation_id, cid))
        return one(cursor, db_type)

    def _apply_deposit(cursor, db_type, user, folio, res, entry_date):
        p = m._ph(db_type); cid = user["company_id"]
        remaining = _d(res.get("deposit_paid")) - _d(res.get("deposit_applied"))
        if remaining <= 0:
            return ZERO
        bal = folio_balance(cursor, db_type, p, cid, folio["id"])
        amt = min(remaining, bal) if bal > 0 else ZERO
        if amt <= 0:
            return ZERO
        recv = folio.get("receivable_account_code") or "1150"
        jid = m.post_journal(cursor, db_type, cid, user.get("username"), entry_date,
                             f"تطبيق عربون {res['reservation_number']}", "hotel_deposit_application", folio["id"],
                             [{"account_code": "2140", "debit": float(amt), "credit": 0, "description": "Deposit applied"},
                              {"account_code": recv, "debit": 0, "credit": float(amt), "description": "Deposit applied"}])
        cursor.execute(f"""INSERT INTO hotel_folio_items (folio_id,item_type,description,quantity,unit_price,amount,vat_rate,vat_amount,tourism_fee_amount,journal_id,company_id)
            VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
            (folio["id"], "deposit_application", "تطبيق عربون", 1, float(-amt), float(-amt), 0, 0, 0, jid, cid))
        cursor.execute(f"UPDATE hotel_reservations SET deposit_applied={p} WHERE id={p} AND company_id={p}",
                       (float(_d(res.get("deposit_applied")) + amt), res["id"], cid))
        res["deposit_applied"] = float(_d(res.get("deposit_applied")) + amt)
        return amt

    def _charge_night_if_missing(cursor, db_type, user, folio, res, prop, rtype, plan, night):
        p = m._ph(db_type); cid = user["company_id"]
        cursor.execute(f"SELECT id FROM hotel_folio_items WHERE folio_id={p} AND company_id={p} AND item_type='room' AND night_date={p} LIMIT 1",
                       (folio["id"], cid, night))
        if cursor.fetchone():
            return None
        net = nightly_price(cursor, db_type, p, cid, rtype, plan, night, int(res.get("adults") or 1))
        return post_charge(cursor, db_type, user, folio, res, prop, "room", f"رسوم ليلة {res['reservation_number']} {night}",
                           net, _d(res.get("vat_rate") or 15), _d(prop.get("tourism_fee_percent")), "4111", night, night_date=night)

    def _plan_for(cursor, db_type, p, cid, res):
        if not res.get("rate_plan_id"):
            return None
        cursor.execute(f"SELECT * FROM hotel_rate_plans WHERE id={p} AND company_id={p} LIMIT 1", (int(res["rate_plan_id"]), cid))
        return one(cursor, db_type)

    @app.route("/api/hotels/reservations/<int:reservation_id>/check-in", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def check_in(current_user, reservation_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            if res.get("status") != "confirmed":
                raise ValueError("يُسكَّن فقط الحجز المؤكد.")
            cursor.execute(f"SELECT * FROM hotel_properties WHERE id={p} AND company_id={p} LIMIT 1", (int(res["property_id"]), cid))
            prop = one(cursor, db_type)
            cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (int(res["room_type_id"]), cid))
            rtype = one(cursor, db_type)
            room_id = data.get("room_id") or res.get("room_id")
            if not room_id:
                raise ValueError("اختر الغرفة الفعلية للتسكين.")
            cursor.execute(f"SELECT * FROM hotel_rooms WHERE id={p} AND company_id={p} LIMIT 1", (int(room_id), cid))
            room = one(cursor, db_type)
            if not room:
                raise ValueError("الغرفة غير موجودة.")
            if int(room.get("room_type_id") or 0) != int(res["room_type_id"]):
                raise ValueError("نوع الغرفة لا يطابق الحجز.")
            if room.get("operational_status") != "available":
                raise ValueError("الغرفة خارج الخدمة ولا يمكن تسكينها.")
            if room.get("housekeeping_status") != "clean" and room.get("housekeeping_status") != "inspected":
                if not (data.get("force") and current_user.get("role") in MANAGER_ROLES):
                    raise ValueError("الغرفة ليست نظيفة/جاهزة. نظّفها أولًا أو تجاوز بصلاحية مدير (force).")
            ci = str(res["checkin_date"])[:10]; co = str(res["checkout_date"])[:10]
            if overlaps(cursor, db_type, p, cid, ci, co, room_id=int(room_id), exclude_id=reservation_id):
                raise ValueError("تعارض: الغرفة مشغولة في نفس الفترة.")
            _check_period(cursor, db_type, cid, ci)
            today = req_day(data.get("actual_checkin") or m._today_riyadh().isoformat(), "تاريخ التسكين")
            _check_period(cursor, db_type, cid, today)
            plan = _plan_for(cursor, db_type, p, cid, res)
            is_company = (res.get("payer_type") == "company" and res.get("customer_id")) or data.get("folio_type") == "company"
            folio_type = "company" if is_company else "guest"
            recv_code = "1160" if folio_type == "company" else "1150"
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_stays (reservation_id,room_id,actual_checkin,status,company_id) VALUES ({p},{p},{p},{p},{p}) RETURNING id",
                               (reservation_id, int(room_id), today, "inhouse", cid))
                stay_id = cursor.fetchone()["id"]
                cursor.execute(f"INSERT INTO hotel_folios (reservation_id,stay_id,folio_type,customer_id,receivable_account_code,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                               (reservation_id, stay_id, folio_type, int(res["customer_id"]) if res.get("customer_id") else None, recv_code, cid))
                folio_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_stays (reservation_id,room_id,actual_checkin,status,company_id) VALUES ({p},{p},{p},{p},{p})",
                               (reservation_id, int(room_id), today, "inhouse", cid))
                stay_id = cursor.lastrowid
                cursor.execute(f"INSERT INTO hotel_folios (reservation_id,stay_id,folio_type,customer_id,receivable_account_code,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                               (reservation_id, stay_id, folio_type, int(res["customer_id"]) if res.get("customer_id") else None, recv_code, cid))
                folio_id = cursor.lastrowid
            folio = {"id": folio_id, "receivable_account_code": recv_code}
            # First night charged at check-in; remaining nights at night audit / checkout.
            _charge_night_if_missing(cursor, db_type, current_user, folio, res, prop, rtype, plan, ci)
            cursor.execute(f"UPDATE hotel_reservations SET status='inhouse', room_id={p} WHERE id={p} AND company_id={p}", (int(room_id), reservation_id, cid))
            # Occupied rooms must stop showing as available for new bookings.
            cursor.execute(f"UPDATE hotel_rooms SET operational_status='occupied' WHERE id={p} AND company_id={p}", (int(room_id), cid))
            _apply_deposit(cursor, db_type, current_user, folio, res, today)
            audit(cursor, db_type, current_user, "check_in", "hotel_reservation", reservation_id,
                  {"room_id": int(room_id), "folio_id": folio_id, "stay_id": stay_id})
            conn.commit()
            balance = folio_balance(cursor, db_type, p, cid, folio_id)
            return m.jsonify({"success": True, "id": reservation_id, "folio_id": folio_id, "stay_id": stay_id,
                              "folio_balance": float(balance), "status": "inhouse"})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/night-audit/run", methods=["POST"])
    @require_roles(*MANAGER_ROLES, "cost_controller")
    @route
    def run_night_audit(current_user):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            run_date = req_day(data.get("date") or m._today_riyadh().isoformat(), "تاريخ التدقيق الليلي")
            prop = property_of(cursor, db_type, p, cid, data.get("property_id"))
            cursor.execute(f"SELECT * FROM hotel_night_audits WHERE company_id={p} AND property_id={p} AND hotel_date={p} LIMIT 1",
                           (cid, prop["id"], run_date))
            existing = one(cursor, db_type)
            if existing:
                return m.jsonify({"success": True, "duplicate": True, "id": existing["id"],
                                  "summary": json.loads(existing.get("summary_json") or "{}")})
            _check_period(cursor, db_type, cid, run_date)
            cursor.execute(f"""SELECT r.* FROM hotel_reservations r WHERE r.company_id={p} AND r.property_id={p}
                AND r.status='inhouse' AND r.checkin_date <= {p} ORDER BY r.id""", (cid, prop["id"], run_date))
            active = allrows(cursor, db_type)
            summary = {"date": run_date, "reservations": 0, "nights_charged": 0, "room_revenue": 0.0}
            for res in active:
                cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (int(res["room_type_id"]), cid))
                rtype = one(cursor, db_type)
                if not rtype:
                    continue
                folio = _folio_for_reservation(cursor, db_type, p, cid, res["id"])
                if not folio:
                    continue
                plan = _plan_for(cursor, db_type, p, cid, res)
                # Charge every night from check-in through the audit night itself
                # (dates_between is [ci, co), so the bound is run_date + 1 day).
                run_next = (m.datetime.date.fromisoformat(run_date) + m.datetime.timedelta(days=1)).isoformat()
                end = min(run_next, str(res["checkout_date"])[:10])
                charged_here = 0
                for night in dates_between(str(res["checkin_date"])[:10], end):
                    _check_period(cursor, db_type, cid, night)
                    before = folio_balance(cursor, db_type, p, cid, folio["id"])
                    jid = _charge_night_if_missing(cursor, db_type, current_user, folio, res, prop, rtype, plan, night)
                    if jid:
                        charged_here += 1
                        net = nightly_price(cursor, db_type, p, cid, rtype, plan, night, int(res.get("adults") or 1))
                        summary["room_revenue"] = float(_d(summary["room_revenue"]) + net)
                if charged_here:
                    summary["reservations"] += 1; summary["nights_charged"] += charged_here
                    _apply_deposit(cursor, db_type, current_user, folio, res, run_date)
            if db_type == "postgres":
                cursor.execute(f"INSERT INTO hotel_night_audits (property_id,hotel_date,executed_by,summary_json,company_id) VALUES ({p},{p},{p},{p},{p}) RETURNING id",
                               (prop["id"], run_date, current_user.get("username"), json.dumps(summary), cid))
                audit_id = cursor.fetchone()["id"]
            else:
                cursor.execute(f"INSERT INTO hotel_night_audits (property_id,hotel_date,executed_by,summary_json,company_id) VALUES ({p},{p},{p},{p},{p})",
                               (prop["id"], run_date, current_user.get("username"), json.dumps(summary), cid))
                audit_id = cursor.lastrowid
            audit(cursor, db_type, current_user, "night_audit", "hotel_night_audit", audit_id, summary)
            conn.commit()
            return m.jsonify({"success": True, "id": audit_id, "summary": summary})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/folios", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_folios(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            status = (m.request.args.get("status") or "open").strip()
            cursor.execute(f"""SELECT f.*, r.guest_name, r.reservation_number, rm.room_number
                FROM hotel_folios f JOIN hotel_reservations r ON r.id=f.reservation_id
                LEFT JOIN hotel_rooms rm ON rm.id=r.room_id
                WHERE f.company_id={p} AND f.status={p} ORDER BY f.id DESC LIMIT 200""", (cid, status))
            folios = allrows(cursor, db_type)
            for f in folios:
                f["balance"] = float(folio_balance(cursor, db_type, p, cid, f["id"]))
            return m.jsonify({"success": True, "folios": folios})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/folios/<int:folio_id>", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def get_folio(current_user, folio_id):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            cursor.execute(f"""SELECT f.*, r.guest_name, r.reservation_number, r.checkin_date, r.checkout_date
                FROM hotel_folios f JOIN hotel_reservations r ON r.id=f.reservation_id
                WHERE f.id={p} AND f.company_id={p} LIMIT 1""", (folio_id, cid))
            folio = one(cursor, db_type)
            if not folio:
                return m.jsonify({"success": False, "message": "حساب النزيل غير موجود."}), 404
            cursor.execute(f"SELECT * FROM hotel_folio_items WHERE folio_id={p} AND company_id={p} ORDER BY id", (folio_id, cid))
            items = allrows(cursor, db_type)
            folio["items"] = items
            folio["balance"] = float(folio_balance(cursor, db_type, p, cid, folio_id))
            return m.jsonify({"success": True, "folio": folio})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/folios/<int:folio_id>/items", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def add_folio_item(current_user, folio_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            cursor.execute(f"SELECT * FROM hotel_folios WHERE id={p} AND company_id={p} LIMIT 1", (folio_id, cid))
            folio = one(cursor, db_type)
            if not folio:
                return m.jsonify({"success": False, "message": "حساب النزيل غير موجود."}), 404
            if folio.get("status") != "open":
                raise ValueError("حساب النزيل مغلق.")
            cursor.execute(f"SELECT * FROM hotel_reservations WHERE id={p} AND company_id={p} LIMIT 1", (int(folio["reservation_id"]), cid))
            res = one(cursor, db_type)
            cursor.execute(f"SELECT * FROM hotel_properties WHERE id={p} AND company_id={p} LIMIT 1", (int(res["property_id"]), cid))
            prop = one(cursor, db_type)
            day = req_day(data.get("entry_date") or m._today_riyadh().isoformat(), "تاريخ البند")
            _check_period(cursor, db_type, cid, day)
            item_type = str(data.get("item_type") or "service").strip().lower()
            if item_type == "service":
                service_id = data.get("service_id")
                if service_id:
                    cursor.execute(f"SELECT * FROM hotel_services WHERE id={p} AND company_id={p} LIMIT 1", (int(service_id), cid))
                    svc = one(cursor, db_type)
                    if not svc:
                        raise ValueError("الخدمة غير موجودة.")
                    qty = m._positive_float(data.get("quantity") or 1, "الكمية")
                    net = _d(svc.get("price")) * _d(qty)
                    desc = str(svc.get("name_ar") or "خدمة")
                    account = str(svc.get("revenue_account_code") or "4112")
                else:
                    qty = m._positive_float(data.get("quantity") or 1, "الكمية")
                    net = _d(data.get("unit_price")) * _d(qty)
                    desc = str(data.get("description") or "خدمة").strip()
                    if not desc:
                        raise ValueError("وصف البند إلزامي.")
                    account = str(data.get("account_code") or "4112")
                jid = post_charge(cursor, db_type, current_user, folio, res, prop, "service", desc,
                                  net, _d(res.get("vat_rate") or 15), ZERO, account, day, quantity=qty,
                                  unit_price=_d(net) / _d(qty) if _d(qty) else net)
            elif item_type in ("penalty", "other"):
                qty = m._positive_float(data.get("quantity") or 1, "الكمية")
                net = _d(data.get("amount")) if data.get("amount") not in (None, "") else _d(data.get("unit_price")) * _d(qty)
                if net <= 0:
                    raise ValueError("مبلغ البند يجب أن يكون أكبر من صفر.")
                desc = str(data.get("description") or "رسم إضافي").strip()
                jid = post_charge(cursor, db_type, current_user, folio, res, prop, "penalty", desc,
                                  net, _d(res.get("vat_rate") or 15), ZERO, "4113", day, quantity=qty)
            else:
                raise ValueError("نوع البند غير صالح. استخدم service أو penalty (الدفعات عبر /payments).")
            audit(cursor, db_type, current_user, "folio_item", "hotel_folio", folio_id, {"item_type": item_type, "journal_id": jid})
            conn.commit()
            return m.jsonify({"success": True, "folio_id": folio_id, "journal_id": jid,
                              "balance": float(folio_balance(cursor, db_type, p, cid, folio_id))})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/folios/<int:folio_id>/payments", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def add_folio_payment(current_user, folio_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            cursor.execute(f"SELECT * FROM hotel_folios WHERE id={p} AND company_id={p} LIMIT 1", (folio_id, cid))
            folio = one(cursor, db_type)
            if not folio:
                return m.jsonify({"success": False, "message": "حساب النزيل غير موجود."}), 404
            if folio.get("status") != "open":
                raise ValueError("حساب النزيل مغلق.")
            amount = m._positive_float(data.get("amount"), "مبلغ الدفع")
            day = req_day(data.get("payment_date") or m._today_riyadh().isoformat(), "تاريخ الدفع")
            _check_period(cursor, db_type, cid, day)
            bal = folio_balance(cursor, db_type, p, cid, folio_id)
            if _d(amount) > bal + Decimal("0.005"):
                raise ValueError(f"المبلغ يتجاوز رصيد حساب النزيل. الرصيد {float(bal):.2f}.")
            jid = _post_payment(cursor, db_type, current_user, folio, amount, data.get("payment_method") or "cash", day, "دفعة نزيل")
            audit(cursor, db_type, current_user, "folio_payment", "hotel_folio", folio_id, {"amount": float(amount), "journal_id": jid})
            conn.commit()
            return m.jsonify({"success": True, "folio_id": folio_id, "journal_id": jid,
                              "balance": float(folio_balance(cursor, db_type, p, cid, folio_id))})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    def _settle_checkout_extras(cursor, db_type, user, folio, res, prop, rtype, plan, data, today):
        """Post remaining nights + late fee + payments + deposit application/refund.
        Returns final balance (must be handled by caller). All in caller's txn."""
        p = m._ph(db_type); cid = user["company_id"]
        # Remaining nights up to booked checkout
        co = str(res["checkout_date"])[:10]
        end = co
        for night in dates_between(str(res["checkin_date"])[:10], end):
            _check_period(cursor, db_type, cid, night)
            _charge_night_if_missing(cursor, db_type, user, folio, res, prop, rtype, plan, night)
        # Late checkout fee
        checkout_time = str(data.get("checkout_time") or "").strip()
        if checkout_time and prop and checkout_time > str(prop.get("checkout_time") or "12:00"):
            nightly = nightly_price(cursor, db_type, p, cid, rtype, plan, str(res["checkin_date"])[:10], int(res.get("adults") or 1))
            if checkout_time > "18:00":
                fee_net = nightly
            else:
                fee_net = (nightly * _d(prop.get("late_checkout_percent")) / Decimal("100")).quantize(CENT)
            if fee_net > 0:
                _check_period(cursor, db_type, cid, today)
                post_charge(cursor, db_type, user, folio, res, prop, "penalty", "رسوم مغادرة متأخرة",
                            fee_net, _d(res.get("vat_rate") or 15), ZERO, "4113", today)
        # Explicit payments supplied at checkout
        for pay in (data.get("payments") or []):
            if not isinstance(pay, dict):
                continue
            amount = m._positive_float(pay.get("amount"), "مبلغ الدفع")
            bal = folio_balance(cursor, db_type, p, cid, folio["id"])
            if _d(amount) > bal + Decimal("0.005"):
                raise ValueError(f"دفعة المغادرة تتجاوز رصيد حساب النزيل ({float(bal):.2f}).")
            _post_payment(cursor, db_type, user, folio, amount, pay.get("payment_method") or "cash", today, "دفعة عند المغادرة")
        # Deposit application then refund of any excess deposit
        _apply_deposit(cursor, db_type, user, folio, res, today)
        bal_after = folio_balance(cursor, db_type, p, cid, folio["id"])
        excess_deposit = _d(res.get("deposit_paid")) - _d(res.get("deposit_applied"))
        if excess_deposit > 0 and bal_after <= Decimal("0.005"):
            method = data.get("refund_method") or "cash"
            cash_code = "1120" if str(method).lower() in ("bank", "card", "mada", "online") else "1110"
            jid = m.post_journal(cursor, db_type, cid, user.get("username"), today, f"استرداد عربون {res['reservation_number']}",
                                 "hotel_deposit_refund", folio["id"],
                                 [{"account_code": "2140", "debit": float(excess_deposit), "credit": 0, "description": "Deposit refund"},
                                  {"account_code": cash_code, "debit": 0, "credit": float(excess_deposit), "description": "Deposit refund"}])
            cursor.execute(f"""INSERT INTO hotel_folio_items (folio_id,item_type,description,quantity,unit_price,amount,vat_rate,vat_amount,tourism_fee_amount,journal_id,company_id)
                VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
                (folio["id"], "deposit_refund", "استرداد عربون فائض", 1, 0, 0, 0, 0, 0, jid, cid))
            cursor.execute(f"UPDATE hotel_reservations SET deposit_applied={p} WHERE id={p} AND company_id={p}",
                           (float(_d(res.get("deposit_applied")) + excess_deposit), res["id"], cid))
            res["deposit_applied"] = float(_d(res.get("deposit_applied")) + excess_deposit)
        return folio_balance(cursor, db_type, p, cid, folio["id"])

    @app.route("/api/hotels/reservations/<int:reservation_id>/check-out", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def check_out(current_user, reservation_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            if res.get("status") != "inhouse":
                raise ValueError("تُغلق المغادرة فقط لإقامة جارية (inhouse).")
            folio = _folio_for_reservation(cursor, db_type, p, cid, reservation_id)
            if not folio or folio.get("status") != "open":
                raise ValueError("لا يوجد حساب نزيل مفتوح.")
            cursor.execute(f"SELECT * FROM hotel_properties WHERE id={p} AND company_id={p} LIMIT 1", (int(res["property_id"]), cid))
            prop = one(cursor, db_type)
            cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (int(res["room_type_id"]), cid))
            rtype = one(cursor, db_type)
            plan = _plan_for(cursor, db_type, p, cid, res)
            today = req_day(data.get("actual_checkout") or m._today_riyadh().isoformat(), "تاريخ المغادرة")
            _check_period(cursor, db_type, cid, today)
            balance = _settle_checkout_extras(cursor, db_type, current_user, folio, res, prop, rtype, plan, data, today)
            if balance > Decimal("0.005"):
                can_company = (folio.get("folio_type") == "company") or data.get("charge_to_company") or res.get("payer_type") == "company"
                if not can_company:
                    raise ValueError(f"يوجد رصيد غير مسدد {float(balance):.2f}. سدّده أو حوّله لذمة شركة (charge_to_company).")
                recv = folio.get("receivable_account_code") or "1150"
                if recv != "1160":
                    jid = m.post_journal(cursor, db_type, cid, current_user.get("username"), today, f"تحويل رصيد مغادرة {res['reservation_number']}",
                                         "hotel_credit_transfer", folio["id"],
                                         [{"account_code": "1160", "debit": float(balance), "credit": 0, "description": "Checkout balance to corporate AR"},
                                          {"account_code": recv, "debit": 0, "credit": float(balance), "description": "Checkout balance to corporate AR"}])
                    cursor.execute(f"""INSERT INTO hotel_folio_items (folio_id,item_type,description,quantity,unit_price,amount,vat_rate,vat_amount,tourism_fee_amount,journal_id,company_id)
                        VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
                        (folio["id"], "transfer", "تحويل الرصيد لذمة شركة", 1, float(-balance), float(-balance), 0, 0, 0, jid, cid))
                    balance = folio_balance(cursor, db_type, p, cid, folio["id"])
            # Close everything
            cursor.execute(f"UPDATE hotel_folios SET status='closed', closed_at=CURRENT_TIMESTAMP WHERE id={p} AND company_id={p}", (folio["id"], cid))
            cursor.execute(f"UPDATE hotel_stays SET status='completed', actual_checkout={p} WHERE reservation_id={p} AND company_id={p}", (today, reservation_id, cid))
            cursor.execute(f"UPDATE hotel_reservations SET status='checked_out' WHERE id={p} AND company_id={p}", (reservation_id, cid))
            if res.get("room_id"):
                cursor.execute(f"UPDATE hotel_rooms SET housekeeping_status='dirty', operational_status='available' WHERE id={p} AND company_id={p}", (int(res["room_id"]), cid))
                # Phase 2: checkout automatically opens a cleaning task for the room.
                _create_hk_task(cursor, db_type, current_user, int(res["room_id"]), int(res["property_id"]),
                                "checkout_clean", today, notes=f"تنظيف مغادرة {res.get('reservation_number') or ''}".strip(),
                                reservation_id=reservation_id)
            audit(cursor, db_type, current_user, "check_out", "hotel_reservation", reservation_id,
                  {"folio_id": folio["id"], "final_balance": float(balance), "date": today})
            conn.commit()
            cursor.execute(f"SELECT * FROM hotel_folio_items WHERE folio_id={p} AND company_id={p} ORDER BY id", (folio["id"], cid))
            items = allrows(cursor, db_type)
            return m.jsonify({"success": True, "id": reservation_id, "folio_id": folio["id"], "status": "checked_out",
                              "final_balance": float(balance), "items": items})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    def _cancel_impl(current_user, reservation_id, data, new_status):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            if res.get("status") not in ("tentative", "confirmed", "waitlist"):
                raise ValueError("يُلغى/يُعدم حضور فقط الحجز غير المسكن بعد.")
            cursor.execute(f"SELECT * FROM hotel_properties WHERE id={p} AND company_id={p} LIMIT 1", (int(res["property_id"]), cid))
            prop = one(cursor, db_type)
            cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (int(res["room_type_id"]), cid))
            rtype = one(cursor, db_type)
            plan = _plan_for(cursor, db_type, p, cid, res)
            today = req_day(data.get("entry_date") or m._today_riyadh().isoformat(), "تاريخ الإلغاء")
            _check_period(cursor, db_type, cid, today)
            ci = str(res["checkin_date"])[:10]
            free_days = int(prop.get("free_cancel_days") or 1) if new_status == "cancelled" else 0
            deadline = (m.datetime.date.fromisoformat(ci) - m.datetime.timedelta(days=free_days)).isoformat()
            fee_net = ZERO
            if today > deadline or new_status == "no_show":
                fee_net = nightly_price(cursor, db_type, p, cid, rtype, plan, ci, int(res.get("adults") or 1))
            rate = _d(res.get("vat_rate") or 15)
            fee_vat = (fee_net * rate / Decimal("100")).quantize(CENT) if fee_net else ZERO
            fee_total = fee_net + fee_vat
            deposit_paid = _d(res.get("deposit_paid")); deposit_applied = _d(res.get("deposit_applied"))
            available_deposit = deposit_paid - deposit_applied
            refund = ZERO
            if fee_total > 0:
                from_deposit = min(available_deposit, fee_total)
                lines = []
                if from_deposit > 0:
                    lines.append({"account_code": "2140", "debit": float(from_deposit), "credit": 0, "description": "Cancellation fee from deposit"})
                remainder = fee_total - from_deposit
                if remainder > 0:
                    lines.append({"account_code": "1110", "debit": float(remainder), "credit": 0, "description": "Cancellation fee collected"})
                lines.append({"account_code": "4113", "debit": 0, "credit": float(fee_net), "description": "Cancellation/no-show fee"})
                if fee_vat > 0:
                    lines.append({"account_code": "2130", "debit": 0, "credit": float(fee_vat), "description": "VAT on cancellation fee"})
                m.post_journal(cursor, db_type, cid, current_user.get("username"), today,
                               f"{'إلغاء' if new_status == 'cancelled' else 'عدم حضور'} {res['reservation_number']}",
                               "hotel_cancellation_fee", reservation_id, lines)
                applied_now = from_deposit
            else:
                applied_now = ZERO
            refund = available_deposit - applied_now
            if refund > 0:
                method = data.get("refund_method") or "cash"
                cash_code = "1120" if str(method).lower() in ("bank", "card", "mada", "online") else "1110"
                m.post_journal(cursor, db_type, cid, current_user.get("username"), today, f"استرداد عربون إلغاء {res['reservation_number']}",
                               "hotel_deposit_refund", reservation_id,
                               [{"account_code": "2140", "debit": float(refund), "credit": 0, "description": "Deposit refund"},
                                {"account_code": cash_code, "debit": 0, "credit": float(refund), "description": "Deposit refund"}])
            cursor.execute(f"UPDATE hotel_reservations SET status={p}, cancellation_fee={p}, deposit_applied={p} WHERE id={p} AND company_id={p}",
                           (new_status, float(fee_net), float(deposit_applied + applied_now), reservation_id, cid))
            if res.get("room_id"):
                pass  # room released by status change (overlap queries ignore cancelled/no_show)
            audit(cursor, db_type, current_user, new_status, "hotel_reservation", reservation_id,
                  {"fee_net": float(fee_net), "fee_vat": float(fee_vat), "refund": float(refund)})
            conn.commit()
            return m.jsonify({"success": True, "id": reservation_id, "status": new_status,
                              "cancellation_fee_net": float(fee_net), "cancellation_fee_vat": float(fee_vat),
                              "refund": float(refund)})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/reservations/<int:reservation_id>/cancel", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def cancel_reservation(current_user, reservation_id):
        return _cancel_impl(current_user, reservation_id, body(), "cancelled")

    @app.route("/api/hotels/reservations/<int:reservation_id>/no-show", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def no_show_reservation(current_user, reservation_id):
        return _cancel_impl(current_user, reservation_id, body(), "no_show")

    @app.route("/api/hotels/reservations/<int:reservation_id>", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def get_reservation(current_user, reservation_id):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            folio = _folio_for_reservation(cursor, db_type, p, cid, reservation_id)
            if folio:
                res["folio_id"] = folio["id"]
                res["folio_balance"] = float(folio_balance(cursor, db_type, p, cid, folio["id"]))
            return m.jsonify({"success": True, "reservation": res})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/reservations/<int:reservation_id>", methods=["PUT"])
    @require_roles(*WRITE_ROLES)
    @route
    def update_reservation(current_user, reservation_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            if res.get("status") not in ("tentative", "confirmed", "waitlist"):
                raise ValueError("يُعدَّل فقط الحجز غير المسكن بعد.")
            ci = req_day(data.get("checkin_date") or str(res["checkin_date"])[:10], "تاريخ الوصول")
            co = req_day(data.get("checkout_date") or str(res["checkout_date"])[:10], "تاريخ المغادرة")
            if co <= ci:
                raise ValueError("تاريخ المغادرة يجب أن يكون بعد الوصول.")
            room_type_id = int(data.get("room_type_id") or res["room_type_id"])
            cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (room_type_id, cid))
            rtype = one(cursor, db_type)
            if not rtype:
                raise ValueError("نوع الغرفة غير موجود.")
            cursor.execute(f"SELECT * FROM hotel_properties WHERE id={p} AND company_id={p} LIMIT 1", (int(res["property_id"]), cid))
            prop = one(cursor, db_type)
            plan = _plan_for(cursor, db_type, p, cid, res)
            adults = int(data.get("adults") or res.get("adults") or 1)
            room_id = data.get("room_id") if "room_id" in data else res.get("room_id")
            if room_id and overlaps(cursor, db_type, p, cid, ci, co, room_id=int(room_id), exclude_id=reservation_id):
                raise ValueError("تعارض حجز: الغرفة محجوزة في الفترة الجديدة.")
            q = quote(cursor, db_type, p, cid, prop, rtype, plan, ci, co, adults)
            cursor.execute(f"""UPDATE hotel_reservations SET checkin_date={p}, checkout_date={p}, nights={p},
                room_type_id={p}, room_id={p}, adults={p}, children={p}, nightly_price={p}, total_net={p},
                vat_amount={p}, tourism_fee_amount={p}, guest_name={p}, guest_phone={p}, notes={p}
                WHERE id={p} AND company_id={p}""",
                (ci, co, len(q["nights"]), room_type_id, int(room_id) if room_id else None, adults,
                 int(data.get("children") if data.get("children") is not None else res.get("children") or 0),
                 float(q["nightly_first"]), float(q["total_net"]), float(q["vat_amount"]), float(q["tourism_fee"]),
                 str(data.get("guest_name") or res.get("guest_name")), data.get("guest_phone") or res.get("guest_phone"),
                 data.get("notes") if "notes" in data else res.get("notes"), reservation_id, cid))
            audit(cursor, db_type, current_user, "update", "hotel_reservation", reservation_id,
                  {"checkin_date": ci, "checkout_date": co, "total_net": float(q["total_net"])})
            conn.commit()
            return m.jsonify({"success": True, "id": reservation_id, "total_net": float(q["total_net"]),
                              "vat_amount": float(q["vat_amount"]), "tourism_fee_amount": float(q["tourism_fee"])})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    # ---------------------------------------------------------- Phase 2: housekeeping / maintenance / reports
    def _insert_row(cursor, db_type, p, table, cols, values):
        placeholders = ",".join([p] * len(values))
        if db_type == "postgres":
            cursor.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders}) RETURNING id", tuple(values))
            return cursor.fetchone()["id"]
        cursor.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders})", tuple(values))
        return cursor.lastrowid

    def _room_row(cursor, db_type, p, cid, room_id):
        cursor.execute(f"SELECT * FROM hotel_rooms WHERE id={p} AND company_id={p} LIMIT 1", (room_id, cid))
        return one(cursor, db_type)

    def _priority(value):
        v = str(value or "normal").strip().lower()
        if v not in ("low", "normal", "high", "urgent"):
            raise ValueError("أولوية غير صالحة — اختر low أو normal أو high أو urgent.")
        return v

    def _create_hk_task(cursor, db_type, user, room_id, property_id, task_type, scheduled_date,
                        notes=None, reservation_id=None, priority="normal", assignee=None):
        p = m._ph(db_type)
        return _insert_row(cursor, db_type, p, "hotel_housekeeping_tasks",
                           ["room_id", "property_id", "task_type", "assignee", "priority", "status",
                            "scheduled_date", "notes", "reservation_id", "company_id"],
                           (room_id, property_id, task_type, assignee, priority, "pending",
                            scheduled_date, notes, reservation_id, user["company_id"]))

    def _hk_row(cursor, db_type, p, cid, task_id):
        cursor.execute(f"SELECT * FROM hotel_housekeeping_tasks WHERE id={p} AND company_id={p} LIMIT 1", (task_id, cid))
        return one(cursor, db_type)

    @app.route("/api/hotels/housekeeping", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_housekeeping(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            day_raw = m.request.args.get("date")
            day = req_day(day_raw, "تاريخ المهام") if day_raw else m._today_riyadh().isoformat()
            conds = [f"t.company_id={p}", f"t.scheduled_date={p}"]; params = [cid, day]
            status = (m.request.args.get("status") or "").strip()
            if status:
                conds.append(f"t.status={p}"); params.append(status)
            room_id = m.request.args.get("room_id")
            if room_id:
                conds.append(f"t.room_id={p}"); params.append(int(room_id))
            cursor.execute(f"""SELECT t.*, rm.room_number, pr.name_ar AS property_name
                FROM hotel_housekeeping_tasks t
                LEFT JOIN hotel_rooms rm ON rm.id=t.room_id
                LEFT JOIN hotel_properties pr ON pr.id=t.property_id
                WHERE {' AND '.join(conds)}
                ORDER BY CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END, t.id""",
                tuple(params))
            return m.jsonify({"success": True, "date": day, "tasks": allrows(cursor, db_type)})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/housekeeping", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def create_housekeeping(current_user):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            room_id = data.get("room_id")
            if not room_id:
                raise ValueError("اختر الغرفة لمهمة النظافة.")
            room = _room_row(cursor, db_type, p, cid, int(room_id))
            if not room:
                raise ValueError("الغرفة غير موجودة.")
            task_type = str(data.get("task_type") or "daily").strip().lower()
            if task_type not in ("checkout_clean", "daily", "deep", "turndown", "inspection"):
                raise ValueError("نوع مهمة النظافة غير صالح.")
            day = req_day(data.get("scheduled_date") or m._today_riyadh().isoformat(), "تاريخ المهمة")
            new_id = _create_hk_task(cursor, db_type, current_user, int(room_id), int(room["property_id"]),
                                     task_type, day, notes=data.get("notes") or None,
                                     priority=_priority(data.get("priority")),
                                     assignee=str(data.get("assignee") or "").strip() or None)
            audit(cursor, db_type, current_user, "create", "hotel_housekeeping_task", new_id,
                  {"room_id": int(room_id), "task_type": task_type, "scheduled_date": day})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    def _hk_transition(current_user, task_id, action):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            task = _hk_row(cursor, db_type, p, cid, task_id)
            if not task:
                return m.jsonify({"success": False, "message": "مهمة النظافة غير موجودة."}), 404
            cur = task.get("status") or "pending"
            room_id = task.get("room_id")
            user_name = current_user.get("username")
            if action == "start":
                if cur != "pending":
                    raise ValueError(f"لا تبدأ إلا مهمة معلقة — الحالة الحالية: {cur}.")
                cursor.execute(f"UPDATE hotel_housekeeping_tasks SET status='in_progress', started_by={p} WHERE id={p} AND company_id={p}", (user_name, task_id, cid))
                if room_id:
                    cursor.execute(f"UPDATE hotel_rooms SET housekeeping_status='cleaning' WHERE id={p} AND company_id={p}", (int(room_id), cid))
                new_status = "in_progress"
            elif action == "complete":
                if cur not in ("pending", "in_progress"):
                    raise ValueError(f"لا تُكمل إلا مهمة جارية — الحالة الحالية: {cur}.")
                cursor.execute(f"UPDATE hotel_housekeeping_tasks SET status='done', completed_by={p}, completed_at=CURRENT_TIMESTAMP WHERE id={p} AND company_id={p}", (user_name, task_id, cid))
                if room_id:
                    cursor.execute(f"UPDATE hotel_rooms SET housekeeping_status='clean' WHERE id={p} AND company_id={p}", (int(room_id), cid))
                new_status = "done"
            elif action == "inspect":
                if cur != "done":
                    raise ValueError("يُفحص فقط مهمة مكتملة النظافة.")
                cursor.execute(f"UPDATE hotel_housekeeping_tasks SET status='inspected', inspected_by={p} WHERE id={p} AND company_id={p}", (user_name, task_id, cid))
                if room_id:
                    cursor.execute(f"UPDATE hotel_rooms SET housekeeping_status='inspected' WHERE id={p} AND company_id={p}", (int(room_id), cid))
                new_status = "inspected"
            else:  # cancel
                if cur in ("done", "inspected", "cancelled"):
                    raise ValueError(f"لا تُلغى مهمة بحالة: {cur}.")
                cursor.execute(f"UPDATE hotel_housekeeping_tasks SET status='cancelled' WHERE id={p} AND company_id={p}", (task_id, cid))
                new_status = "cancelled"
            audit(cursor, db_type, current_user, action, "hotel_housekeeping_task", task_id,
                  {"from_status": cur, "to_status": new_status, "room_id": room_id})
            conn.commit()
            return m.jsonify({"success": True, "id": task_id, "status": new_status, "room_id": room_id})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/housekeeping/<int:task_id>/start", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def hk_start(current_user, task_id):
        return _hk_transition(current_user, task_id, "start")

    @app.route("/api/hotels/housekeeping/<int:task_id>/complete", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def hk_complete(current_user, task_id):
        return _hk_transition(current_user, task_id, "complete")

    @app.route("/api/hotels/housekeeping/<int:task_id>/inspect", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def hk_inspect(current_user, task_id):
        return _hk_transition(current_user, task_id, "inspect")

    @app.route("/api/hotels/housekeeping/<int:task_id>/cancel", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def hk_cancel(current_user, task_id):
        return _hk_transition(current_user, task_id, "cancel")

    def _maint_row(cursor, db_type, p, cid, maint_id):
        cursor.execute(f"SELECT * FROM hotel_maintenance_requests WHERE id={p} AND company_id={p} LIMIT 1", (maint_id, cid))
        return one(cursor, db_type)

    def _restore_room_if_clear(cursor, db_type, p, cid, room_id):
        if not room_id:
            return
        cursor.execute(f"SELECT COUNT(*) AS c FROM hotel_maintenance_requests WHERE company_id={p} AND room_id={p} AND status IN ('open','in_progress')", (cid, int(room_id)))
        r = one(cursor, db_type) or {}
        if int(r.get("c") or 0) == 0:
            cursor.execute(f"UPDATE hotel_rooms SET operational_status='available' WHERE id={p} AND company_id={p} AND operational_status='maintenance'", (int(room_id), cid))

    @app.route("/api/hotels/maintenance", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_maintenance(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            conds = [f"t.company_id={p}"]; params = [cid]
            status = (m.request.args.get("status") or "").strip()
            if status:
                conds.append(f"t.status={p}"); params.append(status)
            room_id = m.request.args.get("room_id")
            if room_id:
                conds.append(f"t.room_id={p}"); params.append(int(room_id))
            cursor.execute(f"""SELECT t.*, rm.room_number, pr.name_ar AS property_name
                FROM hotel_maintenance_requests t
                LEFT JOIN hotel_rooms rm ON rm.id=t.room_id
                LEFT JOIN hotel_properties pr ON pr.id=t.property_id
                WHERE {' AND '.join(conds)}
                ORDER BY CASE t.priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END, t.id DESC LIMIT 200""",
                tuple(params))
            return m.jsonify({"success": True, "requests": allrows(cursor, db_type)})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/maintenance", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def create_maintenance(current_user):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            room_id = data.get("room_id")
            if not room_id:
                raise ValueError("اختر الغرفة لبلاغ الصيانة.")
            room = _room_row(cursor, db_type, p, cid, int(room_id))
            if not room:
                raise ValueError("الغرفة غير موجودة.")
            issue = str(data.get("issue") or "").strip()
            if not issue:
                raise ValueError("وصف العطل إلزامي.")
            day = req_day(data.get("reported_date") or m._today_riyadh().isoformat(), "تاريخ البلاغ")
            new_id = _insert_row(cursor, db_type, p, "hotel_maintenance_requests",
                                 ["room_id", "property_id", "issue", "category", "priority", "status",
                                  "reported_by", "assigned_to", "reported_date", "company_id"],
                                 (int(room_id), int(room["property_id"]), issue,
                                  str(data.get("category") or "")[:50] or None, _priority(data.get("priority")),
                                  "open", current_user.get("username"),
                                  str(data.get("assigned_to") or "").strip() or None, day, cid))
            if data.get("out_of_service"):
                cursor.execute(f"UPDATE hotel_rooms SET operational_status='maintenance' WHERE id={p} AND company_id={p}", (int(room_id), cid))
            audit(cursor, db_type, current_user, "create", "hotel_maintenance_request", new_id,
                  {"room_id": int(room_id), "issue": issue, "reported_date": day})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    def _maint_transition(current_user, maint_id, action):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            req = _maint_row(cursor, db_type, p, cid, maint_id)
            if not req:
                return m.jsonify({"success": False, "message": "طلب الصيانة غير موجود."}), 404
            cur = req.get("status") or "open"
            if action == "assign":
                if cur in ("done", "cancelled"):
                    raise ValueError(f"لا يُسند طلب بحالة: {cur}.")
                assignee = str(data.get("assigned_to") or req.get("assigned_to") or "").strip()
                if not assignee:
                    raise ValueError("اسم الفني المسند إليه إلزامي.")
                cursor.execute(f"UPDATE hotel_maintenance_requests SET status='in_progress', assigned_to={p} WHERE id={p} AND company_id={p}", (assignee, maint_id, cid))
                audit(cursor, db_type, current_user, "assign", "hotel_maintenance_request", maint_id, {"assigned_to": assignee})
                new_status = "in_progress"
            elif action == "complete":
                if cur in ("done", "cancelled"):
                    raise ValueError(f"طلب الصيانة منتهٍ بالفعل: {cur}.")
                cursor.execute(f"UPDATE hotel_maintenance_requests SET status='done', resolution={p}, completed_at=CURRENT_TIMESTAMP WHERE id={p} AND company_id={p}",
                               (str(data.get("resolution") or "")[:2000] or None, maint_id, cid))
                _restore_room_if_clear(cursor, db_type, p, cid, req.get("room_id"))
                audit(cursor, db_type, current_user, "complete", "hotel_maintenance_request", maint_id,
                      {"resolution": str(data.get("resolution") or "")[:500]})
                new_status = "done"
            else:  # cancel
                if cur in ("done", "cancelled"):
                    raise ValueError(f"لا يُلغى طلب بحالة: {cur}.")
                cursor.execute(f"UPDATE hotel_maintenance_requests SET status='cancelled' WHERE id={p} AND company_id={p}", (maint_id, cid))
                _restore_room_if_clear(cursor, db_type, p, cid, req.get("room_id"))
                audit(cursor, db_type, current_user, "cancel", "hotel_maintenance_request", maint_id, {"from_status": cur})
                new_status = "cancelled"
            conn.commit()
            return m.jsonify({"success": True, "id": maint_id, "status": new_status})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/maintenance/<int:maint_id>/assign", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def maint_assign(current_user, maint_id):
        return _maint_transition(current_user, maint_id, "assign")

    @app.route("/api/hotels/maintenance/<int:maint_id>/complete", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def maint_complete(current_user, maint_id):
        return _maint_transition(current_user, maint_id, "complete")

    @app.route("/api/hotels/maintenance/<int:maint_id>/cancel", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def maint_cancel(current_user, maint_id):
        return _maint_transition(current_user, maint_id, "cancel")

    def _report_period():
        today = m._today_riyadh()
        frm_raw = m.request.args.get("from") or m.request.args.get("from_date")
        to_raw = m.request.args.get("to") or m.request.args.get("to_date")
        frm = req_day(frm_raw, "تاريخ البداية") if frm_raw else today.replace(day=1).isoformat()
        to = req_day(to_raw, "تاريخ النهاية") if to_raw else today.isoformat()
        if to < frm:
            raise ValueError("تاريخ النهاية قبل البداية.")
        return frm, to

    def _tourism_fee_data(cursor, db_type, p, cid, frm, to, property_id=None):
        conds = [f"f.company_id={p}", "f.item_type='room'", f"f.night_date >= {p}", f"f.night_date <= {p}"]
        params = [cid, frm, to]
        if property_id:
            conds.append(f"r.property_id={p}"); params.append(int(property_id))
        cursor.execute(f"""SELECT r.property_id, pr.name_ar AS property_name, pr.tourism_fee_percent,
            COUNT(*) AS nights, COALESCE(SUM(f.amount),0) AS room_revenue,
            COALESCE(SUM(f.vat_amount),0) AS vat_amount, COALESCE(SUM(f.tourism_fee_amount),0) AS tourism_fee
            FROM hotel_folio_items f
            JOIN hotel_folios fo ON fo.id=f.folio_id
            JOIN hotel_reservations r ON r.id=fo.reservation_id
            LEFT JOIN hotel_properties pr ON pr.id=r.property_id
            WHERE {' AND '.join(conds)}
            GROUP BY r.property_id, pr.name_ar, pr.tourism_fee_percent ORDER BY r.property_id""", tuple(params))
        rows = allrows(cursor, db_type)
        for row in rows:
            row["nights"] = int(row.get("nights") or 0)
            row["room_revenue"] = float(_d(row.get("room_revenue")))
            row["vat_amount"] = float(_d(row.get("vat_amount")))
            row["tourism_fee"] = float(_d(row.get("tourism_fee")))
            row["tourism_fee_percent"] = float(row.get("tourism_fee_percent") or 0)
        totals = {"nights": sum(r["nights"] for r in rows),
                  "room_revenue": float(_d(sum(r["room_revenue"] for r in rows))),
                  "vat_amount": float(_d(sum(r["vat_amount"] for r in rows))),
                  "tourism_fee": float(_d(sum(r["tourism_fee"] for r in rows)))}
        gl_payable = 0.0
        try:
            for a in (m._account_balances(cursor, db_type, cid) or []):
                if str(a.get("code")) == "2141":
                    gl_payable = round(float(a.get("total_credit") or 0) - float(a.get("total_debit") or 0), 2)
        except Exception:
            gl_payable = 0.0
        return rows, totals, gl_payable

    @app.route("/api/hotels/reports/tourism-fee", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def tourism_fee_report(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            frm, to = _report_period()
            rows, totals, gl_payable = _tourism_fee_data(cursor, db_type, p, cid, frm, to, m.request.args.get("property_id"))
            return m.jsonify({"success": True, "from": frm, "to": to, "rows": rows, "totals": totals,
                              "gl_2141_payable": gl_payable})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/reports/tourism-fee.xlsx", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def tourism_fee_export(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            frm, to = _report_period()
            rows, totals, gl_payable = _tourism_fee_data(cursor, db_type, p, cid, frm, to, m.request.args.get("property_id"))
            xrows = [{"المنشأة": r.get("property_name"), "نسبة الرسم %": r.get("tourism_fee_percent"),
                      "ليالي": r.get("nights"), "إيراد الغرف": r.get("room_revenue"),
                      "الضريبة": r.get("vat_amount"), "رسم الإشغال السياحي": r.get("tourism_fee")} for r in rows]
            return m._xlsx_response(xrows, "tourism-fee.xlsx",
                                    totals=["ليالي", "إيراد الغرف", "الضريبة", "رسم الإشغال السياحي"])
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/reports/shams.xlsx", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def shams_export(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            frm, to = _report_period()
            conds = [f"r.company_id={p}", "r.status IN ('inhouse','checked_out')", f"r.checkin_date <= {p}", f"r.checkout_date >= {p}"]
            params = [cid, to, frm]
            property_id = m.request.args.get("property_id")
            if property_id:
                conds.append(f"r.property_id={p}"); params.append(int(property_id))
            cursor.execute(f"""SELECT r.reservation_number, pr.name_ar AS property_name, pr.tourism_license,
                r.guest_name, r.guest_id_type, r.guest_id_number, r.guest_phone, rm.room_number,
                s.actual_checkin, s.actual_checkout, r.checkin_date, r.checkout_date, r.nights,
                (COALESCE(r.adults,0) + COALESCE(r.children,0)) AS guests_total, r.source
                FROM hotel_reservations r
                LEFT JOIN hotel_properties pr ON pr.id=r.property_id
                LEFT JOIN hotel_rooms rm ON rm.id=r.room_id
                LEFT JOIN hotel_stays s ON s.reservation_id=r.id
                WHERE {' AND '.join(conds)}
                ORDER BY COALESCE(s.actual_checkin, r.checkin_date), r.id""", tuple(params))
            grows = allrows(cursor, db_type)
            xrows = [{"رقم الحجز": g.get("reservation_number"), "المنشأة": g.get("property_name"),
                      "رقم الترخيص السياحي": g.get("tourism_license"), "اسم النزيل": g.get("guest_name"),
                      "نوع الهوية": g.get("guest_id_type"), "رقم الهوية": g.get("guest_id_number"),
                      "الجوال": g.get("guest_phone"), "الغرفة": g.get("room_number"),
                      "تاريخ الوصول": str(g.get("actual_checkin") or g.get("checkin_date") or "")[:10],
                      "تاريخ المغادرة": str(g.get("actual_checkout") or g.get("checkout_date") or "")[:10],
                      "ليالي": g.get("nights"), "عدد النزلاء": g.get("guests_total"), "مصدر الحجز": g.get("source")}
                     for g in grows]
            return m._xlsx_response(xrows, "shams.xlsx")
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/night-audits", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_night_audits(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            cursor.execute(f"""SELECT a.*, pr.name_ar AS property_name FROM hotel_night_audits a
                LEFT JOIN hotel_properties pr ON pr.id=a.property_id
                WHERE a.company_id={p} ORDER BY a.hotel_date DESC, a.id DESC LIMIT 100""", (cid,))
            rows = allrows(cursor, db_type)
            for row in rows:
                try:
                    row["summary"] = json.loads(row.get("summary_json") or "{}")
                except Exception:
                    row["summary"] = None
            return m.jsonify({"success": True, "night_audits": rows})
        finally:
            conn.rollback(); cursor.close()

    # ---------------------------------------------------------- Phase 3: outlets + company invoices
    OUTLET_TYPES = ("restaurant", "laundry", "room_service", "minibar", "shop", "other")

    def _revenue_account(value, fallback="4112"):
        code = str(value or fallback or "4112").strip()[:20]
        if not code.startswith("4"):
            raise ValueError("حساب الإيراد يجب أن يكون من قسم الإيرادات (يبدأ بـ4).")
        return code

    def _default_plan(cursor, db_type, p, cid, property_id=None):
        if property_id:
            cursor.execute(f"SELECT * FROM hotel_rate_plans WHERE company_id={p} AND property_id={p} AND is_default ORDER BY id LIMIT 1", (cid, int(property_id)))
            plan = one(cursor, db_type)
            if plan:
                return plan
        cursor.execute(f"SELECT * FROM hotel_rate_plans WHERE company_id={p} AND is_default ORDER BY id LIMIT 1", (cid,))
        return one(cursor, db_type)

    def _new_doc_number(cursor, db_type, p, cid, table, column, prefix):
        for _try in range(5):
            cand = prefix + str(int(m.time.time() * 1000))[-8:] + "-" + uuid.uuid4().hex[:4].upper()
            cursor.execute(f"SELECT id FROM {table} WHERE {column}={p} AND company_id={p} LIMIT 1", (cand, cid))
            if not cursor.fetchone():
                return cand
        raise ValueError("تعذر تخصيص رقم مستند فريد، حاول مرة أخرى.")

    @app.route("/api/hotels/outlets", methods=["GET", "POST"])
    @require_roles(*READ_ROLES)
    @route
    def outlets_view(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            if m.request.method == "GET":
                cursor.execute(f"SELECT * FROM hotel_outlets WHERE company_id={p} AND is_active ORDER BY id", (cid,))
                return m.jsonify({"success": True, "outlets": allrows(cursor, db_type)})
            if current_user.get("role") not in WRITE_ROLES and current_user.get("role") != "admin":
                return m.jsonify({"success": False, "message": "صلاحية غير كافية."}), 403
            data = body(); name = str(data.get("name_ar") or "").strip()
            if not name:
                raise ValueError("اسم المنفذ إلزامي.")
            otype = str(data.get("outlet_type") or "restaurant").strip().lower()
            if otype not in OUTLET_TYPES:
                raise ValueError("نوع المنفذ غير صالح.")
            prop = property_of(cursor, db_type, p, cid, data.get("property_id"))
            new_id = _insert_row(cursor, db_type, p, "hotel_outlets",
                                 ["property_id", "name_ar", "outlet_type", "revenue_account_code", "company_id"],
                                 (prop["id"], name, otype, _revenue_account(data.get("revenue_account_code")), cid))
            audit(cursor, db_type, current_user, "create", "hotel_outlet", new_id, {"name_ar": name, "outlet_type": otype})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id})
        except Exception:
            conn.rollback(); raise
        finally:
            conn.rollback(); cursor.close()

    def _outlet_order_row(cursor, db_type, p, cid, order_id):
        cursor.execute(f"SELECT * FROM hotel_outlet_orders WHERE id={p} AND company_id={p} LIMIT 1", (order_id, cid))
        return one(cursor, db_type)

    @app.route("/api/hotels/outlet-orders", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_outlet_orders(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            conds = [f"o.company_id={p}"]; params = [cid]
            status = (m.request.args.get("status") or "").strip()
            if status:
                conds.append(f"o.status={p}"); params.append(status)
            folio_id = m.request.args.get("folio_id")
            if folio_id:
                conds.append(f"o.folio_id={p}"); params.append(int(folio_id))
            cursor.execute(f"""SELECT o.*, ou.name_ar AS outlet_name FROM hotel_outlet_orders o
                LEFT JOIN hotel_outlets ou ON ou.id=o.outlet_id
                WHERE {' AND '.join(conds)} ORDER BY o.id DESC LIMIT 200""", tuple(params))
            rows = allrows(cursor, db_type)
            for row in rows:
                cursor.execute(f"SELECT * FROM hotel_outlet_order_items WHERE order_id={p} AND company_id={p} ORDER BY id", (row["id"], cid))
                row["items"] = allrows(cursor, db_type)
            return m.jsonify({"success": True, "orders": rows})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/outlet-orders", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def create_outlet_order(current_user):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            outlet_id = data.get("outlet_id")
            if not outlet_id:
                raise ValueError("اختر منفذ البيع (مطعم/مغسلة/خدمة غرف...).")
            cursor.execute(f"SELECT * FROM hotel_outlets WHERE id={p} AND company_id={p} LIMIT 1", (int(outlet_id), cid))
            outlet = one(cursor, db_type)
            if not outlet:
                raise ValueError("المنفذ غير موجود.")
            raw_items = data.get("items") or []
            if not isinstance(raw_items, list) or not raw_items:
                raise ValueError("أضف بندًا واحدًا على الأقل للطلب.")
            folio = None; reservation_id = None; customer_id = None; payer_type = "individual"
            if data.get("folio_id"):
                cursor.execute(f"SELECT * FROM hotel_folios WHERE id={p} AND company_id={p} LIMIT 1", (int(data["folio_id"]), cid))
                folio = one(cursor, db_type)
                if not folio:
                    raise ValueError("حساب النزيل غير موجود.")
                if folio.get("status") != "open":
                    raise ValueError("حساب النزيل مغلق.")
                reservation_id = int(folio["reservation_id"])
                customer_id = int(folio["customer_id"]) if folio.get("customer_id") else None
                payer_type = "company" if folio.get("folio_type") == "company" else "individual"
            elif data.get("reservation_id"):
                cursor.execute(f"SELECT id FROM hotel_reservations WHERE id={p} AND company_id={p} LIMIT 1", (int(data["reservation_id"]), cid))
                if not cursor.fetchone():
                    raise ValueError("الحجز غير موجود.")
                reservation_id = int(data["reservation_id"])
                folio = _folio_for_reservation(cursor, db_type, p, cid, reservation_id)
                if not folio or folio.get("status") != "open":
                    raise ValueError("لا يوجد حساب نزيل مفتوح لهذا الحجز — سكّن النزيل أولًا أو حوّل الطلب لشركة.")
                customer_id = int(folio["customer_id"]) if folio.get("customer_id") else None
                payer_type = "company" if folio.get("folio_type") == "company" else "individual"
            else:
                if data.get("customer_id"):
                    cursor.execute(f"SELECT id FROM customers WHERE id={p} AND company_id={p} LIMIT 1", (int(data["customer_id"]), cid))
                    if not cursor.fetchone():
                        raise ValueError("عميل الشركة غير موجود.")
                    customer_id = int(data["customer_id"]); payer_type = "company"
                else:
                    raise ValueError("اربط الطلب بحساب نزيل مفتوح أو بعميل شركة.")
            if data.get("customer_id") and not folio:
                payer_type = "company"
            lines = []
            total_net = total_vat = ZERO
            for it in raw_items:
                if not isinstance(it, dict):
                    raise ValueError("بند طلب غير صالح.")
                desc = str(it.get("description") or "").strip()
                if not desc:
                    raise ValueError("وصف كل بند إلزامي.")
                qty = m._positive_float(it.get("quantity") or 1, "الكمية")
                unit = _d(it.get("unit_price"))
                if unit < 0:
                    raise ValueError("سعر البند لا يمكن أن يكون سالبًا.")
                rate = _d(it.get("vat_rate") if it.get("vat_rate") is not None else vat_rate_of(cursor, db_type, cid))
                if rate < 0 or rate > 100:
                    raise ValueError("نسبة الضريبة غير صالحة.")
                net = _d(Decimal(str(qty)) * unit)
                vat = _d(net * rate / Decimal("100"))
                lines.append({"description": desc, "quantity": float(qty), "unit_price": float(unit),
                              "amount": float(net), "vat_rate": float(rate), "vat_amount": float(vat),
                              "revenue_account_code": _revenue_account(it.get("revenue_account_code"), outlet.get("revenue_account_code"))})
                total_net += net; total_vat += vat
            entry_date = req_day(data.get("entry_date") or m._today_riyadh().isoformat(), "تاريخ الطلب")
            order_number = _new_doc_number(cursor, db_type, p, cid, "hotel_outlet_orders", "order_number", "OUT-")
            folio_id = int(folio["id"]) if folio else None
            new_id = _insert_row(cursor, db_type, p, "hotel_outlet_orders",
                                 ["order_number", "property_id", "outlet_id", "reservation_id", "folio_id", "customer_id",
                                  "payer_type", "status", "total_net", "vat_amount", "total_gross", "entry_date", "notes", "created_by", "company_id"],
                                 (order_number, int(outlet["property_id"]), int(outlet_id), reservation_id, folio_id,
                                  customer_id, payer_type, "draft", float(total_net), float(total_vat),
                                  float(total_net + total_vat), entry_date, data.get("notes") or None,
                                  current_user.get("username"), cid))
            for ln in lines:
                _insert_row(cursor, db_type, p, "hotel_outlet_order_items",
                            ["order_id", "description", "quantity", "unit_price", "amount", "vat_rate", "vat_amount", "revenue_account_code", "company_id"],
                            (new_id, ln["description"], ln["quantity"], ln["unit_price"], ln["amount"],
                             ln["vat_rate"], ln["vat_amount"], ln["revenue_account_code"], cid))
            audit(cursor, db_type, current_user, "create", "hotel_outlet_order", new_id,
                  {"order_number": order_number, "total_gross": float(total_net + total_vat), "folio_id": folio_id, "customer_id": customer_id})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id, "order_number": order_number, "status": "draft",
                              "total_net": float(total_net), "vat_amount": float(total_vat),
                              "total_gross": float(total_net + total_vat)})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    def _outlet_order_transition(current_user, order_id, action):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            order = _outlet_order_row(cursor, db_type, p, cid, order_id)
            if not order:
                return m.jsonify({"success": False, "message": "طلب المنفذ غير موجود."}), 404
            cur = order.get("status") or "draft"
            if action == "cancel":
                if cur != "draft":
                    raise ValueError("يُلغى فقط طلب مسودة لم يُرحَّل بعد.")
                cursor.execute(f"UPDATE hotel_outlet_orders SET status='cancelled' WHERE id={p} AND company_id={p}", (order_id, cid))
                audit(cursor, db_type, current_user, "cancel", "hotel_outlet_order", order_id, {"from_status": cur})
                conn.commit()
                return m.jsonify({"success": True, "id": order_id, "status": "cancelled"})
            # post
            if cur != "draft":
                raise ValueError(f"لا يُرحَّل إلا طلب مسودة — الحالة الحالية: {cur}.")
            entry_date = str(order.get("entry_date") or m._today_riyadh().isoformat())[:10]
            _check_period(cursor, db_type, cid, entry_date)
            cursor.execute(f"SELECT * FROM hotel_outlet_order_items WHERE order_id={p} AND company_id={p} ORDER BY id", (order_id, cid))
            items = allrows(cursor, db_type)
            if not items:
                raise ValueError("طلب المنفذ بلا بنود.")
            cursor.execute(f"SELECT * FROM hotel_outlets WHERE id={p} AND company_id={p} LIMIT 1", (int(order["outlet_id"]), cid))
            outlet = one(cursor, db_type) or {}
            folio = None; receivable = "1160"
            if order.get("folio_id"):
                cursor.execute(f"SELECT * FROM hotel_folios WHERE id={p} AND company_id={p} LIMIT 1", (int(order["folio_id"]), cid))
                folio = one(cursor, db_type)
                if not folio or folio.get("status") != "open":
                    raise ValueError("حساب النزيل المرتبط مغلق أو غير موجود — لا يمكن ترحيل الطلب.")
                receivable = folio.get("receivable_account_code") or "1150"
            total_net = _d(order.get("total_net")); total_vat = _d(order.get("vat_amount")); gross = _d(order.get("total_gross"))
            by_account = {}
            for it in items:
                by_account[it.get("revenue_account_code") or "4112"] = by_account.get(it.get("revenue_account_code") or "4112", ZERO) + _d(it.get("amount"))
            lines = [{"account_code": receivable, "debit": float(gross), "credit": 0, "description": f"طلب {order.get('order_number')}"}]
            for acct, amt in by_account.items():
                lines.append({"account_code": acct, "debit": 0, "credit": float(_d(amt)), "description": f"طلب {order.get('order_number')}"})
            if total_vat > 0:
                lines.append({"account_code": "2130", "debit": 0, "credit": float(total_vat), "description": f"ضريبة {order.get('order_number')}"})
            jid = m.post_journal(cursor, db_type, cid, current_user.get("username"), entry_date,
                                 f"Outlet order {order.get('order_number')} ({outlet.get('name_ar') or ''})",
                                 "hotel_outlet_order", order_id, lines)
            if folio:
                for it in items:
                    cursor.execute(f"""INSERT INTO hotel_folio_items (folio_id,item_type,description,quantity,unit_price,amount,vat_rate,vat_amount,tourism_fee_amount,night_date,journal_id,company_id)
                        VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
                        (folio["id"], "service", f"طلب {(outlet.get('name_ar') or 'منفذ')} {order.get('order_number')}: {it.get('description')}",
                         float(it.get("quantity") or 1), float(it.get("unit_price") or 0), float(it.get("amount") or 0),
                         float(it.get("vat_rate") or 0), float(it.get("vat_amount") or 0), 0, entry_date, jid, cid))
            cursor.execute(f"UPDATE hotel_outlet_orders SET status='posted', journal_id={p}, posted_at=CURRENT_TIMESTAMP WHERE id={p} AND company_id={p}", (jid, order_id, cid))
            audit(cursor, db_type, current_user, "post", "hotel_outlet_order", order_id,
                  {"journal_id": jid, "total_gross": float(gross), "folio_id": order.get("folio_id"), "customer_id": order.get("customer_id")})
            conn.commit()
            resp = {"success": True, "id": order_id, "status": "posted", "journal_id": jid, "total_gross": float(gross)}
            if folio:
                resp["folio_balance"] = float(folio_balance(cursor, db_type, p, cid, folio["id"]))
            return m.jsonify(resp)
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/outlet-orders/<int:order_id>/post", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def post_outlet_order(current_user, order_id):
        return _outlet_order_transition(current_user, order_id, "post")

    @app.route("/api/hotels/outlet-orders/<int:order_id>/cancel", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def cancel_outlet_order(current_user, order_id):
        return _outlet_order_transition(current_user, order_id, "cancel")

    def _company_invoice_row(cursor, db_type, p, cid, invoice_id):
        cursor.execute(f"SELECT * FROM hotel_company_invoices WHERE id={p} AND company_id={p} LIMIT 1", (invoice_id, cid))
        return one(cursor, db_type)

    @app.route("/api/hotels/company-invoices", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def list_company_invoices(current_user):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            cursor.execute(f"""SELECT i.*, cu.name_ar AS customer_name FROM hotel_company_invoices i
                LEFT JOIN customers cu ON cu.id=i.customer_id
                WHERE i.company_id={p} ORDER BY i.id DESC LIMIT 200""", (cid,))
            rows = allrows(cursor, db_type)
            for row in rows:
                row["outstanding"] = float(_d(row.get("total_gross")) - _d(row.get("amount_paid")))
            return m.jsonify({"success": True, "invoices": rows})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/company-invoices/<int:invoice_id>", methods=["GET"])
    @require_roles(*READ_ROLES)
    @route
    def get_company_invoice(current_user, invoice_id):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            inv = _company_invoice_row(cursor, db_type, p, cid, invoice_id)
            if not inv:
                return m.jsonify({"success": False, "message": "فاتورة الشركة غير موجودة."}), 404
            cursor.execute(f"SELECT * FROM hotel_company_invoice_lines WHERE invoice_id={p} AND company_id={p} ORDER BY id", (invoice_id, cid))
            inv["lines"] = allrows(cursor, db_type)
            cursor.execute(f"SELECT * FROM hotel_company_invoice_payments WHERE invoice_id={p} AND company_id={p} ORDER BY id", (invoice_id, cid))
            inv["payments"] = allrows(cursor, db_type)
            inv["outstanding"] = float(_d(inv.get("total_gross")) - _d(inv.get("amount_paid")))
            return m.jsonify({"success": True, "invoice": inv})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/company-invoices/generate", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def generate_company_invoice(current_user):
        """Consolidate uninvoiced corporate AR (outlet orders posted straight
        to 1160 + folio balances transferred to company) into one invoice.
        Sources already sit in GL 1160, so no duplicate journal is posted."""
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            customer_id = data.get("customer_id")
            if not customer_id:
                raise ValueError("اختر عميل الشركة.")
            cursor.execute(f"SELECT id, name_ar FROM customers WHERE id={p} AND company_id={p} LIMIT 1", (int(customer_id), cid))
            cust = one(cursor, db_type)
            if not cust:
                raise ValueError("عميل الشركة غير موجود.")
            today = m._today_riyadh()
            frm = req_day(data.get("from") or today.replace(day=1).isoformat(), "تاريخ بداية الفترة")
            to = req_day(data.get("to") or today.isoformat(), "تاريخ نهاية الفترة")
            if to < frm:
                raise ValueError("تاريخ نهاية الفترة قبل بدايتها.")
            property_id = int(data["property_id"]) if data.get("property_id") else None
            sources = []
            conds = [f"o.company_id={p}", "o.status='posted'", "o.payer_type='company'", f"o.customer_id={p}",
                     f"o.entry_date >= {p}", f"o.entry_date <= {p}",
                     f"NOT EXISTS (SELECT 1 FROM hotel_company_invoice_lines l WHERE l.company_id={p} AND l.source_type='outlet_order' AND l.source_id=o.id)"]
            params = [cid, int(customer_id), frm, to, cid]
            if property_id:
                conds.append(f"o.property_id={p}"); params.append(property_id)
            cursor.execute(f"""SELECT o.*, ou.name_ar AS outlet_name FROM hotel_outlet_orders o
                LEFT JOIN hotel_outlets ou ON ou.id=o.outlet_id
                WHERE {' AND '.join(conds)} ORDER BY o.entry_date, o.id""", tuple(params))
            for o in allrows(cursor, db_type):
                sources.append({"source_type": "outlet_order", "source_id": int(o["id"]),
                                "description": f"طلب منفذ {o.get('outlet_name') or ''} {o.get('order_number')}".strip(),
                                "amount_net": _d(o.get("total_net")), "vat_amount": _d(o.get("vat_amount")),
                                "amount_gross": _d(o.get("total_gross"))})
            conds2 = [f"fi.company_id={p}", "fi.item_type='transfer'", f"fo.customer_id={p}",
                      f"je.entry_date >= {p}", f"je.entry_date <= {p}",
                      f"NOT EXISTS (SELECT 1 FROM hotel_company_invoice_lines l WHERE l.company_id={p} AND l.source_type='folio_transfer' AND l.source_id=fi.id)"]
            params2 = [cid, int(customer_id), frm, to, cid]
            if property_id:
                conds2.append(f"r.property_id={p}"); params2.append(property_id)
            cursor.execute(f"""SELECT fi.id, fi.amount, r.reservation_number FROM hotel_folio_items fi
                JOIN hotel_folios fo ON fo.id=fi.folio_id
                JOIN hotel_reservations r ON r.id=fo.reservation_id
                JOIN journal_entries je ON je.id=fi.journal_id
                WHERE {' AND '.join(conds2)} ORDER BY fi.id""", tuple(params2))
            for fi in allrows(cursor, db_type):
                gross = _d(-_d(fi.get("amount")))
                if gross <= 0:
                    continue
                sources.append({"source_type": "folio_transfer", "source_id": int(fi["id"]),
                                "description": f"رصيد حجز {fi.get('reservation_number') or ''} محوّل لذمة الشركة (شامل الضريبة)",
                                "amount_net": gross, "vat_amount": ZERO, "amount_gross": gross})
            if not sources:
                raise ValueError("لا توجد مبالغ شركات غير مفوترة لهذا العميل في الفترة المحددة.")
            total_net = sum((s["amount_net"] for s in sources), ZERO)
            total_vat = sum((s["vat_amount"] for s in sources), ZERO)
            total_gross = sum((s["amount_gross"] for s in sources), ZERO)
            inv_number = _new_doc_number(cursor, db_type, p, cid, "hotel_company_invoices", "invoice_number", "CINV-")
            new_id = _insert_row(cursor, db_type, p, "hotel_company_invoices",
                                 ["invoice_number", "customer_id", "property_id", "period_from", "period_to",
                                  "total_net", "vat_amount", "total_gross", "amount_paid", "status", "created_by", "company_id"],
                                 (inv_number, int(customer_id), property_id, frm, to, float(_d(total_net)),
                                  float(_d(total_vat)), float(_d(total_gross)), 0.0, "open",
                                  current_user.get("username"), cid))
            for s in sources:
                _insert_row(cursor, db_type, p, "hotel_company_invoice_lines",
                            ["invoice_id", "source_type", "source_id", "description", "amount_net", "vat_amount", "amount_gross", "company_id"],
                            (new_id, s["source_type"], s["source_id"], s["description"],
                             float(s["amount_net"]), float(s["vat_amount"]), float(s["amount_gross"]), cid))
            audit(cursor, db_type, current_user, "generate", "hotel_company_invoice", new_id,
                  {"invoice_number": inv_number, "customer_id": int(customer_id), "lines": len(sources),
                   "total_gross": float(_d(total_gross)), "from": frm, "to": to})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id, "invoice_number": inv_number, "status": "open",
                              "lines_count": len(sources), "total_net": float(_d(total_net)),
                              "vat_amount": float(_d(total_vat)), "total_gross": float(_d(total_gross))})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/company-invoices/<int:invoice_id>/payments", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def pay_company_invoice(current_user, invoice_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            amount = m._positive_float(data.get("amount"), "مبلغ الدفع")
            inv = _company_invoice_row(cursor, db_type, p, cid, invoice_id)
            if not inv:
                return m.jsonify({"success": False, "message": "فاتورة الشركة غير موجودة."}), 404
            if inv.get("status") == "cancelled":
                raise ValueError("فاتورة ملغاة لا تُسدد.")
            outstanding = _d(inv.get("total_gross")) - _d(inv.get("amount_paid"))
            if _d(amount) > outstanding + Decimal("0.005"):
                raise ValueError(f"المبلغ يتجاوز المستحق على الفاتورة. المستحق {float(outstanding):.2f}.")
            day = req_day(data.get("payment_date") or m._today_riyadh().isoformat(), "تاريخ الدفع")
            _check_period(cursor, db_type, cid, day)
            method = str(data.get("payment_method") or "cash").strip().lower() or "cash"
            cash_code = "1120" if method in ("bank", "card", "mada", "online", "بنك", "بطاقة", "شبكة") else "1110"
            jid = m.post_journal(cursor, db_type, cid, current_user.get("username"), day,
                                 f"Company invoice payment {inv.get('invoice_number')}", "hotel_company_invoice_payment", invoice_id,
                                 [{"account_code": cash_code, "debit": float(_d(amount)), "credit": 0, "description": "Company invoice payment"},
                                  {"account_code": "1160", "debit": 0, "credit": float(_d(amount)), "description": "Company invoice payment"}])
            _insert_row(cursor, db_type, p, "hotel_company_invoice_payments",
                        ["invoice_id", "amount", "payment_method", "payment_date", "journal_id", "company_id"],
                        (invoice_id, float(_d(amount)), method, day, jid, cid))
            new_paid = _d(inv.get("amount_paid")) + _d(amount)
            new_status = "paid" if new_paid >= _d(inv.get("total_gross")) - Decimal("0.005") else "partial"
            cursor.execute(f"UPDATE hotel_company_invoices SET amount_paid={p}, status={p} WHERE id={p} AND company_id={p}",
                           (float(new_paid), new_status, invoice_id, cid))
            audit(cursor, db_type, current_user, "payment", "hotel_company_invoice", invoice_id,
                  {"amount": float(_d(amount)), "journal_id": jid, "amount_paid": float(new_paid), "status": new_status})
            conn.commit()
            return m.jsonify({"success": True, "id": invoice_id, "status": new_status,
                              "amount_paid": float(new_paid),
                              "outstanding": float(_d(inv.get("total_gross")) - new_paid), "journal_id": jid})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    # ---------------------------------------------------------- Phase 4: portal / online pay / channel import
    @app.route("/hotels-portal", methods=["GET"])
    def hotel_portal_page():
        return app.response_class(PORTAL_HTML, content_type="text/html; charset=utf-8")

    @app.route("/api/hotels/public/properties", methods=["GET"])
    def public_properties():
        conn, db_type, cursor, p = ctx()
        try:
            cursor.execute("SELECT id, name_ar, checkin_time, checkout_time FROM hotel_properties WHERE is_active ORDER BY id")
            return m.jsonify({"success": True, "properties": allrows(cursor, db_type)})
        finally:
            conn.rollback(); cursor.close()

    @app.route("/api/hotels/public/room-types", methods=["GET"])
    def public_room_types():
        conn, db_type, cursor, p = ctx()
        try:
            pid = m.request.args.get("property_id")
            if pid:
                cursor.execute(f"SELECT id, property_id, name_ar, capacity, standard_price, extra_person_price FROM hotel_room_types WHERE is_active AND property_id={p} ORDER BY id", (int(pid),))
            else:
                cursor.execute("SELECT id, property_id, name_ar, capacity, standard_price, extra_person_price FROM hotel_room_types WHERE is_active ORDER BY id")
            return m.jsonify({"success": True, "room_types": allrows(cursor, db_type)})
        finally:
            conn.rollback(); cursor.close()

    _RES_COLS = ("reservation_number,property_id,guest_name,guest_phone,guest_id_type,guest_id_number,payer_type,customer_id,"
                 "room_type_id,room_id,rate_plan_id,source,source_name,checkin_date,checkout_date,nights,adults,children,"
                 "nightly_price,vat_rate,total_net,vat_amount,tourism_fee_amount,deposit_amount,deposit_paid,deposit_applied,"
                 "commission_percent,status,notes,created_by,company_id,external_ref")

    def _insert_reservation(cursor, db_type, p, cid, values):
        cols = _RES_COLS.split(",")
        assert len(cols) == len(values), (len(cols), len(values))
        return _insert_row(cursor, db_type, p, "hotel_reservations", cols, values)

    @app.route("/api/hotels/public/bookings", methods=["POST"])
    def public_booking():
        conn, db_type, cursor, p = ctx()
        try:
            data = m.request.get_json(silent=True) or {}
            if not isinstance(data, dict):
                raise ValueError("الطلب غير صالح.")
            prop_id = data.get("property_id")
            if not prop_id:
                raise ValueError("اختر المنشأة.")
            cursor.execute(f"SELECT * FROM hotel_properties WHERE id={p} AND is_active LIMIT 1", (int(prop_id),))
            prop = one(cursor, db_type)
            if not prop:
                raise ValueError("المنشأة غير موجودة أو غير متاحة للحجز المباشر.")
            cid = int(prop["company_id"])
            type_id = data.get("room_type_id")
            if not type_id:
                raise ValueError("اختر نوع الغرفة.")
            cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} AND is_active LIMIT 1", (int(type_id), cid))
            rtype = one(cursor, db_type)
            if not rtype:
                raise ValueError("نوع الغرفة غير موجود.")
            if rtype.get("property_id") and int(rtype["property_id"]) != int(prop_id):
                raise ValueError("نوع الغرفة لا ينتمي لهذه المنشأة.")
            guest = str(data.get("guest_name") or "").strip()
            if not guest:
                raise ValueError("اسم النزيل إلزامي.")
            ci = req_day(data.get("checkin_date"), "تاريخ الوصول")
            co = req_day(data.get("checkout_date"), "تاريخ المغادرة")
            if co <= ci:
                raise ValueError("تاريخ المغادرة يجب أن يكون بعد الوصول.")
            plan = _default_plan(cursor, db_type, p, cid, int(prop_id))
            adults = int(data.get("adults") or 1); children = int(data.get("children") or 0)
            q = quote(cursor, db_type, p, cid, prop, rtype, plan, ci, co, adults)
            res_number = _new_doc_number(cursor, db_type, p, cid, "hotel_reservations", "reservation_number", "RES-")
            values = (res_number, int(prop_id), guest, data.get("guest_phone") or None,
                      data.get("guest_id_type") or None, data.get("guest_id_number") or None, "individual", None,
                      int(type_id), None, int(plan["id"]) if plan else None, "portal", "Direct Booking Portal",
                      ci, co, len(q["nights"]), adults, children, float(q["nightly_first"]), float(q["vat_rate"]),
                      float(q["total_net"]), float(q["vat_amount"]), float(q["tourism_fee"]), 0.0, 0.0, 0.0,
                      0.0, "tentative", data.get("notes") or None, "portal", cid, None)
            new_id = _insert_reservation(cursor, db_type, p, cid, values)
            audit(cursor, db_type, {"id": None, "username": "portal", "company_id": cid}, "create", "hotel_reservation", new_id,
                  {"reservation_number": res_number, "source": "portal", "status": "tentative"})
            conn.commit()
            return m.jsonify({"success": True, "id": new_id, "reservation_number": res_number, "status": "tentative",
                              "total_net": float(q["total_net"]), "vat_amount": float(q["vat_amount"]),
                              "tourism_fee_amount": float(q["tourism_fee"])})
        except ValueError as e:
            conn.rollback()
            return m.jsonify({"success": False, "message": str(e)}), 400
        except Exception:
            conn.rollback()
            return m.jsonify({"success": False, "message": m._safe_user_error(Exception("portal booking failed"), "تعذر إرسال الحجز الآن — حاول مرة أخرى.")}), 400
        finally:
            cursor.close()

    @app.route("/api/hotels/reservations/<int:reservation_id>/online-pay", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def reservation_online_pay(current_user, reservation_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            if res.get("status") in ("cancelled", "checked_out", "no_show"):
                raise ValueError("لا يمكن تسجيل دفعة إلكترونية على حجز منتهٍ.")
            amount = m._positive_float(data.get("amount"), "مبلغ الدفع")
            reference = str(data.get("reference") or "").strip()
            if not reference:
                raise ValueError("المرجع الخارجي للدفع الإلكتروني إلزامي (رقم عملية بوابة الدفع).")
            day = req_day(data.get("payment_date") or m._today_riyadh().isoformat(), "تاريخ الدفع")
            _check_period(cursor, db_type, cid, day)
            jid = _deposit_journal(cursor, db_type, current_user, res, amount,
                                   data.get("payment_method") or "online", day,
                                   f"دفع إلكتروني {res.get('reservation_number')} مرجع {reference}")
            new_paid = _d(res.get("deposit_paid")) + _d(amount)
            cursor.execute(f"UPDATE hotel_reservations SET deposit_paid={p} WHERE id={p} AND company_id={p}", (float(new_paid), reservation_id, cid))
            audit(cursor, db_type, current_user, "online_payment", "hotel_reservation", reservation_id,
                  {"amount": float(_d(amount)), "reference": reference, "journal_id": jid, "deposit_paid": float(new_paid)})
            conn.commit()
            return m.jsonify({"success": True, "id": reservation_id, "reference": reference,
                              "deposit_paid": float(new_paid), "journal_id": jid})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/reservations/<int:reservation_id>/online-refund", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def reservation_online_refund(current_user, reservation_id):
        data = body(); conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            res = _reservation_row(cursor, db_type, p, cid, reservation_id)
            if not res:
                return m.jsonify({"success": False, "message": "الحجز غير موجود."}), 404
            amount = m._positive_float(data.get("amount"), "مبلغ الاسترداد")
            reference = str(data.get("reference") or "").strip()
            if not reference:
                raise ValueError("مرجع الاسترداد الخارجي إلزامي.")
            available = _d(res.get("deposit_paid")) - _d(res.get("deposit_applied"))
            if _d(amount) > available + Decimal("0.005"):
                raise ValueError(f"المبلغ يتجاوز العربون القابل للاسترداد ({float(available):.2f}).")
            day = req_day(data.get("payment_date") or m._today_riyadh().isoformat(), "تاريخ الاسترداد")
            _check_period(cursor, db_type, cid, day)
            method = str(data.get("payment_method") or "online").strip().lower()
            cash_code = "1120" if method in ("bank", "card", "mada", "online", "بنك", "بطاقة", "شبكة") else "1110"
            jid = m.post_journal(cursor, db_type, cid, current_user.get("username"), day,
                                 f"استرداد دفع إلكتروني {res.get('reservation_number')} مرجع {reference}",
                                 "hotel_online_refund", reservation_id,
                                 [{"account_code": "2140", "debit": float(_d(amount)), "credit": 0, "description": "Online deposit refund"},
                                  {"account_code": cash_code, "debit": 0, "credit": float(_d(amount)), "description": "Online deposit refund"}])
            new_paid = _d(res.get("deposit_paid")) - _d(amount)
            cursor.execute(f"UPDATE hotel_reservations SET deposit_paid={p} WHERE id={p} AND company_id={p}", (float(new_paid), reservation_id, cid))
            audit(cursor, db_type, current_user, "online_refund", "hotel_reservation", reservation_id,
                  {"amount": float(_d(amount)), "reference": reference, "journal_id": jid, "deposit_paid": float(new_paid)})
            conn.commit()
            return m.jsonify({"success": True, "id": reservation_id, "reference": reference,
                              "deposit_paid": float(new_paid), "journal_id": jid})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    def _channel_import_rows(current_user, rows_in, source_name, default_property_id=None):
        conn, db_type, cursor, p = ctx(); cid = current_user["company_id"]
        try:
            if not isinstance(rows_in, list) or not rows_in:
                raise ValueError("صفوف الاستيراد فارغة — أرسل مصفوفة rows غير فارغة.")
            source_name = str(source_name or "Channel Import")[:100]
            created = []; skipped = []; errors = []
            for idx, row in enumerate(rows_in):
                try:
                    if not isinstance(row, dict):
                        raise ValueError("الصف يجب أن يكون كائنًا.")
                    ext = str(row.get("external_ref") or "").strip()[:100] or None
                    if ext:
                        cursor.execute(f"SELECT id FROM hotel_reservations WHERE company_id={p} AND source_name={p} AND external_ref={p} LIMIT 1",
                                       (cid, source_name, ext))
                        if cursor.fetchone():
                            skipped.append({"row": idx, "external_ref": ext}); continue
                    prop = property_of(cursor, db_type, p, cid, row.get("property_id") or default_property_id)
                    rtype = None
                    if row.get("room_type_id"):
                        cursor.execute(f"SELECT * FROM hotel_room_types WHERE id={p} AND company_id={p} LIMIT 1", (int(row["room_type_id"]), cid))
                        rtype = one(cursor, db_type)
                    elif row.get("room_type_name"):
                        cursor.execute(f"SELECT * FROM hotel_room_types WHERE company_id={p} AND name_ar={p} ORDER BY id LIMIT 1", (cid, str(row["room_type_name"]).strip()))
                        rtype = one(cursor, db_type)
                    if not rtype:
                        raise ValueError("نوع الغرفة غير موجود (أرسل room_type_id أو room_type_name مطابق).")
                    ci = req_day(row.get("checkin_date"), "تاريخ الوصول")
                    co = req_day(row.get("checkout_date"), "تاريخ المغادرة")
                    if co <= ci:
                        raise ValueError("تاريخ المغادرة يجب أن يكون بعد الوصول.")
                    guest = str(row.get("guest_name") or "").strip()
                    if not guest:
                        raise ValueError("اسم النزيل إلزامي في كل صف.")
                    adults = int(row.get("adults") or 1); children = int(row.get("children") or 0)
                    plan = None
                    if row.get("rate_plan_id"):
                        cursor.execute(f"SELECT * FROM hotel_rate_plans WHERE id={p} AND company_id={p} LIMIT 1", (int(row["rate_plan_id"]), cid))
                        plan = one(cursor, db_type)
                        if not plan:
                            raise ValueError("خطة السعر غير موجودة.")
                    else:
                        plan = _default_plan(cursor, db_type, p, cid, int(prop["id"]))
                    room_id = None
                    if row.get("room_number"):
                        cursor.execute(f"SELECT id FROM hotel_rooms WHERE company_id={p} AND property_id={p} AND room_number={p} LIMIT 1",
                                       (cid, int(prop["id"]), str(row["room_number"]).strip()))
                        rrow = cursor.fetchone()
                        if not rrow:
                            raise ValueError("الغرفة المذكورة بالرقم غير موجودة في المنشأة.")
                        room_id = int(rrow["id"] if isinstance(rrow, dict) else rrow[0])
                    status_in = str(row.get("status") or "tentative").strip().lower()
                    if status_in not in ("tentative", "confirmed", "waitlist"):
                        raise ValueError("حالة الحجز المستورد غير صالحة (tentative/confirmed/waitlist).")
                    if status_in == "confirmed":
                        if room_id and overlaps(cursor, db_type, p, cid, ci, co, room_id=room_id):
                            raise ValueError("تعارض حجز: الغرفة محجوزة في الفترة المطلوبة.")
                        if not room_id and type_available(cursor, db_type, p, cid, int(rtype["id"]), ci, co) <= 0:
                            raise ValueError("لا توجد غرف متاحة من هذا النوع في الفترة المطلوبة.")
                    q = quote(cursor, db_type, p, cid, prop, rtype, plan, ci, co, adults)
                    res_number = _new_doc_number(cursor, db_type, p, cid, "hotel_reservations", "reservation_number", "RES-")
                    values = (res_number, int(prop["id"]), guest, row.get("guest_phone") or None,
                              row.get("guest_id_type") or None, row.get("guest_id_number") or None,
                              "company" if str(row.get("payer_type") or "").lower() == "company" else "individual",
                              int(row["customer_id"]) if row.get("customer_id") else None,
                              int(rtype["id"]), room_id, int(plan["id"]) if plan else None, "channel", source_name,
                              ci, co, len(q["nights"]), adults, children, float(q["nightly_first"]), float(q["vat_rate"]),
                              float(q["total_net"]), float(q["vat_amount"]), float(q["tourism_fee"]), 0.0, 0.0, 0.0,
                              float(row.get("commission_percent") or 0), status_in, row.get("notes") or None,
                              current_user.get("username"), cid, ext)
                    new_id = _insert_reservation(cursor, db_type, p, cid, values)
                    created.append({"id": new_id, "reservation_number": res_number, "external_ref": ext, "row": idx})
                except ValueError as e:
                    errors.append({"row": idx, "message": str(e)})
                except Exception as e:
                    errors.append({"row": idx, "message": m._safe_user_error(e)})
            if created:
                audit(cursor, db_type, current_user, "channel_import", "hotel_reservation", created[0]["id"],
                      {"source_name": source_name, "created": len(created), "skipped": len(skipped), "errors": len(errors)})
            conn.commit()
            return m.jsonify({"success": True, "created_count": len(created), "skipped_count": len(skipped),
                              "error_count": len(errors), "created": created,
                              "skipped_duplicates": skipped, "errors": errors})
        except Exception:
            conn.rollback(); raise
        finally:
            cursor.close()

    @app.route("/api/hotels/channel-import", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def channel_import(current_user):
        data = body()
        return _channel_import_rows(current_user, data.get("rows"),
                                    data.get("source_name") or data.get("channel"), data.get("property_id"))

    @app.route("/api/hotels/channel-import/file", methods=["POST"])
    @require_roles(*WRITE_ROLES)
    @route
    def channel_import_file(current_user):
        upload = m.request.files.get("file") if m.request.files else None
        if not upload or not (getattr(upload, "filename", "") or ""):
            raise ValueError("اختر ملف الاستيراد (CSV أو XLSX).")
        _cols, parsed = m._parse_tabular(upload)
        aliases = {"guest_name": "guest_name", "اسم النزيل": "guest_name", "النزيل": "guest_name",
                   "guest_phone": "guest_phone", "الجوال": "guest_phone", "الهاتف": "guest_phone",
                   "guest_id_type": "guest_id_type", "نوع الهوية": "guest_id_type",
                   "guest_id_number": "guest_id_number", "رقم الهوية": "guest_id_number",
                   "room_type_id": "room_type_id", "room_type_name": "room_type_name", "نوع الغرفة": "room_type_name",
                   "room_number": "room_number", "الغرفة": "room_number", "رقم الغرفة": "room_number",
                   "checkin_date": "checkin_date", "تاريخ الوصول": "checkin_date", "الوصول": "checkin_date",
                   "checkout_date": "checkout_date", "تاريخ المغادرة": "checkout_date", "المغادرة": "checkout_date",
                   "adults": "adults", "children": "children", "external_ref": "external_ref",
                   "المرجع الخارجي": "external_ref", "status": "status", "notes": "notes",
                   "commission_percent": "commission_percent", "customer_id": "customer_id", "property_id": "property_id"}
        rows = []
        for raw in (parsed or []):
            row = {}
            for k, v in (raw or {}).items():
                key = aliases.get(str(k).strip(), str(k).strip())
                if hasattr(v, "isoformat") and not isinstance(v, str):
                    v = v.isoformat()[:10]
                row[key] = v
            if any(str(v or "").strip() for v in row.values()):
                rows.append(row)
        return _channel_import_rows(current_user, rows,
                                    m.request.form.get("source_name") or "Channel Import",
                                    m.request.form.get("property_id"))

    return app
