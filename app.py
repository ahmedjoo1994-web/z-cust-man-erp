import sqlite3
import os
import time
import jwt
import datetime
import decimal
import uuid
import hashlib
import json
import io
import csv
import math
import re
import calendar
from functools import wraps
from flask import Flask, request, jsonify, g, send_from_directory, send_file
from flask_cors import CORS
from flask.json.provider import DefaultJSONProvider
from werkzeug.security import generate_password_hash, check_password_hash

# ============================================================
# CONFIGURATION
# ============================================================
app = Flask(__name__)
CORS(app, supports_credentials=True)

# PostgreSQL returns Decimal/datetime objects that Flask's default JSON
# encoder cannot serialize (this caused HTTP 500 on Render). Teach it how.
class AppJSONProvider(DefaultJSONProvider):
    def default(self, obj):
        if isinstance(obj, decimal.Decimal):
            return float(obj)
        if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
            return obj.isoformat()
        if isinstance(obj, uuid.UUID):
            return str(obj)
        return super().default(obj)

app.json = AppJSONProvider(app)


def _safe_user_error(exc, fallback='تعذر إتمام العملية. راجع البيانات وحاول مرة أخرى.'):
    """Return a useful user message without exposing database/internal details.

    Technical details are scrubbed and logged server-side; application validation
    messages (especially Arabic messages) are preserved.
    """
    raw = str(exc) or type(exc).__name__
    raw_lower = raw.lower()
    module = type(exc).__module__
    type_name = type(exc).__name__
    db_type = module.startswith(('sqlite3', 'psycopg2', 'psycopg', 'pg8000'))
    db_names = {
        'IntegrityError', 'UniqueViolation', 'ForeignKeyViolation', 'NotNullViolation',
        'CheckViolation', 'DataError', 'UndefinedColumn', 'UndefinedTable', 'DatabaseError',
        'OperationalError', 'ProgrammingError', 'InternalError', 'InFailedSqlTransaction',
    }
    scrubbed = re.sub(r'(?i)(password|api[_-]?key|token|secret)\s*[=:]\s*\S+', r'\1=***', raw)
    try:
        app.logger.error('Operation failed: %s', scrubbed[:1200])
    except Exception:
        pass

    if isinstance(exc, KeyError):
        field = str(exc.args[0]) if exc.args else ''
        labels = {
            'sku': 'رقم الصنف (SKU)', 'name_ar': 'الاسم', 'item_id': 'الصنف',
            'quantity': 'الكمية', 'quantity_purchase': 'الكمية', 'recipe_id': 'الوصفة',
            'cost_account_id': 'الحساب', 'amount': 'المبلغ', 'product_item_id': 'المنتج',
            'component_item_id': 'المكوّن', 'bom_id': 'قائمة الإنتاج',
        }
        label = labels.get(field, 'حقل مطلوب')
        return f'الحقل المطلوب مفقود: {label}.'

    duplicate = ('duplicate key value violates unique constraint' in raw_lower
                 or 'unique constraint failed' in raw_lower
                 or type_name == 'UniqueViolation')
    if duplicate:
        if 'sku' in raw_lower:
            return 'رقم الصنف (SKU) مستخدم بالفعل في هذه الشركة. اختر رقمًا آخر.'
        if 'recipes' in raw_lower and 'code' in raw_lower:
            return 'كود الوصفة مستخدم بالفعل. اختر كودًا آخر.'
        if 'name' in raw_lower:
            return 'هذا الاسم مستخدم بالفعل. اختر اسمًا آخر.'
        return 'هذا السجل موجود بالفعل. راجع البيانات واختر قيمة أخرى.'

    if ('violates foreign key constraint' in raw_lower or 'foreign key constraint failed' in raw_lower
            or type_name == 'ForeignKeyViolation'):
        return 'العملية مرتبطة بسجل غير موجود أو غير صحيح. تحقق من البيانات المختارة.'
    if ('null value in column' in raw_lower or 'not null constraint failed' in raw_lower
            or type_name == 'NotNullViolation'):
        return 'هناك حقل مطلوب ناقص. أكمل البيانات وحاول مرة أخرى.'
    if ('violates check constraint' in raw_lower or 'check constraint failed' in raw_lower
            or type_name == 'CheckViolation'):
        return 'بيانات غير مقبولة. تحقق من الكميات والقيم وحاول مرة أخرى.'
    if 'current transaction is aborted' in raw_lower or type_name == 'InFailedSqlTransaction':
        return fallback
    if 'value too long' in raw_lower or 'string data, right truncation' in raw_lower:
        return 'أحد الحقول أطول من المسموح. اختصر النص وحاول مرة أخرى.'

    if db_type or type_name in db_names or 'postgres' in raw_lower or 'sqlite' in raw_lower:
        return fallback
    if re.search(r'[\u0600-\u06FF]', raw):
        return raw[:500]
    if isinstance(exc, ValueError):
        return raw[:500] if raw.isascii() is False else fallback
    return raw[:500] if re.search(r'[\u0600-\u06FF]', raw) else fallback


def _finite_float(value, label):
    if value is None or value == '' or isinstance(value, bool):
        raise ValueError(f'{label} يجب أن يكون رقمًا صحيحًا.')
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'{label} يجب أن يكون رقمًا صحيحًا.') from None
    if not math.isfinite(result):
        raise ValueError(f'{label} يجب أن يكون رقمًا صحيحًا.')
    return result


def _positive_float(value, label):
    result = _finite_float(value, label)
    if result <= 0:
        raise ValueError(f'{label} يجب أن تكون أكبر من صفر.')
    return result


def _nonnegative_float(value, label):
    result = _finite_float(value, label)
    if result < 0:
        raise ValueError(f'{label} لا يمكن أن تكون سالبة.')
    return result


def _month_period_bounds(period):
    """Validate YYYY-MM and return inclusive first/last days."""
    value = (period or '').strip() if isinstance(period, str) else ''
    if not re.fullmatch(r'\d{4}-\d{2}', value):
        raise ValueError('فترة الضريبة غير صحيحة. استخدم صيغة YYYY-MM.')
    year, month = (int(part) for part in value.split('-'))
    if year < 1 or month < 1 or month > 12:
        raise ValueError('فترة الضريبة غير صحيحة. اختر شهرًا وسنة صحيحين.')
    try:
        datetime.date(year, month, 1)
    except ValueError:
        raise ValueError('فترة الضريبة غير صحيحة. اختر شهرًا وسنة صحيحين.') from None
    last_day = calendar.monthrange(year, month)[1]
    return f'{value}-01', f'{value}-{last_day:02d}'


def _required_iso_day(value, label):
    raw = str(value or '').strip()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw):
        raise ValueError(f'{label} غير صحيح. استخدم صيغة YYYY-MM-DD.')
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        raise ValueError(f'{label} غير صحيح. اختر تاريخًا حقيقيًا.') from None


@app.errorhandler(500)
def handle_500(error):
    import traceback
    traceback.print_exc()
    # Do not leak internal error details to unauthenticated callers
    if request.headers.get('Authorization'):
        return jsonify({'success': False, 'message': 'Internal server error',
                        'error': _safe_user_error(error, 'Internal server error')}), 500
    return jsonify({'success': False, 'message': 'Internal server error'}), 500


@app.errorhandler(400)
def handle_bad_request(error):
    return jsonify({'success': False, 'message': 'الطلب غير صحيح أو بيانات JSON غير صالحة.'}), 400


@app.errorhandler(415)
def handle_unsupported_media_type(error):
    return jsonify({'success': False, 'message': 'نوع الطلب غير صحيح. يلزم إرسال JSON صالح.'}), 400

@app.after_request
def set_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(), geolocation=(), payment=()'
    response.headers['X-Permitted-Cross-Domain-Policies'] = 'none'
    response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.tailwindcss.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
        "font-src 'self' data: https://fonts.gstatic.com https://cdnjs.cloudflare.com; "
        "img-src 'self' data: https:; "
        "connect-src 'self'; "
        "worker-src 'self' blob:; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    return response

app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'z-cust-man-secret-key-2026-ERP')
app.config['JWT_EXPIRATION_HOURS'] = 24

# Database configuration: PostgreSQL (via DATABASE_URL or PG_* vars) or SQLite fallback
DATABASE_URL = os.environ.get('DATABASE_URL', '').strip() or None
USE_POSTGRESQL = bool(DATABASE_URL) or os.environ.get('USE_POSTGRESQL', 'false').lower() == 'true'
PG_HOST = os.environ.get('PG_HOST', 'localhost')
PG_PORT = os.environ.get('PG_PORT', '5432')
PG_DB = os.environ.get('PG_DB', 'erp_taklif')
PG_USER = os.environ.get('PG_USER', 'postgres')
PG_PASSWORD = os.environ.get('PG_PASSWORD', 'postgres')

SQLITE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'erp_taklif.db')

# ============================================================
# DATABASE CONNECTION HELPERS
# ============================================================
def get_db():
    """Get database connection (PostgreSQL or SQLite)"""
    if 'db' not in g:
        if USE_POSTGRESQL:
            import psycopg2
            import psycopg2.extras
            if DATABASE_URL:
                # Supabase / external PostgreSQL: requires SSL
                try:
                    g.db = psycopg2.connect(DATABASE_URL, sslmode='require')
                except Exception:
                    g.db = psycopg2.connect(DATABASE_URL)
            else:
                g.db = psycopg2.connect(
                    host=PG_HOST,
                    port=PG_PORT,
                    dbname=PG_DB,
                    user=PG_USER,
                    password=PG_PASSWORD
                )
            g.db.cursor_factory = psycopg2.extras.RealDictCursor
            g.db_type = 'postgres'
        else:
            g.db = sqlite3.connect(SQLITE_PATH)
            g.db.row_factory = sqlite3.Row
            g.db_type = 'sqlite'
    return g.db

def get_db_type():
    if 'db_type' not in g:
        get_db()
    return g.db_type

@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()

def dict_fetchall(cursor, db_type):
    """Convert cursor results to list of dicts"""
    if db_type == 'postgres':
        return cursor.fetchall()  # RealDictCursor already returns dicts
    else:
        columns = [description[0] for description in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

def dict_fetchone(cursor, db_type):
    """Convert single cursor result to dict"""
    if db_type == 'postgres':
        return cursor.fetchone()
    else:
        row = cursor.fetchone()
        if row is None:
            return None
        columns = [description[0] for description in cursor.description]
        return dict(zip(columns, row))

def execute_query(query, params=None, fetch=False, fetchone=False, commit=False):
    """Execute a query and return results"""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    try:
        if params:
            cursor.execute(query, params)
        else:
            cursor.execute(query)
        
        if commit:
            conn.commit()
        
        if fetchone:
            result = dict_fetchone(cursor, db_type)
        elif fetch:
            result = dict_fetchall(cursor, db_type)
        else:
            result = None
        
        return result
    finally:
        cursor.close()

def get_last_insert_id(cursor, db_type):
    """Get last inserted ID"""
    if db_type == 'postgres':
        cursor.execute("SELECT lastval()")
        row = cursor.fetchone()
        return row['lastval'] if row else None
    else:
        return cursor.lastrowid

# ============================================================
# JWT AUTHENTICATION DECORATORS
# ============================================================
def _subscription_blocked_response(info):
    msgs = {
        'trial_expired': 'انتهت الفترة التجريبية (45 يوم) لحساب شركتك. تواصل مع إدارة نظام Z Cust Man ERP لتفعيل الاشتراك المدفوع.',
        'paid_expired': 'انتهى اشتراك شركتك المدفوع. تواصل مع إدارة النظام للتجديد.',
        'suspended': 'تم إيقاف حساب شركتك من إدارة النظام. تواصل مع الدعم.',
    }
    return jsonify({'success': False, 'code': info.get('effective'),
                    'message': msgs.get(info.get('effective'), 'اشتراك شركتك غير مفعّل حاليًا.')}), 403

def token_required(f):
    """Require a valid JWT + a currently active user + an accessible company.

    Authorization claims in the token are NOT trusted after issuance: role,
    company, active state, company suspension and subscription are re-read
    from the database for every request. Login-time checks alone would leave
    revoked/demoted users working with old tokens."""
    @wraps(f)
    def decorated(*args, **kwargs):
        token = None
        # Check Authorization header
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            try:
                token = auth_header.split(" ")[1]  # Bearer <token>
            except IndexError:
                return jsonify({'success': False, 'message': 'Invalid token format'}), 401
        
        if not token:
            return jsonify({'success': False, 'message': 'Token is missing'}), 401
        
        try:
            data = jwt.decode(token, app.config['SECRET_KEY'], algorithms=["HS256"])
            current_user = {
                'id': data['user_id'],
                'username': data['username'],
                'role': data['role'],
                'company_id': data.get('company_id', 1)
            }
        except jwt.ExpiredSignatureError:
            return jsonify({'success': False, 'message': 'Token has expired'}), 401
        except jwt.InvalidTokenError:
            return jsonify({'success': False, 'message': 'Invalid token'}), 401

        # Live database verification (not cached JWT claims). One JOIN query
        # instead of separate user + company round-trips on every request.
        try:
            conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
            cursor.execute(f"""SELECT u.id, u.username, u.role, u.company_id, u.is_active,
                c.id AS company_pk, c.plan, c.trial_ends_at, c.paid_until, c.suspended
                FROM users u LEFT JOIN companies c ON c.id = u.company_id
                WHERE u.id = {p} LIMIT 1""", (current_user['id'],))
            user_row = dict_fetchone(cursor, db_type)
            if not user_row or not bool(user_row.get('is_active')):
                cursor.close()
                return jsonify({'success': False, 'message': 'Invalid or inactive account'}), 401
            current_user['id'] = user_row['id']
            current_user['username'] = user_row.get('username') or current_user.get('username') or ''
            current_user['role'] = user_row.get('role') or 'user'
            current_user['company_id'] = user_row.get('company_id', current_user.get('company_id', 1))
            if user_row.get('company_pk') is not None:
                info = _subscription_info(user_row)
                if info['blocked']:
                    cursor.close()
                    return _subscription_blocked_response(info)
            cursor.close()
        except Exception:
            try: cursor.close()
            except Exception: pass
            return jsonify({'success': False, 'message': 'Database connection failed'}), 503
        
        return f(current_user, *args, **kwargs)
    return decorated

def admin_required(f):
    """Decorator to require admin role"""
    @wraps(f)
    def decorated(current_user, *args, **kwargs):
        if current_user.get('role') != 'admin':
            return jsonify({'success': False, 'message': 'Admin access required'}), 403
        return f(current_user, *args, **kwargs)
    return decorated

# ============================================================
# DATABASE INITIALIZATION
# ============================================================
def init_db():
    """Initialize database tables"""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        if db_type == 'postgres':
            # PostgreSQL schema
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS companies (
                    id SERIAL PRIMARY KEY,
                    name_ar VARCHAR(200) NOT NULL,
                    name_en VARCHAR(200),
                    code VARCHAR(50) UNIQUE,
                    currency VARCHAR(10) DEFAULT 'SAR',
                    plan VARCHAR(10) DEFAULT 'paid',
                    trial_ends_at VARCHAR(20),
                    paid_until VARCHAR(20),
                    suspended BOOLEAN DEFAULT FALSE,
                    last_reminder_sent VARCHAR(20),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    username VARCHAR(100) UNIQUE NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    full_name_ar VARCHAR(200),
                    full_name_en VARCHAR(200),
                    email VARCHAR(200) UNIQUE,
                    role VARCHAR(50) DEFAULT 'user',
                    company_id INTEGER REFERENCES companies(id),
                    is_active BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS items (
                    id SERIAL PRIMARY KEY,
                    sku VARCHAR(100) UNIQUE NOT NULL,
                    name_ar VARCHAR(200) NOT NULL,
                    name_en VARCHAR(200),
                    type VARCHAR(50) DEFAULT 'product',
                    uom VARCHAR(50) DEFAULT 'piece',
                    standard_cost DECIMAL(18,2) DEFAULT 0,
                    current_cost DECIMAL(18,6) DEFAULT 0,
                    current_stock DECIMAL(18,6) DEFAULT 0,
                    is_active BOOLEAN DEFAULT TRUE,
                    company_id INTEGER REFERENCES companies(id),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cost_accounts (
                    id SERIAL PRIMARY KEY,
                    code VARCHAR(50) UNIQUE NOT NULL,
                    name_ar VARCHAR(200) NOT NULL,
                    name_en VARCHAR(200),
                    account_type VARCHAR(50),
                    parent_id INTEGER REFERENCES cost_accounts(id),
                    is_active BOOLEAN DEFAULT TRUE,
                    company_id INTEGER REFERENCES companies(id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cost_entries (
                    id SERIAL PRIMARY KEY,
                    reference_id INTEGER,
                    reference_type VARCHAR(50),
                    cost_account_id INTEGER REFERENCES cost_accounts(id),
                    amount DECIMAL(18,2) NOT NULL,
                    description TEXT,
                    entry_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    company_id INTEGER REFERENCES companies(id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS inventory_movements (
                    id SERIAL PRIMARY KEY,
                    item_id INTEGER REFERENCES items(id),
                    movement_type VARCHAR(50) NOT NULL,
                    quantity DECIMAL(18,6) NOT NULL,
                    unit_cost DECIMAL(18,6),
                    total_cost DECIMAL(18,2),
                    reference_doc_id INTEGER,
                    reference_type VARCHAR(50),
                    notes TEXT,
                    movement_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    company_id INTEGER REFERENCES companies(id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS production_boms (
                    id SERIAL PRIMARY KEY,
                    code VARCHAR(100) UNIQUE NOT NULL,
                    name_ar VARCHAR(200) NOT NULL,
                    name_en VARCHAR(200),
                    product_item_id INTEGER REFERENCES items(id),
                    quantity_produced DECIMAL(18,6) NOT NULL,
                    total_cost DECIMAL(18,2) DEFAULT 0,
                    is_active BOOLEAN DEFAULT TRUE,
                    company_id INTEGER REFERENCES companies(id)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS production_bom_items (
                    id SERIAL PRIMARY KEY,
                    bom_id INTEGER REFERENCES production_boms(id),
                    component_item_id INTEGER REFERENCES items(id),
                    quantity_required DECIMAL(18,6) NOT NULL,
                    unit_cost DECIMAL(18,2)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS work_orders (
                    id SERIAL PRIMARY KEY,
                    wo_number VARCHAR(100) UNIQUE NOT NULL,
                    bom_id INTEGER REFERENCES production_boms(id),
                    status VARCHAR(50) DEFAULT 'planned',
                    planned_start DATE,
                    planned_end DATE,
                    actual_start DATE,
                    actual_end DATE,
                    quantity_planned DECIMAL(18,6) DEFAULT 1,
                    quantity_completed DECIMAL(18,6) DEFAULT 0,
                    total_cost DECIMAL(18,2) DEFAULT 0,
                    company_id INTEGER REFERENCES companies(id),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sales_orders (
                    id SERIAL PRIMARY KEY,
                    so_number VARCHAR(100) UNIQUE NOT NULL,
                    customer_id INTEGER,
                    status VARCHAR(50) DEFAULT 'pending',
                    total_amount DECIMAL(18,2) DEFAULT 0,
                    discount_percent DECIMAL(5,2) DEFAULT 0,
                    net_amount DECIMAL(18,2) DEFAULT 0,
                    expected_date DATE,
                    notes TEXT,
                    company_id INTEGER REFERENCES companies(id),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS price_lists (
                    id SERIAL PRIMARY KEY,
                    name_ar VARCHAR(200) NOT NULL,
                    name_en VARCHAR(200),
                    currency VARCHAR(10) DEFAULT 'SAR',
                    is_default BOOLEAN DEFAULT FALSE,
                    is_active BOOLEAN DEFAULT TRUE,
                    company_id INTEGER REFERENCES companies(id)
                )
            """)
        else:
            # SQLite schema
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS companies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name_ar TEXT NOT NULL,
                    name_en TEXT,
                    code TEXT UNIQUE,
                    currency TEXT DEFAULT 'SAR',
                    plan TEXT DEFAULT 'paid',
                    trial_ends_at TEXT,
                    paid_until TEXT,
                    suspended INTEGER DEFAULT 0,
                    last_reminder_sent TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    full_name_ar TEXT,
                    full_name_en TEXT,
                    email TEXT UNIQUE,
                    role TEXT DEFAULT 'user',
                    company_id INTEGER,
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sku TEXT UNIQUE NOT NULL,
                    name_ar TEXT NOT NULL,
                    name_en TEXT,
                    type TEXT DEFAULT 'product',
                    uom TEXT DEFAULT 'piece',
                    standard_cost DECIMAL(18,2) DEFAULT 0,
                    current_cost DECIMAL(18,6) DEFAULT 0,
                    current_stock DECIMAL(18,6) DEFAULT 0,
                    is_active BOOLEAN DEFAULT 1,
                    company_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cost_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT UNIQUE NOT NULL,
                    name_ar TEXT NOT NULL,
                    name_en TEXT,
                    account_type TEXT,
                    parent_id INTEGER,
                    is_active BOOLEAN DEFAULT 1,
                    company_id INTEGER
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cost_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference_id INTEGER,
                    reference_type TEXT,
                    cost_account_id INTEGER NOT NULL,
                    amount DECIMAL(18,2) NOT NULL,
                    description TEXT,
                    entry_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    company_id INTEGER
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS inventory_movements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id INTEGER,
                    movement_type TEXT NOT NULL,
                    quantity DECIMAL(18,6) NOT NULL,
                    unit_cost DECIMAL(18,6),
                    total_cost DECIMAL(18,2),
                    reference_doc_id INTEGER,
                    reference_type TEXT,
                    notes TEXT,
                    movement_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    company_id INTEGER
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS production_boms (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT UNIQUE NOT NULL,
                    name_ar TEXT NOT NULL,
                    name_en TEXT,
                    product_item_id INTEGER,
                    quantity_produced DECIMAL(18,6) NOT NULL,
                    total_cost DECIMAL(18,2) DEFAULT 0,
                    is_active BOOLEAN DEFAULT 1,
                    company_id INTEGER
                )
            """)
            # Migration: add total_cost column if missing (for existing SQLite databases)
            try:
                cursor.execute("ALTER TABLE production_boms ADD COLUMN total_cost DECIMAL(18,2) DEFAULT 0")
            except Exception:
                pass  # Column already exists
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS production_bom_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bom_id INTEGER,
                    component_item_id INTEGER,
                    quantity_required DECIMAL(18,6) NOT NULL,
                    unit_cost DECIMAL(18,2)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS work_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wo_number TEXT UNIQUE NOT NULL,
                    bom_id INTEGER,
                    status TEXT DEFAULT 'planned',
                    planned_start DATE,
                    planned_end DATE,
                    actual_start DATE,
                    actual_end DATE,
                    quantity_planned DECIMAL(18,6) DEFAULT 1,
                    quantity_completed DECIMAL(18,6) DEFAULT 0,
                    total_cost DECIMAL(18,2) DEFAULT 0,
                    company_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS sales_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    so_number TEXT UNIQUE NOT NULL,
                    customer_id INTEGER,
                    status TEXT DEFAULT 'pending',
                    total_amount DECIMAL(18,2) DEFAULT 0,
                    discount_percent DECIMAL(5,2) DEFAULT 0,
                    net_amount DECIMAL(18,2) DEFAULT 0,
                    expected_date DATE,
                    notes TEXT,
                    company_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS price_lists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name_ar TEXT NOT NULL,
                    name_en TEXT,
                    currency TEXT DEFAULT 'SAR',
                    is_default BOOLEAN DEFAULT 0,
                    is_active BOOLEAN DEFAULT 1,
                    company_id INTEGER
                )
            """)
        
        # Widen weighted-average cost precision on Postgres (2dp storage of the
        # average was a source of accumulated cent drift vs GL 1310). Widening
        # only; existing values are untouched.
        if db_type == 'postgres':
            for _tbl, _col in (('items', 'current_cost'), ('inventory_movements', 'unit_cost')):
                try:
                    cursor.execute("SAVEPOINT widen_cost_precision")
                    cursor.execute(f"ALTER TABLE {_tbl} ALTER COLUMN {_col} TYPE DECIMAL(18,6)")
                    cursor.execute("RELEASE SAVEPOINT widen_cost_precision")
                except Exception:
                    try:
                        cursor.execute("ROLLBACK TO SAVEPOINT widen_cost_precision")
                        cursor.execute("RELEASE SAVEPOINT widen_cost_precision")
                    except Exception:
                        pass
        conn.commit()

        # Insert default data
        insert_default_data(cursor, db_type, conn)
        init_tourism_db(cursor, db_type, conn)
        # Backfill any missing standard accounts for pre-existing companies
        # (idempotent; never alters existing accounts).
        _ensure_default_chart(cursor, db_type, conn)
        # Performance indexes on hot paths (idempotent both engines; after all tables exist).
        for _idx in (
            'idx_jl_journal ON journal_lines(journal_id)',
            'idx_je_company_date ON journal_entries(company_id, entry_date)',
            'idx_je_ref ON journal_entries(company_id, reference_type, reference_id)',
            'idx_im_company_item_date ON inventory_movements(company_id, item_id, movement_date)',
            'idx_pos_company_date ON pos_sales(company_id, sale_date)',
            'idx_psi_sale ON pos_sale_items(sale_id)',
            'idx_audit_company_created ON audit_log(company_id, created_at)',
            'idx_ce_company_date ON cost_entries(company_id, entry_date)',
            'idx_items_company ON items(company_id)',
            'idx_support_company_status ON support_requests(company_id, status)',
            'idx_payreq_company_status ON payment_requests(company_id, status)',
            'idx_ready_company_created ON readiness_snapshots(company_id, created_at)',
        ):
            try:
                cursor.execute("SAVEPOINT idx_step")
                cursor.execute(f"CREATE INDEX IF NOT EXISTS {_idx}")
                cursor.execute("RELEASE SAVEPOINT idx_step")
            except Exception:
                try:
                    cursor.execute("ROLLBACK TO SAVEPOINT idx_step")
                    cursor.execute("RELEASE SAVEPOINT idx_step")
                except Exception:
                    pass
        conn.commit()
        
    except Exception as e:
        conn.rollback()
        print(f"Database init error: {e}")
        raise
    finally:
        cursor.close()

def insert_default_data(cursor, db_type, conn):
    """Insert default company, admin user, cost accounts, and sample items"""
    # Check if company exists
    cursor.execute("SELECT id FROM companies WHERE code = 'AMMA' LIMIT 1")
    company = cursor.fetchone()
    
    if not company:
        if db_type == 'postgres':
            cursor.execute(
                "INSERT INTO companies (name_ar, name_en, code, currency) VALUES (%s, %s, %s, %s) RETURNING id",
                ('الشركة العامرة', 'Al Amma Company', 'AMMA', 'SAR')
            )
            company_id = cursor.fetchone()['id']
        else:
            cursor.execute(
                "INSERT INTO companies (name_ar, name_en, code, currency) VALUES (?, ?, ?, ?)",
                ('الشركة العامرة', 'Al Amma Company', 'AMMA', 'SAR')
            )
            company_id = cursor.lastrowid
        conn.commit()
    else:
        company_id = company['id'] if isinstance(company, dict) else company[0]
    
    # Check if admin user exists
    cursor.execute("SELECT id FROM users WHERE username = 'admin' LIMIT 1")
    admin = cursor.fetchone()
    
    if not admin:
        password_hash = generate_password_hash('admin123')
        if db_type == 'postgres':
            cursor.execute(
                "INSERT INTO users (username, password_hash, full_name_ar, full_name_en, email, role, company_id) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                ('admin', password_hash, 'المدير العام', 'Admin Manager', 'admin@amma.com', 'admin', company_id)
            )
        else:
            cursor.execute(
                "INSERT INTO users (username, password_hash, full_name_ar, full_name_en, email, role, company_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ('admin', password_hash, 'المدير العام', 'Admin Manager', 'admin@amma.com', 'admin', company_id)
            )
        conn.commit()
    
    # Insert default cost accounts
    cost_accounts = [
        ('1000', 'المواد المباشرة', 'Direct Materials', 'direct_material', None),
        ('2000', 'العمل المباشر', 'Direct Labor', 'direct_labor', None),
        ('3000', 'التكاليف الإضافية', 'Manufacturing Overhead', 'overhead', None),
        ('4000', 'تكلفة الشحن', 'Shipping Cost', 'overhead', None),
        ('5000', 'تكلفة التخزين', 'Storage Cost', 'overhead', None),
    ]
    
    for code, name_ar, name_en, acct_type, parent in cost_accounts:
        cursor.execute("SELECT id FROM cost_accounts WHERE code = %s LIMIT 1" if db_type == 'postgres' else "SELECT id FROM cost_accounts WHERE code = ? LIMIT 1", (code,))
        if not cursor.fetchone():
            if db_type == 'postgres':
                cursor.execute(
                    "INSERT INTO cost_accounts (code, name_ar, name_en, account_type, company_id) VALUES (%s, %s, %s, %s, %s)",
                    (code, name_ar, name_en, acct_type, company_id)
                )
            else:
                cursor.execute(
                    "INSERT INTO cost_accounts (code, name_ar, name_en, account_type, company_id) VALUES (?, ?, ?, ?, ?)",
                    (code, name_ar, name_en, acct_type, company_id)
                )
    conn.commit()
    
    # Insert sample items
    # Demo items start with ZERO stock: seeded stock without a movement/journal
    # permanently breaks the GL-vs-physical inventory reconciliation.
    sample_items = [
        ('ITEM001', 'منتج نهائي أ', 'Final Product A', 'product', 'piece', 100.00, 100.00, 0),
        ('MAT001', 'مادة أولية أ', 'Raw Material A', 'material', 'kg', 20.00, 20.00, 0),
        ('MAT002', 'مادة أولية ب', 'Raw Material B', 'material', 'kg', 15.00, 15.00, 0),
    ]
    
    for sku, name_ar, name_en, item_type, uom, std_cost, curr_cost, stock in sample_items:
        cursor.execute("SELECT id FROM items WHERE sku = %s LIMIT 1" if db_type == 'postgres' else "SELECT id FROM items WHERE sku = ? LIMIT 1", (sku,))
        if not cursor.fetchone():
            if db_type == 'postgres':
                cursor.execute(
                    "INSERT INTO items (sku, name_ar, name_en, type, uom, standard_cost, current_cost, current_stock, company_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (sku, name_ar, name_en, item_type, uom, std_cost, curr_cost, stock, company_id)
                )
            else:
                cursor.execute(
                    "INSERT INTO items (sku, name_ar, name_en, type, uom, standard_cost, current_cost, current_stock, company_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (sku, name_ar, name_en, item_type, uom, std_cost, curr_cost, stock, company_id)
                )
    conn.commit()
    
    # Insert default BOM (Bill of Materials)
    cursor.execute("SELECT id FROM production_boms WHERE code = 'BOM001' LIMIT 1" if db_type == 'postgres' else "SELECT id FROM production_boms WHERE code = 'BOM001' LIMIT 1")
    if not cursor.fetchone():
        # Get product item ID
        cursor.execute("SELECT id FROM items WHERE sku = 'ITEM001' LIMIT 1")
        product = cursor.fetchone()
        if product:
            product_id = product['id'] if isinstance(product, dict) else product[0]
            
            if db_type == 'postgres':
                cursor.execute(
                    "INSERT INTO production_boms (code, name_ar, name_en, product_item_id, quantity_produced, company_id) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                    ('BOM001', 'قائمة إنتاج منتج أ', 'Product A BOM', product_id, 1, company_id)
                )
                bom_id = cursor.fetchone()['id']
            else:
                cursor.execute(
                    "INSERT INTO production_boms (code, name_ar, name_en, product_item_id, quantity_produced, company_id) VALUES (?, ?, ?, ?, ?, ?)",
                    ('BOM001', 'قائمة إنتاج منتج أ', 'Product A BOM', product_id, 1, company_id)
                )
                bom_id = cursor.lastrowid
            
            # Add BOM components
            cursor.execute("SELECT id FROM items WHERE sku = 'MAT001' LIMIT 1")
            mat1 = cursor.fetchone()
            mat1_id = mat1['id'] if isinstance(mat1, dict) else (mat1[0] if mat1 else None)
            
            cursor.execute("SELECT id FROM items WHERE sku = 'MAT002' LIMIT 1")
            mat2 = cursor.fetchone()
            mat2_id = mat2['id'] if isinstance(mat2, dict) else (mat2[0] if mat2 else None)
            
            if mat1_id:
                if db_type == 'postgres':
                    cursor.execute(
                        "INSERT INTO production_bom_items (bom_id, component_item_id, quantity_required, unit_cost) VALUES (%s, %s, %s, %s)",
                        (bom_id, mat1_id, 2, 20.00)
                    )
                else:
                    cursor.execute(
                        "INSERT INTO production_bom_items (bom_id, component_item_id, quantity_required, unit_cost) VALUES (?, ?, ?, ?)",
                        (bom_id, mat1_id, 2, 20.00)
                    )
            if mat2_id:
                if db_type == 'postgres':
                    cursor.execute(
                        "INSERT INTO production_bom_items (bom_id, component_item_id, quantity_required, unit_cost) VALUES (%s, %s, %s, %s)",
                        (bom_id, mat2_id, 1, 15.00)
                    )
                else:
                    cursor.execute(
                        "INSERT INTO production_bom_items (bom_id, component_item_id, quantity_required, unit_cost) VALUES (?, ?, ?, ?)",
                        (bom_id, mat2_id, 1, 15.00)
                    )
    
    conn.commit()

# Initialize database on first request
@app.before_request
def ensure_db_init():
    if not hasattr(app, '_db_initialized'):
        try:
            init_db()
            app._db_initialized = True
            app.config['LAST_INIT_ERROR'] = None
        except Exception as e:
            import traceback
            traceback.print_exc()
            app.config['LAST_INIT_ERROR'] = str(e)
            print(f"DB Init warning: {e}")

# ============================================================
# TOURISM ERP EXTENSION (v3) - Cost/Profit Centers, F&B, Diving, Housing
# ============================================================
def get_account_id(cursor, db_type, code, company_id):
    p = _ph(db_type)
    cursor.execute(f"SELECT id FROM chart_of_accounts WHERE code = {p} AND company_id = {p} LIMIT 1", (code, company_id))
    row = cursor.fetchone()
    if not row:
        return None
    return row['id'] if isinstance(row, dict) else row[0]

def post_journal(cursor, db_type, company_id, created_by, entry_date, description, reference_type, reference_id, lines):
    """Post a balanced double-entry journal. lines: [{account_code|account_id, debit, credit, cost_center_id, description}]"""
    total_debit = round(sum(float(l.get('debit', 0) or 0) for l in lines), 2)
    total_credit = round(sum(float(l.get('credit', 0) or 0) for l in lines), 2)
    if total_debit <= 0 or abs(total_debit - total_credit) > 0.01:
        raise ValueError(f"Journal not balanced: debits {total_debit} != credits {total_credit}")
    p = _ph(db_type)
    entry_number = _unique_number('JE')
    if db_type == 'postgres':
        cursor.execute(f"INSERT INTO journal_entries (entry_number,entry_date,description,reference_type,reference_id,status,created_by,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                       (entry_number, entry_date, description, reference_type, reference_id, 'posted', created_by, company_id))
        journal_id = cursor.fetchone()['id']
    else:
        cursor.execute(f"INSERT INTO journal_entries (entry_number,entry_date,description,reference_type,reference_id,status,created_by,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
                       (entry_number, entry_date, description, reference_type, reference_id, 'posted', created_by, company_id))
        journal_id = cursor.lastrowid
    for line in lines:
        account_id = line.get('account_id')
        if not account_id and line.get('account_code'):
            account_id = get_account_id(cursor, db_type, line['account_code'], company_id)
        if not account_id:
            raise ValueError(f"Account not found: {line.get('account_code') or account_id}")
        cursor.execute(f"SELECT is_active FROM chart_of_accounts WHERE id = {p} LIMIT 1", (account_id,))
        _arow = cursor.fetchone()
        _aval = (_arow['is_active'] if isinstance(_arow, dict) else _arow[0]) if _arow else 1
        if _aval in (0, False, '0', 'false', 'FALSE'):
            raise ValueError(f"Account is inactive: {line.get('account_code') or account_id}")
        cursor.execute(f"INSERT INTO journal_lines (journal_id,account_id,debit,credit,cost_center_id,description) VALUES ({p},{p},{p},{p},{p},{p})",
                       (journal_id, account_id, float(line.get('debit', 0) or 0), float(line.get('credit', 0) or 0), line.get('cost_center_id'), line.get('description', '')))
    return journal_id

def safe_post_journal(cursor, db_type, company_id, created_by, entry_date, description, reference_type, reference_id, lines):
    """Auto-posting that never breaks the parent document: rolls back to a savepoint on failure.
    Idempotent per (company, reference_type, reference_id): a retry/backfill of the
    same document returns the already-posted journal instead of double-posting."""
    try:
        cursor.execute("SAVEPOINT auto_journal")
        if reference_id is not None:
            _p = _ph(db_type)
            cursor.execute(f"SELECT id FROM journal_entries WHERE company_id = {_p} AND reference_type = {_p} AND reference_id = {_p} ORDER BY id LIMIT 1",
                           (company_id, reference_type, reference_id))
            _existing = cursor.fetchone()
            if _existing:
                _eid = _existing['id'] if isinstance(_existing, dict) else _existing[0]
                cursor.execute("RELEASE SAVEPOINT auto_journal")
                return _eid
        jid = post_journal(cursor, db_type, company_id, created_by, entry_date, description, reference_type, reference_id, lines)
        cursor.execute("RELEASE SAVEPOINT auto_journal")
        return jid
    except Exception:
        try:
            cursor.execute("ROLLBACK TO SAVEPOINT auto_journal")
            cursor.execute("RELEASE SAVEPOINT auto_journal")
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return None

def _vat_treatment(data, line=None):
    # An explicit exempt marker on either level always wins
    for _src in (line, data):
        _v = (_src or {}).get('vat_treatment') if isinstance(_src, dict) else None
        if _v and str(_v).strip().lower() in ('exempt', 'معفى', 'معفي', 'zero', 'none'):
            return 'exempt'
    raw = None
    if line is not None and line.get('price_includes_vat') is not None:
        raw = line.get('price_includes_vat')
    elif data is not None and data.get('price_includes_vat') is not None:
        raw = data.get('price_includes_vat')
    elif line is not None and line.get('vat_treatment'):
        raw = line.get('vat_treatment')
    elif data is not None and data.get('vat_treatment'):
        raw = data.get('vat_treatment')
    if raw is True:
        return 'inclusive'
    t = '' if raw is None else str(raw).strip().lower()
    if t in ('exclusive', 'exclude', 'net', 'غير شامل', 'بدون ضريبة', 'false', '0', 'no'):
        return 'exclusive'
    if t in ('exempt', 'معفى', 'معفي', 'zero', 'none'):
        return 'exempt'
    return 'inclusive'

def _split_amount(amount, rate, treatment):
    """Return (net, vat, gross) for an entered amount under the given VAT treatment."""
    amt = float(amount or 0)
    rate = float(rate or 0)
    if treatment == 'exempt' or rate <= 0:
        return (amt, 0.0, amt)
    if treatment == 'exclusive':
        net = amt
        vat = net * rate / 100.0
        return (net, vat, net + vat)
    gross = amt
    net = gross / (1 + rate / 100.0)
    return (net, gross - net, gross)

def _pos_debit_account(method):
    m = str(method or 'cash').strip().lower()
    if m in ('bank', 'card'):
        return '1120'
    if m == 'room_charge':
        # Charged to the guest folio in the hotels unit (1150 guest AR), not a
        # standalone customer receivable — matches the method's name/behavior.
        return '1150'
    if m in ('room', 'credit', 'customer', 'receivable'):
        return '1210'
    return '1110'

def _money2(v):
    """One cent-rounding rule (HALF_UP on the rounded-to-6dp value) shared by
    inventory movement totals, POS line costs and COGS journals, so the stock
    card, the sale-lines list and the GL agree to the cent."""
    try:
        return float(decimal.Decimal(str(round(float(v or 0), 6))).quantize(
            decimal.Decimal('0.01'), rounding=decimal.ROUND_HALF_UP))
    except Exception:
        return round(float(v or 0), 2)

def _pos_line_cost_money(cursor, db_type, pl, _cache=None):
    """Authoritative line cost = sum of the (cent-rounded) inventory movement
    totals this line will record: item lines use gross_qty x current_cost;
    recipe lines sum each ingredient movement. Journals post this amount."""
    if pl.get('line_type') == 'recipe':
        if _cache is None:
            _cache = {}
        _tot = decimal.Decimal('0')
        for _iid, _gq in (pl.get('explosion') or {}).items():
            if _iid not in _cache:
                _cache[_iid] = get_item_cost_row(cursor, db_type, _iid) or {}
            _uc = float((_cache[_iid] or {}).get('current_cost') or 0)
            _tot += decimal.Decimal(str(_money2(float(_gq or 0) * float(pl.get('qty') or 0) * _uc)))
        return float(_tot)
    _item = pl.get('item') or get_item_cost_row(cursor, db_type, pl.get('item_id')) or {}
    return _money2(float(pl.get('gross_qty', pl.get('qty') or 0)) * float(_item.get('current_cost') or 0))

def _resolve_pos_folio(cursor, db_type, company_id, folio_id, room_ref):
    """Resolve the open guest folio for a room_charge sale: explicit folio_id
    wins; otherwise match the open folio by room number (payment_reference).
    Returns (folio_row_or_None, error_or_None)."""
    p = _ph(db_type)
    _sel = f"""SELECT f.id AS id, f.status AS status, f.folio_type AS folio_type,
        f.receivable_account_code AS receivable_account_code, rm.room_number AS room_number
        FROM hotel_folios f
        LEFT JOIN hotel_reservations r ON r.id = f.reservation_id
        LEFT JOIN hotel_stays st ON st.id = f.stay_id
        LEFT JOIN hotel_rooms rm ON rm.id = COALESCE(r.room_id, st.room_id)"""
    _fid = folio_id or None
    if _fid not in (None, ''):
        try:
            _fid = int(_fid)
        except (TypeError, ValueError):
            return None, 'الفوليو المختار غير صحيح.'
        cursor.execute(_sel + f" WHERE f.id = {p} AND f.company_id = {p} LIMIT 1", (_fid, company_id))
        row = dict_fetchone(cursor, db_type)
        if not row:
            return None, 'الفوليو المختار غير موجود.'
        if str(row.get('status') or '') != 'open':
            return None, 'الفوليو المختار مغلق — اختر فوليو نزيل مفتوحًا.'
        if str(row.get('receivable_account_code') or '1150') != '1150':
            return None, 'الفوليو المختار ليس فوليو نزيل (ذمة 1150) — بيع الغرفة يُرحّل على ذمة النزلاء.'
        return row, None
    _ref = str(room_ref or '').strip()
    if _ref:
        cursor.execute(_sel + f""" WHERE f.company_id = {p} AND f.status='open'
            AND f.receivable_account_code='1150' AND TRIM(CAST(rm.room_number AS VARCHAR)) = {p}
            ORDER BY f.id DESC LIMIT 1""", (company_id, _ref))
        return dict_fetchone(cursor, db_type), None
    return None, None

def _insert_pos_folio_item(cursor, db_type, company_id, folio, description, net, vat, vat_rate, journal_id, sign=1, item_type='pos_sale'):
    """Add the POS sale as a folio subledger line (no new journal — the sale
    journal already debits 1150). Balance of the folio then includes the sale
    exactly once. Savepoint-guarded so a missing folio table never breaks POS."""
    p = _ph(db_type)
    try:
        cursor.execute("SAVEPOINT pos_folio_link")
        cursor.execute(f"""INSERT INTO hotel_folio_items
            (folio_id,item_type,description,quantity,unit_price,amount,vat_rate,vat_amount,tourism_fee_amount,journal_id,company_id)
            VALUES ({p},{p},{p},1,{p},{p},{p},{p},0,{p},{p})""",
            (int(folio['id']), item_type, description, float(net) * sign, float(net) * sign,
             float(vat_rate or 0), float(vat or 0) * sign, journal_id, company_id))
        cursor.execute("RELEASE SAVEPOINT pos_folio_link")
        return True
    except Exception:
        try:
            cursor.execute("ROLLBACK TO SAVEPOINT pos_folio_link")
            cursor.execute("RELEASE SAVEPOINT pos_folio_link")
        except Exception:
            pass
        return False

def _folio_id_for_pos_sale(cursor, db_type, company_id, sale_id):
    p = _ph(db_type)
    try:
        cursor.execute(f"""SELECT fi.folio_id AS folio_id FROM hotel_folio_items fi
            JOIN journal_entries je ON je.id = fi.journal_id
            WHERE je.company_id = {p} AND je.reference_type='pos_sale' AND je.reference_id = {p}
            AND fi.item_type='pos_sale' ORDER BY fi.id LIMIT 1""", (company_id, sale_id))
        row = dict_fetchone(cursor, db_type)
        return (row or {}).get('folio_id')
    except Exception:
        return None

def _inventory_reconciliation(cursor, db_type, company_id, total_value):
    """Card value vs GL 1310 vs movement-ledger net — the supported tie-out:
    any residual is historical per-transaction cent rounding (avg cost was
    stored at 2dp on Postgres before v3.4.87 widened it to 6dp)."""
    p = _ph(db_type)
    _gl = _cash_account_balance(cursor, db_type, company_id, '1310')
    cursor.execute(f"""SELECT COALESCE(SUM(CASE WHEN movement_type='out' THEN -total_cost ELSE total_cost END),0) AS mv
        FROM inventory_movements WHERE company_id = {p}""", (company_id,))
    _mv = dict_fetchone(cursor, db_type) or {}
    _mv_val = _money2(float(_mv.get('mv') or 0))
    return {'gl_1310': _money2(_gl), 'movement_net_value': _mv_val,
            'inventory_gl_difference': _money2(float(total_value or 0) - _gl)}

def _customer_credit_check(cursor, db_type, company_id, customer_id, new_amount):
    """Return an error message if adding new_amount to the customer's open receivable
    would exceed their credit limit; None when allowed. Limit 0/empty means no limit."""
    p = _ph(db_type)
    cursor.execute(f"SELECT name_ar, credit_limit FROM customers WHERE id = {p} AND company_id = {p} LIMIT 1", (customer_id, company_id))
    row = cursor.fetchone()
    if not row:
        return None
    name = row['name_ar'] if isinstance(row, dict) else row[0]
    limit = float((row['credit_limit'] if isinstance(row, dict) else row[1]) or 0)
    if limit <= 0:
        return None
    cursor.execute(f"SELECT COALESCE(SUM(total_amount),0) FROM pos_sales WHERE company_id = {p} AND customer_id = {p} AND payment_method IN ('room_charge', 'credit')", (company_id, customer_id))
    r = cursor.fetchone()
    charged = float((r[0] if not isinstance(r, dict) else list(r.values())[0]) or 0)
    cursor.execute(f"SELECT COALESCE(SUM(amount),0) FROM customer_settlements WHERE company_id = {p} AND customer_id = {p}", (company_id, customer_id))
    r = cursor.fetchone()
    paid = float((r[0] if not isinstance(r, dict) else list(r.values())[0]) or 0)
    cursor.execute(f"SELECT COALESCE(SUM(total_amount),0) FROM sales_returns WHERE company_id = {p} AND customer_id = {p}", (company_id, customer_id))
    r = cursor.fetchone()
    returned = float((r[0] if not isinstance(r, dict) else list(r.values())[0]) or 0)
    outstanding = charged - paid - returned
    if outstanding + float(new_amount or 0) > limit + 0.005:
        return f"تجاوز حد الائتمان للعميل {name}: الحد {limit:.2f}، المستحق {outstanding:.2f}، البيع الجديد {float(new_amount or 0):.2f}"
    return None

_CASH_MANAGER_ROLES = ('admin', 'general_manager')

def _cash_account_balance(cursor, db_type, company_id, code):
    """Gl-debit-minus-credit balance of a cash/bank account (1110/1120)."""
    p = _ph(db_type)
    cursor.execute(f"""SELECT COALESCE(SUM(jl.debit),0) - COALESCE(SUM(jl.credit),0) AS bal
        FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
        JOIN chart_of_accounts a ON a.id = jl.account_id
        WHERE je.company_id = {p} AND a.company_id = {p} AND a.code = {p}""", (company_id, company_id, code))
    row = dict_fetchone(cursor, db_type) or {}
    return round(float(row.get('bal') or 0), 2)

def _cash_guard(cursor, db_type, company_id, cash_code, amount, data, user):
    """Prevent a disbursement from driving treasury/bank negative.

    Returns (allowed, override_used, error_payload). When the balance cannot
    cover the amount, the caller must reject with error_payload unless an
    admin/general_manager explicitly passes allow_cash_overdraft=true
    (override_used is then True so the caller can flag/audit it)."""
    amt = round(float(amount or 0), 2)
    if db_type == 'postgres':
        # Serialize concurrent cash-outs on the same account inside this txn.
        cursor.execute(f"SELECT pg_advisory_xact_lock(hashtext({ _ph(db_type) }))", (f"{company_id}:{cash_code}",))
    balance = _cash_account_balance(cursor, db_type, company_id, cash_code)
    shortfall = round(amt - balance, 2)
    if shortfall <= 0.005:
        return True, False, None
    is_manager = str((user or {}).get('role') or '') in _CASH_MANAGER_ROLES
    allow = bool((data or {}).get('allow_cash_overdraft'))
    label = 'البنك' if cash_code == '1120' else 'الخزينة'
    if allow and is_manager:
        return True, True, None
    message = (f"رصيد {label} ({cash_code}) الحالي {balance:.2f} لا يكفي لمبلغ الصرف {amt:.2f} "
               f"(العجز {shortfall:.2f}). لن يتم الحفظ حتى يتوفر الرصيد أو تُخفَّض الدفعة"
               + ("، أو يتجاوز مدير صراحةً (allow_cash_overdraft)." if is_manager
                  else "، والتجاوز يحتاج صلاحية مدير (admin/general_manager)."))
    payload = {'success': False, 'message': message, 'insufficient_cash': True,
               'cash_account': cash_code, 'cash_balance': balance, 'amount': amt,
               'shortfall': shortfall, 'cash_override_required': True,
               'manager_override_allowed': is_manager}
    return False, False, payload

def _spoilage_by_center(cursor, db_type, company_id, from_date=None, to_date=None):
    """Single source of truth for spoilage: GL debits on 5130 from spoilage journals and
    item-deletion write-offs (so deleted items are included). Returns {center_id_or_None: amount}."""
    p = _ph(db_type)
    # Sargable range on the raw column (no to_char/substr wrapper) so
    # idx_journals_company_date_ref can serve the date filter.
    q = f"""SELECT jl.cost_center_id, COALESCE(SUM(jl.debit - jl.credit),0) AS amt
        FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
        JOIN chart_of_accounts a ON a.id = jl.account_id
        WHERE je.company_id = {p} AND je.reference_type IN ('spoilage', 'item_writeoff') AND a.code = '5130'"""
    prm = [company_id]
    if from_date:
        q += f" AND je.entry_date >= {p}"; prm.append(str(from_date)[:10])
    if to_date:
        _to_d = _parse_iso_date(to_date)
        q += f" AND je.entry_date < {p}"; prm.append((_to_d + datetime.timedelta(days=1)).isoformat() if _to_d else str(to_date)[:10])
    q += " GROUP BY jl.cost_center_id"
    cursor.execute(q, tuple(prm))
    return {r['cost_center_id']: float(r['amt'] or 0) for r in dict_fetchall(cursor, db_type)}

def _sale_net_amount(s):
    try:
        n = float(s.get('net_amount') or 0)
        if n > 0:
            return n
    except Exception:
        pass
    return float(s.get('total_amount') or 0) - float(s.get('vat_amount') or 0)

def _ensure_per_company_uniques(cursor, db_type, conn):
    # Allow the same codes (SKUs, account codes, center codes...) in every company:
    # replace global UNIQUE(code) with composite UNIQUE(company_id, code).
    tables = [
        ('cost_centers', 'code'), ('stores', 'code'), ('chart_of_accounts', 'code'),
        ('items', 'sku'), ('cost_accounts', 'code'), ('recipes', 'code'),
        ('accommodation_units', 'code'), ('assets', 'asset_code'), ('production_boms', 'code'),
    ]
    if db_type == 'postgres':
        for table, col in tables:
            try:
                cursor.execute("SAVEPOINT cons_mig")
                cursor.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_{col}_key")
                cursor.execute(f"ALTER TABLE {table} ADD CONSTRAINT {table}_company_{col}_key UNIQUE (company_id, {col})")
                cursor.execute("RELEASE SAVEPOINT cons_mig")
            except Exception:
                try:
                    cursor.execute("ROLLBACK TO SAVEPOINT cons_mig")
                    cursor.execute("RELEASE SAVEPOINT cons_mig")
                except Exception:
                    pass
        conn.commit()
        return
    # SQLite: rebuild tables whose schema still has a global UNIQUE on the code column
    for table, col in tables:
        try:
            cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name = ?", (table,))
            row = cursor.fetchone()
            if not row:
                continue
            sql_str = row[0] if not isinstance(row, dict) else row.get('sql') or ''
            if not sql_str or 'UNIQUE' not in sql_str.upper():
                continue
            if f"UNIQUE(company_id,{col})" in sql_str.replace(' ', ''):
                continue
            cursor.execute(f"PRAGMA table_info({table})")
            cols = cursor.fetchall()
            col_names = [dict(c) if isinstance(c, dict) else {'name': c[1], 'type': c[2], 'notnull': c[3], 'dflt': c[4], 'pk': c[5]} for c in cols]
            names = [c['name'] for c in col_names]
            if 'company_id' not in names or col not in names:
                continue
            defs = []
            for cinfo in col_names:
                d = f"{cinfo['name']} {cinfo['type'] or 'TEXT'}"
                if cinfo.get('pk') and str(cinfo.get('type') or '').upper() == 'INTEGER':
                    d += " PRIMARY KEY AUTOINCREMENT"
                elif cinfo.get('notnull'):
                    d += " NOT NULL"
                if cinfo.get('dflt') is not None:
                    d += f" DEFAULT {cinfo['dflt']}"
                defs.append(d)
            tmp = f"_rebuild_{table}"
            collist = ", ".join(names)
            cursor.execute(f"CREATE TABLE {tmp} ({', '.join(defs)}, UNIQUE(company_id, {col}))")
            cursor.execute(f"INSERT INTO {tmp} ({collist}) SELECT {collist} FROM {table}")
            cursor.execute(f"DROP TABLE {table}")
            cursor.execute(f"ALTER TABLE {tmp} RENAME TO {table}")
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    conn.commit()

# Standard Saudi chart of accounts (SOCPA-aligned sections).
# Section by first digit: 1=Asset, 2=Liability, 3=Equity, 4=Income, 5=Expense.
# Existing codes are NEVER renumbered (posted journals reference them);
# this list only adds the missing standard accounts around them.
_DEFAULT_CHART_ACCOUNTS = [
    ('1110', 'النقدية بالخزينة', 'Cash on Hand', 'asset'),
    ('1120', 'البنك', 'Bank', 'asset'),
    ('1130', 'ضريبة قيمة مضافة مدخلات', 'Input VAT', 'asset'),
    ('1210', 'العملاء', 'Trade Receivables', 'asset'),
    ('1220', 'ذمم الموظفين وسلف', 'Employee Receivables & Advances', 'asset'),
    ('1230', 'دفعات مقدمة للموردين', 'Supplier Advances', 'asset'),
    ('1240', 'إيرادات مستحقة', 'Accrued Revenue', 'asset'),
    ('1150', 'ذمم النزلاء', 'Guest Receivables', 'asset'),
    ('1160', 'ذمم شركات ووكالات', 'Corporate & Agency Receivables', 'asset'),
    ('1290', 'مخصص الديون المشكوك فيها', 'Allowance for Doubtful Accounts', 'asset'),
    ('1310', 'المخزون', 'Inventory', 'asset'),
    ('1320', 'مصروفات مدفوعة مقدماً', 'Prepaid Expenses', 'asset'),
    ('1330', 'إنتاج تحت التنفيذ', 'Work in Progress', 'asset'),
    ('1410', 'الأصول الثابتة', 'Fixed Assets', 'asset'),
    ('1420', 'مجمع الإهلاك', 'Accumulated Depreciation', 'asset'),
    ('1430', 'أصول غير ملموسة', 'Intangible Assets', 'asset'),
    ('2110', 'الموردون', 'Trade Payables', 'liability'),
    ('2120', 'مصروفات مستحقة', 'Accrued Expenses', 'liability'),
    ('2130', 'ضريبة قيمة مضافة مخرجات', 'Output VAT', 'liability'),
    ('2140', 'إيرادات مؤجلة (عربون عملاء)', 'Deferred Revenue', 'liability'),
    ('2150', 'رواتب مستحقة', 'Accrued Salaries', 'liability'),
    ('2160', 'تأمينات اجتماعية مستحقة', 'GOSI Payable', 'liability'),
    ('2170', 'توزيعات أرباح مستحقة', 'Dividends Payable', 'liability'),
    ('2141', 'رسوم إشغال سياحي مستحقة', 'Tourism Fee Payable', 'liability'),
    ('2180', 'مخصص مكافأة نهاية الخدمة', 'End-of-Service Indemnity Provision', 'liability'),
    ('2210', 'قروض', 'Loans', 'liability'),
    ('2220', 'أقساط قروض مستحقة خلال عام', 'Current Portion of Loans', 'liability'),
    ('2230', 'مخصص زكاة وضريبة مستحقة', 'Zakat & Income Tax Payable', 'liability'),
    ('3110', 'رأس المال', 'Capital', 'equity'),
    ('3120', 'الأرباح المحتجزة', 'Retained Earnings', 'equity'),
    ('3130', 'احتياطي نظامي', 'Statutory Reserve', 'equity'),
    ('3140', 'مسحوبات المالك', 'Owner Withdrawals', 'equity'),
    ('4110', 'إيرادات المبيعات', 'Sales Revenue', 'income'),
    ('4120', 'إيرادات أخرى', 'Other Income', 'income'),
    ('4111', 'إيرادات الغرف', 'Room Revenue', 'income'),
    ('4112', 'إيرادات المطاعم والخدمات', 'Restaurant & Services Revenue', 'income'),
    ('4113', 'إيرادات أخرى فندقية', 'Other Hotel Revenue', 'income'),
    ('4130', 'إيرادات فوائد وعوائد', 'Interest Income', 'income'),
    ('5110', 'تكلفة البضاعة المباعة', 'Cost of Goods Sold', 'expense'),
    ('5120', 'مصروفات الإهلاك', 'Depreciation Expense', 'expense'),
    ('5130', 'مصروفات تشغيلية', 'Operating Expenses', 'expense'),
    ('5140', 'مصروف الإيجار', 'Rent Expense', 'expense'),
    ('5150', 'كهرباء ومياه واتصالات', 'Utilities & Communication', 'expense'),
    ('5160', 'صيانة وإصلاح', 'Maintenance & Repairs', 'expense'),
    ('5170', 'نقل وسفر وانتقالات', 'Transport & Travel', 'expense'),
    ('5210', 'رواتب وأجور', 'Salaries & Wages', 'expense'),
    ('5220', 'تأمينات اجتماعية (حصة الشركة)', 'GOSI Expense', 'expense'),
    ('5230', 'مكافأة نهاية الخدمة', 'End-of-Service Expense', 'expense'),
    ('5310', 'عمولات ومصروفات بيعية', 'Selling & Commissions', 'expense'),
    ('5315', 'عمولات قنوات البيع', 'Channel Commissions', 'expense'),
    ('5320', 'تسويق وإعلان', 'Marketing & Advertising', 'expense'),
    ('5330', 'رسوم بنكية', 'Bank Fees', 'expense'),
    ('5340', 'فوائد ومصروفات تمويل', 'Interest & Finance Costs', 'expense'),
    ('5350', 'ديون معدومة ومخصص ديون', 'Bad Debts & Allowance', 'expense'),
    ('5360', 'زكاة وضريبة دخل', 'Zakat & Income Tax', 'expense'),
]
_ACCOUNT_TYPE_BY_PREFIX = {'1': 'asset', '2': 'liability', '3': 'equity', '4': 'income', '5': 'expense'}


def _ensure_default_chart(cursor, db_type, conn):
    """Insert any missing standard accounts for every existing company.

    Idempotent and non-destructive: existing accounts (incl. renamed or
    custom ones) are never altered; only absent codes are added.
    """
    p = _ph(db_type)
    try:
        cursor.execute("SELECT id FROM companies")
        company_ids = [r['id'] if isinstance(r, dict) else r[0] for r in cursor.fetchall()]
    except Exception:
        return 0
    added = 0
    for company_id in company_ids:
        for code, ar, en, atype in _DEFAULT_CHART_ACCOUNTS:
            cursor.execute(f"SELECT id FROM chart_of_accounts WHERE code = {p} AND company_id = {p} LIMIT 1", (code, company_id))
            if not cursor.fetchone():
                cursor.execute(f"INSERT INTO chart_of_accounts (code,name_ar,name_en,account_type,company_id) VALUES ({p},{p},{p},{p},{p})",
                               (code, ar, en, atype, company_id))
                added += 1
    if added:
        conn.commit()
    return added


def _seed_company_defaults(cursor, db_type, conn, company_id):
    # Clean-slate structure for a brand-new company: centers, stores, chart, cost accounts.
    # Deliberately NO items, NO stock, NO balances - the owner adds their own numbers.
    p = _ph(db_type)
    centers = [
        ('DIVING', 'مركز الغوص', 'Diving Center', 'profit', 12),
        ('YACHTS', 'اليخوت واللنشات', 'Yachts & Boats', 'profit', 6),
        ('BAZAAR', 'بازار الغوص', 'Diving Bazaar', 'profit', 4),
        ('RESTAURANT', 'المطعم الرئيسي', 'Main Restaurant', 'profit', 18),
        ('CAFETERIA', 'الكافيتريا', 'Cafeteria', 'profit', 7),
        ('CHALETS', 'الشاليهات', 'Chalets', 'profit', 3),
        ('NANO', 'وحدات النانو', 'Nano Units', 'profit', 2),
        ('TENTS', 'الخيام', 'Tents', 'profit', 2),
        ('HUTS', 'الهتات', 'Huts', 'profit', 2),
        ('STORES_MAIN', 'المخازن الرئيسية', 'Main Stores', 'service', 5),
        ('MAINTENANCE', 'قسم الصيانة', 'Maintenance', 'service', 8),
        ('STAFF_HOUSING', 'سكن العاملين', 'Staff Housing', 'service', 0),
        ('ADMIN', 'الإدارة العامة', 'General Administration', 'service', 4),
    ]
    center_ids = {}
    for code, ar, en, ctype, hc in centers:
        cursor.execute(f"SELECT id FROM cost_centers WHERE code = {p} AND company_id = {p} LIMIT 1", (code, company_id))
        row = cursor.fetchone()
        if row:
            center_ids[code] = row['id'] if isinstance(row, dict) else row[0]
            continue
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO cost_centers (code, name_ar, name_en, center_type, headcount, allocation_basis, company_id) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (code, ar, en, ctype, hc, 'headcount', company_id))
            center_ids[code] = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO cost_centers (code, name_ar, name_en, center_type, headcount, allocation_basis, company_id) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                           (code, ar, en, ctype, hc, 'headcount', company_id))
            center_ids[code] = cursor.lastrowid
    stores = [
        ('DRY_FOOD', 'مخزن الأغذية الجافة', 'STORES_MAIN'),
        ('FREEZER', 'الثلاجات والمجمدات', 'STORES_MAIN'),
        ('BEVERAGES', 'مخزن المشروبات', 'STORES_MAIN'),
        ('CHEMICALS', 'مخزن الكيماويات والمنظفات', 'STORES_MAIN'),
        ('SPARE_PARTS', 'قطع الغيار والصيانة', 'MAINTENANCE'),
        ('DIVE_GEAR', 'معدات الغوص والبازار', 'BAZAAR'),
        ('MAIN_STORE', 'المخزن الرئيسي', 'STORES_MAIN'),
    ]
    for code, ar, center_code in stores:
        cursor.execute(f"SELECT id FROM stores WHERE code = {p} AND company_id = {p} LIMIT 1", (code, company_id))
        if not cursor.fetchone():
            cursor.execute(f"INSERT INTO stores (code, name_ar, cost_center_id, company_id) VALUES ({p},{p},{p},{p})",
                           (code, ar, center_ids.get(center_code), company_id))
    for code, ar, _en, atype in _DEFAULT_CHART_ACCOUNTS:
        cursor.execute(f"SELECT id FROM chart_of_accounts WHERE code = {p} AND company_id = {p} LIMIT 1", (code, company_id))
        if not cursor.fetchone():
            cursor.execute(f"INSERT INTO chart_of_accounts (code, name_ar, name_en, account_type, company_id) VALUES ({p},{p},{p},{p},{p})",
                           (code, ar, _en, atype, company_id))
    cost_accounts = [
        ('1000', 'المواد المباشرة', 'Direct Materials', 'direct_material'),
        ('2000', 'العمل المباشر', 'Direct Labor', 'direct_labor'),
        ('3000', 'التكاليف الإضافية', 'Manufacturing Overhead', 'overhead'),
        ('4000', 'تكلفة الشحن', 'Shipping Cost', 'overhead'),
        ('5000', 'تكلفة التخزين', 'Storage Cost', 'overhead'),
    ]
    for code, ar, en, atype in cost_accounts:
        cursor.execute(f"SELECT id FROM cost_accounts WHERE code = {p} AND company_id = {p} LIMIT 1", (code, company_id))
        if not cursor.fetchone():
            cursor.execute(f"INSERT INTO cost_accounts (code, name_ar, name_en, account_type, company_id) VALUES ({p},{p},{p},{p},{p})",
                           (code, ar, en, atype, company_id))
    return center_ids


def _unique_number(prefix):
    return f"{prefix}-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6].upper()}"

def _ph(db_type):
    return '%s' if db_type == 'postgres' else '?'

def require_roles(*roles):
    def decorator(f):
        @wraps(f)
        @token_required
        def wrapped(current_user, *args, **kwargs):
            if current_user.get('role') != 'admin' and current_user.get('role') not in roles:
                return jsonify({'success': False, 'message': 'Insufficient permissions for this role'}), 403
            return f(current_user, *args, **kwargs)
        return wrapped
    return decorator

def audit_insert(cursor, db_type, current_user, action, entity, entity_id, before=None, after=None):
    try:
        p = _ph(db_type)
        cursor.execute(
            f"INSERT INTO audit_log (user_id, username, action, entity, entity_id, before_json, after_json, company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
            ((current_user or {}).get('id'), (current_user or {}).get('username'), action, entity, entity_id,
             json.dumps(before, default=str) if before is not None else None,
             json.dumps(after, default=str) if after is not None else None,
             (current_user or {}).get('company_id', 1))
        )
    except Exception:
        try:
            cursor.execute("ROLLBACK")
        except Exception:
            pass

def is_period_closed(cursor, db_type, date_str, company_id=None):
    if not date_str:
        return False
    period = str(date_str)[:7]
    p = _ph(db_type)
    try:
        if company_id is None:
            cursor.execute(f"SELECT closed FROM accounting_periods WHERE period = {p} LIMIT 1", (period,))
        else:
            cursor.execute(f"SELECT closed FROM accounting_periods WHERE period = {p} AND company_id = {p} LIMIT 1", (period, company_id))
        row = cursor.fetchone()
        if not row:
            return False
        val = row['closed'] if isinstance(row, dict) else row[0]
        return bool(val)
    except Exception:
        return False

def period_closed_check(cursor, db_type, date_str, company_id=None):
    return is_period_closed(cursor, db_type, date_str, company_id)

def tourism_alert(cursor, db_type, company_id, alert_type, title, details, ref_type=None, ref_id=None):
    p = _ph(db_type)
    try:
        cursor.execute(
            f"INSERT INTO alerts_tbl (alert_type, title, details, reference_type, reference_id, company_id) VALUES ({p},{p},{p},{p},{p},{p})",
            (alert_type, title, details, ref_type, ref_id, company_id)
        )
    except Exception:
        pass

def get_item_cost_row(cursor, db_type, item_id):
    p = _ph(db_type)
    cursor.execute(f"SELECT * FROM items WHERE id = {p} LIMIT 1", (item_id,))
    row = cursor.fetchone()
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    cols = [d[0] for d in cursor.description]
    return dict(zip(cols, row))

def record_movement(cursor, db_type, company_id, item_id, movement_type, quantity, unit_cost=None,
                    store_id=None, cost_center_id=None, reference_type=None, reference_id=None,
                    notes=None, batch_no=None, expiry_date=None, update_avg=True, movement_date=None):
    """Insert an inventory movement and update global item stock.
    For 'in' movements the weighted-average cost is recomputed when update_avg."""
    p = _ph(db_type)
    if not item_id:
        raise ValueError('اختر الصنف أولًا — لم يتم تحديد صنف')
    item = get_item_cost_row(cursor, db_type, item_id)
    if not item:
        raise ValueError(f"الصنف {item_id} غير موجود")
    if item.get('company_id') is not None and str(item.get('company_id')) != str(company_id):
        raise ValueError("الصنف تابع لشركة أخرى")
    qty = float(quantity or 0)
    cur_stock = float(item.get('current_stock') or 0)
    cur_cost = float(item.get('current_cost') or 0)
    if unit_cost is None:
        unit_cost = cur_cost
    unit_cost = float(unit_cost or 0)
    _layer_in = 0.0
    _layer_consume = 0.0
    if movement_type == 'in':
        new_stock = cur_stock + qty
        if update_avg and new_stock > 0:
            new_cost = ((cur_stock * cur_cost) + (qty * unit_cost)) / new_stock
        else:
            new_cost = unit_cost if qty else cur_cost
        cursor.execute(f"UPDATE items SET current_stock = {p}, current_cost = {p} WHERE id = {p}",
                       (new_stock, new_cost, item_id))
        eff_cost = new_cost
        _layer_in = qty
    elif movement_type == 'out':
        new_stock = cur_stock - qty
        eff_cost = unit_cost
        cursor.execute(f"UPDATE items SET current_stock = {p} WHERE id = {p}", (new_stock, item_id))
        _layer_consume = qty
    else:  # adjustment: qty is a signed delta
        new_stock = cur_stock + qty
        eff_cost = unit_cost
        cursor.execute(f"UPDATE items SET current_stock = {p} WHERE id = {p}", (new_stock, item_id))
        if qty > 0:
            _layer_in = qty
        elif qty < 0:
            _layer_consume = -qty
    # FIFO/FEFO layer tracking (valuation stays weighted-average; layers drive alerts & FIFO reports)
    try:
        if _layer_in > 0:
            cursor.execute(f"INSERT INTO inventory_layers (item_id,store_id,qty_remaining,unit_cost,batch_no,expiry_date,reference_type,reference_id,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (item_id, store_id, _layer_in, unit_cost, batch_no, expiry_date, reference_type, reference_id, company_id))
        if _layer_consume > 0:
            _lq = f"SELECT * FROM inventory_layers WHERE item_id = {p} AND qty_remaining > 0"
            _lp = [item_id]
            if store_id is not None:
                _lq += f" AND (store_id = {p} OR store_id IS NULL)"
                _lp.append(store_id)
            _lq += " ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END, expiry_date ASC, id ASC"
            cursor.execute(_lq, tuple(_lp))
            _remaining = _layer_consume
            for _lrow in cursor.fetchall():
                if _remaining <= 0:
                    break
                _ld = dict(_lrow) if hasattr(_lrow, 'keys') else _lrow
                _avail = float(_ld.get('qty_remaining') or 0)
                _take = min(_avail, _remaining)
                if _take > 0:
                    cursor.execute(f"UPDATE inventory_layers SET qty_remaining = qty_remaining - {p} WHERE id = {p}", (_take, _ld['id']))
                    _remaining -= _take
    except Exception:
        pass
    total = _money2(qty * eff_cost)
    # Returns restock at the ORIGINAL issue cost: 'in' movements recompute the
    # weighted average, which would otherwise drift the stock-card value away
    # from the GL inventory balance by pennies (1.91 vs 2.00). Returning at the
    # original cost keeps stock value == GL after sale->receipt->return chains.
    if movement_type == 'in' and reference_type == 'sales_return' and unit_cost:
        total = _money2(qty * float(unit_cost))
    _movement_date = str(movement_date or _today_riyadh().isoformat())[:10]
    if db_type == 'postgres':
        cursor.execute("""
            INSERT INTO inventory_movements
            (item_id, movement_type, movement_date, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, store_id, cost_center_id, batch_no, expiry_date, company_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
        """, (item_id, movement_type, _movement_date, qty, eff_cost, total, reference_type, reference_id, notes, store_id, cost_center_id, batch_no, expiry_date, company_id))
        return cursor.fetchone()['id']
    cursor.execute("""
        INSERT INTO inventory_movements
        (item_id, movement_type, movement_date, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, store_id, cost_center_id, batch_no, expiry_date, company_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (item_id, movement_type, _movement_date, qty, eff_cost, total, reference_type, reference_id, notes, store_id, cost_center_id, batch_no, expiry_date, company_id))
    return cursor.lastrowid

def init_tourism_db(cursor, db_type, conn):
    """Tourism tables + column migrations + seed centers/stores/users."""
    # Multi-currency / country settings (created first so settings endpoints always work)
    if db_type == 'postgres':
        cursor.execute("CREATE TABLE IF NOT EXISTS company_settings (company_id INTEGER PRIMARY KEY REFERENCES companies(id), country_code VARCHAR(5) DEFAULT 'SA', country_name_ar VARCHAR(100) DEFAULT 'السعودية', base_currency VARCHAR(10) DEFAULT 'SAR', currency_name_ar VARCHAR(100) DEFAULT 'ريال سعودي', currency_symbol VARCHAR(10) DEFAULT 'ر.س', vat_rate DECIMAL(6,2) DEFAULT 15, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS chart_of_accounts (id SERIAL PRIMARY KEY, code VARCHAR(50) UNIQUE NOT NULL, name_ar VARCHAR(200) NOT NULL, name_en VARCHAR(200), parent_id INTEGER REFERENCES chart_of_accounts(id), account_type VARCHAR(20), is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id))")
        cursor.execute("CREATE TABLE IF NOT EXISTS journal_entries (id SERIAL PRIMARY KEY, entry_number VARCHAR(100) UNIQUE NOT NULL, entry_date DATE NOT NULL, description TEXT, reference_type VARCHAR(50), reference_id INTEGER, status VARCHAR(20) DEFAULT 'posted', created_by VARCHAR(100), company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS journal_lines (id SERIAL PRIMARY KEY, journal_id INTEGER REFERENCES journal_entries(id), account_id INTEGER REFERENCES chart_of_accounts(id), debit DECIMAL(18,2) DEFAULT 0, credit DECIMAL(18,2) DEFAULT 0, cost_center_id INTEGER, description TEXT)")
        cursor.execute("CREATE TABLE IF NOT EXISTS supplier_payments (id SERIAL PRIMARY KEY, supplier_name VARCHAR(300), grn_id INTEGER, amount DECIMAL(18,2) NOT NULL, payment_date DATE, payment_method VARCHAR(20) DEFAULT 'cash', notes TEXT, company_id INTEGER REFERENCES companies(id), created_by VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS customer_deposits (id SERIAL PRIMARY KEY, customer_name VARCHAR(300), amount DECIMAL(18,2) NOT NULL, recognized_amount DECIMAL(18,2) DEFAULT 0, cost_center_id INTEGER, deposit_date DATE, notes TEXT, company_id INTEGER REFERENCES companies(id), created_by VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS labor_timesheets (id SERIAL PRIMARY KEY, employee_name VARCHAR(200), cost_center_id INTEGER, work_date DATE, hours DECIMAL(10,2) NOT NULL, hour_rate DECIMAL(18,2) DEFAULT 0, total_cost DECIMAL(18,2) DEFAULT 0, activity_type VARCHAR(50) DEFAULT 'general', notes TEXT, company_id INTEGER REFERENCES companies(id), created_by VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS budgets (id SERIAL PRIMARY KEY, cost_center_id INTEGER NOT NULL, period VARCHAR(7) NOT NULL, budget_amount DECIMAL(18,2) NOT NULL, notes TEXT, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(cost_center_id, period, company_id))")
        cursor.execute("CREATE TABLE IF NOT EXISTS inventory_layers (id SERIAL PRIMARY KEY, item_id INTEGER NOT NULL, store_id INTEGER, qty_remaining DECIMAL(18,6) DEFAULT 0, unit_cost DECIMAL(18,2) DEFAULT 0, batch_no VARCHAR(100), expiry_date DATE, reference_type VARCHAR(50), reference_id INTEGER, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS password_resets (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, code_hash VARCHAR(255) NOT NULL, expires_at TIMESTAMP NOT NULL, used BOOLEAN DEFAULT FALSE, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS customers (id SERIAL PRIMARY KEY, code VARCHAR(50), name_ar VARCHAR(300) NOT NULL, name_en VARCHAR(300), email VARCHAR(200), phone VARCHAR(50), credit_limit DECIMAL(18,2) DEFAULT 0, is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS customer_settlements (id SERIAL PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), amount DECIMAL(18,2) NOT NULL, payment_date DATE, payment_method VARCHAR(20) DEFAULT 'cash', notes TEXT, company_id INTEGER REFERENCES companies(id), created_by VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    else:
        cursor.execute("CREATE TABLE IF NOT EXISTS company_settings (company_id INTEGER PRIMARY KEY, country_code TEXT DEFAULT 'SA', country_name_ar TEXT DEFAULT 'السعودية', base_currency TEXT DEFAULT 'SAR', currency_name_ar TEXT DEFAULT 'ريال سعودي', currency_symbol TEXT DEFAULT 'ر.س', vat_rate DECIMAL(6,2) DEFAULT 15, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS chart_of_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name_ar TEXT NOT NULL, name_en TEXT, parent_id INTEGER, account_type TEXT, is_active BOOLEAN DEFAULT 1, company_id INTEGER)")
        cursor.execute("CREATE TABLE IF NOT EXISTS journal_entries (id INTEGER PRIMARY KEY AUTOINCREMENT, entry_number TEXT UNIQUE NOT NULL, entry_date DATE NOT NULL, description TEXT, reference_type TEXT, reference_id INTEGER, status TEXT DEFAULT 'posted', created_by TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS journal_lines (id INTEGER PRIMARY KEY AUTOINCREMENT, journal_id INTEGER, account_id INTEGER, debit DECIMAL(18,2) DEFAULT 0, credit DECIMAL(18,2) DEFAULT 0, cost_center_id INTEGER, description TEXT)")
        cursor.execute("CREATE TABLE IF NOT EXISTS supplier_payments (id INTEGER PRIMARY KEY AUTOINCREMENT, supplier_name TEXT, grn_id INTEGER, amount DECIMAL(18,2) NOT NULL, payment_date DATE, payment_method TEXT DEFAULT 'cash', notes TEXT, company_id INTEGER, created_by TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS customer_deposits (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_name TEXT, amount DECIMAL(18,2) NOT NULL, recognized_amount DECIMAL(18,2) DEFAULT 0, cost_center_id INTEGER, deposit_date DATE, notes TEXT, company_id INTEGER, created_by TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS labor_timesheets (id INTEGER PRIMARY KEY AUTOINCREMENT, employee_name TEXT, cost_center_id INTEGER, work_date DATE, hours DECIMAL(10,2) NOT NULL, hour_rate DECIMAL(18,2) DEFAULT 0, total_cost DECIMAL(18,2) DEFAULT 0, activity_type TEXT DEFAULT 'general', notes TEXT, company_id INTEGER, created_by TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS budgets (id INTEGER PRIMARY KEY AUTOINCREMENT, cost_center_id INTEGER NOT NULL, period TEXT NOT NULL, budget_amount DECIMAL(18,2) NOT NULL, notes TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(cost_center_id, period, company_id))")
        cursor.execute("CREATE TABLE IF NOT EXISTS inventory_layers (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, store_id INTEGER, qty_remaining DECIMAL(18,6) DEFAULT 0, unit_cost DECIMAL(18,2) DEFAULT 0, batch_no TEXT, expiry_date DATE, reference_type TEXT, reference_id INTEGER, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS password_resets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, code_hash TEXT NOT NULL, expires_at TIMESTAMP NOT NULL, used BOOLEAN DEFAULT 0, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS customers (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT, name_ar TEXT NOT NULL, name_en TEXT, email TEXT, phone TEXT, credit_limit DECIMAL(18,2) DEFAULT 0, is_active BOOLEAN DEFAULT 1, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("CREATE TABLE IF NOT EXISTS customer_settlements (id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER, amount DECIMAL(18,2) NOT NULL, payment_date DATE, payment_method TEXT DEFAULT 'cash', notes TEXT, company_id INTEGER, created_by TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    conn.commit()
    if db_type == 'postgres':
        DDL = [
            "CREATE TABLE IF NOT EXISTS cost_centers (id SERIAL PRIMARY KEY, code VARCHAR(50) UNIQUE NOT NULL, name_ar VARCHAR(200) NOT NULL, name_en VARCHAR(200), center_type VARCHAR(20) DEFAULT 'profit', parent_id INTEGER REFERENCES cost_centers(id), headcount INTEGER DEFAULT 0, allocation_basis VARCHAR(100), is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS stores (id SERIAL PRIMARY KEY, code VARCHAR(50) UNIQUE NOT NULL, name_ar VARCHAR(200) NOT NULL, name_en VARCHAR(200), store_type VARCHAR(100), cost_center_id INTEGER REFERENCES cost_centers(id), is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id))",
            "CREATE TABLE IF NOT EXISTS assets (id SERIAL PRIMARY KEY, asset_code VARCHAR(100) UNIQUE NOT NULL, serial_no VARCHAR(100), name_ar VARCHAR(200) NOT NULL, category VARCHAR(100), purchase_date DATE, purchase_cost DECIMAL(18,2) DEFAULT 0, useful_life_months INTEGER DEFAULT 60, status VARCHAR(30) DEFAULT 'available', cost_center_id INTEGER REFERENCES cost_centers(id), next_service_date DATE, notes TEXT, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS maintenance_orders (id SERIAL PRIMARY KEY, wo_number VARCHAR(100) UNIQUE NOT NULL, asset_id INTEGER REFERENCES assets(id), cost_center_id INTEGER REFERENCES cost_centers(id), order_type VARCHAR(30) DEFAULT 'corrective', status VARCHAR(30) DEFAULT 'open', description TEXT, scheduled_date DATE, completed_date DATE, labor_cost DECIMAL(18,2) DEFAULT 0, parts_cost DECIMAL(18,2) DEFAULT 0, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS spoilage_log (id SERIAL PRIMARY KEY, item_id INTEGER REFERENCES items(id), quantity DECIMAL(18,6) NOT NULL, unit_cost DECIMAL(18,2) DEFAULT 0, reason TEXT, cost_center_id INTEGER REFERENCES cost_centers(id), status VARCHAR(30) DEFAULT 'pending', approved_by VARCHAR(100), company_id INTEGER REFERENCES companies(id), entry_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS staff_custody (id SERIAL PRIMARY KEY, employee_name VARCHAR(200) NOT NULL, item_description VARCHAR(300) NOT NULL, asset_id INTEGER REFERENCES assets(id), issued_date DATE, returned_date DATE, status VARCHAR(30) DEFAULT 'issued', notes TEXT, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS recipes (id SERIAL PRIMARY KEY, code VARCHAR(100) UNIQUE NOT NULL, name_ar VARCHAR(200) NOT NULL, name_en VARCHAR(200), recipe_type VARCHAR(30) DEFAULT 'food', cost_center_id INTEGER REFERENCES cost_centers(id), selling_price DECIMAL(18,2) DEFAULT 0, target_cost_pct DECIMAL(5,2) DEFAULT 30, is_sub_recipe BOOLEAN DEFAULT FALSE, is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS recipe_ingredients (id SERIAL PRIMARY KEY, recipe_id INTEGER REFERENCES recipes(id), component_type VARCHAR(20) DEFAULT 'item', item_id INTEGER REFERENCES items(id), sub_recipe_id INTEGER REFERENCES recipes(id), quantity DECIMAL(18,6) NOT NULL, notes TEXT)",
            "CREATE TABLE IF NOT EXISTS purchase_requisitions (id SERIAL PRIMARY KEY, pr_number VARCHAR(100) UNIQUE NOT NULL, beneficiary_center_id INTEGER REFERENCES cost_centers(id), requested_by VARCHAR(100), status VARCHAR(30) DEFAULT 'requested', notes TEXT, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS pr_items (id SERIAL PRIMARY KEY, pr_id INTEGER REFERENCES purchase_requisitions(id), item_id INTEGER REFERENCES items(id), item_name VARCHAR(300), uom VARCHAR(50), current_stock DECIMAL(18,6) DEFAULT 0, quantity DECIMAL(18,6) NOT NULL, estimated_price DECIMAL(18,2) DEFAULT 0, total_price DECIMAL(18,2) DEFAULT 0, execution_type VARCHAR(30) DEFAULT 'general')",
            "CREATE TABLE IF NOT EXISTS pr_approvals (id SERIAL PRIMARY KEY, pr_id INTEGER REFERENCES purchase_requisitions(id), step VARCHAR(100), action VARCHAR(30) NOT NULL, user_id INTEGER, username VARCHAR(100), role VARCHAR(50), note TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS goods_receipts (id SERIAL PRIMARY KEY, grn_number VARCHAR(100) UNIQUE NOT NULL, supplier_name VARCHAR(300), pr_id INTEGER REFERENCES purchase_requisitions(id), store_id INTEGER REFERENCES stores(id), currency VARCHAR(10) DEFAULT 'SAR', exchange_rate DECIMAL(18,6) DEFAULT 1, vat_rate DECIMAL(5,2) DEFAULT 0, status VARCHAR(30) DEFAULT 'received', notes TEXT, company_id INTEGER REFERENCES companies(id), receipt_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS grn_items (id SERIAL PRIMARY KEY, grn_id INTEGER REFERENCES goods_receipts(id), item_id INTEGER REFERENCES items(id), quantity_purchase DECIMAL(18,6) NOT NULL, unit_cost_purchase DECIMAL(18,2) NOT NULL, quantity_issue DECIMAL(18,6) NOT NULL, unit_cost_issue DECIMAL(18,2) NOT NULL, batch_no VARCHAR(100), expiry_date DATE)",
            "CREATE TABLE IF NOT EXISTS pos_sales (id SERIAL PRIMARY KEY, sale_number VARCHAR(100) UNIQUE NOT NULL, cost_center_id INTEGER REFERENCES cost_centers(id), sale_type VARCHAR(30) DEFAULT 'bazaar', sale_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP, total_amount DECIMAL(18,2) DEFAULT 0, vat_amount DECIMAL(18,2) DEFAULT 0, currency VARCHAR(10) DEFAULT 'SAR', exchange_rate DECIMAL(18,6) DEFAULT 1, notes TEXT, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS pos_sale_items (id SERIAL PRIMARY KEY, sale_id INTEGER REFERENCES pos_sales(id), line_type VARCHAR(20) DEFAULT 'item', item_id INTEGER REFERENCES items(id), recipe_id INTEGER REFERENCES recipes(id), quantity DECIMAL(18,6) NOT NULL, unit_price DECIMAL(18,2) DEFAULT 0, unit_cost DECIMAL(18,2) DEFAULT 0, total_price DECIMAL(18,2) DEFAULT 0, total_cost DECIMAL(18,2) DEFAULT 0)",
            "CREATE TABLE IF NOT EXISTS package_allocations (id SERIAL PRIMARY KEY, sale_id INTEGER REFERENCES pos_sales(id), cost_center_id INTEGER REFERENCES cost_centers(id), percent DECIMAL(6,2) NOT NULL)",
            "CREATE TABLE IF NOT EXISTS accommodation_units (id SERIAL PRIMARY KEY, code VARCHAR(100) UNIQUE NOT NULL, name_ar VARCHAR(200) NOT NULL, unit_type VARCHAR(50), cost_center_id INTEGER REFERENCES cost_centers(id), capacity INTEGER DEFAULT 2, is_active BOOLEAN DEFAULT TRUE, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS occupancy_records (id SERIAL PRIMARY KEY, unit_id INTEGER REFERENCES accommodation_units(id), record_date DATE NOT NULL, occupied_nights DECIMAL(18,2) DEFAULT 0, guests INTEGER DEFAULT 0, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS internal_transfers (id SERIAL PRIMARY KEY, transfer_number VARCHAR(100) UNIQUE NOT NULL, item_id INTEGER REFERENCES items(id), quantity DECIMAL(18,6) NOT NULL, from_store_id INTEGER REFERENCES stores(id), to_store_id INTEGER REFERENCES stores(id), from_center_id INTEGER REFERENCES cost_centers(id), to_center_id INTEGER REFERENCES cost_centers(id), notes TEXT, status VARCHAR(30) DEFAULT 'completed', company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS alerts_tbl (id SERIAL PRIMARY KEY, alert_type VARCHAR(50), title VARCHAR(300), details TEXT, reference_type VARCHAR(50), reference_id INTEGER, is_read BOOLEAN DEFAULT FALSE, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS audit_log (id SERIAL PRIMARY KEY, user_id INTEGER, username VARCHAR(100), action VARCHAR(100), entity VARCHAR(100), entity_id INTEGER, before_json TEXT, after_json TEXT, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS accounting_periods (id SERIAL PRIMARY KEY, period VARCHAR(7) UNIQUE NOT NULL, closed BOOLEAN DEFAULT FALSE, closed_by VARCHAR(100), company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            """CREATE TABLE IF NOT EXISTS document_reversals (
                id SERIAL PRIMARY KEY,
                company_id INTEGER NOT NULL,
                doc_type VARCHAR(50) NOT NULL,
                doc_id INTEGER NOT NULL,
                mode VARCHAR(20) NOT NULL DEFAULT 'reverse',
                reversal_journal_ids TEXT NOT NULL DEFAULT '[]',
                reversal_document_id INTEGER,
                reason TEXT NOT NULL,
                reversal_date DATE,
                created_by VARCHAR(100),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(company_id, doc_type, doc_id, mode)
            )""",
            """CREATE TABLE IF NOT EXISTS test_data_archive (
                id SERIAL PRIMARY KEY,
                source_table VARCHAR(100) NOT NULL,
                row_json TEXT NOT NULL,
                archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            "CREATE TABLE IF NOT EXISTS petty_cash_expenses (id SERIAL PRIMARY KEY, employee_name VARCHAR(200), description VARCHAR(300), amount DECIMAL(18,2) NOT NULL, currency VARCHAR(10) DEFAULT 'SAR', cost_center_id INTEGER REFERENCES cost_centers(id), expense_date DATE, company_id INTEGER REFERENCES companies(id), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
        ]
    else:
        DDL = [
            "CREATE TABLE IF NOT EXISTS cost_centers (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name_ar TEXT NOT NULL, name_en TEXT, center_type TEXT DEFAULT 'profit', parent_id INTEGER, headcount INTEGER DEFAULT 0, allocation_basis TEXT, is_active BOOLEAN DEFAULT 1, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS stores (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name_ar TEXT NOT NULL, name_en TEXT, store_type TEXT, cost_center_id INTEGER, is_active BOOLEAN DEFAULT 1, company_id INTEGER)",
            "CREATE TABLE IF NOT EXISTS assets (id INTEGER PRIMARY KEY AUTOINCREMENT, asset_code TEXT UNIQUE NOT NULL, serial_no TEXT, name_ar TEXT NOT NULL, category TEXT, purchase_date DATE, purchase_cost DECIMAL(18,2) DEFAULT 0, useful_life_months INTEGER DEFAULT 60, status TEXT DEFAULT 'available', cost_center_id INTEGER, next_service_date DATE, notes TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS maintenance_orders (id INTEGER PRIMARY KEY AUTOINCREMENT, wo_number TEXT UNIQUE NOT NULL, asset_id INTEGER, cost_center_id INTEGER, order_type TEXT DEFAULT 'corrective', status TEXT DEFAULT 'open', description TEXT, scheduled_date DATE, completed_date DATE, labor_cost DECIMAL(18,2) DEFAULT 0, parts_cost DECIMAL(18,2) DEFAULT 0, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS spoilage_log (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, quantity DECIMAL(18,6) NOT NULL, unit_cost DECIMAL(18,2) DEFAULT 0, reason TEXT, cost_center_id INTEGER, status TEXT DEFAULT 'pending', approved_by TEXT, company_id INTEGER, entry_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS staff_custody (id INTEGER PRIMARY KEY AUTOINCREMENT, employee_name TEXT NOT NULL, item_description TEXT NOT NULL, asset_id INTEGER, issued_date DATE, returned_date DATE, status TEXT DEFAULT 'issued', notes TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS recipes (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name_ar TEXT NOT NULL, name_en TEXT, recipe_type TEXT DEFAULT 'food', cost_center_id INTEGER, selling_price DECIMAL(18,2) DEFAULT 0, target_cost_pct DECIMAL(5,2) DEFAULT 30, is_sub_recipe BOOLEAN DEFAULT 0, is_active BOOLEAN DEFAULT 1, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS recipe_ingredients (id INTEGER PRIMARY KEY AUTOINCREMENT, recipe_id INTEGER, component_type TEXT DEFAULT 'item', item_id INTEGER, sub_recipe_id INTEGER, quantity DECIMAL(18,6) NOT NULL, notes TEXT)",
            "CREATE TABLE IF NOT EXISTS purchase_requisitions (id INTEGER PRIMARY KEY AUTOINCREMENT, pr_number TEXT UNIQUE NOT NULL, beneficiary_center_id INTEGER, requested_by TEXT, status TEXT DEFAULT 'requested', notes TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS pr_items (id INTEGER PRIMARY KEY AUTOINCREMENT, pr_id INTEGER, item_id INTEGER, item_name TEXT, uom TEXT, current_stock DECIMAL(18,6) DEFAULT 0, quantity DECIMAL(18,6) NOT NULL, estimated_price DECIMAL(18,2) DEFAULT 0, total_price DECIMAL(18,2) DEFAULT 0, execution_type TEXT DEFAULT 'general')",
            "CREATE TABLE IF NOT EXISTS pr_approvals (id INTEGER PRIMARY KEY AUTOINCREMENT, pr_id INTEGER, step TEXT, action TEXT NOT NULL, user_id INTEGER, username TEXT, role TEXT, note TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS goods_receipts (id INTEGER PRIMARY KEY AUTOINCREMENT, grn_number TEXT UNIQUE NOT NULL, supplier_name TEXT, pr_id INTEGER, store_id INTEGER, currency TEXT DEFAULT 'SAR', exchange_rate DECIMAL(18,6) DEFAULT 1, vat_rate DECIMAL(5,2) DEFAULT 0, status TEXT DEFAULT 'received', notes TEXT, company_id INTEGER, receipt_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS grn_items (id INTEGER PRIMARY KEY AUTOINCREMENT, grn_id INTEGER, item_id INTEGER, quantity_purchase DECIMAL(18,6) NOT NULL, unit_cost_purchase DECIMAL(18,2) NOT NULL, quantity_issue DECIMAL(18,6) NOT NULL, unit_cost_issue DECIMAL(18,2) NOT NULL, batch_no TEXT, expiry_date DATE)",
            "CREATE TABLE IF NOT EXISTS pos_sales (id INTEGER PRIMARY KEY AUTOINCREMENT, sale_number TEXT UNIQUE NOT NULL, cost_center_id INTEGER, sale_type TEXT DEFAULT 'bazaar', sale_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP, total_amount DECIMAL(18,2) DEFAULT 0, vat_amount DECIMAL(18,2) DEFAULT 0, currency TEXT DEFAULT 'SAR', exchange_rate DECIMAL(18,6) DEFAULT 1, notes TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS pos_sale_items (id INTEGER PRIMARY KEY AUTOINCREMENT, sale_id INTEGER, line_type TEXT DEFAULT 'item', item_id INTEGER, recipe_id INTEGER, quantity DECIMAL(18,6) NOT NULL, unit_price DECIMAL(18,2) DEFAULT 0, unit_cost DECIMAL(18,2) DEFAULT 0, total_price DECIMAL(18,2) DEFAULT 0, total_cost DECIMAL(18,2) DEFAULT 0)",
            "CREATE TABLE IF NOT EXISTS package_allocations (id INTEGER PRIMARY KEY AUTOINCREMENT, sale_id INTEGER, cost_center_id INTEGER, percent DECIMAL(6,2) NOT NULL)",
            "CREATE TABLE IF NOT EXISTS accommodation_units (id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, name_ar TEXT NOT NULL, unit_type TEXT, cost_center_id INTEGER, capacity INTEGER DEFAULT 2, is_active BOOLEAN DEFAULT 1, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS occupancy_records (id INTEGER PRIMARY KEY AUTOINCREMENT, unit_id INTEGER, record_date DATE NOT NULL, occupied_nights DECIMAL(18,2) DEFAULT 0, guests INTEGER DEFAULT 0, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS internal_transfers (id INTEGER PRIMARY KEY AUTOINCREMENT, transfer_number TEXT UNIQUE NOT NULL, item_id INTEGER, quantity DECIMAL(18,6) NOT NULL, from_store_id INTEGER, to_store_id INTEGER, from_center_id INTEGER, to_center_id INTEGER, notes TEXT, status TEXT DEFAULT 'completed', company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS alerts_tbl (id INTEGER PRIMARY KEY AUTOINCREMENT, alert_type TEXT, title TEXT, details TEXT, reference_type TEXT, reference_id INTEGER, is_read BOOLEAN DEFAULT 0, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, action TEXT, entity TEXT, entity_id INTEGER, before_json TEXT, after_json TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS accounting_periods (id INTEGER PRIMARY KEY AUTOINCREMENT, period TEXT UNIQUE NOT NULL, closed BOOLEAN DEFAULT 0, closed_by TEXT, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
            """CREATE TABLE IF NOT EXISTS document_reversals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_id INTEGER NOT NULL,
                doc_type VARCHAR(50) NOT NULL,
                doc_id INTEGER NOT NULL,
                mode VARCHAR(20) NOT NULL DEFAULT 'reverse',
                reversal_journal_ids TEXT NOT NULL DEFAULT '[]',
                reversal_document_id INTEGER,
                reason TEXT NOT NULL,
                reversal_date DATE,
                created_by VARCHAR(100),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(company_id, doc_type, doc_id, mode)
            )""",
            """CREATE TABLE IF NOT EXISTS test_data_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_table VARCHAR(100) NOT NULL,
                row_json TEXT NOT NULL,
                archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )""",
            "CREATE TABLE IF NOT EXISTS petty_cash_expenses (id INTEGER PRIMARY KEY AUTOINCREMENT, employee_name TEXT, description TEXT, amount DECIMAL(18,2) NOT NULL, currency TEXT DEFAULT 'SAR', cost_center_id INTEGER, expense_date DATE, company_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
        ]
    for stmt in DDL:
        cursor.execute(stmt)
    conn.commit()

    # --- Column migrations on pre-existing tables ---
    migrations = [
        ('items', 'category', 'VARCHAR(100)', 'TEXT'),
        ('items', 'purchase_uom', 'VARCHAR(50)', 'TEXT'),
        ('items', 'issue_uom', 'VARCHAR(50)', 'TEXT'),
        ('items', 'conversion_factor', 'DECIMAL(18,6) DEFAULT 1', 'DECIMAL(18,6) DEFAULT 1'),
        ('items', 'yield_percent', 'DECIMAL(6,2) DEFAULT 100', 'DECIMAL(6,2) DEFAULT 100'),
        ('items', 'execution_type', "VARCHAR(30) DEFAULT 'general'", "TEXT DEFAULT 'general'"),
        ('items', 'reorder_point', 'DECIMAL(18,6) DEFAULT 0', 'DECIMAL(18,6) DEFAULT 0'),
        ('items', 'max_stock', 'DECIMAL(18,6) DEFAULT 0', 'DECIMAL(18,6) DEFAULT 0'),
        ('items', 'last_purchase_price', 'DECIMAL(18,2) DEFAULT 0', 'DECIMAL(18,2) DEFAULT 0'),
        ('cost_entries', 'cost_center_id', 'INTEGER', 'INTEGER'),
        ('inventory_movements', 'store_id', 'INTEGER', 'INTEGER'),
        ('inventory_movements', 'cost_center_id', 'INTEGER', 'INTEGER'),
        ('inventory_movements', 'batch_no', 'VARCHAR(100)', 'TEXT'),
        ('inventory_movements', 'expiry_date', 'DATE', 'DATE'),
        ('pos_sales', 'vat_rate', 'DECIMAL(6,2) DEFAULT 0', 'DECIMAL(6,2) DEFAULT 0'),
        ('assets', 'depreciation_posted_amount', 'DECIMAL(18,2) DEFAULT 0', 'DECIMAL(18,2) DEFAULT 0'),
        ('assets', 'residual_value', 'DECIMAL(18,2) DEFAULT 0', 'DECIMAL(18,2) DEFAULT 0'),
        ('goods_receipts', 'vat_treatment', "TEXT DEFAULT 'inclusive'", "TEXT DEFAULT 'inclusive'"),
        ('pos_sales', 'vat_treatment', "TEXT DEFAULT 'inclusive'", "TEXT DEFAULT 'inclusive'"),
        ('pos_sales', 'net_amount', 'DECIMAL(18,2) DEFAULT 0', 'DECIMAL(18,2) DEFAULT 0'),
        ('pos_sales', 'payment_method', "TEXT DEFAULT 'cash'", "TEXT DEFAULT 'cash'"),
        ('pos_sale_items', 'net_amount', 'DECIMAL(18,2) DEFAULT 0', 'DECIMAL(18,2) DEFAULT 0'),
        ('pos_sale_items', 'vat_amount', 'DECIMAL(18,2) DEFAULT 0', 'DECIMAL(18,2) DEFAULT 0'),
        ('pos_sales', 'payment_reference', 'TEXT', 'TEXT'),
        ('pos_sales', 'customer_id', 'INTEGER', 'INTEGER'),
        ('company_settings', 'allow_registration', 'INTEGER DEFAULT 1', 'INTEGER DEFAULT 1'),
        ('company_settings', 'tax_number', 'VARCHAR(50)', 'TEXT'),
        ('company_settings', 'city', 'VARCHAR(100)', 'TEXT'),
        ('company_settings', 'postal_code', 'VARCHAR(20)', 'TEXT'),
        ('company_settings', 'address', 'TEXT', 'TEXT'),
        ('company_settings', 'commercial_register', 'VARCHAR(50)', 'TEXT'),
        ('company_settings', 'zatca_status', "VARCHAR(30) DEFAULT 'not_configured'", "TEXT DEFAULT 'not_configured'"),
        ('users', 'must_change_password', 'BOOLEAN DEFAULT FALSE', 'BOOLEAN DEFAULT 0'),
        ('companies', 'plan', "VARCHAR(10) DEFAULT 'paid'", "TEXT DEFAULT 'paid'"),
        ('companies', 'trial_ends_at', 'VARCHAR(20)', 'TEXT'),
        ('companies', 'paid_until', 'VARCHAR(20)', 'TEXT'),
        ('companies', 'suspended', 'BOOLEAN DEFAULT FALSE', 'INTEGER DEFAULT 0'),
        ('companies', 'last_reminder_sent', 'VARCHAR(20)', 'TEXT'),
        ('companies', 'plan_tier', "VARCHAR(20) DEFAULT 'trial'", "TEXT DEFAULT 'trial'"),
        ('companies', 'custom_user_limit', 'INTEGER DEFAULT 0', 'INTEGER DEFAULT 0'),
    ]
    for table, col, pg_type, lite_type in migrations:
        try:
            if db_type == 'postgres':
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {pg_type}")
            else:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {lite_type}")
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    conn.commit()

    # Sales returns / credit notes. Partial quantities are tracked per original
    # POS line; all inventory + journal effects are posted atomically.
    _pk = 'SERIAL PRIMARY KEY' if db_type == 'postgres' else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    cursor.execute(f"""CREATE TABLE IF NOT EXISTS support_requests (
        id {_pk},
        company_id INTEGER REFERENCES companies(id),
        user_id INTEGER,
        username VARCHAR(100),
        subject VARCHAR(200) NOT NULL,
        category VARCHAR(50) DEFAULT 'عام',
        message TEXT NOT NULL,
        status VARCHAR(20) DEFAULT 'open',
        admin_reply TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute(f"""CREATE TABLE IF NOT EXISTS payment_requests (
        id {_pk},
        company_id INTEGER REFERENCES companies(id),
        customer_id INTEGER,
        folio_id INTEGER,
        amount DECIMAL(18,2) NOT NULL DEFAULT 0,
        reference VARCHAR(60),
        description TEXT,
        due_date DATE,
        status VARCHAR(20) DEFAULT 'pending',
        pay_method VARCHAR(20),
        journal_id INTEGER,
        paid_at TIMESTAMP,
        created_by VARCHAR(100),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute(f"""CREATE TABLE IF NOT EXISTS readiness_snapshots (
        id {_pk},
        company_id INTEGER REFERENCES companies(id),
        user_id INTEGER,
        username VARCHAR(100),
        summary_json TEXT,
        checks_json TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    for _idx in ('idx_support_company_status ON support_requests(company_id, status)',
                 'idx_payreq_company_status ON payment_requests(company_id, status)',
                 'idx_ready_company_created ON readiness_snapshots(company_id, created_at)'):
        try:
            cursor.execute(f"CREATE INDEX IF NOT EXISTS {_idx}")
        except Exception:
            pass
    cursor.execute(f"""CREATE TABLE IF NOT EXISTS sales_returns (
        id {_pk},
        return_number VARCHAR(100) UNIQUE NOT NULL,
        sale_id INTEGER NOT NULL REFERENCES pos_sales(id),
        customer_id INTEGER,
        cost_center_id INTEGER,
        return_date TIMESTAMP NOT NULL,
        reason TEXT,
        total_amount DECIMAL(18,2) DEFAULT 0,
        net_amount DECIMAL(18,2) DEFAULT 0,
        vat_amount DECIMAL(18,2) DEFAULT 0,
        total_cost DECIMAL(18,2) DEFAULT 0,
        payment_method VARCHAR(30) DEFAULT 'cash',
        status VARCHAR(30) DEFAULT 'posted',
        created_by VARCHAR(100),
        company_id INTEGER REFERENCES companies(id),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )""")
    cursor.execute(f"""CREATE TABLE IF NOT EXISTS sales_return_items (
        id {_pk},
        return_id INTEGER NOT NULL REFERENCES sales_returns(id),
        sale_item_id INTEGER NOT NULL REFERENCES pos_sale_items(id),
        line_type VARCHAR(20),
        item_id INTEGER REFERENCES items(id),
        recipe_id INTEGER REFERENCES recipes(id),
        quantity DECIMAL(18,6) NOT NULL,
        unit_price DECIMAL(18,2) DEFAULT 0,
        unit_cost DECIMAL(18,2) DEFAULT 0,
        total_price DECIMAL(18,2) DEFAULT 0,
        total_cost DECIMAL(18,2) DEFAULT 0,
        net_amount DECIMAL(18,2) DEFAULT 0,
        vat_amount DECIMAL(18,2) DEFAULT 0
    )""")
    conn.commit()

    # v3.4.8: platform-owner company (the first company) is exempt from trial/subscription gates
    try:
        cursor.execute("SELECT MIN(id) AS mid FROM companies")
        _mr = dict_fetchone(cursor, db_type)
        if _mr and _mr.get('mid'):
            cursor.execute(f"UPDATE companies SET plan = 'owner' WHERE id = {_ph(db_type)}", (_mr['mid'],))
            conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # v3.4.8: owner notifications (new registrations, subscription changes)
    try:
        if db_type == 'postgres':
            cursor.execute("CREATE TABLE IF NOT EXISTS platform_notifications (id SERIAL PRIMARY KEY, type VARCHAR(50), title VARCHAR(300), body TEXT, ref_company_id INTEGER, is_read BOOLEAN DEFAULT FALSE, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        else:
            cursor.execute("CREATE TABLE IF NOT EXISTS platform_notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, title TEXT, body TEXT, ref_company_id INTEGER, is_read INTEGER DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # v3.4.22: platform-owner welcome message log (manual sends to new users)
    try:
        if db_type == 'postgres':
            cursor.execute("CREATE TABLE IF NOT EXISTS welcome_messages (id SERIAL PRIMARY KEY, user_id INTEGER REFERENCES users(id), company_id INTEGER REFERENCES companies(id), recipient_email VARCHAR(255) NOT NULL, recipient_name VARCHAR(255), username VARCHAR(255), company_name VARCHAR(255), subject VARCHAR(300) NOT NULL, body TEXT NOT NULL, status VARCHAR(20) NOT NULL, error TEXT, sent_by VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        else:
            cursor.execute("CREATE TABLE IF NOT EXISTS welcome_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, company_id INTEGER, recipient_email TEXT NOT NULL, recipient_name TEXT, username TEXT, company_name TEXT, subject TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, error TEXT, sent_by TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # v3.4.24: saved platform welcome template (one singleton row, id=1)
    try:
        if db_type == 'postgres':
            cursor.execute("CREATE TABLE IF NOT EXISTS welcome_template_settings (id INTEGER PRIMARY KEY, subject VARCHAR(300) NOT NULL, body TEXT NOT NULL, updated_by VARCHAR(100), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        else:
            cursor.execute("CREATE TABLE IF NOT EXISTS welcome_template_settings (id INTEGER PRIMARY KEY, subject TEXT NOT NULL, body TEXT NOT NULL, updated_by TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # v3.4.21: POS sale idempotency keys (double-click / retry protection)
    try:
        if db_type == 'postgres':
            cursor.execute("CREATE TABLE IF NOT EXISTS idempotency_keys (id SERIAL PRIMARY KEY, company_id INTEGER NOT NULL, idem_key VARCHAR(100) NOT NULL, entity_type VARCHAR(50) NOT NULL, entity_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(company_id, idem_key))")
        else:
            cursor.execute("CREATE TABLE IF NOT EXISTS idempotency_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, company_id INTEGER NOT NULL, idem_key TEXT NOT NULL, entity_type TEXT NOT NULL, entity_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, UNIQUE(company_id, idem_key))")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # v3.4.23: short-window POS payload fingerprints (same cashier re-clicking
    # an identical sale a few seconds apart = one sale, even with a fresh key)
    try:
        if db_type == 'postgres':
            cursor.execute("CREATE TABLE IF NOT EXISTS pos_sale_fingerprints (id SERIAL PRIMARY KEY, company_id INTEGER NOT NULL, user_id INTEGER, fingerprint VARCHAR(64) NOT NULL, sale_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        else:
            cursor.execute("CREATE TABLE IF NOT EXISTS pos_sale_fingerprints (id INTEGER PRIMARY KEY AUTOINCREMENT, company_id INTEGER NOT NULL, user_id INTEGER, fingerprint TEXT NOT NULL, sale_id INTEGER, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    # v3.4.21: hot-path indexes (additive, IF NOT EXISTS both dialects)
    for _idx_sql in [
        "CREATE INDEX IF NOT EXISTS idx_pos_sales_company_date ON pos_sales(company_id, sale_date)",
        "CREATE INDEX IF NOT EXISTS idx_pos_items_sale ON pos_sale_items(sale_id)",
        "CREATE INDEX IF NOT EXISTS idx_movements_company_item ON inventory_movements(company_id, item_id)",
        "CREATE INDEX IF NOT EXISTS idx_movements_company_date ON inventory_movements(company_id, movement_date)",
        "CREATE INDEX IF NOT EXISTS idx_journal_lines_journal ON journal_lines(journal_id)",
        "CREATE INDEX IF NOT EXISTS idx_journals_company_ref ON journal_entries(company_id, reference_type, reference_id)",
        "CREATE INDEX IF NOT EXISTS idx_cost_entries_company ON cost_entries(company_id)",
        "CREATE INDEX IF NOT EXISTS idx_items_company_active ON items(company_id, is_active)",
        "CREATE INDEX IF NOT EXISTS idx_grn_items_grn ON grn_items(grn_id)",
        "CREATE INDEX IF NOT EXISTS idx_spoilage_company_date ON spoilage_log(company_id, entry_date)",
        "CREATE INDEX IF NOT EXISTS idx_customers_company ON customers(company_id)",
        "CREATE INDEX IF NOT EXISTS idx_idem_company_key ON idempotency_keys(company_id, idem_key)",
        "CREATE INDEX IF NOT EXISTS idx_welcome_created ON welcome_messages(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_welcome_user_status ON welcome_messages(user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_cost_entries_company_date_center ON cost_entries(company_id, entry_date, cost_center_id)",
        "CREATE INDEX IF NOT EXISTS idx_cost_entries_company_account ON cost_entries(company_id, cost_account_id)",
        "CREATE INDEX IF NOT EXISTS idx_journals_company_date_ref ON journal_entries(company_id, entry_date, reference_type)",
        "CREATE INDEX IF NOT EXISTS idx_journal_lines_account ON journal_lines(account_id, journal_id)",
        "CREATE INDEX IF NOT EXISTS idx_centers_company ON cost_centers(company_id)",
        "CREATE INDEX IF NOT EXISTS idx_movements_company_type_date_center ON inventory_movements(company_id, movement_type, movement_date, cost_center_id)",
        "CREATE INDEX IF NOT EXISTS idx_occupancy_company_date ON occupancy_records(company_id, record_date)",
        "CREATE INDEX IF NOT EXISTS idx_units_company_center ON accommodation_units(company_id, cost_center_id)",
        "CREATE INDEX IF NOT EXISTS idx_pos_fp_lookup ON pos_sale_fingerprints(company_id, user_id, fingerprint, created_at)",
    ]:
        try:
            cursor.execute(_idx_sql)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
    conn.commit()

    # Tour 18/23: occupancy rows saved without a unit are invalid data — back
    # them up first (recoverable), log the count, and only then purge them.
    try:
        cursor.execute("CREATE TABLE IF NOT EXISTS occupancy_records_backup (id INTEGER, unit_id INTEGER, record_date DATE, occupied_nights DECIMAL(18,2), guests INTEGER, company_id INTEGER, created_at TIMESTAMP, deleted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        cursor.execute("INSERT INTO occupancy_records_backup (id, unit_id, record_date, occupied_nights, guests, company_id, created_at) SELECT id, unit_id, record_date, occupied_nights, guests, company_id, created_at FROM occupancy_records WHERE unit_id IS NULL")
        cursor.execute("DELETE FROM occupancy_records WHERE unit_id IS NULL")
        if cursor.rowcount:
            print(f"Occupancy cleanup: backed up and removed {cursor.rowcount} unit-less row(s) at startup")
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass

    _ensure_per_company_uniques(cursor, db_type, conn)

    # --- Seed cost centers, stores, role users, sample accommodation ---
    p = _ph(db_type)
    cursor.execute(f"SELECT id FROM companies WHERE code = 'AMMA' LIMIT 1")
    comp = cursor.fetchone()
    company_id = (comp['id'] if isinstance(comp, dict) else comp[0]) if comp else 1

    centers = [
        ('DIVING', 'مركز الغوص', 'Diving Center', 'profit', 12),
        ('YACHTS', 'اليخوت واللنشات', 'Yachts & Boats', 'profit', 6),
        ('BAZAAR', 'بازار الغوص', 'Diving Bazaar', 'profit', 4),
        ('RESTAURANT', 'المطعم الرئيسي', 'Main Restaurant', 'profit', 18),
        ('CAFETERIA', 'الكافيتريا', 'Cafeteria', 'profit', 7),
        ('CHALETS', 'الشاليهات', 'Chalets', 'profit', 3),
        ('NANO', 'وحدات النانو', 'Nano Units', 'profit', 2),
        ('TENTS', 'الخيام', 'Tents', 'profit', 2),
        ('HUTS', 'الهتات', 'Huts', 'profit', 2),
        ('STORES_MAIN', 'المخازن الرئيسية', 'Main Stores', 'service', 5),
        ('MAINTENANCE', 'قسم الصيانة', 'Maintenance', 'service', 8),
        ('STAFF_HOUSING', 'سكن العاملين', 'Staff Housing', 'service', 0),
        ('ADMIN', 'الإدارة العامة', 'General Administration', 'service', 4),
    ]
    center_ids = {}
    for code, ar, en, ctype, hc in centers:
        cursor.execute(f"SELECT id FROM cost_centers WHERE code = {p} LIMIT 1", (code,))
        row = cursor.fetchone()
        if row:
            center_ids[code] = row['id'] if isinstance(row, dict) else row[0]
        else:
            if db_type == 'postgres':
                cursor.execute(f"INSERT INTO cost_centers (code, name_ar, name_en, center_type, headcount, allocation_basis, company_id) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                               (code, ar, en, ctype, hc, 'headcount', company_id))
                center_ids[code] = cursor.fetchone()['id']
            else:
                cursor.execute(f"INSERT INTO cost_centers (code, name_ar, name_en, center_type, headcount, allocation_basis, company_id) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                               (code, ar, en, ctype, hc, 'headcount', company_id))
                center_ids[code] = cursor.lastrowid
    conn.commit()

    # Seed chart of accounts (for GL / journals / financial statements)
    for code, ar, en, atype in _DEFAULT_CHART_ACCOUNTS:
        cursor.execute(f"SELECT id FROM chart_of_accounts WHERE code = {p} AND company_id = {p} LIMIT 1", (code, company_id))
        if not cursor.fetchone():
            cursor.execute(f"INSERT INTO chart_of_accounts (code, name_ar, name_en, account_type, company_id) VALUES ({p},{p},{p},{p},{p})",
                           (code, ar, en, atype, company_id))
    conn.commit()

    stores = [
        ('DRY_FOOD', 'مخزن الأغذية الجافة', 'Dry Food Store', 'STORES_MAIN'),
        ('FREEZER', 'الثلاجات والمجمدات', 'Cold & Frozen', 'STORES_MAIN'),
        ('BEVERAGES', 'مخزن المشروبات', 'Beverages', 'STORES_MAIN'),
        ('CHEMICALS', 'مخزن الكيماويات والمنظفات', 'Chemicals & Cleaning', 'STORES_MAIN'),
        ('SPARE_PARTS', 'قطع الغيار والصيانة', 'Spare Parts', 'MAINTENANCE'),
        ('DIVE_GEAR', 'معدات الغوص والبازار', 'Dive Gear & Bazaar', 'BAZAAR'),
        ('MAIN_STORE', 'المخزن الرئيسي', 'Main Store', 'STORES_MAIN'),
    ]
    for code, ar, en, center_code in stores:
        cursor.execute(f"SELECT id FROM stores WHERE code = {p} LIMIT 1", (code,))
        if not cursor.fetchone():
            cursor.execute(f"INSERT INTO stores (code, name_ar, name_en, cost_center_id, company_id) VALUES ({p},{p},{p},{p},{p})",
                           (code, ar, en, center_ids.get(center_code), company_id))
    conn.commit()

    role_users = [
        ('storekeeper', 'store_keeper', 'أمين المخزن'),
        ('chef', 'executive_chef', 'الشيف التنفيذي'),
        ('divemanager', 'dive_manager', 'مدير الغوص'),
        ('costcontroller', 'cost_controller', 'مراقب التكاليف'),
        ('purchaser', 'purchasing_manager', 'مدير المشتريات'),
        ('gm', 'general_manager', 'المدير العام'),
    ]
    for uname, role, full_ar in role_users:
        cursor.execute(f"SELECT id FROM users WHERE username = {p} LIMIT 1", (uname,))
        if not cursor.fetchone():
            cursor.execute(f"INSERT INTO users (username, password_hash, full_name_ar, role, company_id) VALUES ({p},{p},{p},{p},{p})",
                           (uname, generate_password_hash('admin123'), full_ar, role, company_id))
    conn.commit()

    sample_units = [
        ('CHALET-01', 'شاليه 1', 'chalet', 'CHALETS'),
        ('NANO-01', 'وحدة نانو 1', 'nano', 'NANO'),
        ('TENT-01', 'خيمة 1', 'tent', 'TENTS'),
        ('HUT-01', 'هت 1', 'hut', 'HUTS'),
    ]
    for code, ar, utype, ccode in sample_units:
        cursor.execute(f"SELECT id FROM accommodation_units WHERE code = {p} LIMIT 1", (code,))
        if not cursor.fetchone():
            cursor.execute(f"INSERT INTO accommodation_units (code, name_ar, unit_type, cost_center_id, capacity, company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                           (code, ar, utype, center_ids.get(ccode), 2, company_id))
    conn.commit()

# ============================================================
# AUTH ROUTES
# ============================================================
_LOGIN_FAILS = {}

def _login_rate_limited(username):
    import time as _time
    now = _time.time()
    lst = [x for x in _LOGIN_FAILS.get(username, []) if now - x < 300]
    _LOGIN_FAILS[username] = lst
    return len(lst) >= 10

def _login_record_fail(username):
    import time as _time
    _LOGIN_FAILS.setdefault(username, []).append(_time.time())

def _login_clear(username):
    _LOGIN_FAILS.pop(username, None)

@app.route('/api/auth/login', methods=['POST'])
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'اكتب اسم المستخدم وكلمة المرور'}), 400
    username_raw = data.get('username')
    password_raw = data.get('password')
    if not isinstance(username_raw, str) or not isinstance(password_raw, str):
        return jsonify({'success': False, 'message': 'اكتب اسم المستخدم وكلمة المرور'}), 400
    # Usernames are case-insensitive: trim surrounding spaces and lowercase
    # both the input and the stored value (SQL LOWER below) before matching.
    username = username_raw.strip().lower()
    password = password_raw

    if not username or not password:
        return jsonify({'success': False, 'message': 'اكتب اسم المستخدم وكلمة المرور'}), 400

    if _login_rate_limited(username):
        return jsonify({'success': False, 'message': 'محاولات دخول كثيرة فاشلة لهذا المستخدم — حاول مرة أخرى بعد 5 دقائق.'}), 429

    def fetch_user():
        conn = get_db()
        db_type = get_db_type()
        cursor = conn.cursor()
        if db_type == 'postgres':
            cursor.execute("SELECT * FROM users WHERE LOWER(TRIM(username)) = %s AND is_active = TRUE ORDER BY id LIMIT 1", (username,))
        else:
            cursor.execute("SELECT * FROM users WHERE LOWER(TRIM(username)) = ? AND is_active = 1 ORDER BY id LIMIT 1", (username,))
        result = dict_fetchone(cursor, db_type)
        cursor.close()
        return result

    try:
        user = fetch_user()
        if user is None:
            # Tables may exist but the seed admin may be missing (partial
            # first-run init) - re-run init once and look again.
            try:
                init_db()
                app._db_initialized = True
                user = fetch_user()
            except Exception:
                pass
    except Exception as e:
        # One retry: (re)create tables + admin user, then try again
        try:
            if hasattr(app, '_db_initialized'):
                del app._db_initialized
            g.pop('db', None)
            g.pop('db_type', None)
            init_db()
            app._db_initialized = True
            user = fetch_user()
        except Exception as e2:
            import traceback
            traceback.print_exc()
            return jsonify({'success': False, 'message': 'تعذّر الاتصال بالخادم — حاول مرة أخرى بعد لحظات'}), 503

    if not user or not check_password_hash(user['password_hash'], password):
        _login_record_fail(username)
        return jsonify({'success': False, 'message': 'اسم المستخدم أو كلمة المرور غير صحيحة — تأكد من البيانات وحاول مرة أخرى'}), 401
    _login_clear(username)

    # v3.4.8 subscription gate: expired trial/paid or suspended companies cannot log in
    try:
        _c2 = get_db(); _dt2 = get_db_type(); _cur2 = _c2.cursor(); _pp = _ph(_dt2)
        _cur2.execute(f"SELECT plan, trial_ends_at, paid_until, suspended FROM companies WHERE id = {_pp} LIMIT 1", (user['company_id'],))
        _comp = dict_fetchone(_cur2, _dt2)
        _cur2.close()
        if _comp:
            _info = _subscription_info(_comp)
            if _info['blocked']:
                return _subscription_blocked_response(_info)
    except Exception:
        pass

    token = jwt.encode({
        'user_id': user['id'],
        'username': user['username'],
        'role': user['role'],
        'company_id': user['company_id'],
        'exp': datetime.datetime.utcnow() + datetime.timedelta(hours=app.config['JWT_EXPIRATION_HOURS'])
    }, app.config['SECRET_KEY'], algorithm="HS256")
    
    return jsonify({
        'success': True,
        'token': token,
        'user': {
            'id': user['id'],
            'username': user['username'],
            'full_name_ar': user['full_name_ar'],
            'role': user['role'],
            'must_change_password': bool(user.get('must_change_password'))
        }
    })

@app.route('/api/auth/me', methods=['GET'])
@token_required
def get_current_user(current_user):
    # Enrich token claims with live DB state (role, active, must-change-password, company)
    try:
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
        cursor.execute(f"SELECT * FROM users WHERE id = {p} LIMIT 1", (current_user['id'],))
        row = dict_fetchone(cursor, db_type)
        if row:
            current_user = {
                'id': row['id'], 'username': row['username'],
                'full_name_ar': row.get('full_name_ar'), 'role': row.get('role'),
                'company_id': row.get('company_id'),
                'is_active': row.get('is_active'),
                'must_change_password': bool(row.get('must_change_password')),
            }
            cursor.execute(f"SELECT * FROM companies WHERE id = {p} LIMIT 1", (row.get('company_id'),))
            comp = dict_fetchone(cursor, db_type)
            if comp:
                current_user['company'] = comp
                current_user['subscription'] = _subscription_info(comp)
                current_user['is_platform_owner'] = _is_platform_owner(cursor, db_type, current_user)
        cursor.close()
    except Exception:
        pass
    return jsonify({'success': True, 'user': current_user})

@app.route('/api/auth/register', methods=['POST'])
@token_required
@admin_required
def register(current_user):
    data = request.json
    username = data.get('username')
    password = data.get('password')
    role = data.get('role', 'user')
    full_name_ar = data.get('full_name_ar', '')
    email = data.get('email', '')
    
    if not username or not password:
        return jsonify({'success': False, 'message': 'username and password required'}), 400
    if len(str(password)) < 8:
        return jsonify({'success': False, 'message': 'password must be at least 8 characters'}), 400
    
    password_hash = generate_password_hash(password)
    
    try:
        conn = get_db()
        db_type = get_db_type()
        cursor = conn.cursor()
        _ppu = _ph(db_type)
        cursor.execute(f"SELECT * FROM companies WHERE id = {_ppu} LIMIT 1", (current_user['company_id'],))
        _comp_now = dict_fetchone(cursor, db_type) or {}
        _limit_err = _plan_limit_error(cursor, db_type, current_user['company_id'], _comp_now, 'users')
        if _limit_err:
            cursor.close()
            return jsonify({'success': False, 'message': _limit_err, 'plan_limit': True}), 400

        if db_type == 'postgres':
            cursor.execute(
                "INSERT INTO users (username, password_hash, full_name_ar, role, company_id) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (username, password_hash, full_name_ar, role, current_user['company_id'])
            )
            user_id = cursor.fetchone()['id']
        else:
            cursor.execute(
                "INSERT INTO users (username, password_hash, full_name_ar, role, company_id) VALUES (?, ?, ?, ?, ?)",
                (username, password_hash, full_name_ar, role, current_user['company_id'])
            )
            user_id = cursor.lastrowid
        
        conn.commit()
        cursor.close()
        
        return jsonify({'success': True, 'message': 'User registered', 'user_id': user_id})
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

# ============================================================
# COMPANIES
# ============================================================
@app.route('/api/companies', methods=['GET'])
@token_required
def get_companies(current_user):
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    if db_type == 'postgres':
        cursor.execute("SELECT * FROM companies WHERE id = %s ORDER BY id", (current_user['company_id'],))
    else:
        cursor.execute("SELECT * FROM companies WHERE id = ? ORDER BY id", (current_user['company_id'],))
    
    companies = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'companies': companies})

# ============================================================
# ITEMS (with Stock Management)
# ============================================================
@app.route('/api/items', methods=['GET'])
@token_required
def get_items(current_user):
    try:
        conn = get_db()
        db_type = get_db_type()
        cursor = conn.cursor()
        
        active_clause = "is_active = TRUE" if db_type == 'postgres' else "is_active = 1"
        
        company_clause = "AND company_id = %s" if db_type == 'postgres' else "AND company_id = ?"
        query = f"SELECT * FROM items WHERE {active_clause} {company_clause} ORDER BY id"
        cursor.execute(query, (current_user['company_id'],))
        
        items = dict_fetchall(cursor, db_type)
        cursor.close()
        return jsonify({'items': items})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'items': [], 'error': _safe_user_error(e)}), 500

@app.route('/api/items', methods=['POST'])
@token_required
def add_item(current_user):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب فارغ أو غير صالح.'}), 400
    sku = str(data.get('sku') or '').strip()
    name_ar = str(data.get('name_ar') or '').strip()
    if not sku:
        return jsonify({'success': False, 'message': 'الحقل المطلوب مفقود: رقم الصنف (SKU).'}), 400
    if not name_ar:
        return jsonify({'success': False, 'message': 'الحقل المطلوب مفقود: اسم الصنف.'}), 400
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        _pp = _ph(db_type)
        cursor.execute(f"SELECT * FROM companies WHERE id = {_pp} LIMIT 1", (current_user['company_id'],))
        _comp_now = dict_fetchone(cursor, db_type) or {}
        _limit_err = _plan_limit_error(cursor, db_type, current_user['company_id'], _comp_now, 'items')
        if _limit_err:
            cursor.close()
            return jsonify({'success': False, 'message': _limit_err, 'plan_limit': True}), 400
        _extra = (
            data.get('category'), data.get('purchase_uom') or data.get('uom', 'piece'),
            data.get('issue_uom') or data.get('uom', 'piece'), float(data.get('conversion_factor', 1) or 1),
            float(data.get('yield_percent', 100) or 100), data.get('execution_type', 'general'),
            float(data.get('reorder_point', 0) or 0), float(data.get('max_stock', 0) or 0),
            float(data.get('last_purchase_price', 0) or 0),  # no purchase history yet: never seed gross-basis last price from net current_cost
        )
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO items (sku, name_ar, name_en, type, uom, standard_cost, current_cost, current_stock, category, purchase_uom, issue_uom, conversion_factor, yield_percent, execution_type, reorder_point, max_stock, last_purchase_price, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (
                sku, name_ar, data.get('name_en', ''),
                data.get('type', 'product'), data.get('uom', 'piece'),
                data.get('standard_cost', 0), data.get('current_cost', 0),
                0, *_extra, current_user['company_id']
            ))
            item_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO items (sku, name_ar, name_en, type, uom, standard_cost, current_cost, current_stock, category, purchase_uom, issue_uom, conversion_factor, yield_percent, execution_type, reorder_point, max_stock, last_purchase_price, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                sku, name_ar, data.get('name_en', ''),
                data.get('type', 'product'), data.get('uom', 'piece'),
                data.get('standard_cost', 0), data.get('current_cost', 0),
                0, *_extra, current_user['company_id']
            ))
            item_id = cursor.lastrowid
        
        conn.commit()
        cursor.close()
        
        # Log inventory movement if initial stock > 0, and post its opening journal (Dr Inventory / Cr Retained earnings)
        if data.get('current_stock', 0) > 0:
            _mid = log_inventory_movement(
                item_id, 'in', data['current_stock'],
                data.get('current_cost', 0),
                data['current_stock'] * data.get('current_cost', 0),
                'Initial stock', current_user['company_id']
            )
            _amt = round(float(data['current_stock'] or 0) * float(data.get('current_cost', 0) or 0), 2)
            if _amt > 0 and _mid:
                try:
                    _c2 = conn.cursor()
                    safe_post_journal(_c2, db_type, current_user['company_id'], current_user.get('username'), datetime.date.today().isoformat(),
                                      f"Opening stock {data.get('sku','')}", 'opening_inventory', _mid,
                                      [{'account_code': '1310', 'debit': _amt, 'credit': 0},
                                       {'account_code': '3120', 'debit': 0, 'credit': _amt}])
                    conn.commit(); _c2.close()
                except Exception:
                    pass
        
        return jsonify({'success': True, 'message': 'Item added successfully', 'id': item_id})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/items/<int:item_id>', methods=['PUT'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def update_item(current_user, item_id):
    data = request.json or {}
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    p = _ph(db_type)

    try:
        cursor.execute(f"SELECT * FROM items WHERE id = {p} AND company_id = {p} LIMIT 1", (item_id, current_user['company_id']))
        existing = dict_fetchone(cursor, db_type)
        if not existing:
            cursor.close()
            return jsonify({'success': False, 'message': 'Item not found'}), 404
        # SKU is the item identity - allow changing it only to a non-duplicate value
        if data.get('sku') and data['sku'] != existing.get('sku'):
            cursor.execute(f"SELECT id FROM items WHERE sku = {p} AND company_id = {p} LIMIT 1", (data['sku'], current_user['company_id']))
            if cursor.fetchone():
                cursor.close()
                return jsonify({'success': False, 'message': 'SKU already exists'}), 400
        allowed = {
            'sku': lambda v: str(v).strip(),
            'name_ar': lambda v: str(v).strip(),
            'name_en': lambda v: str(v),
            'type': lambda v: str(v),
            'uom': lambda v: str(v),
            'standard_cost': lambda v: float(v or 0),
            'current_cost': lambda v: float(v or 0),
            'category': lambda v: v,
            'purchase_uom': lambda v: v,
            'issue_uom': lambda v: v,
            'conversion_factor': lambda v: float(v or 1),
            'yield_percent': lambda v: float(v if v not in (None, '') else 100),
            'execution_type': lambda v: str(v),
            'reorder_point': lambda v: float(v or 0),
            'max_stock': lambda v: float(v or 0),
            'last_purchase_price': lambda v: float(v or 0),
            'is_active': lambda v: bool(v),
        }
        sets = []
        params = []
        for field, conv in allowed.items():
            if field in data:
                sets.append(f"{field} = {p}")
                params.append(conv(data[field]))
        if not sets:
            cursor.close()
            return jsonify({'success': False, 'message': 'Nothing to update'}), 400
        params.extend([item_id, current_user['company_id']])
        cursor.execute(f"UPDATE items SET {', '.join(sets)} WHERE id = {p} AND company_id = {p}", tuple(params))
        # Manually changing current_cost revalues on-hand stock: post the delta to GL
        # (Dr/Cr Inventory vs retained earnings) so GL inventory keeps tying to stock value.
        if 'current_cost' in data:
            try:
                _old_cost = float(existing.get('current_cost') or 0)
                _new_cost = float(data.get('current_cost') or 0)
                _stk = float(existing.get('current_stock') or 0)
                _delta_amt = round((_new_cost - _old_cost) * _stk, 2)
                if _stk > 0 and abs(_delta_amt) > 0.005:
                    if _delta_amt > 0:
                        _adj_lines = [{'account_code': '1310', 'debit': _delta_amt, 'credit': 0}, {'account_code': '3120', 'debit': 0, 'credit': _delta_amt}]
                    else:
                        _adj_lines = [{'account_code': '3120', 'debit': abs(_delta_amt), 'credit': 0}, {'account_code': '1310', 'debit': 0, 'credit': abs(_delta_amt)}]
                    safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), datetime.date.today().isoformat(),
                                      f"Item cost revaluation {existing.get('sku','')}", 'item_cost_adjustment', item_id, _adj_lines)
            except Exception:
                pass
        audit_insert(cursor, db_type, current_user, 'update_item', 'item', item_id, {'sku': existing.get('sku')}, data)
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Item updated successfully'})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/items/<int:item_id>', methods=['DELETE'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def delete_item(current_user, item_id):
    """Soft-delete: deactivate the item (history/movements/journals stay intact)."""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM items WHERE id = {p} AND company_id = {p} LIMIT 1", (item_id, current_user['company_id']))
        item = dict_fetchone(cursor, db_type)
        if not item:
            cursor.close()
            return jsonify({'success': False, 'message': 'Item not found'}), 404
        active_lit = 'FALSE' if db_type == 'postgres' else '0'
        # Write off any remaining stock value so GL inventory keeps tying to the
        # active-items stock report after deactivation (once only, on first delete)
        _was_active = item.get('is_active') in (True, 1, 't', 'true', 'TRUE')
        _remaining_value = round(float(item.get('current_stock') or 0) * float(item.get('current_cost') or 0), 2)
        if _was_active and _remaining_value > 0:
            safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), datetime.date.today().isoformat(),
                              f"Write-off on item deactivation {item.get('sku','')}", 'item_writeoff', item_id,
                              [{'account_code': '5130', 'debit': _remaining_value, 'credit': 0, 'cost_center_id': item.get('cost_center_id')},
                               {'account_code': '1310', 'debit': 0, 'credit': _remaining_value}])
        cursor.execute(f"UPDATE items SET is_active = {active_lit} WHERE id = {p} AND company_id = {p}", (item_id, current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'delete_item', 'item', item_id, {'sku': item.get('sku'), 'stock': item.get('current_stock')}, None)
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Item deactivated (soft deleted)', 'sku': item.get('sku'),
                        'current_stock': float(item.get('current_stock') or 0)})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

# ============================================================
# INVENTORY MOVEMENTS (Stock Management)
# ============================================================
@app.route('/api/inventory/movements', methods=['GET'])
@token_required
def get_inventory_movements(current_user):
    """Paginated, filterable movements log (v3.4.30).

    Query params: page (1), per_page (50, max 200), item_id, type /
    movement_type (in|out|adjustment), store_id, from, to (YYYY-MM-DD),
    q (item sku/name search). Response keeps the legacy `movements` key and
    adds total/page/per_page/pages so the UI renders one page at a time
    instead of the whole history."""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    p = _ph(db_type)
    cid = current_user['company_id']

    def _int_arg(name, default):
        try:
            return int(request.args.get(name) or default)
        except Exception:
            return default

    page = max(1, _int_arg('page', 1))
    per_page = max(1, min(200, _int_arg('per_page', 50)))
    offset = (page - 1) * per_page

    where = [f"im.company_id = {p}"]
    params = [cid]
    _item_id = request.args.get('item_id') or ''
    if str(_item_id).isdigit():
        where.append(f"im.item_id = {p}"); params.append(int(_item_id))
    _mtype = str(request.args.get('type') or request.args.get('movement_type') or '').strip().lower()
    if _mtype in ('in', 'out', 'adjustment'):
        where.append(f"im.movement_type = {p}"); params.append(_mtype)
    _store_id = request.args.get('store_id') or ''
    if str(_store_id).isdigit():
        where.append(f"im.store_id = {p}"); params.append(int(_store_id))
    _from_d = _parse_iso_date(request.args.get('from'))
    if _from_d:
        where.append(f"im.movement_date >= {p}"); params.append(_from_d.isoformat())
    _to_d = _parse_iso_date(request.args.get('to'))
    if _to_d:
        where.append(f"im.movement_date < {p}"); params.append((_to_d + datetime.timedelta(days=1)).isoformat())
    _q = str(request.args.get('q') or '').strip()
    if _q:
        where.append(f"(UPPER(i.sku) LIKE {p} OR UPPER(i.name_ar) LIKE {p})")
        _like = '%' + _q.upper() + '%'
        params += [_like, _like]
    where_sql = " AND ".join(where)

    cursor.execute(f"""SELECT COUNT(*) AS c FROM inventory_movements im
        LEFT JOIN items i ON im.item_id = i.id WHERE {where_sql}""", tuple(params))
    total = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
    pages = (total + per_page - 1) // per_page if total else 1
    if page > pages:
        page = pages
        offset = (page - 1) * per_page
    cursor.execute(f"""SELECT im.*, i.sku, i.name_ar as item_name
        FROM inventory_movements im
        LEFT JOIN items i ON im.item_id = i.id
        WHERE {where_sql} ORDER BY im.id DESC LIMIT {p} OFFSET {p}""", tuple(params + [per_page, offset]))
    movements = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'success': True, 'movements': movements, 'total': total,
                    'page': page, 'per_page': per_page, 'pages': pages})

@app.route('/api/inventory/movements', methods=['POST'])
@token_required
def add_inventory_movement(current_user):
    data = request.json
    item_id = data.get('item_id')
    if not item_id:
        return jsonify({'success': False, 'message': 'اختر الصنف أولًا — لا يمكن تسجيل حركة بدون صنف'}), 400
    movement_type = data.get('movement_type')  # 'in', 'out', 'adjustment'
    quantity = float(data.get('quantity', 0))
    unit_cost = float(data.get('unit_cost', 0))
    total_cost = quantity * unit_cost
    notes = data.get('notes', '')
    reference_type = data.get('reference_type', 'manual')
    reference_id = data.get('reference_id')
    
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        _mv_date = str(data.get('movement_date') or _today_riyadh().isoformat())[:10]
        if is_period_closed(cursor, db_type, _mv_date, current_user['company_id']):
            cursor.close()
            return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
        _pre_item = get_item_cost_row(cursor, db_type, item_id) or {}
        _pre_stock = float(_pre_item.get('current_stock') or 0)
        _pre_cost = float(_pre_item.get('current_cost') or 0)
        # Single source of truth: record_movement updates item stock/cost,
        # FIFO layers and the movement row in one place.
        movement_id = record_movement(cursor, db_type, current_user['company_id'], item_id, movement_type, quantity, unit_cost,
                                      store_id=data.get('store_id'), cost_center_id=data.get('cost_center_id'),
                                      reference_type=reference_type, reference_id=reference_id, notes=notes,
                                      batch_no=data.get('batch_no'), expiry_date=data.get('expiry_date'), movement_date=_mv_date)
        if movement_type == 'in':
            stock_change = quantity
        elif movement_type == 'out':
            stock_change = -quantity
        else:  # adjustment
            stock_change = quantity

        # GL follow-through (v3.4.31): manual movements must keep GL 1310 tied
        # to the physical stock value — receipts accrue AP (2110), issues and
        # negative adjustments are expensed (5130 at current average cost).
        _mv_delta = stock_change
        if _mv_delta > 0:
            _mv_amount = round(abs(_mv_delta) * float(unit_cost or 0), 2)
            if _mv_amount > 0.005:
                safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), _mv_date,
                                  f"Manual inventory {movement_type} #{movement_id}", 'inventory_movement', movement_id,
                                  [{'account_code': '1310', 'debit': _mv_amount, 'credit': 0, 'cost_center_id': data.get('cost_center_id')},
                                   {'account_code': '2110', 'debit': 0, 'credit': _mv_amount}])
        elif _mv_delta < 0:
            _mv_amount = round(abs(_mv_delta) * _pre_cost, 2)
            if _mv_amount > 0.005:
                safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), _mv_date,
                                  f"Manual inventory {movement_type} #{movement_id}", 'inventory_movement', movement_id,
                                  [{'account_code': '5130', 'debit': _mv_amount, 'credit': 0, 'cost_center_id': data.get('cost_center_id')},
                                   {'account_code': '1310', 'debit': 0, 'credit': _mv_amount}])

        audit_insert(cursor, db_type, current_user, 'inventory_' + str(movement_type), 'inventory_movement', movement_id, None, data)
        conn.commit()
        cursor.close()

        return jsonify({
            'success': True,
            'message': 'Inventory movement recorded',
            'movement_id': movement_id,
            'stock_change': stock_change
        })
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

def log_inventory_movement(item_id, movement_type, quantity, unit_cost, total_cost, notes, company_id, reference_type='system', reference_id=None):
    """Internal function to log inventory movement"""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    movement_id = None
    try:
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO inventory_movements 
                (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_id, notes, company_id))
            
            movement_id = cursor.fetchone()['id']
            stock_change = quantity if movement_type == 'in' else (-quantity if movement_type == 'out' else quantity)
            cursor.execute("UPDATE items SET current_stock = current_stock + %s WHERE id = %s", (stock_change, item_id))
        else:
            cursor.execute("""
                INSERT INTO inventory_movements 
                (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_id, notes, company_id))
            
            movement_id = cursor.lastrowid
            stock_change = quantity if movement_type == 'in' else (-quantity if movement_type == 'out' else quantity)
            cursor.execute("UPDATE items SET current_stock = current_stock + ? WHERE id = ?", (stock_change, item_id))
        
        conn.commit()
        cursor.close()
        return movement_id
    except Exception as e:
        print(f"Inventory log error: {e}")

# ============================================================
# COST ACCOUNTS
# ============================================================
@app.route('/api/cost-accounts', methods=['GET'])
@token_required
def get_cost_accounts(current_user):
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    if db_type == 'postgres':
        cursor.execute("SELECT * FROM cost_accounts WHERE is_active = TRUE AND company_id = %s ORDER BY id", (current_user['company_id'],))
    else:
        cursor.execute("SELECT * FROM cost_accounts WHERE is_active = 1 AND company_id = ? ORDER BY id", (current_user['company_id'],))
    
    accounts = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'accounts': accounts})

# ============================================================
# COST ENTRIES
# ============================================================
@app.route('/api/cost-entries', methods=['GET'])
@token_required
def get_cost_entries(current_user):
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    query = """
        SELECT ce.*, ca.name_ar as account_name 
        FROM cost_entries ce 
        LEFT JOIN cost_accounts ca ON ce.cost_account_id = ca.id
        WHERE ce.company_id = %s
    """ if db_type == 'postgres' else """
        SELECT ce.*, ca.name_ar as account_name 
        FROM cost_entries ce 
        LEFT JOIN cost_accounts ca ON ce.cost_account_id = ca.id
        WHERE ce.company_id = ?
    """
    
    params = (current_user['company_id'],)
    cursor.execute(query, params)
    entries = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'entries': entries})

@app.route('/api/cost-entries', methods=['POST'])
@token_required
def add_cost_entry(current_user):
    data = request.json
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        _entry_day = _required_iso_day(data.get('entry_date') or _today_riyadh().isoformat(), 'تاريخ القيد').isoformat()
        if is_period_closed(cursor, db_type, _entry_day, current_user['company_id']):
            cursor.close()
            return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO cost_entries (reference_id, reference_type, cost_account_id, amount, description, cost_center_id, entry_date, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (
                data.get('reference_id'), data.get('reference_type'),
                data['cost_account_id'], data['amount'],
                data.get('description', ''), data.get('cost_center_id'), _entry_day, current_user['company_id']
            ))
            entry_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO cost_entries (reference_id, reference_type, cost_account_id, amount, description, cost_center_id, entry_date, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                data.get('reference_id'), data.get('reference_type'),
                data['cost_account_id'], data['amount'],
                data.get('description', ''), data.get('cost_center_id'), _entry_day, current_user['company_id']
            ))
            entry_id = cursor.lastrowid

        audit_insert(cursor, db_type, current_user, 'create', 'cost_entry', entry_id, None, data)
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Cost entry added successfully', 'id': entry_id})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/cost-entries/<int:entry_id>', methods=['DELETE'])
@require_roles('admin', 'general_manager', 'cost_controller', 'accountant')
def delete_cost_entry(current_user, entry_id):
    """Period-aware audited delete; reversal is available for posted costs."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب غير صالح.'}), 400
    try:
        from document_reversal import DocumentError, delete_document
        result = delete_document(sys.modules[__name__], 'cost_entry', entry_id, current_user, data)
    except DocumentError as exc:
        return jsonify({'success': False, 'message': str(exc)}), 400
    except ModuleNotFoundError as exc:
        if exc.name == 'document_reversal':
            return jsonify({'success': False, 'message': 'وحدة العكس/الحذف غير متاحة.'}), 503
        raise
    except Exception as exc:
        return jsonify({'success': False, 'message': _safe_user_error(exc)}), 400
    if isinstance(result, tuple):
        payload, status = result; return jsonify(payload), status
    return jsonify(result)

# ============================================================
# BILLS OF MATERIALS (BOM)
# ============================================================
@app.route('/api/boms', methods=['GET'])
@token_required
def get_boms(current_user):
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    query = """
        SELECT b.*, p.sku as product_sku, p.name_ar as product_name_ar
        FROM production_boms b
        LEFT JOIN items p ON b.product_item_id = p.id
        WHERE b.company_id = %s
    """ if db_type == 'postgres' else """
        SELECT b.*, p.sku as product_sku, p.name_ar as product_name_ar
        FROM production_boms b
        LEFT JOIN items p ON b.product_item_id = p.id
        WHERE b.company_id = ?
    """
    
    cursor.execute(query, (current_user['company_id'],))
    boms = dict_fetchall(cursor, db_type)
    
    # Get BOM items for each BOM
    for bom in boms:
        if db_type == 'postgres':
            cursor.execute("SELECT * FROM production_bom_items WHERE bom_id = %s", (bom['id'],))
        else:
            cursor.execute("SELECT * FROM production_bom_items WHERE bom_id = ?", (bom['id'],))
        bom_items = dict_fetchall(cursor, db_type)
        bom['bom_items'] = bom_items
    
    cursor.close()
    return jsonify({'boms': boms})

@app.route('/api/boms', methods=['POST'])
@token_required
def add_bom(current_user):
    data = request.json
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO production_boms (code, name_ar, name_en, product_item_id, quantity_produced, company_id)
                VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            """, (
                data['code'], data['name_ar'], data.get('name_en', ''),
                data['product_item_id'], data.get('quantity_produced', 1),
                current_user['company_id']
            ))
            bom_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO production_boms (code, name_ar, name_en, product_item_id, quantity_produced, company_id)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                data['code'], data['name_ar'], data.get('name_en', ''),
                data['product_item_id'], data.get('quantity_produced', 1),
                current_user['company_id']
            ))
            bom_id = cursor.lastrowid
        
        # Add BOM items
        for item in data.get('bom_items', []):
            if db_type == 'postgres':
                cursor.execute("""
                    INSERT INTO production_bom_items (bom_id, component_item_id, quantity_required, unit_cost)
                    VALUES (%s, %s, %s, %s)
                """, (bom_id, item['component_item_id'], item['quantity_required'], item.get('unit_cost', 0)))
            else:
                cursor.execute("""
                    INSERT INTO production_bom_items (bom_id, component_item_id, quantity_required, unit_cost)
                    VALUES (?, ?, ?, ?)
                """, (bom_id, item['component_item_id'], item['quantity_required'], item.get('unit_cost', 0)))
        
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'BOM created successfully', 'bom_id': bom_id})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

# ============================================================
# WORK ORDERS
# ============================================================
@app.route('/api/work-orders', methods=['GET'])
@token_required
def get_work_orders(current_user):
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    query = """
        SELECT wo.*, b.code as bom_code, p.sku as product_sku, p.name_ar as product_name_ar
        FROM work_orders wo
        LEFT JOIN production_boms b ON wo.bom_id = b.id
        LEFT JOIN items p ON b.product_item_id = p.id
        WHERE wo.company_id = %s
    """ if db_type == 'postgres' else """
        SELECT wo.*, b.code as bom_code, p.sku as product_sku, p.name_ar as product_name_ar
        FROM work_orders wo
        LEFT JOIN production_boms b ON wo.bom_id = b.id
        LEFT JOIN items p ON b.product_item_id = p.id
        WHERE wo.company_id = ?
    """
    
    cursor.execute(query, (current_user['company_id'],))
    orders = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'work_orders': orders})

@app.route('/api/work-orders', methods=['POST'])
@token_required
def add_work_order(current_user):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب فارغ أو غير صالح.'}), 400
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    p = _ph(db_type)

    def reject(message, status=400):
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': message}), status

    try:
        if not data:
            return reject('لا يمكن إنشاء أمر إنتاج فارغ. اختر قائمة الإنتاج وأدخل الكمية.')
        if not data.get('bom_id'):
            return reject('الحقل المطلوب مفقود: قائمة الإنتاج (BOM).')
        try:
            bom_id = int(data.get('bom_id'))
        except (TypeError, ValueError):
            return reject('قائمة الإنتاج المختارة غير صحيحة.')
        if bom_id <= 0:
            return reject('قائمة الإنتاج المختارة غير صحيحة.')
        cursor.execute(f"SELECT id FROM production_boms WHERE id = {p} AND company_id = {p} LIMIT 1",
                       (bom_id, current_user['company_id']))
        if not cursor.fetchone():
            return reject('قائمة الإنتاج غير موجودة. اختر BOM صحيحًا.')
        quantity_planned = _positive_float(data.get('quantity_planned', 1), 'الكمية المخططة')
        quantity_completed_raw = data.get('quantity_completed', 0)
        quantity_completed = _nonnegative_float(0 if quantity_completed_raw in (None, '') else quantity_completed_raw, 'الكمية المنجزة')
        total_cost_raw = data.get('total_cost', 0)
        total_cost = _nonnegative_float(0 if total_cost_raw in (None, '') else total_cost_raw, 'التكلفة')
        wo_number = data.get('wo_number') or _unique_number("WO")

        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO work_orders (wo_number, bom_id, status, planned_start, planned_end, 
                actual_start, actual_end, quantity_planned, quantity_completed, total_cost, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (
                wo_number, bom_id, data.get('status', 'planned'),
                data.get('planned_start'), data.get('planned_end'),
                data.get('actual_start'), data.get('actual_end'),
                quantity_planned, quantity_completed, total_cost, current_user['company_id']
            ))
            wo_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO work_orders (wo_number, bom_id, status, planned_start, planned_end, 
                actual_start, actual_end, quantity_planned, quantity_completed, total_cost, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                wo_number, bom_id, data.get('status', 'planned'),
                data.get('planned_start'), data.get('planned_end'),
                data.get('actual_start'), data.get('actual_end'),
                quantity_planned, quantity_completed, total_cost, current_user['company_id']
            ))
            wo_id = cursor.lastrowid

        # Calculate and update BOM material cost
        if db_type == 'postgres':
            cursor.execute("SELECT * FROM production_bom_items WHERE bom_id = %s", (bom_id,))
        else:
            cursor.execute("SELECT * FROM production_bom_items WHERE bom_id = ?", (bom_id,))
        bom_items = dict_fetchall(cursor, db_type)
        total_mat_cost = 0
        for bi in bom_items:
            comp_id = bi['component_item_id']
            qty = bi['quantity_required']
            if db_type == 'postgres':
                cursor.execute("SELECT current_cost FROM items WHERE id = %s", (comp_id,))
            else:
                cursor.execute("SELECT current_cost FROM items WHERE id = ?", (comp_id,))
            comp = dict_fetchone(cursor, db_type)
            comp_cost = comp['current_cost'] if comp else 0
            total_mat_cost += float(qty) * float(comp_cost)

        if db_type == 'postgres':
            cursor.execute("UPDATE production_boms SET total_cost = %s WHERE id = %s", (total_mat_cost, bom_id))
        else:
            cursor.execute("UPDATE production_boms SET total_cost = ? WHERE id = ?", (total_mat_cost, bom_id))
        
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Work order added', 'wo_id': wo_id})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/work-orders/<int:work_order_id>/consume', methods=['POST'])
@token_required
def consume_work_order(current_user, work_order_id):
    """Issue BOM components to production: stock out + Dr1330 WIP / Cr1310.
    One-way transition planned -> in_progress, so it cannot be double-issued."""
    data = request.get_json(silent=True) or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        entry_date = str(data.get('entry_date') or _today_riyadh().isoformat())[:10]
        if is_period_closed(cursor, db_type, entry_date, current_user['company_id']):
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'الفترة المحاسبية مغلقة — لا يمكن صرف الخامات في هذا التاريخ.'}), 400
        cursor.execute(f"""SELECT wo.*, b.product_item_id AS bom_product_item_id, b.quantity_produced AS bom_yield
            FROM work_orders wo LEFT JOIN production_boms b ON b.id = wo.bom_id
            WHERE wo.id = {p} AND wo.company_id = {p} LIMIT 1""", (work_order_id, current_user['company_id']))
        wo = dict_fetchone(cursor, db_type)
        if not wo:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'أمر الإنتاج غير موجود في هذه الشركة.'}), 404
        if (wo.get('status') or 'planned') != 'planned':
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': f"لا يمكن صرف الخامات — حالة الأمر الحالية «{wo.get('status')}» (يُصرف فقط لأمر مخطط)."}), 400
        if not wo.get('bom_id'):
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'أمر الإنتاج بلا قائمة مكونات (BOM) مرتبطة — اربط BOM أولًا.'}), 400
        planned = float(wo.get('quantity_planned') or 0)
        if planned <= 0:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'كمية الأمر المخططة غير صالحة.'}), 400
        yld = float(wo.get('bom_yield') or 1) or 1
        cursor.execute(f"SELECT * FROM production_bom_items WHERE bom_id = {p}", (int(wo['bom_id']),))
        bom_items = dict_fetchall(cursor, db_type)
        if not bom_items:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'قائمة الإنتاج (BOM) فارغة — أضف المكونات قبل صرف الخامات.'}), 400
        prepared = []
        total = 0.0
        for bi in bom_items:
            comp_id = bi.get('component_item_id')
            required = float(bi.get('quantity_required') or 0) * planned / yld
            if required <= 0 or not comp_id:
                continue
            item = get_item_cost_row(cursor, db_type, comp_id)
            if not item:
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': f"مكوّن غير موجود في قائمة الإنتاج (صنف {comp_id})."}), 400
            stock = float(item.get('current_stock') or 0); cost = float(item.get('current_cost') or 0)
            if stock + 1e-9 < required:
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': f"المخزون غير كافٍ لصرف الخامات: {item.get('name_ar') or item.get('sku')} — المتاح {stock:g} والمطلوب {required:g}."}), 400
            prepared.append({'item_id': comp_id, 'quantity': round(required, 3), 'unit_cost': cost})
            total += required * cost
        total = round(total, 2)
        for line in prepared:
            record_movement(cursor, db_type, current_user['company_id'], line['item_id'], 'out', line['quantity'], line['unit_cost'],
                            reference_type='work_order_consume', reference_id=work_order_id,
                            notes=wo.get('wo_number') or '', movement_date=entry_date)
            line_amount = round(line['quantity'] * line['unit_cost'], 2)
            if line_amount > 0.005:
                post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), entry_date,
                             f"Work order {wo.get('wo_number') or work_order_id} material issue", 'work_order_consume', work_order_id,
                             [{'account_code': '1330', 'debit': line_amount, 'credit': 0},
                              {'account_code': '1310', 'debit': 0, 'credit': line_amount}])
        cursor.execute(f"""UPDATE work_orders SET status='in_progress',
            actual_start = COALESCE(actual_start, {p}), total_cost = COALESCE(total_cost, 0) + {p}
            WHERE id = {p} AND company_id = {p}""",
            (entry_date, total, work_order_id, current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'consume', 'work_order', work_order_id, None,
                     {'consumed_cost': total, 'items': prepared, 'entry_date': entry_date})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': work_order_id, 'status': 'in_progress',
                        'consumed_cost': total, 'items': prepared})
    except ValueError as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/work-orders/<int:work_order_id>/complete', methods=['POST'])
@token_required
def complete_work_order(current_user, work_order_id):
    """Finish production: finished product into stock + Dr1310 / Cr1330 WIP.
    One-way transition in_progress -> completed, so it cannot run twice."""
    data = request.get_json(silent=True) or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        entry_date = str(data.get('entry_date') or _today_riyadh().isoformat())[:10]
        if is_period_closed(cursor, db_type, entry_date, current_user['company_id']):
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'الفترة المحاسبية مغلقة — لا يمكن إتمام الإنتاج في هذا التاريخ.'}), 400
        cursor.execute(f"""SELECT wo.*, b.product_item_id AS bom_product_item_id
            FROM work_orders wo LEFT JOIN production_boms b ON b.id = wo.bom_id
            WHERE wo.id = {p} AND wo.company_id = {p} LIMIT 1""", (work_order_id, current_user['company_id']))
        wo = dict_fetchone(cursor, db_type)
        if not wo:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'أمر الإنتاج غير موجود في هذه الشركة.'}), 404
        if wo.get('status') != 'in_progress':
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': f"لا يمكن إتمام الإنتاج — حالة الأمر الحالية «{wo.get('status')}» (يُتمَّم فقط أمر جارٍ تنفيذه بعد صرف الخامات)."}), 400
        product_id = wo.get('bom_product_item_id')
        if not product_id:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'قائمة الإنتاج بلا صنف منتج نهائي مرتبط (BOM.product_item_id).'}), 400
        planned = float(wo.get('quantity_planned') or 0)
        try:
            qty_completed = _positive_float(data.get('quantity_completed') if data.get('quantity_completed') not in (None, '') else planned, 'الكمية المنجزة')
        except ValueError as e:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': str(e)}), 400
        if planned > 0 and qty_completed > planned + 1e-9:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': f'الكمية المنجزة {qty_completed:g} تتجاوز المخططة {planned:g}.'}), 400
        product = get_item_cost_row(cursor, db_type, product_id)
        if not product:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'الصنف المنتج النهائي غير موجود.'}), 400
        total_cost = round(float(wo.get('total_cost') or 0), 2)
        unit_cost = round(total_cost / qty_completed, 2) if qty_completed else 0
        record_movement(cursor, db_type, current_user['company_id'], product_id, 'in', qty_completed, unit_cost,
                        reference_type='work_order_complete', reference_id=work_order_id,
                        notes=wo.get('wo_number') or '', movement_date=entry_date)
        if total_cost > 0.005:
            post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), entry_date,
                         f"Work order {wo.get('wo_number') or work_order_id} completion", 'work_order_complete', work_order_id,
                         [{'account_code': '1310', 'debit': total_cost, 'credit': 0},
                          {'account_code': '1330', 'debit': 0, 'credit': total_cost}])
        cursor.execute(f"""UPDATE work_orders SET status='completed', quantity_completed = {p},
            actual_end = {p} WHERE id = {p} AND company_id = {p}""",
            (qty_completed, entry_date, work_order_id, current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'complete', 'work_order', work_order_id, None,
                     {'quantity_completed': qty_completed, 'total_cost': total_cost, 'unit_cost': unit_cost, 'entry_date': entry_date})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': work_order_id, 'status': 'completed',
                        'quantity_completed': qty_completed, 'total_cost': total_cost, 'unit_cost': unit_cost,
                        'product_item_id': product_id})
    except ValueError as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

# ============================================================
# COST ANALYTICS / REPORTS DATA
# ============================================================
@app.route('/api/reports/cost-summary', methods=['GET'])
@token_required
def cost_summary_report(current_user):
    """Get cost summary by account for charts"""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    query = """
        SELECT ca.name_ar as account_name, ca.account_type,
               SUM(ce.amount) as total_amount,
               COUNT(ce.id) as entry_count
        FROM cost_entries ce
        JOIN cost_accounts ca ON ce.cost_account_id = ca.id
        WHERE ce.company_id = %s
        GROUP BY ca.id, ca.name_ar, ca.account_type
        ORDER BY total_amount DESC
    """ if db_type == 'postgres' else """
        SELECT ca.name_ar as account_name, ca.account_type,
               SUM(ce.amount) as total_amount,
               COUNT(ce.id) as entry_count
        FROM cost_entries ce
        JOIN cost_accounts ca ON ce.cost_account_id = ca.id
        WHERE ce.company_id = ?
        GROUP BY ca.id, ca.name_ar, ca.account_type
        ORDER BY total_amount DESC
    """
    
    cursor.execute(query, (current_user['company_id'],))
    summary = dict_fetchall(cursor, db_type)
    
    # Calculate grand total
    grand_total = sum(float(item['total_amount'] or 0) for item in summary)
    
    _settings = get_company_settings(cursor, db_type, current_user['company_id'])
    cursor.close()
    return jsonify({
        'summary': summary,
        'grand_total': grand_total,
        'currency': _settings.get('base_currency', 'SAR'),
        'currency_symbol': _settings.get('currency_symbol', ''),
        'vat_rate': _settings.get('vat_rate')
    })

@app.route('/api/reports/monthly-costs', methods=['GET'])
@token_required
def monthly_costs_report(current_user):
    """Get monthly cost trends for charts"""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    query = """
        SELECT to_char(entry_date, 'YYYY-MM') as month,
               SUM(amount) as total_amount
        FROM cost_entries
        WHERE company_id = %s
        GROUP BY to_char(entry_date, 'YYYY-MM')
        ORDER BY month
    """ if db_type == 'postgres' else """
        SELECT strftime('%Y-%m', entry_date) as month,
               SUM(amount) as total_amount
        FROM cost_entries
        WHERE company_id = ?
        GROUP BY strftime('%Y-%m', entry_date)
        ORDER BY month
    """
    
    cursor.execute(query, (current_user['company_id'],))
    monthly = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'monthly': monthly})

@app.route('/api/reports/inventory-value', methods=['GET'])
@token_required
def inventory_value_report(current_user):
    """Get current inventory valuation"""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    query = """
        SELECT i.sku, i.name_ar, i.current_stock, i.current_cost,
               (i.current_stock * i.current_cost) as total_value
        FROM items i
        WHERE i.company_id = %s AND i.is_active = TRUE AND i.current_stock > 0
        ORDER BY total_value DESC
    """ if db_type == 'postgres' else """
        SELECT i.sku, i.name_ar, i.current_stock, i.current_cost,
               (i.current_stock * i.current_cost) as total_value
        FROM items i
        WHERE i.company_id = ? AND i.is_active = 1 AND i.current_stock > 0
        ORDER BY total_value DESC
    """
    
    cursor.execute(query, (current_user['company_id'],))
    inventory = dict_fetchall(cursor, db_type)

    total_value = _money2(sum(float(item['total_value'] or 0) for item in inventory))
    _recon = _inventory_reconciliation(cursor, db_type, current_user['company_id'], total_value)
    cursor.close()
    return jsonify({'inventory': inventory, 'total_value': total_value, **_recon})

@app.route('/api/reports/overview', methods=['GET'])
@token_required
def reports_overview(current_user):
    """One-call reports payload (v3.4.23): cost summary + monthly costs +
    inventory value/list + active item count, on a single DB connection and
    behind a single auth check. Replaces the dashboard/reports pages' chain
    of 3-4 sequential calls (cost-summary, monthly-costs, inventory-value,
    and a full /items download just to count rows)."""
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cid = current_user['company_id']
    cursor.execute(f"""SELECT ca.name_ar as account_name, ca.account_type,
               SUM(ce.amount) as total_amount, COUNT(ce.id) as entry_count
        FROM cost_entries ce JOIN cost_accounts ca ON ce.cost_account_id = ca.id
        WHERE ce.company_id = {p} GROUP BY ca.id, ca.name_ar, ca.account_type
        ORDER BY total_amount DESC""", (cid,))
    summary = dict_fetchall(cursor, db_type)
    grand_total = sum(float(item['total_amount'] or 0) for item in summary)
    month_expr = "to_char(entry_date, 'YYYY-MM')" if db_type == 'postgres' else "strftime('%Y-%m', entry_date)"
    cursor.execute(f"SELECT {month_expr} as month, SUM(amount) as total_amount FROM cost_entries WHERE company_id = {p} GROUP BY {month_expr} ORDER BY month", (cid,))
    monthly = dict_fetchall(cursor, db_type)
    active_clause = "i.is_active = TRUE" if db_type == 'postgres' else "i.is_active = 1"
    cursor.execute(f"""SELECT i.sku, i.name_ar, i.current_stock, i.current_cost,
               (i.current_stock * i.current_cost) as total_value
        FROM items i WHERE i.company_id = {p} AND {active_clause} AND i.current_stock > 0
        ORDER BY total_value DESC""", (cid,))
    inventory = dict_fetchall(cursor, db_type)
    total_value = _money2(sum(float(item['total_value'] or 0) for item in inventory))
    _recon = _inventory_reconciliation(cursor, db_type, cid, total_value)
    active_items_clause = "is_active = TRUE" if db_type == 'postgres' else "is_active = 1"
    cursor.execute(f"SELECT COUNT(*) AS c FROM items WHERE company_id = {p} AND {active_items_clause}", (cid,))
    items_count = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
    _settings = get_company_settings(cursor, db_type, cid)
    cursor.close()
    return jsonify({'success': True, 'summary': summary, 'grand_total': grand_total,
                    'monthly': monthly, 'inventory': inventory, 'total_value': total_value, **_recon,
                    'items_count': items_count,
                    'currency': _settings.get('base_currency', 'SAR'),
                    'currency_symbol': _settings.get('currency_symbol', ''),
                    'vat_rate': _settings.get('vat_rate')})

@app.route('/api/ping-db', methods=['GET'])
def ping_db():
    """Public liveness probe that also wakes the database compute (v3.4.16).
    Returns only ok/error - no data. Used by the keep-alive workflow."""
    try:
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
        cursor.execute("SELECT 1 AS one")
        cursor.fetchone()
        cursor.close()
        return jsonify({'status': 'ok'})
    except Exception:
        return jsonify({'status': 'error'}), 503

@app.route('/api/dashboard/stats', methods=['GET'])
@token_required
def dashboard_stats(current_user):
    """Lightweight dashboard aggregates (v3.4.14): counts/sums server-side so the
    dashboard never downloads full item/entry/movement lists."""
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cid = current_user['company_id']
    active_clause = "is_active = TRUE" if db_type == 'postgres' else "is_active = 1"
    # One round-trip for all four aggregates (UNION ALL) instead of four sequential queries.
    cursor.execute(f"""SELECT 'items_count' AS metric, COUNT(*) AS value FROM items WHERE company_id = {p} AND {active_clause}
        UNION ALL SELECT 'total_cost', COALESCE(SUM(amount),0) FROM cost_entries WHERE company_id = {p}
        UNION ALL SELECT 'inventory_value', COALESCE(SUM(current_stock * current_cost),0) FROM items WHERE company_id = {p} AND {active_clause} AND current_stock > 0
        UNION ALL SELECT 'orders_count', COUNT(*) FROM work_orders WHERE company_id = {p} AND COALESCE(LOWER(status),'planned') NOT IN ('completed','cancelled','done','closed')""", (cid, cid, cid, cid))
    _agg = {r.get('metric'): r.get('value') for r in dict_fetchall(cursor, db_type)}
    items_count = _agg.get('items_count', 0)
    total_cost = float(_agg.get('total_cost') or 0)
    inventory_value = float(_agg.get('inventory_value') or 0)
    orders_count = _agg.get('orders_count', 0)
    cursor.execute(f"""SELECT im.movement_type, im.quantity, im.movement_date, i.sku, i.name_ar AS item_name
        FROM inventory_movements im LEFT JOIN items i ON i.id = im.item_id
        WHERE im.company_id = {p} ORDER BY im.id DESC LIMIT 5""", (cid,))
    recent = []
    for r in dict_fetchall(cursor, db_type):
        recent.append({'movement_type': r.get('movement_type'), 'quantity': float(r.get('quantity') or 0),
                       'movement_date': str(r.get('movement_date') or ''), 'sku': r.get('sku'), 'item_name': r.get('item_name')})
    _settings = get_company_settings(cursor, db_type, cid)
    cursor.close()
    return jsonify({'success': True, 'items_count': items_count, 'total_cost': round(total_cost, 2),
                    'inventory_value': round(inventory_value, 2), 'orders_count': orders_count,
                    'recent_movements': recent,
                    'currency': _settings.get('base_currency', ''), 'currency_symbol': _settings.get('currency_symbol', '')})

# ============================================================
# HEALTH CHECK
# ============================================================
@app.route('/api/health', methods=['GET'])
def health():
    # Public liveness probe (used by keep-alive pingers): intentionally minimal,
    # leaks no database/version/admin diagnostics. Detailed checks live below.
    return jsonify({'status': 'ok'})

@app.route('/api/health/details', methods=['GET'])
@require_roles('admin')
def health_details(current_user):
    db_status = 'not-checked'
    db_error = None
    admin_exists = None
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT 1")
        cursor.fetchall()
        db_status = 'connected'
        try:
            cursor.execute("SELECT COUNT(*) AS c FROM users WHERE username = 'admin'")
            row = dict_fetchone(cursor, get_db_type())
            admin_exists = bool(row and row.get('c'))
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            admin_exists = False
        cursor.close()
    except Exception as e:
        db_status = 'failed'
        db_error = _safe_user_error(e, 'تعذر الاتصال بقاعدة البيانات.')
    return jsonify({
        'status': 'ok',
        'message': 'Z Cust Man ERP System is running',
        'database': 'PostgreSQL' if USE_POSTGRESQL else 'SQLite',
        'db_status': db_status,
        'db_error': db_error,
        'admin_exists': admin_exists,
        'db_initialized': bool(getattr(app, '_db_initialized', False)),
        'init_error': _safe_user_error(app.config.get('LAST_INIT_ERROR'), 'خطأ تهيئة داخلي. راجع سجلات الخادم.') if app.config.get('LAST_INIT_ERROR') else None,
        'version': '3.4.90'
    })

# ============================================================
# TOURISM: CENTERS / STORES / ASSETS / RECIPES / CONTROLS
# ============================================================
@app.route('/api/cost-centers', methods=['GET'])
@token_required
def get_cost_centers(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT cc.*, parent.name_ar AS parent_name FROM cost_centers cc
        LEFT JOIN cost_centers parent ON cc.parent_id = parent.id
        WHERE cc.company_id = {p} AND cc.is_active = {'TRUE' if db_type=='postgres' else '1'} ORDER BY cc.center_type, cc.id""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'centers': rows})

@app.route('/api/cost-centers', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def add_cost_center(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO cost_centers (code,name_ar,name_en,center_type,parent_id,headcount,allocation_basis,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('code'), data.get('name_ar'), data.get('name_en',''), data.get('center_type','profit'), data.get('parent_id'), int(data.get('headcount',0)), data.get('allocation_basis','headcount'), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO cost_centers (code,name_ar,name_en,center_type,parent_id,headcount,allocation_basis,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
                           (data.get('code'), data.get('name_ar'), data.get('name_en',''), data.get('center_type','profit'), data.get('parent_id'), int(data.get('headcount',0)), data.get('allocation_basis','headcount'), current_user['company_id']))
            new_id = cursor.lastrowid
        audit_insert(cursor, db_type, current_user, 'create', 'cost_center', new_id, None, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/cost-centers/<int:center_id>', methods=['PUT'])
@require_roles('admin', 'cost_controller', 'general_manager')
def update_cost_center(current_user, center_id):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"""UPDATE cost_centers SET name_ar={p}, name_en={p}, center_type={p}, headcount={p},
            allocation_basis={p}, is_active={p} WHERE id={p} AND company_id={p}""",
            (data.get('name_ar'), data.get('name_en'), data.get('center_type','profit'), int(data.get('headcount',0)),
             data.get('allocation_basis','headcount'), data.get('is_active', True), center_id, current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'update', 'cost_center', center_id, None, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/stores', methods=['GET'])
@token_required
def get_stores(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT s.*, cc.name_ar AS center_name FROM stores s
        LEFT JOIN cost_centers cc ON s.cost_center_id = cc.id
        WHERE s.company_id = {p} AND s.is_active = {'TRUE' if db_type=='postgres' else '1'} ORDER BY s.id""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'stores': rows})

@app.route('/api/stores', methods=['POST'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def add_store(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO stores (code,name_ar,name_en,store_type,cost_center_id,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('code'), data.get('name_ar'), data.get('name_en',''), data.get('store_type',''), data.get('cost_center_id'), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO stores (code,name_ar,name_en,store_type,cost_center_id,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                           (data.get('code'), data.get('name_ar'), data.get('name_en',''), data.get('store_type',''), data.get('cost_center_id'), current_user['company_id']))
            new_id = cursor.lastrowid
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/assets', methods=['GET'])
@token_required
def get_assets(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT a.*, cc.name_ar AS center_name,
        COALESCE((SELECT SUM(mo.labor_cost + mo.parts_cost) FROM maintenance_orders mo WHERE mo.asset_id = a.id),0) AS total_maintenance_cost
        FROM assets a LEFT JOIN cost_centers cc ON a.cost_center_id = cc.id
        WHERE a.company_id = {p} ORDER BY a.id""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'assets': rows})

@app.route('/api/assets', methods=['POST'])
@require_roles('admin', 'dive_manager', 'store_keeper', 'cost_controller')
def add_asset(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO assets (asset_code,serial_no,name_ar,category,purchase_date,purchase_cost,useful_life_months,status,cost_center_id,next_service_date,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('asset_code'), data.get('serial_no'), data.get('name_ar'), data.get('category',''), data.get('purchase_date'), float(data.get('purchase_cost',0)), int(data.get('useful_life_months',60)), data.get('status','available'), data.get('cost_center_id'), data.get('next_service_date'), data.get('notes',''), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO assets (asset_code,serial_no,name_ar,category,purchase_date,purchase_cost,useful_life_months,status,cost_center_id,next_service_date,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (data.get('asset_code'), data.get('serial_no'), data.get('name_ar'), data.get('category',''), data.get('purchase_date'), float(data.get('purchase_cost',0)), int(data.get('useful_life_months',60)), data.get('status','available'), data.get('cost_center_id'), data.get('next_service_date'), data.get('notes',''), current_user['company_id']))
            new_id = cursor.lastrowid
        # GL follow-through: capitalize the purchase Dr 1410 / Cr 2110 so the
        # fixed-asset register always ties to the general ledger.
        _purchase_cost = float(data.get('purchase_cost', 0) or 0)
        if _purchase_cost > 0.005:
            _pur_date = str(data.get('purchase_date') or _today_riyadh().isoformat())[:10]
            safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), _pur_date,
                              f"Asset purchase {data.get('asset_code','')}", 'asset_purchase', new_id,
                              [{'account_code': '1410', 'debit': round(_purchase_cost, 2), 'credit': 0, 'cost_center_id': data.get('cost_center_id')},
                               {'account_code': '2110', 'debit': 0, 'credit': round(_purchase_cost, 2)}])
        audit_insert(cursor, db_type, current_user, 'create', 'asset', new_id, None, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/assets/<int:asset_id>', methods=['PUT'])
@require_roles('admin', 'dive_manager', 'store_keeper', 'cost_controller')
def update_asset(current_user, asset_id):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"""UPDATE assets SET serial_no={p}, name_ar={p}, category={p}, status={p},
            cost_center_id={p}, next_service_date={p}, notes={p} WHERE id={p} AND company_id={p}""",
            (data.get('serial_no'), data.get('name_ar'), data.get('category',''), data.get('status','available'),
             data.get('cost_center_id'), data.get('next_service_date'), data.get('notes',''), asset_id, current_user['company_id']))
        conn.commit(); cursor.close()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/maintenance-orders', methods=['GET'])
@token_required
def get_maintenance_orders(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT mo.*, a.name_ar AS asset_name, cc.name_ar AS center_name
        FROM maintenance_orders mo
        LEFT JOIN assets a ON mo.asset_id = a.id
        LEFT JOIN cost_centers cc ON mo.cost_center_id = cc.id
        WHERE mo.company_id = {p} ORDER BY mo.id DESC""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'maintenance_orders': rows})

@app.route('/api/maintenance-orders', methods=['POST'])
@require_roles('admin', 'dive_manager', 'store_keeper')
def add_maintenance_order(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        wo = data.get('wo_number') or (_unique_number('MO'))
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO maintenance_orders (wo_number,asset_id,cost_center_id,order_type,status,description,scheduled_date,labor_cost,parts_cost,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (wo, data.get('asset_id'), data.get('cost_center_id'), data.get('order_type','corrective'), data.get('status','open'), data.get('description',''), data.get('scheduled_date'), float(data.get('labor_cost',0)), float(data.get('parts_cost',0)), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO maintenance_orders (wo_number,asset_id,cost_center_id,order_type,status,description,scheduled_date,labor_cost,parts_cost,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (wo, data.get('asset_id'), data.get('cost_center_id'), data.get('order_type','corrective'), data.get('status','open'), data.get('description',''), data.get('scheduled_date'), float(data.get('labor_cost',0)), float(data.get('parts_cost',0)), current_user['company_id']))
            new_id = cursor.lastrowid
        if data.get('asset_id'):
            cursor.execute(f"UPDATE assets SET status = 'maintenance' WHERE id = {p}", (data['asset_id'],))
        audit_insert(cursor, db_type, current_user, 'create', 'maintenance_order', new_id, None, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id, 'wo_number': wo})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/maintenance-orders/<int:order_id>/complete', methods=['PUT'])
@require_roles('admin', 'dive_manager', 'store_keeper')
def complete_maintenance_order(current_user, order_id):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM maintenance_orders WHERE id = {p} AND company_id = {p} LIMIT 1", (order_id, current_user['company_id']))
        order = dict_fetchone(cursor, db_type)
        if not order:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'أمر الصيانة غير موجود في هذه الشركة.'}), 404
        # Safe numeric parsing: null/empty/non-numeric from the UI must not
        # crash with a generic error — fall back to the stored amounts.
        def _amt(key, fallback):
            raw = data.get(key, fallback)
            if raw in (None, ''):
                raw = fallback
            try:
                return _nonnegative_float(raw, key)
            except ValueError:
                return _nonnegative_float(fallback or 0, key)
        if (order.get('status') or '') == 'completed':
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'أمر الصيانة منجز بالفعل — لا يمكن إقفاله مرتين.'}), 400
        _labor = _amt('labor_cost', order.get('labor_cost') or 0)
        _parts = _amt('parts_cost', order.get('parts_cost') or 0)
        _completed_day = str(data.get('completed_date') or _today_riyadh().isoformat())[:10]
        # GL follow-through: completion costs hit expense 5130 paid from treasury,
        # guarded like every other disbursement (manager override only).
        _total_cost = round(float(_labor) + float(_parts), 2)
        _journal_id = None; _cash_override = False
        if _total_cost > 0.005:
            _ok, _cash_override, _err = _cash_guard(cursor, db_type, current_user['company_id'], '1110', _total_cost, data, current_user)
            if not _ok:
                conn.rollback(); cursor.close()
                return jsonify(_err), 400
            if is_period_closed(cursor, db_type, _completed_day, current_user['company_id']):
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': 'الفترة المحاسبية مغلقة — لا يمكن ترحيل تكلفة الصيانة في هذا التاريخ.'}), 400
            _journal_id = post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'),
                                       _completed_day, f"Maintenance completion {order.get('wo_number') or order_id}",
                                       'maintenance_completion', order_id,
                                       [{'account_code': '5130', 'debit': _total_cost, 'credit': 0, 'cost_center_id': order.get('cost_center_id')},
                                        {'account_code': '1110', 'debit': 0, 'credit': _total_cost}])
        cursor.execute(f"""UPDATE maintenance_orders SET status='completed', completed_date={p}, labor_cost={p}, parts_cost={p}
            WHERE id={p} AND company_id={p}""",
            (_completed_day, _labor, _parts, order_id, current_user['company_id']))
        if order.get('asset_id'):
            cursor.execute(f"UPDATE assets SET status='available' WHERE id={p} AND company_id={p}", (order['asset_id'], current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'complete', 'maintenance_order', order_id, None,
                     {'labor_cost': _labor, 'parts_cost': _parts, 'journal_id': _journal_id, 'cash_override': _cash_override})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'labor_cost': _labor, 'parts_cost': _parts,
                        'journal_id': _journal_id, 'cash_override': _cash_override})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

def compute_recipe_cost(cursor, db_type, recipe_id, visited=None):
    """Returns (total_cost, explosion{item_id: gross_qty}). Handles sub-recipes + yield."""
    if visited is None:
        visited = set()
    if recipe_id in visited:
        return 0.0, {}
    visited = set(visited) | {recipe_id}
    p = _ph(db_type)
    cursor.execute(f"SELECT * FROM recipe_ingredients WHERE recipe_id = {p}", (recipe_id,))
    lines = dict_fetchall(cursor, db_type)
    total = 0.0
    explosion = {}
    for line in lines:
        qty = float(line.get('quantity') or 0)
        if line.get('component_type') == 'sub_recipe' and line.get('sub_recipe_id'):
            sub_cost, sub_explosion = compute_recipe_cost(cursor, db_type, line['sub_recipe_id'], visited)
            total += qty * sub_cost
            for iid, gq in sub_explosion.items():
                explosion[iid] = explosion.get(iid, 0) + qty * gq
        elif line.get('item_id'):
            item = get_item_cost_row(cursor, db_type, line['item_id'])
            if not item:
                continue
            yld = float(item.get('yield_percent') or 100)
            if yld <= 0:
                yld = 100
            yf = yld / 100.0
            eff_cost = float(item.get('current_cost') or 0) / yf
            total += qty * eff_cost
            explosion[line['item_id']] = explosion.get(line['item_id'], 0) + (qty / yf)
    return total, explosion

@app.route('/api/recipes', methods=['GET'])
@token_required
def get_recipes(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT r.*, cc.name_ar AS center_name FROM recipes r
        LEFT JOIN cost_centers cc ON r.cost_center_id = cc.id
        WHERE r.company_id = {p} AND r.is_active = {'TRUE' if db_type=='postgres' else '1'} ORDER BY r.id""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type)
    for r in rows:
        cost, _ = compute_recipe_cost(cursor, db_type, r['id'])
        price = float(r.get('selling_price') or 0)
        r['computed_cost'] = round(cost, 2)
        r['cost_pct'] = round((cost / price * 100) if price > 0 else 0, 2)
        r['over_target'] = bool(price > 0 and r['cost_pct'] > float(r.get('target_cost_pct') or 30))
        cursor.execute(f"SELECT ri.*, i.name_ar AS item_name, i.sku FROM recipe_ingredients ri LEFT JOIN items i ON ri.item_id = i.id WHERE ri.recipe_id = {p}", (r['id'],))
        r['ingredients'] = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'recipes': rows})

@app.route('/api/recipes', methods=['POST'])
@require_roles('admin', 'executive_chef', 'cost_controller')
def add_recipe(current_user):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب فارغ أو غير صالح.'}), 400
    name_ar = str(data.get('name_ar') or '').strip()
    if not name_ar:
        return jsonify({'success': False, 'message': 'الحقل المطلوب مفقود: اسم الوصفة.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        code = data.get('code') or (_unique_number('REC'))
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO recipes (code,name_ar,name_en,recipe_type,cost_center_id,selling_price,target_cost_pct,is_sub_recipe,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (code, name_ar, data.get('name_en',''), data.get('recipe_type','food'), data.get('cost_center_id'), float(data.get('selling_price',0)), float(data.get('target_cost_pct',30)), bool(data.get('is_sub_recipe', False)), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO recipes (code,name_ar,name_en,recipe_type,cost_center_id,selling_price,target_cost_pct,is_sub_recipe,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (code, name_ar, data.get('name_en',''), data.get('recipe_type','food'), data.get('cost_center_id'), float(data.get('selling_price',0)), float(data.get('target_cost_pct',30)), bool(data.get('is_sub_recipe', False)), current_user['company_id']))
            new_id = cursor.lastrowid
        for ing in data.get('ingredients', []) or []:
            cursor.execute(f"INSERT INTO recipe_ingredients (recipe_id,component_type,item_id,sub_recipe_id,quantity,notes) VALUES ({p},{p},{p},{p},{p},{p})",
                           (new_id, ing.get('component_type','item'), ing.get('item_id'), ing.get('sub_recipe_id'), float(ing.get('quantity',0)), ing.get('notes','')))
        audit_insert(cursor, db_type, current_user, 'create', 'recipe', new_id, None, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/recipes/<int:recipe_id>/ingredients', methods=['POST'])
@require_roles('admin', 'executive_chef', 'cost_controller')
def add_recipe_ingredient(current_user, recipe_id):
    data = request.json or {}
    if data.get('sub_recipe_id') and int(data['sub_recipe_id']) == recipe_id:
        return jsonify({'success': False, 'message': 'A recipe cannot contain itself'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO recipe_ingredients (recipe_id,component_type,item_id,sub_recipe_id,quantity,notes) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (recipe_id, data.get('component_type','item'), data.get('item_id'), data.get('sub_recipe_id'), float(data.get('quantity',0)), data.get('notes','')))
            ing_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO recipe_ingredients (recipe_id,component_type,item_id,sub_recipe_id,quantity,notes) VALUES ({p},{p},{p},{p},{p},{p})",
                           (recipe_id, data.get('component_type','item'), data.get('item_id'), data.get('sub_recipe_id'), float(data.get('quantity',0)), data.get('notes','')))
            ing_id = cursor.lastrowid
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': ing_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/spoilage', methods=['GET'])
@token_required
def get_spoilage(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT s.*, i.name_ar AS item_name, cc.name_ar AS center_name FROM spoilage_log s
        LEFT JOIN items i ON s.item_id = i.id LEFT JOIN cost_centers cc ON s.cost_center_id = cc.id
        WHERE s.company_id = {p} ORDER BY s.id DESC""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'spoilage': rows})

@app.route('/api/spoilage', methods=['POST'])
@require_roles('admin', 'executive_chef', 'store_keeper', 'cost_controller')
def add_spoilage(current_user):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب فارغ أو غير صالح.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    _idem_key = str(data.get('idempotency_key') or request.headers.get('Idempotency-Key') or '').strip()[:100]
    _idem_reserved = False

    def reject(message, status=400):
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': message}), status

    if _idem_key:
        try:
            _found, _eid = _doc_idem_lookup(cursor, db_type, current_user['company_id'], _idem_key, 'spoilage')
        except Exception:
            conn.rollback(); _found, _eid = False, None
        if _found:
            cursor.close()
            if _eid:
                return jsonify({'success': True, 'id': _eid, 'duplicate': True})
            return jsonify({'success': False, 'message': 'جارٍ تنفيذ نفس الهالك الآن — انتظر إتمام العملية'}), 409
    try:
        if not data.get('item_id'):
            return reject('الحقل المطلوب مفقود: الصنف.')
        try:
            item_id = int(data.get('item_id'))
        except (TypeError, ValueError):
            return reject('الصنف المختار غير صحيح.')
        if item_id <= 0:
            return reject('الصنف المختار غير صحيح.')
        item = get_item_cost_row(cursor, db_type, item_id)
        if not item:
            return reject('الصنف غير موجود.')
        if item.get('company_id') is not None and str(item.get('company_id')) != str(current_user['company_id']):
            return reject('الصنف تابع لشركة أخرى.')
        try:
            qty = _positive_float(data.get('quantity'), 'الكمية')
        except ValueError as e:
            return reject(_safe_user_error(e, 'الكمية يجب أن تكون أكبر من صفر.'))
        unit_cost = float(item.get('current_cost') or 0)
        available = float(item.get('current_stock') or 0)
        if available + 1e-9 < qty:
            item_name = item.get('name_ar') or item.get('sku') or item_id
            return reject(f'المخزون غير كافٍ للصنف {item_name} — المتاح {available:g} والمطلوب {qty:g}.')
        _entry_date = str(data.get('entry_date') or _today_riyadh().isoformat())[:10]
        if _idem_key:
            try:
                cursor.execute(f"INSERT INTO idempotency_keys (company_id,idem_key,entity_type,entity_id) VALUES ({p},{p},'spoilage',NULL)", (current_user['company_id'], _idem_key))
                _idem_reserved = True
            except Exception:
                conn.rollback()
                try:
                    _found, _eid = _doc_idem_lookup(cursor, db_type, current_user['company_id'], _idem_key, 'spoilage')
                except Exception:
                    _found, _eid = False, None
                if _found:
                    cursor.close()
                    if _eid:
                        return jsonify({'success': True, 'id': _eid, 'duplicate': True})
                    return jsonify({'success': False, 'message': 'جارٍ تنفيذ نفس الهالك الآن — انتظر إتمام العملية'}), 409
                _idem_reserved = False
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO spoilage_log (item_id,quantity,unit_cost,reason,cost_center_id,status,company_id,entry_date) VALUES ({p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (item_id, qty, unit_cost, data.get('reason',''), data.get('cost_center_id'), 'pending', current_user['company_id'], _entry_date))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO spoilage_log (item_id,quantity,unit_cost,reason,cost_center_id,status,company_id,entry_date) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
                           (item_id, qty, unit_cost, data.get('reason',''), data.get('cost_center_id'), 'pending', current_user['company_id'], _entry_date))
            new_id = cursor.lastrowid
        if _idem_reserved:
            cursor.execute(f"UPDATE idempotency_keys SET entity_id = {p} WHERE company_id = {p} AND idem_key = {p} AND entity_type = 'spoilage'", (new_id, current_user['company_id'], _idem_key))
        if qty > 0:
            record_movement(cursor, db_type, current_user['company_id'], item_id, 'out', qty, unit_cost,
                            store_id=data.get('store_id'), cost_center_id=data.get('cost_center_id'),
                            reference_type='spoilage', reference_id=new_id, notes=data.get('reason',''), movement_date=_entry_date)
            if unit_cost > 0:
                safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), _entry_date,
                                  f"Spoilage write-off: {data.get('reason','')}", 'spoilage', new_id,
                                  [{'account_code': '5130', 'debit': round(qty * unit_cost, 2), 'credit': 0, 'cost_center_id': data.get('cost_center_id')},
                                   {'account_code': '1310', 'debit': 0, 'credit': round(qty * unit_cost, 2)}])
        audit_insert(cursor, db_type, current_user, 'create', 'spoilage', new_id, None,
                     {'item_id': item_id, 'quantity': qty, 'unit_cost': unit_cost, 'reason': data.get('reason', ''),
                      'cost_center_id': data.get('cost_center_id'), 'entry_date': _entry_date})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/spoilage/<int:spoilage_id>/approve', methods=['PUT'])
@require_roles('admin', 'cost_controller', 'general_manager')
def approve_spoilage(current_user, spoilage_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT id, item_id, quantity, unit_cost FROM spoilage_log WHERE id={p} AND company_id={p} LIMIT 1",
                       (spoilage_id, current_user['company_id']))
        _sp = dict_fetchone(cursor, db_type)
        if not _sp:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'سجل الهالك غير موجود في هذه الشركة.'}), 404
        cursor.execute(f"UPDATE spoilage_log SET status='approved', approved_by={p} WHERE id={p} AND company_id={p}",
                       (current_user.get('username'), spoilage_id, current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'approve', 'spoilage', spoilage_id, None,
                     {'item_id': _sp.get('item_id'), 'quantity': _sp.get('quantity'), 'unit_cost': _sp.get('unit_cost'),
                      'approved_by': current_user.get('username')})
        conn.commit(); cursor.close()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/custody', methods=['GET'])
@token_required
def get_custody(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM staff_custody WHERE company_id = {p} ORDER BY id DESC", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'custody': rows, 'all_clear': all((r.get('status') == 'returned') for r in rows) if rows else True})

@app.route('/api/custody', methods=['POST'])
@require_roles('admin', 'store_keeper', 'dive_manager')
def add_custody(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO staff_custody (employee_name,item_description,asset_id,issued_date,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('employee_name'), data.get('item_description'), data.get('asset_id'), data.get('issued_date'), data.get('notes',''), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO staff_custody (employee_name,item_description,asset_id,issued_date,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                           (data.get('employee_name'), data.get('item_description'), data.get('asset_id'), data.get('issued_date'), data.get('notes',''), current_user['company_id']))
            new_id = cursor.lastrowid
        audit_insert(cursor, db_type, current_user, 'create', 'custody', new_id, None,
                     {'employee_name': data.get('employee_name'), 'item_description': data.get('item_description'), 'asset_id': data.get('asset_id')})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/custody/<int:custody_id>/return', methods=['PUT'])
@require_roles('admin', 'store_keeper', 'dive_manager')
def return_custody(current_user, custody_id):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"UPDATE staff_custody SET status='returned', returned_date={p} WHERE id={p} AND company_id={p}",
                       (data.get('returned_date') or datetime.date.today().isoformat(), custody_id, current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'return', 'custody', custody_id, None,
                     {'returned_date': str(data.get('returned_date') or _today_riyadh().isoformat())[:10]})
        conn.commit(); cursor.close()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/petty-cash', methods=['GET'])
@token_required
def get_petty_cash(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT pc.*, cc.name_ar AS center_name FROM petty_cash_expenses pc
        LEFT JOIN cost_centers cc ON pc.cost_center_id = cc.id WHERE pc.company_id = {p} ORDER BY pc.id DESC""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'expenses': rows})

@app.route('/api/petty-cash', methods=['POST'])
@token_required
def add_petty_cash(current_user):
    data = request.json or {}
    try:
        # Reject negative, zero, non-numeric, NaN and infinity; petty cash is a real disbursement only.
        _amount = _positive_float(data.get('amount', 0), 'المبلغ')
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e) or 'Amount must be positive'}), 400
    _exp_date = str(data.get('expense_date') or _today_riyadh().isoformat())[:10]
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if is_period_closed(cursor, db_type, _exp_date, current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    # Cash guard: petty cash is a disbursement; block it when treasury/bank
    # cannot cover it unless a manager explicitly overrides.
    _cash_code = '1120' if str(data.get('payment_method') or 'cash').strip().lower() == 'bank' else '1110'
    _cash_before = _cash_account_balance(cursor, db_type, current_user['company_id'], _cash_code)
    _ok, _override, _err = _cash_guard(cursor, db_type, current_user['company_id'], _cash_code, _amount, data, current_user)
    if not _ok:
        conn.rollback(); cursor.close()
        return jsonify(_err), 400
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO petty_cash_expenses (employee_name,description,amount,currency,cost_center_id,expense_date,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('employee_name'), data.get('description'), _amount, (data.get('currency') or get_default_currency(current_user['company_id'])), data.get('cost_center_id'), _exp_date, current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO petty_cash_expenses (employee_name,description,amount,currency,cost_center_id,expense_date,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                           (data.get('employee_name'), data.get('description'), _amount, (data.get('currency') or get_default_currency(current_user['company_id'])), data.get('cost_center_id'), _exp_date, current_user['company_id']))
            new_id = cursor.lastrowid
        # GL follow-through: petty cash is a cash operating expense
        # Dr 5130 (by cost center) / Cr 1110 treasury (or 1120 bank).
        if _amount > 0:
            post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), _exp_date,
                         f"Petty cash: {data.get('description','')}", 'petty_cash', new_id,
                         [{'account_code': '5130', 'debit': _amount, 'credit': 0, 'cost_center_id': data.get('cost_center_id')},
                          {'account_code': _cash_code, 'debit': 0, 'credit': _amount}])
        _audit_after = dict(data)
        _audit_after.update({'amount': _amount, 'cash_account': _cash_code, 'cash_balance_before': _cash_before})
        if _override:
            _audit_after.update({'cash_override': True, 'shortfall': round(float(_amount) - _cash_before, 2)})
        audit_insert(cursor, db_type, current_user, 'create', 'petty_cash', new_id, None, _audit_after)
        conn.commit(); cursor.close()
        _resp = {'success': True, 'id': new_id, 'cash_account': _cash_code, 'cash_balance_before': _cash_before}
        if _override:
            _resp.update({'cash_override': True, 'shortfall': round(float(_amount) - _cash_before, 2)})
        return jsonify(_resp)
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/alerts', methods=['GET'])
@token_required
def get_alerts(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM alerts_tbl WHERE company_id = {p} ORDER BY id DESC LIMIT 200", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'alerts': rows})

@app.route('/api/alerts/<int:alert_id>/read', methods=['PUT'])
@token_required
def read_alert(current_user, alert_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"UPDATE alerts_tbl SET is_read = TRUE WHERE id = {p} AND company_id = {p}" if db_type=='postgres' else f"UPDATE alerts_tbl SET is_read = 1 WHERE id = {p} AND company_id = {p}", (alert_id, current_user['company_id']))
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/periods', methods=['GET'])
@token_required
def get_periods(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM accounting_periods WHERE company_id = {p} ORDER BY period DESC", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'periods': rows})

@app.route('/api/periods/close', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def close_period(current_user):
    data = request.json or {}
    period = (data.get('period') or '').strip()[:7]
    reason = str(data.get('reason') or '').strip()
    if len(reason) < 3 or len(reason) > 500:
        return jsonify({'success': False, 'message': 'سبب إقفال الفترة إلزامي (3–500 حرف).'}), 400
    try:
        period_from, period_to = _month_period_bounds(period)
    except ValueError:
        return jsonify({'success': False, 'message': 'period must be valid YYYY-MM'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        # Reconcile every journal in the month before permanently closing it.
        date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
        cursor.execute(f"""SELECT je.id FROM journal_entries je JOIN journal_lines jl ON jl.journal_id=je.id
            WHERE je.company_id={p} AND {date_expr} >= {p} AND {date_expr} <= {p}
            GROUP BY je.id HAVING ABS(COALESCE(SUM(jl.debit),0)-COALESCE(SUM(jl.credit),0)) > 0.01 LIMIT 1""",
                       (current_user['company_id'], period_from, period_to))
        if cursor.fetchone():
            conn.rollback(); cursor.close(); return jsonify({'success': False, 'message': 'فترة معطلة: توجد قيود غير متوازنة.'}), 400
        cursor.execute(f"SELECT id FROM accounting_periods WHERE period = {p} AND company_id = {p} LIMIT 1", (period, current_user['company_id']))
        existing = cursor.fetchone()
        if existing:
            cursor.execute(f"UPDATE accounting_periods SET closed = {'TRUE' if db_type=='postgres' else '1'}, closed_by = {p} WHERE period = {p} AND company_id = {p}", (current_user.get('username'), period, current_user['company_id']))
        else:
            cursor.execute(f"INSERT INTO accounting_periods (period, closed, closed_by, company_id) VALUES ({p},{p},{p},{p})",
                           (period, True if db_type=='postgres' else 1, current_user.get('username'), current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'close_period', 'accounting_period', None, None, {'period': period, 'reason': reason})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'period': period, 'closed': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/audit-log', methods=['GET'])
@require_roles('admin', 'cost_controller', 'general_manager')
def get_audit_log(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        _limit = int(request.args.get('limit') or 200)
    except (TypeError, ValueError):
        _limit = 200
    _limit = max(1, min(_limit, 500))
    _where = f"company_id = {p}"; _params = [current_user['company_id']]
    for _key, _col in (('entity', 'entity'), ('action', 'action'), ('username', 'username')):
        _v = str(request.args.get(_key) or '').strip()
        if _v:
            _where += f" AND {_col} = {p}"; _params.append(_v)
    cursor.execute(f"SELECT * FROM audit_log WHERE {_where} ORDER BY id DESC LIMIT {_limit}", tuple(_params))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'audit_log': rows})

_SUPPORT_CATEGORIES = ('عام', 'محاسبة', 'مخزون ومبيعات', 'فنادق', 'فوترة إلكترونية', 'اشتراك وفوترة المنصة', 'أخرى')
_SUPPORT_STATUSES = ('open', 'in_progress', 'resolved', 'closed')

@app.route('/api/support-requests', methods=['GET'])
@token_required
def list_support_requests(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    _owner = _is_platform_owner(cursor, db_type, current_user)
    _role = str(current_user.get('role') or '')
    _where = ''; _params = []
    if _owner:
        _cid = str(request.args.get('company_id') or '').strip()
        if _cid.isdigit():
            _where = f"company_id = {p}"; _params = [int(_cid)]
    elif _role in ('admin', 'general_manager'):
        _where = f"company_id = {p}"; _params = [current_user['company_id']]
    else:
        _where = f"company_id = {p} AND user_id = {p}"; _params = [current_user['company_id'], current_user.get('id')]
    _status = str(request.args.get('status') or '').strip()
    if _status in _SUPPORT_STATUSES:
        _where = (_where + f" AND status = {p}") if _where else f"status = {p}"; _params.append(_status)
    _q = f"SELECT * FROM support_requests" + (f" WHERE {_where}" if _where else "") + " ORDER BY id DESC LIMIT 200"
    cursor.execute(_q, tuple(_params))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'success': True, 'support_requests': rows, 'is_platform_owner': bool(_owner)})

@app.route('/api/support-requests', methods=['POST'])
@token_required
def create_support_request(current_user):
    data = request.get_json(silent=True) or {}
    subject = str(data.get('subject') or '').strip()
    message = str(data.get('message') or '').strip()
    if not subject or not message:
        return jsonify({'success': False, 'message': 'اكتب موضوع الطلب ونص الرسالة.'}), 400
    if len(subject) > 200 or len(message) > 4000:
        return jsonify({'success': False, 'message': 'الموضوع أو الرسالة أطول من الحد المسموح.'}), 400
    category = str(data.get('category') or 'عام').strip()
    if category not in _SUPPORT_CATEGORIES:
        category = 'عام'
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO support_requests (company_id,user_id,username,subject,category,message) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (current_user['company_id'], current_user.get('id'), current_user.get('username'), subject, category, message))
            _id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO support_requests (company_id,user_id,username,subject,category,message) VALUES ({p},{p},{p},{p},{p},{p})",
                           (current_user['company_id'], current_user.get('id'), current_user.get('username'), subject, category, message))
            _id = cursor.lastrowid
        audit_insert(cursor, db_type, current_user, 'support_create', 'support_request', _id, None, {'subject': subject, 'category': category})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': _id, 'status': 'open'})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر إرسال طلب الدعم.')}), 400

@app.route('/api/support-requests/<int:request_id>', methods=['PUT'])
@require_roles('admin', 'general_manager')
def update_support_request(current_user, request_id):
    data = request.get_json(silent=True) or {}
    _status = str(data.get('status') or '').strip()
    if _status and _status not in _SUPPORT_STATUSES:
        return jsonify({'success': False, 'message': 'حالة غير معروفة.'}), 400
    _reply = str(data.get('admin_reply') or '').strip()
    if len(_reply) > 4000:
        return jsonify({'success': False, 'message': 'الرد أطول من الحد المسموح.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        _owner = _is_platform_owner(cursor, db_type, current_user)
        cursor.execute(f"SELECT * FROM support_requests WHERE id = {p} LIMIT 1", (request_id,))
        _row = dict_fetchone(cursor, db_type)
        if not _row:
            cursor.close(); return jsonify({'success': False, 'message': 'طلب الدعم غير موجود.'}), 404
        if not _owner and str(_row.get('company_id')) != str(current_user['company_id']):
            cursor.close(); return jsonify({'success': False, 'message': 'الطلب تابع لشركة أخرى.'}), 403
        _sets = []; _params = []
        if _status:
            _sets.append(f"status = {p}"); _params.append(_status)
        if _reply:
            _sets.append(f"admin_reply = {p}"); _params.append(_reply)
        if not _sets:
            cursor.close(); return jsonify({'success': False, 'message': 'حدّث الحالة أو اكتب ردًا أولًا.'}), 400
        _params.append(request_id)
        cursor.execute(f"UPDATE support_requests SET {', '.join(_sets)} WHERE id = {p}", tuple(_params))
        audit_insert(cursor, db_type, current_user, 'support_update', 'support_request', request_id, None, {'status': _status or _row.get('status'), 'replied': bool(_reply)})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': request_id, 'status': _status or _row.get('status')})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر تحديث طلب الدعم.')}), 400

@app.route('/api/payment-requests', methods=['GET'])
@token_required
def list_payment_requests(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    _where = f"pr.company_id = {p}"; _params = [current_user['company_id']]
    _status = str(request.args.get('status') or '').strip()
    if _status in ('pending', 'paid', 'cancelled'):
        _where += f" AND pr.status = {p}"; _params.append(_status)
    cursor.execute(f"""SELECT pr.*, c.name_ar AS customer_name FROM payment_requests pr
        LEFT JOIN customers c ON c.id = pr.customer_id
        WHERE {_where} ORDER BY pr.id DESC LIMIT 200""", tuple(_params))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'success': True, 'payment_requests': rows})

@app.route('/api/payment-requests', methods=['POST'])
@token_required
def create_payment_request(current_user):
    data = request.get_json(silent=True) or {}
    try:
        amount = _money2(_positive_float(data.get('amount'), 'مبلغ طلب الدفع'))
    except ValueError as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'مبلغ طلب الدفع يجب أن يكون أكبر من صفر.')}), 400
    _cust = data.get('customer_id') or None
    _folio = data.get('folio_id') or None
    try:
        _cust = int(_cust) if _cust not in (None, '') else None
        _folio = int(_folio) if _folio not in (None, '') else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'العميل أو الفوليو المختار غير صحيح.'}), 400
    if not _cust and not _folio:
        return jsonify({'success': False, 'message': 'اختر العميل أو فوليو النزيل أولًا — طلب الدفع يُحصّل ذمة.'}), 400
    _desc = str(data.get('description') or '').strip()[:300]
    _due = data.get('due_date') or None
    if _due:
        _due_d = _parse_iso_date(_due)
        if not _due_d:
            return jsonify({'success': False, 'message': 'تاريخ الاستحقاق غير صحيح.'}), 400
        _due = _due_d.isoformat()
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if _cust:
            cursor.execute(f"SELECT id FROM customers WHERE id = {p} AND company_id = {p} LIMIT 1", (_cust, current_user['company_id']))
            if not cursor.fetchone():
                cursor.close(); return jsonify({'success': False, 'message': 'العميل غير موجود في هذه الشركة.'}), 400
        if _folio:
            cursor.execute(f"SELECT id, status FROM hotel_folios WHERE id = {p} AND company_id = {p} LIMIT 1", (_folio, current_user['company_id']))
            _frow = dict_fetchone(cursor, db_type)
            if not _frow:
                cursor.close(); return jsonify({'success': False, 'message': 'الفوليو غير موجود.'}), 400
            if str(_frow.get('status') or '') != 'open':
                cursor.close(); return jsonify({'success': False, 'message': 'الفوليو مغلق — لا يمكن إنشاء طلب دفع عليه.'}), 400
        _ref = str(data.get('reference') or '').strip()[:60] or _unique_number('PAY')
        cursor.execute(f"SELECT id FROM payment_requests WHERE company_id = {p} AND reference = {p} LIMIT 1", (current_user['company_id'], _ref))
        if cursor.fetchone():
            cursor.close(); return jsonify({'success': False, 'message': 'رقم مرجع الدفع مستخدم من قبل في هذه الشركة.'}), 400
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO payment_requests (company_id,customer_id,folio_id,amount,reference,description,due_date,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (current_user['company_id'], _cust, _folio, amount, _ref, _desc, _due, current_user.get('username')))
            _id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO payment_requests (company_id,customer_id,folio_id,amount,reference,description,due_date,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
                           (current_user['company_id'], _cust, _folio, amount, _ref, _desc, _due, current_user.get('username')))
            _id = cursor.lastrowid
        audit_insert(cursor, db_type, current_user, 'payment_request_create', 'payment_request', _id, None, {'reference': _ref, 'amount': amount, 'customer_id': _cust, 'folio_id': _folio})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': _id, 'reference': _ref, 'status': 'pending', 'amount': amount})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر إنشاء طلب الدفع.')}), 400

@app.route('/api/payment-requests/<int:pay_id>/pay', methods=['PUT'])
@require_roles('admin', 'general_manager', 'cost_controller', 'accountant')
def pay_payment_request(current_user, pay_id):
    data = request.get_json(silent=True) or {}
    _method = str(data.get('payment_method') or data.get('method') or 'cash').strip().lower()
    _cash_acct = '1120' if _method in ('bank', 'card', 'mada', 'online') else '1110'
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM payment_requests WHERE id = {p} AND company_id = {p} LIMIT 1", (pay_id, current_user['company_id']))
        _row = dict_fetchone(cursor, db_type)
        if not _row:
            cursor.close(); return jsonify({'success': False, 'message': 'طلب الدفع غير موجود.'}), 404
        if str(_row.get('status') or '') == 'paid':
            cursor.close(); return jsonify({'success': True, 'duplicate': True, 'id': pay_id, 'journal_id': _row.get('journal_id')})
        if str(_row.get('status') or '') == 'cancelled':
            cursor.close(); return jsonify({'success': False, 'message': 'طلب الدفع ملغي ولا يمكن تحصيله.'}), 400
        _amount = _money2(float(_row.get('amount') or 0))
        _recv = '1150' if _row.get('folio_id') else '1210'
        _jid = safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'),
                                 str(data.get('payment_date') or _today_riyadh().isoformat())[:10],
                                 f"Payment request {_row.get('reference') or pay_id}", 'payment_request', pay_id,
                                 [{'account_code': _cash_acct, 'debit': _amount, 'credit': 0, 'description': str(_row.get('reference') or '')},
                                  {'account_code': _recv, 'debit': 0, 'credit': _amount, 'description': str(_row.get('reference') or '')}])
        cursor.execute(f"UPDATE payment_requests SET status='paid', pay_method={p}, journal_id={p}, paid_at={p} WHERE id={p}",
                       (_method, _jid, _riyadh_now().replace(tzinfo=None).isoformat(), pay_id))
        if _row.get('folio_id'):
            _insert_pos_folio_item(cursor, db_type, current_user['company_id'], {'id': _row['folio_id']},
                                   f"Payment request {_row.get('reference') or pay_id} ({_method})", _amount, 0, 0, _jid,
                                   sign=-1, item_type='payment')
        audit_insert(cursor, db_type, current_user, 'payment_request_pay', 'payment_request', pay_id, None, {'amount': _amount, 'method': _method, 'journal_id': _jid, 'receivable': _recv})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': pay_id, 'status': 'paid', 'journal_id': _jid, 'amount': _amount})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر تسجيل تحصيل طلب الدفع.')}), 400

@app.route('/api/payment-requests/<int:pay_id>/cancel', methods=['PUT'])
@require_roles('admin', 'general_manager', 'cost_controller')
def cancel_payment_request(current_user, pay_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM payment_requests WHERE id = {p} AND company_id = {p} LIMIT 1", (pay_id, current_user['company_id']))
        _row = dict_fetchone(cursor, db_type)
        if not _row:
            cursor.close(); return jsonify({'success': False, 'message': 'طلب الدفع غير موجود.'}), 404
        if str(_row.get('status') or '') == 'paid':
            cursor.close(); return jsonify({'success': False, 'message': 'طلب الدفع محصّل بالفعل — اعكس قيده من مركز الحذف والعكس إن لزم.'}), 400
        cursor.execute(f"UPDATE payment_requests SET status='cancelled' WHERE id = {p}", (pay_id,))
        audit_insert(cursor, db_type, current_user, 'payment_request_cancel', 'payment_request', pay_id, None, None)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': pay_id, 'status': 'cancelled'})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر إلغاء طلب الدفع.')}), 400

# ============================================================
# TOURISM: PR WORKFLOW / GRN / POS / TRANSFERS / REPORTS
# ============================================================
@app.route('/api/items/<int:item_id>/control-fields', methods=['PUT'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def update_item_control_fields(current_user, item_id):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"""UPDATE items SET category={p}, purchase_uom={p}, issue_uom={p}, conversion_factor={p},
            yield_percent={p}, execution_type={p}, reorder_point={p}, max_stock={p}
            WHERE id={p} AND company_id={p}""",
            (data.get('category'), data.get('purchase_uom'), data.get('issue_uom'), float(data.get('conversion_factor',1) or 1),
             float(data.get('yield_percent',100) or 100), data.get('execution_type','general'),
             float(data.get('reorder_point',0) or 0), float(data.get('max_stock',0) or 0), item_id, current_user['company_id']))
        conn.commit(); cursor.close()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/purchase-requisitions', methods=['GET'])
@token_required
def get_purchase_requisitions(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT pr.*, cc.name_ar AS center_name FROM purchase_requisitions pr
        LEFT JOIN cost_centers cc ON pr.beneficiary_center_id = cc.id
        WHERE pr.company_id = {p} ORDER BY pr.id DESC""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type)
    for pr in rows:
        cursor.execute(f"SELECT * FROM pr_items WHERE pr_id = {p}", (pr['id'],))
        pr['items'] = dict_fetchall(cursor, db_type)
        pr['food_total'] = round(sum(float(i['total_price'] or 0) for i in pr['items'] if i.get('execution_type') == 'food'), 2)
        pr['general_total'] = round(sum(float(i['total_price'] or 0) for i in pr['items'] if i.get('execution_type') != 'food'), 2)
        cursor.execute(f"SELECT * FROM pr_approvals WHERE pr_id = {p} ORDER BY id", (pr['id'],))
        pr['approvals'] = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'purchase_requisitions': rows})

@app.route('/api/purchase-requisitions', methods=['POST'])
@token_required
def add_purchase_requisition(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    pr_number = data.get('pr_number') or (_unique_number('PR'))
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO purchase_requisitions (pr_number,beneficiary_center_id,requested_by,status,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (pr_number, data.get('beneficiary_center_id'), current_user.get('username'), 'requested', data.get('notes',''), current_user['company_id']))
            pr_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO purchase_requisitions (pr_number,beneficiary_center_id,requested_by,status,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                           (pr_number, data.get('beneficiary_center_id'), current_user.get('username'), 'requested', data.get('notes',''), current_user['company_id']))
            pr_id = cursor.lastrowid
        for line in data.get('items', []) or []:
            item = get_item_cost_row(cursor, db_type, line.get('item_id'))
            if not item:
                continue
            qty = float(line.get('quantity', 0) or 0)
            est = float(item.get('last_purchase_price') or item.get('current_cost') or 0)
            if line.get('estimated_price') is not None:
                est = float(line['estimated_price'])
            cursor.execute(f"INSERT INTO pr_items (pr_id,item_id,item_name,uom,current_stock,quantity,estimated_price,total_price,execution_type) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (pr_id, item['id'], item.get('name_ar'), item.get('issue_uom') or item.get('uom'), float(item.get('current_stock') or 0), qty, est, qty * est, item.get('execution_type') or 'general'))
        cursor.execute(f"INSERT INTO pr_approvals (pr_id,step,action,user_id,username,role,note) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                       (pr_id, 'created', 'requested', current_user.get('id'), current_user.get('username'), current_user.get('role'), data.get('notes','')))
        audit_insert(cursor, db_type, current_user, 'create', 'purchase_requisition', pr_id, None, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': pr_id, 'pr_number': pr_number})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

PR_NEXT = {
    'requested': ('store_keeper', 'store_reviewed'),
    'store_reviewed': ('cost_controller', 'cost_reviewed'),
    'cost_reviewed': ('general_manager', 'approved'),
}

@app.route('/api/purchase-requisitions/<int:pr_id>/approve', methods=['POST'])
@token_required
def approve_purchase_requisition(current_user, pr_id):
    data = request.json or {}
    action = data.get('action', 'approve')
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM purchase_requisitions WHERE id = {p} AND company_id = {p} LIMIT 1", (pr_id, current_user['company_id']))
        pr = dict_fetchone(cursor, db_type)
        if not pr:
            return jsonify({'success': False, 'message': 'PR not found'}), 404
        step = PR_NEXT.get(pr['status'])
        if not step:
            return jsonify({'success': False, 'message': 'PR is not pending approval'}), 400
        expected_role, next_status = step
        if current_user.get('role') != 'admin' and current_user.get('role') != expected_role:
            return jsonify({'success': False, 'message': f'This step requires role: {expected_role}'}), 403
        new_status = 'rejected' if action == 'reject' else next_status
        cursor.execute(f"UPDATE purchase_requisitions SET status = {p} WHERE id = {p} AND company_id = {p}", (new_status, pr_id, current_user['company_id']))
        cursor.execute(f"INSERT INTO pr_approvals (pr_id,step,action,user_id,username,role,note) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                       (pr_id, pr['status'], action, current_user.get('id'), current_user.get('username'), current_user.get('role'), data.get('note','')))
        audit_insert(cursor, db_type, current_user, 'pr_' + action, 'purchase_requisition', pr_id, {'status': pr['status']}, {'status': new_status})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'status': new_status})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/goods-receipts', methods=['GET'])
@token_required
def get_goods_receipts(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM goods_receipts WHERE company_id = {p} ORDER BY id DESC", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type)
    for g in rows:
        cursor.execute(f"SELECT gi.*, i.name_ar AS item_name FROM grn_items gi LEFT JOIN items i ON gi.item_id = i.id WHERE gi.grn_id = {p}", (g['id'],))
        g['items'] = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'goods_receipts': rows})

@app.route('/api/goods-receipts', methods=['POST'])
@require_roles('admin', 'store_keeper', 'cost_controller', 'purchasing_manager')
def add_goods_receipt(current_user):
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب غير صالح. يلزم إرسال JSON صحيح.'}), 400
    receipt_date = data.get('receipt_date') or datetime.date.today().isoformat()
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    raw_items = data.get('items')
    if not isinstance(raw_items, list) or not raw_items:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': 'أضف صنفًا واحدًا على الأقل بكمية أكبر من صفر قبل تسجيل الاستلام.'}), 400
    _idem_key = str(data.get('idempotency_key') or request.headers.get('Idempotency-Key') or '').strip()[:100]
    _idem_reserved = False
    if _idem_key:
        try:
            _found, _eid = _doc_idem_lookup(cursor, db_type, current_user['company_id'], _idem_key, 'goods_receipt')
        except Exception:
            conn.rollback(); _found, _eid = False, None
        if _found:
            if _eid:
                cursor.execute(f"SELECT grn_number FROM goods_receipts WHERE id = {p} AND company_id = {p} LIMIT 1", (_eid, current_user['company_id']))
                _grow = dict_fetchone(cursor, db_type) or {}
                cursor.close()
                return jsonify({'success': True, 'id': _eid, 'grn_number': _grow.get('grn_number'), 'duplicate': True, 'price_variance_warnings': []})
            cursor.close()
            return jsonify({'success': False, 'message': 'جارٍ تنفيذ نفس الاستلام الآن — انتظر إتمام العملية'}), 409
    if is_period_closed(cursor, db_type, receipt_date, current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    grn_number = data.get('grn_number') or (_unique_number('GRN'))
    try:
        vat_rate = float(data['vat_rate']) if data.get('vat_rate') not in (None, '') else float(get_company_settings(cursor, db_type, current_user['company_id']).get('vat_rate') or 0)
    except (TypeError, ValueError):
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': 'نسبة الضريبة يجب أن تكون رقمًا غير سالب.'}), 400
    if not math.isfinite(vat_rate) or vat_rate < 0:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': 'نسبة الضريبة يجب أن تكون رقمًا غير سالب.'}), 400
    _header_treatment = _vat_treatment(data)
    if _header_treatment == 'exempt':
        vat_rate = 0.0
    warnings = []
    try:
        # Pre-validate lines + vendor price variance (before any writes)
        plans = []
        for line_no, line in enumerate(raw_items, 1):
            if not isinstance(line, dict):
                raise ValueError(f'السطر {line_no} غير صالح. راجع بيانات الصنف.')
            if not line.get('item_id'):
                raise ValueError(f'السطر {line_no}: اختر الصنف أولًا.')
            item = get_item_cost_row(cursor, db_type, line.get('item_id'))
            if not item:
                raise ValueError(f"السطر {line_no}: الصنف غير موجود.")
            item_name = item.get('name_ar') or item.get('name_en') or item.get('sku') or str(item['id'])
            conv = float(item.get('conversion_factor') or 1) or 1
            try:
                qty_p = _positive_float(line.get('quantity_purchase'), 'الكمية')
            except ValueError:
                qty_p_raw = line.get('quantity_purchase')
                try:
                    qty_p_display = float(qty_p_raw)
                except (TypeError, ValueError):
                    qty_p_display = 0
                if qty_p_raw in (None, '') or not math.isfinite(qty_p_display) or qty_p_display < 0:
                    raise ValueError(f"الكمية يجب أن تكون أكبر من صفر للصنف {item_name} (الكمية المستلمة: {qty_p_display})") from None
                raise ValueError(f"الكمية يجب أن تكون أكبر من صفر للصنف {item_name} (الكمية المستلمة: {qty_p_display})") from None
            entered_unit_raw = line.get('unit_cost_purchase', 0)
            entered_unit = _nonnegative_float(entered_unit_raw if entered_unit_raw not in (None, '') else 0, 'سعر الشراء')
            line_treatment = _vat_treatment(data, line)
            line_rate = float(line['vat_rate']) if line.get('vat_rate') not in (None, '') else vat_rate
            if not math.isfinite(line_rate) or line_rate < 0:
                raise ValueError('نسبة الضريبة يجب أن تكون رقمًا غير سالب.')
            if line_treatment == 'exempt':
                line_rate = 0.0
            net_unit, _vat_u, gross_unit = _split_amount(entered_unit, line_rate, line_treatment)
            last_gross = float(item.get('last_purchase_price') or 0)
            last_net = last_gross / (1 + line_rate / 100.0) if line_rate > 0 else last_gross
            # Only warn against a real purchase baseline (same gross/net basis):
            # items seeded with a cost but never purchased must not false-alarm.
            _has_prior_purchase = False
            if last_gross > 0:
                cursor.execute(f"SELECT COUNT(*) AS c FROM grn_items gi JOIN goods_receipts gr ON gr.id = gi.grn_id WHERE gi.item_id = {p} AND gr.company_id = {p}", (item['id'], current_user['company_id']))
                _hc = dict_fetchone(cursor, db_type) or {}
                _has_prior_purchase = int(_hc.get('c') or 0) > 0
            if _has_prior_purchase and last_net > 0 and net_unit > last_net * 1.05:
                warnings.append({'item_id': item['id'], 'item_name': item.get('name_ar'), 'last_price': round(last_net, 2), 'new_price': round(net_unit, 2),
                                   'variance_pct': round((net_unit / last_net - 1) * 100, 2)})
            plans.append({
                'item': item, 'qty_purchase': qty_p, 'gross_unit': gross_unit, 'net_unit': net_unit,
                'qty_issue': qty_p * conv, 'unit_issue': net_unit / conv,
                'batch_no': line.get('batch_no'), 'expiry_date': line.get('expiry_date'),
                'store_id': line.get('store_id') or data.get('store_id'),
                'vat_rate': line_rate, 'treatment': line_treatment,
            })
        if not plans:
            raise ValueError('أضف صنفًا واحدًا على الأقل قبل تسجيل الاستلام.')
        if _idem_key:
            try:
                cursor.execute(f"INSERT INTO idempotency_keys (company_id,idem_key,entity_type,entity_id) VALUES ({p},{p},'goods_receipt',NULL)", (current_user['company_id'], _idem_key))
                _idem_reserved = True
            except Exception:
                conn.rollback()
                try:
                    _found, _eid = _doc_idem_lookup(cursor, db_type, current_user['company_id'], _idem_key, 'goods_receipt')
                except Exception:
                    _found, _eid = False, None
                if _found and _eid:
                    cursor.execute(f"SELECT grn_number FROM goods_receipts WHERE id = {p} AND company_id = {p} LIMIT 1", (_eid, current_user['company_id']))
                    _grow = dict_fetchone(cursor, db_type) or {}
                    cursor.close()
                    return jsonify({'success': True, 'id': _eid, 'grn_number': _grow.get('grn_number'), 'duplicate': True, 'price_variance_warnings': []})
                if _found:
                    cursor.close()
                    return jsonify({'success': False, 'message': 'جارٍ تنفيذ نفس الاستلام الآن — انتظر إتمام العملية'}), 409
                _idem_reserved = False
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO goods_receipts (grn_number,supplier_name,pr_id,store_id,currency,exchange_rate,vat_rate,vat_treatment,status,notes,company_id,receipt_date) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (grn_number, data.get('supplier_name',''), data.get('pr_id'), data.get('store_id'), (data.get('currency') or get_default_currency(current_user['company_id'])), float(data.get('exchange_rate',1) or 1), vat_rate, _header_treatment, 'received', data.get('notes',''), current_user['company_id'], receipt_date))
            grn_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO goods_receipts (grn_number,supplier_name,pr_id,store_id,currency,exchange_rate,vat_rate,vat_treatment,status,notes,company_id,receipt_date) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (grn_number, data.get('supplier_name',''), data.get('pr_id'), data.get('store_id'), (data.get('currency') or get_default_currency(current_user['company_id'])), float(data.get('exchange_rate',1) or 1), vat_rate, _header_treatment, 'received', data.get('notes',''), current_user['company_id'], receipt_date))
            grn_id = cursor.lastrowid
        if _idem_reserved:
            cursor.execute(f"UPDATE idempotency_keys SET entity_id = {p} WHERE company_id = {p} AND idem_key = {p} AND entity_type = 'goods_receipt'", (grn_id, current_user['company_id'], _idem_key))
        for plan in plans:
            item = plan['item']
            cursor.execute(f"INSERT INTO grn_items (grn_id,item_id,quantity_purchase,unit_cost_purchase,quantity_issue,unit_cost_issue,batch_no,expiry_date) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
                           (grn_id, item['id'], plan['qty_purchase'], plan['gross_unit'], plan['qty_issue'], plan['unit_issue'], plan['batch_no'], plan['expiry_date']))
            record_movement(cursor, db_type, current_user['company_id'], item['id'], 'in', plan['qty_issue'], plan['unit_issue'],
                            store_id=plan['store_id'], reference_type='goods_receipt', reference_id=grn_id,
                            notes=data.get('supplier_name',''), batch_no=plan['batch_no'], expiry_date=plan['expiry_date'])
            cursor.execute(f"UPDATE items SET last_purchase_price = {p} WHERE id = {p}", (plan['gross_unit'], item['id']))
        for w in warnings:
            tourism_alert(cursor, db_type, current_user['company_id'], 'vendor_price_variance',
                          'Vendor price variance alert', str(w), 'goods_receipt', grn_id)
        _grn_net = round(sum(pl['qty_issue'] * pl['unit_issue'] for pl in plans), 2)
        _grn_gross = round(sum(pl['qty_purchase'] * pl['gross_unit'] for pl in plans), 2)
        _grn_vat = round(_grn_gross - _grn_net, 2)
        if _grn_gross > 0:
            _lines = [{'account_code': '1310', 'debit': _grn_net, 'credit': 0}]
            if _grn_vat > 0.005:
                _lines.append({'account_code': '1130', 'debit': _grn_vat, 'credit': 0})
            _lines.append({'account_code': '2110', 'debit': 0, 'credit': _grn_gross})
            safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), receipt_date,
                              f"GRN {grn_number} - {data.get('supplier_name','')}", 'goods_receipt', grn_id, _lines)
        audit_insert(cursor, db_type, current_user, 'create', 'goods_receipt', grn_id, None, {'grn_number': grn_number, 'warnings': warnings})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': grn_id, 'grn_number': grn_number, 'price_variance_warnings': warnings})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/pos-sales', methods=['GET'])
@token_required
def get_pos_sales(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT ps.*, cc.name_ar AS center_name FROM pos_sales ps
        LEFT JOIN cost_centers cc ON ps.cost_center_id = cc.id
        WHERE ps.company_id = {p} ORDER BY ps.id DESC LIMIT 200""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type)
    sale_ids = [s['id'] for s in rows if s.get('id') is not None]
    items_by_sale = {}
    allocations_by_sale = {}
    if sale_ids:
        marks = ','.join([p] * len(sale_ids))
        cursor.execute(f"SELECT * FROM pos_sale_items WHERE sale_id IN ({marks}) ORDER BY sale_id, id", tuple(sale_ids))
        for it in dict_fetchall(cursor, db_type):
            items_by_sale.setdefault(it.get('sale_id'), []).append(it)
        cursor.execute(f"SELECT pa.*, cc.name_ar AS center_name FROM package_allocations pa LEFT JOIN cost_centers cc ON pa.cost_center_id = cc.id WHERE pa.sale_id IN ({marks})", tuple(sale_ids))
        for al in dict_fetchall(cursor, db_type):
            allocations_by_sale.setdefault(al.get('sale_id'), []).append(al)
    for s in rows:
        s['items'] = items_by_sale.get(s['id'], [])
        s['allocations'] = allocations_by_sale.get(s['id'], [])
    cursor.close()
    return jsonify({'sales': rows})

def _pos_duplicate_response(cursor, db_type, company_id, sale_id):
    """Build the standard duplicate-sale response for an already-recorded sale."""
    p = _ph(db_type)
    cursor.execute(f"SELECT * FROM pos_sales WHERE id = {p} AND company_id = {p} LIMIT 1", (sale_id, company_id))
    sale = dict_fetchone(cursor, db_type)
    if not sale:
        return 404, {'success': False, 'message': 'البيع المرتبط بمفتاح التأكيد غير موجود'}
    cursor.execute(f"SELECT COALESCE(SUM(total_cost),0) AS tc FROM pos_sale_items WHERE sale_id = {p}", (sale_id,))
    _crow = dict_fetchone(cursor, db_type) or {}
    _cost = round(float(_crow.get('tc') or 0), 2)
    _net = round(float(sale.get('net_amount') or 0), 2)
    return 200, {'success': True, 'duplicate': True, 'idempotent_replay': True, 'id': sale.get('id'),
                 'sale_number': sale.get('sale_number'), 'total_amount': round(float(sale.get('total_amount') or 0), 2),
                 'total_cost': _cost, 'margin': round(_net - _cost, 2), 'vat_amount': round(float(sale.get('vat_amount') or 0), 2),
                 'net_amount': _net, 'payment_method': sale.get('payment_method')}

def _pos_idem_existing(cursor, db_type, company_id, idem_key):
    """Return (status, payload) if this idempotency key already produced a sale."""
    p = _ph(db_type)
    cursor.execute(f"SELECT entity_id FROM idempotency_keys WHERE company_id = {p} AND idem_key = {p} AND entity_type = 'pos_sale' LIMIT 1", (company_id, idem_key))
    row = dict_fetchone(cursor, db_type)
    if not row:
        return None
    sale_id = row.get('entity_id')
    if not sale_id:
        return 409, {'success': False, 'message': 'جارٍ تنفيذ نفس البيع الآن — انتظر إتمام العملية وحدّث المبيعات'}
    return _pos_duplicate_response(cursor, db_type, company_id, sale_id)

def _doc_idem_lookup(cursor, db_type, company_id, idem_key, entity_type):
    """(found, entity_id) for a document idempotency key; found with a null
    entity means the same document is currently being created."""
    p = _ph(db_type)
    cursor.execute(f"SELECT entity_id FROM idempotency_keys WHERE company_id = {p} AND idem_key = {p} AND entity_type = {p} LIMIT 1",
                   (company_id, idem_key, entity_type))
    row = dict_fetchone(cursor, db_type)
    if not row:
        return False, None
    return True, row.get('entity_id')

_POS_FP_WINDOW_SECONDS = 15

def _pos_request_fingerprint(data, current_user):
    """Stable hash of one sale attempt (same cashier + same payload).

    Covers the case the explicit key cannot: the first request already
    completed, the button is enabled again, and the same cashier clicks the
    identical sale a second or two later (new key, same intent)."""
    import hashlib
    excluded = {'idempotency_key', 'sale_number', 'sale_date'}
    payload = {k: data.get(k) for k in sorted(data.keys()) if k not in excluded}
    raw = json.dumps({'company_id': current_user.get('company_id'), 'user_id': current_user.get('id'), 'payload': payload},
                     sort_keys=True, ensure_ascii=False, default=str, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()

def _pos_fp_existing(cursor, db_type, company_id, user_id, fingerprint):
    """Return the duplicate response if this exact sale was recorded by the
    same cashier within the short protection window."""
    p = _ph(db_type)
    cursor.execute(f"SELECT sale_id, created_at FROM pos_sale_fingerprints WHERE company_id = {p} AND user_id = {p} AND fingerprint = {p} ORDER BY id DESC LIMIT 1",
                   (company_id, user_id, fingerprint))
    row = dict_fetchone(cursor, db_type)
    if not row:
        return None
    sale_id = row.get('sale_id')
    if not sale_id:
        return 409, {'success': False, 'message': 'جارٍ تنفيذ نفس البيع الآن — انتظر إتمام العملية وحدّث المبيعات'}
    created = row.get('created_at')
    try:
        if isinstance(created, datetime.datetime):
            created_dt = created
            if created_dt.tzinfo is not None:
                created_dt = created_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        elif isinstance(created, datetime.date):
            created_dt = datetime.datetime.combine(created, datetime.time.min)
        else:
            created_dt = datetime.datetime.fromisoformat(str(created).replace(' ', 'T').replace('Z', '').strip())
            if created_dt.tzinfo is not None:
                created_dt = created_dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    except Exception:
        return None
    age = (datetime.datetime.utcnow() - created_dt).total_seconds()
    if age < -5 or age > _POS_FP_WINDOW_SECONDS:
        return None
    return _pos_duplicate_response(cursor, db_type, company_id, sale_id)

@app.route('/api/pos-sales', methods=['POST'])
@token_required
def add_pos_sale(current_user):
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب غير صالح. يلزم إرسال JSON صحيح.'}), 400
    sale_date = data.get('sale_date') or _riyadh_now().replace(tzinfo=None).isoformat()
    sale_type = data.get('sale_type', 'bazaar')
    _idem_key = str(data.get('idempotency_key') or request.headers.get('Idempotency-Key') or '').strip()[:100]
    _fingerprint = _pos_request_fingerprint(data, current_user) if _idem_key else None
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)

    def reject(message, status=400):
        try:
            conn.rollback()
        except Exception:
            pass
        cursor.close()
        return jsonify({'success': False, 'message': message}), status

    raw_items = data.get('items')
    if not isinstance(raw_items, list) or not raw_items:
        return reject('أضف صنفًا واحدًا على الأقل بكمية أكبر من صفر قبل البيع.')

    if _idem_key:
        try:
            _existing = _pos_idem_existing(cursor, db_type, current_user['company_id'], _idem_key)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            _existing = None
        if _existing:
            _status, _payload = _existing
            cursor.close()
            return jsonify(_payload), _status
    if _fingerprint:
        try:
            _fp_existing = _pos_fp_existing(cursor, db_type, current_user['company_id'], current_user.get('id'), _fingerprint)
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            _fp_existing = None
        if _fp_existing:
            _status, _payload = _fp_existing
            cursor.close()
            return jsonify(_payload), _status
    if is_period_closed(cursor, db_type, sale_date, current_user['company_id']):
        return reject('Accounting period is closed')
    allocations = data.get('allocations', []) or []
    if sale_type == 'package' and allocations:
        try:
            total_pct = sum(_finite_float(a.get('percent', 0), 'نسبة التوزيع') for a in allocations if isinstance(a, dict))
        except ValueError as e:
            return reject(_safe_user_error(e, 'نسبة التوزيع غير صحيحة.'))
        if abs(total_pct - 100) > 0.01:
            return reject('Package allocation percentages must sum to 100')
    payment_method = str(data.get('payment_method') or 'cash').strip().lower()
    _customer_id = data.get('customer_id')
    if _customer_id in (None, ''):
        _customer_id = None
    else:
        try:
            _customer_id = int(_customer_id)
        except (TypeError, ValueError):
            return reject('العميل المختار غير صحيح.')
        if _customer_id <= 0:
            return reject('العميل المختار غير صحيح.')
    if payment_method in ('room_charge', 'credit') and not _customer_id:
        return reject('Customer is required for room charge / credit sales')
    if payment_method in ('room_charge', 'credit') and _customer_id:
        cursor.execute(f"""SELECT id FROM customers WHERE id = {p} AND company_id = {p}
            AND is_active = {'TRUE' if db_type == 'postgres' else '1'} LIMIT 1""",
            (_customer_id, current_user['company_id']))
        if not cursor.fetchone():
            return reject('العميل غير موجود أو غير نشط. اختر عميلًا صحيحًا.')
    _pos_folio = None
    if payment_method == 'room_charge':
        _pos_folio, _folio_err = _resolve_pos_folio(
            cursor, db_type, current_user['company_id'],
            data.get('folio_id') or data.get('hotel_folio_id'), data.get('payment_reference', ''))
        if _folio_err:
            return reject(_folio_err)
    pos_treatment = _vat_treatment(data)
    if pos_treatment == 'exempt' or sale_type in ('complimentary', 'staff_meal'):
        pos_vat_rate = 0.0
    elif data.get('vat_rate') not in (None, ''):
        try:
            pos_vat_rate = _nonnegative_float(data['vat_rate'], 'نسبة الضريبة')
        except ValueError as e:
            return reject(_safe_user_error(e, 'نسبة الضريبة غير صحيحة.'))
    else:
        pos_vat_rate = float(get_company_settings(cursor, db_type, current_user['company_id']).get('vat_rate') or 0)

    # Plan every line first. No invalid or partial sale is created.
    try:
        plans = []
        for line_no, line in enumerate(raw_items, 1):
            if not isinstance(line, dict):
                raise ValueError(f'السطر {line_no} غير صالح. راجع بيانات الصنف.')
            qty = _positive_float(line.get('quantity'), f'الكمية للسطر {line_no}')
            priced_zero = sale_type in ('complimentary', 'staff_meal')
            line_type = str(line.get('line_type') or 'item').strip().lower()
            if line_type == 'recipe':
                if not line.get('recipe_id'):
                    raise ValueError(f'السطر {line_no}: اختر الوصفة أولًا.')
                recipe_id = int(line['recipe_id'])
                if recipe_id <= 0:
                    raise ValueError(f'السطر {line_no}: الوصفة المختارة غير صحيحة.')
                cursor.execute(f"SELECT selling_price FROM recipes WHERE id = {p} AND company_id = {p} LIMIT 1",
                               (recipe_id, current_user['company_id']))
                rrow = cursor.fetchone()
                if not rrow:
                    raise ValueError(f'السطر {line_no}: الوصفة غير موجودة.')
                default_price = float((rrow['selling_price'] if isinstance(rrow, dict) else rrow[0]) or 0)
                cost, explosion = compute_recipe_cost(cursor, db_type, recipe_id)
                price = 0 if priced_zero else _nonnegative_float(
                    line.get('unit_price', default_price) if line.get('unit_price') not in (None, '') else 0,
                    f'سعر الوحدة للسطر {line_no}')
                _lt = 'exempt' if priced_zero else _vat_treatment(data, line)
                _lr = 0.0 if _lt == 'exempt' else (_nonnegative_float(line['vat_rate'], 'نسبة الضريبة') if line.get('vat_rate') not in (None, '') else pos_vat_rate)
                _net_u, _vat_u, _gross_u = _split_amount(price, _lr, _lt)
                plans.append({'line_type': 'recipe', 'recipe_id': recipe_id, 'item_id': None, 'qty': qty,
                              'unit_price': price, 'unit_cost': cost, 'explosion': explosion,
                              'gross_total': qty * _gross_u, 'net_total': qty * _net_u, 'vat_total': qty * _vat_u})
            elif line_type in ('item', 'product'):
                if not line.get('item_id'):
                    raise ValueError(f'السطر {line_no}: اختر الصنف أولًا.')
                item = get_item_cost_row(cursor, db_type, line['item_id'])
                if not item:
                    raise ValueError(f'السطر {line_no}: الصنف غير موجود.')
                if item.get('company_id') is not None and str(item.get('company_id')) != str(current_user['company_id']):
                    raise ValueError(f'السطر {line_no}: الصنف تابع لشركة أخرى.')
                yld = float(item.get('yield_percent') or 100) or 100
                eff = float(item.get('current_cost') or 0) / (yld / 100.0)
                price = 0 if priced_zero else _nonnegative_float(
                    line.get('unit_price', 0) if line.get('unit_price') not in (None, '') else 0,
                    f'سعر الوحدة للسطر {line_no}')
                _lt = 'exempt' if priced_zero else _vat_treatment(data, line)
                _lr = 0.0 if _lt == 'exempt' else (_nonnegative_float(line['vat_rate'], 'نسبة الضريبة') if line.get('vat_rate') not in (None, '') else pos_vat_rate)
                _net_u, _vat_u, _gross_u = _split_amount(price, _lr, _lt)
                plans.append({'line_type': 'item', 'recipe_id': None, 'item_id': item['id'], 'qty': qty,
                              'unit_price': price, 'unit_cost': eff, 'gross_qty': qty / (yld / 100.0), 'item': item,
                              'gross_total': qty * _gross_u, 'net_total': qty * _net_u, 'vat_total': qty * _vat_u})
            else:
                raise ValueError(f'السطر {line_no}: نوع السطر غير معروف. اختر صنفًا أو وصفة.')
        if not plans:
            raise ValueError('أضف صنفًا واحدًا على الأقل بكمية أكبر من صفر.')
    except (ValueError, TypeError, KeyError) as e:
        return reject(_safe_user_error(e, 'بيانات البيع غير صحيحة. راجع الحقول والأرقام.'))
    except Exception as e:
        return reject(_safe_user_error(e, 'تعذر قراءة بنود البيع. راجع البيانات.'))

    # Insufficient-stock guard: aggregate every ingredient requirement first.
    _stock_req = {}
    for pl in plans:
        if pl['line_type'] == 'item':
            _stock_req[pl['item_id']] = _stock_req.get(pl['item_id'], 0) + float(pl.get('gross_qty', pl['qty']) or 0)
        else:
            for _iid, _gq in (pl.get('explosion') or {}).items():
                _stock_req[_iid] = _stock_req.get(_iid, 0) + float(_gq or 0) * float(pl['qty'] or 0)
    for _iid, _need in _stock_req.items():
        _irow = get_item_cost_row(cursor, db_type, _iid)
        if not _irow:
            return reject('أحد الأصناف المطلوبة غير موجود. راجع بنود البيع.')
        _avail = float(_irow.get('current_stock') or 0)
        if _avail + 1e-9 < _need:
            return reject(f"المخزون غير كافٍ للصنف {_irow.get('name_ar') or _iid} — المتاح {_avail:g} والمطلوب {_need:g}")
    total_amount = round(sum(pl.get('gross_total', pl.get('gross_total', pl['qty'] * pl['unit_price'])) for pl in plans), 2)
    net_amount = round(sum(pl.get('net_total', pl.get('gross_total', pl['qty'] * pl['unit_price'])) for pl in plans), 2)
    _cost_cache = {}
    for pl in plans:
        pl['_cost_money'] = _pos_line_cost_money(cursor, db_type, pl, _cost_cache)
    total_cost = _money2(sum(pl['_cost_money'] for pl in plans))
    vat_rate = pos_vat_rate
    vat_amount = round(sum(pl.get('vat_total', 0) for pl in plans), 2)
    if payment_method in ('room_charge', 'credit') and _customer_id:
        _cl_err = _customer_credit_check(cursor, db_type, current_user['company_id'], _customer_id, total_amount)
        if _cl_err:
            return reject(_cl_err)
    sale_number = data.get('sale_number') or (_unique_number('POS'))
    _folio_linked = False
    _idem_reserved = False
    if _idem_key:
        try:
            cursor.execute(f"INSERT INTO idempotency_keys (company_id,idem_key,entity_type,entity_id) VALUES ({p},{p},'pos_sale',NULL)", (current_user['company_id'], _idem_key))
            _idem_reserved = True
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                _existing = _pos_idem_existing(cursor, db_type, current_user['company_id'], _idem_key)
            except Exception:
                _existing = None
            if _existing:
                _status, _payload = _existing
                cursor.close()
                return jsonify(_payload), _status
            _idem_reserved = False
    _fp_reserved = False
    if _fingerprint:
        try:
            _fp_cutoff = (datetime.datetime.utcnow() - datetime.timedelta(seconds=_POS_FP_WINDOW_SECONDS)).strftime('%Y-%m-%d %H:%M:%S')
            cursor.execute(f"DELETE FROM pos_sale_fingerprints WHERE company_id = {p} AND user_id = {p} AND fingerprint = {p} AND created_at < {p}",
                           (current_user['company_id'], current_user.get('id'), _fingerprint, _fp_cutoff))
            cursor.execute(f"INSERT INTO pos_sale_fingerprints (company_id,user_id,fingerprint,sale_id) VALUES ({p},{p},{p},NULL)",
                           (current_user['company_id'], current_user.get('id'), _fingerprint))
            _fp_reserved = True
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                _fp_existing = _pos_fp_existing(cursor, db_type, current_user['company_id'], current_user.get('id'), _fingerprint)
            except Exception:
                _fp_existing = None
            if _fp_existing:
                _status, _payload = _fp_existing
                cursor.close()
                return jsonify(_payload), _status
            _fp_reserved = False
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO pos_sales (sale_number,cost_center_id,sale_type,sale_date,total_amount,vat_amount,vat_rate,vat_treatment,net_amount,payment_method,payment_reference,customer_id,currency,exchange_rate,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (sale_number, data.get('cost_center_id'), sale_type, sale_date, total_amount, vat_amount, vat_rate, pos_treatment, net_amount, payment_method, data.get('payment_reference',''), _customer_id, (data.get('currency') or get_default_currency(current_user['company_id'])), float(data.get('exchange_rate',1) or 1), data.get('notes',''), current_user['company_id']))
            sale_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO pos_sales (sale_number,cost_center_id,sale_type,sale_date,total_amount,vat_amount,vat_rate,vat_treatment,net_amount,payment_method,payment_reference,customer_id,currency,exchange_rate,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (sale_number, data.get('cost_center_id'), sale_type, sale_date, total_amount, vat_amount, vat_rate, pos_treatment, net_amount, payment_method, data.get('payment_reference',''), _customer_id, (data.get('currency') or get_default_currency(current_user['company_id'])), float(data.get('exchange_rate',1) or 1), data.get('notes',''), current_user['company_id']))
            sale_id = cursor.lastrowid
        if _idem_reserved:
            cursor.execute(f"UPDATE idempotency_keys SET entity_id = {p} WHERE company_id = {p} AND idem_key = {p} AND entity_type = 'pos_sale'", (sale_id, current_user['company_id'], _idem_key))
        if _fp_reserved:
            cursor.execute(f"UPDATE pos_sale_fingerprints SET sale_id = {p} WHERE company_id = {p} AND user_id = {p} AND fingerprint = {p} AND sale_id IS NULL", (sale_id, current_user['company_id'], current_user.get('id'), _fingerprint))
        for pl in plans:
            cursor.execute(f"INSERT INTO pos_sale_items (sale_id,line_type,item_id,recipe_id,quantity,unit_price,unit_cost,total_price,total_cost,net_amount,vat_amount) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (sale_id, pl['line_type'], pl['item_id'], pl['recipe_id'], pl['qty'], pl['unit_price'], pl['unit_cost'], pl.get('gross_total', pl['qty'] * pl['unit_price']), pl.get('_cost_money', _money2(pl['qty'] * pl['unit_cost'])), pl.get('net_total', 0), pl.get('vat_total', 0)))
            if pl['line_type'] == 'item':
                record_movement(cursor, db_type, current_user['company_id'], pl['item_id'], 'out', pl['gross_qty'], pl['item'].get('current_cost'),
                                store_id=data.get('store_id'), cost_center_id=data.get('cost_center_id'),
                                reference_type='pos_sale', reference_id=sale_id, notes=sale_number, movement_date=str(sale_date)[:10])
            else:
                for iid, gq in pl['explosion'].items():
                    irow = get_item_cost_row(cursor, db_type, iid)
                    record_movement(cursor, db_type, current_user['company_id'], iid, 'out', gq * pl['qty'], (irow or {}).get('current_cost'),
                                    store_id=data.get('store_id'), cost_center_id=data.get('cost_center_id'),
                                    reference_type='pos_recipe', reference_id=sale_id, notes=sale_number, movement_date=str(sale_date)[:10])
        for a in allocations:
            cursor.execute(f"INSERT INTO package_allocations (sale_id,cost_center_id,percent) VALUES ({p},{p},{p})",
                           (sale_id, a.get('cost_center_id'), float(a.get('percent', 0) or 0)))
        # Package allocations (validated to sum 100) split revenue/VAT/COGS
        # journal lines by cost center so the GL and departmental reports agree.
        _allocs = [a for a in (allocations or []) if isinstance(a, dict) and a.get('cost_center_id')]
        _use_allocs = bool(_allocs) and abs(sum(float(a.get('percent') or 0) for a in _allocs) - 100) <= 0.01
        def _alloc_parts(amount):
            parts = []; remaining = round(float(amount), 2)
            for i, a in enumerate(_allocs):
                if i == len(_allocs) - 1:
                    amt = remaining
                else:
                    amt = round(float(amount) * float(a.get('percent') or 0) / 100.0, 2); remaining = round(remaining - amt, 2)
                parts.append((amt, a.get('cost_center_id')))
            return parts
        if total_amount > 0:
            _cash_code = _pos_debit_account(payment_method)
            _net_rev = round(net_amount, 2)
            _slines = [{'account_code': _cash_code, 'debit': round(total_amount, 2), 'credit': 0, 'cost_center_id': data.get('cost_center_id')}]
            if _net_rev > 0:
                if _use_allocs:
                    for _amt, _cc in _alloc_parts(_net_rev):
                        if _amt > 0:
                            _slines.append({'account_code': '4110', 'debit': 0, 'credit': _amt, 'cost_center_id': _cc})
                else:
                    _slines.append({'account_code': '4110', 'debit': 0, 'credit': _net_rev, 'cost_center_id': data.get('cost_center_id')})
            if vat_amount > 0.005:
                if _use_allocs:
                    for _amt, _cc in _alloc_parts(round(vat_amount, 2)):
                        if _amt > 0:
                            _slines.append({'account_code': '2130', 'debit': 0, 'credit': _amt, 'cost_center_id': _cc})
                else:
                    _slines.append({'account_code': '2130', 'debit': 0, 'credit': round(vat_amount, 2), 'cost_center_id': data.get('cost_center_id')})
            _sale_jid = safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), sale_date,
                              f"POS sale {sale_number}", 'pos_sale', sale_id, _slines)
            if _pos_folio and _sale_jid:
                _folio_linked = _insert_pos_folio_item(
                    cursor, db_type, current_user['company_id'], _pos_folio,
                    f"POS sale {sale_number}", _net_rev, vat_amount, pos_vat_rate, _sale_jid)
        if total_cost > 0:
            _cogs_acct = '5130' if sale_type in ('complimentary', 'staff_meal') else '5110'
            _clines = []
            if _use_allocs:
                for _amt, _cc in _alloc_parts(round(total_cost, 2)):
                    if _amt > 0:
                        _clines.append({'account_code': _cogs_acct, 'debit': _amt, 'credit': 0, 'cost_center_id': _cc})
            else:
                _clines.append({'account_code': _cogs_acct, 'debit': round(total_cost, 2), 'credit': 0, 'cost_center_id': data.get('cost_center_id')})
            _clines.append({'account_code': '1310', 'debit': 0, 'credit': round(total_cost, 2), 'cost_center_id': data.get('cost_center_id')})
            safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), sale_date,
                              f"COGS {sale_number}", 'pos_cogs', sale_id, _clines)
        audit_insert(cursor, db_type, current_user, 'create', 'pos_sale', sale_id, None, {'sale_number': sale_number, 'total': total_amount, 'cost': total_cost, 'folio_id': (_pos_folio or {}).get('id') if _folio_linked else None})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': sale_id, 'sale_number': sale_number, 'total_amount': round(total_amount, 2),
                        'total_cost': _money2(total_cost), 'margin': round(net_amount - total_cost, 2), 'vat_amount': round(vat_amount, 2), 'net_amount': round(net_amount, 2), 'payment_method': payment_method,
                        'folio_linked': bool(_folio_linked), 'folio_id': (_pos_folio or {}).get('id') if _folio_linked else None})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

def _sales_return_line_money(orig, sale, all_items, return_qty):
    """Scale a POS line's recorded net/VAT/gross/cost to a returned quantity.

    v3.4.50 stores per-line net + VAT. For legacy lines, allocate sale-level
    net + VAT proportionally by original line gross when per-line data is not
    reconstructable; never invent a revenue/VAT split.
    """
    orig_qty = float(orig.get('quantity') or 0)
    ratio = return_qty / orig_qty if orig_qty > 0 else 0.0
    orig_total = float(orig.get('total_price') or 0)
    orig_total_cost = float(orig.get('total_cost') or 0)
    orig_net = float(orig.get('net_amount') or 0)
    orig_vat = float(orig.get('vat_amount') or 0)
    if orig_total > 0.005 and abs(orig_net + orig_vat - orig_total) > 0.02:
        gross_sum = sum(max(0.0, float(x.get('total_price') or 0)) for x in all_items)
        share = orig_total / gross_sum if gross_sum > 0 else 0.0
        sale_net = float(sale.get('net_amount') or 0)
        sale_vat = float(sale.get('vat_amount') or 0)
        if sale_net + sale_vat > 0.005:
            orig_net = sale_net * share
            orig_vat = sale_vat * share
        else:
            orig_net, orig_vat = orig_total, 0.0
    total_amount = round(orig_total * ratio, 2)
    net_amount = round(orig_net * ratio, 2)
    vat_amount = round(orig_vat * ratio, 2)
    if abs(total_amount - net_amount - vat_amount) > 0.01:
        vat_amount = round(total_amount - net_amount, 2)
    return {'total_price': total_amount, 'net_amount': net_amount, 'vat_amount': vat_amount,
            'total_cost': _money2(orig_total_cost * ratio)}


def _sales_return_original_movement(movements, item_id, reference_type):
    for m in movements:
        if str(m.get('item_id')) == str(item_id) and (m.get('reference_type') or '') == reference_type:
            return m
    return None


def _restore_sales_return_stock(cursor, db_type, current_user, sale, orig_line, return_qty, return_id, return_number, return_date, inventory_movements):
    """Restock exactly the stock originally removed for this original POS line."""
    line_type = orig_line.get('line_type') or 'item'
    if line_type == 'recipe' and orig_line.get('recipe_id'):
        _recipe_cost, explosion = compute_recipe_cost(cursor, db_type, orig_line['recipe_id'])
        for component_id, per_recipe_qty in (explosion or {}).items():
            restock_qty = float(per_recipe_qty or 0) * return_qty
            if restock_qty <= 0:
                continue
            mv = _sales_return_original_movement(inventory_movements, component_id, 'pos_recipe') or {}
            component = get_item_cost_row(cursor, db_type, component_id) or {}
            unit_cost = float(mv.get('unit_cost') or component.get('current_cost') or 0)
            store_id = mv.get('store_id')
            cost_center_id = mv.get('cost_center_id') or sale.get('cost_center_id')
            record_movement(cursor, db_type, current_user['company_id'], component_id, 'in', restock_qty, unit_cost,
                            store_id=store_id, cost_center_id=cost_center_id, reference_type='sales_return',
                            reference_id=return_id, notes=f"Sales return {return_number}", movement_date=return_date[:10])
    elif orig_line.get('item_id'):
        item_id = orig_line['item_id']
        item = get_item_cost_row(cursor, db_type, item_id) or {}
        yld = float(item.get('yield_percent') or 100) or 100
        restock_qty = return_qty / (yld / 100.0)
        if restock_qty <= 0:
            return
        mv = _sales_return_original_movement(inventory_movements, item_id, 'pos_sale') or {}
        unit_cost = float(mv.get('unit_cost') or item.get('current_cost') or 0)
        store_id = mv.get('store_id')
        cost_center_id = mv.get('cost_center_id') or sale.get('cost_center_id')
        record_movement(cursor, db_type, current_user['company_id'], item_id, 'in', restock_qty, unit_cost,
                        store_id=store_id, cost_center_id=cost_center_id, reference_type='sales_return',
                        reference_id=return_id, notes=f"Sales return {return_number}", movement_date=return_date[:10])


def _process_sales_return(current_user, sale_id, data):
    data = data if isinstance(data, dict) else {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        try:
            sale_id = int(sale_id)
        except (TypeError, ValueError):
            cursor.close(); return jsonify({'success': False, 'message': 'رقم البيع غير صحيح.'}), 400
        if sale_id <= 0:
            cursor.close(); return jsonify({'success': False, 'message': 'رقم البيع غير صحيح.'}), 400

        _idem_key = str(data.get('idempotency_key') or request.headers.get('Idempotency-Key') or '').strip()[:100]
        if _idem_key:
            _found, _eid = _doc_idem_lookup(cursor, db_type, current_user['company_id'], _idem_key, 'sales_return')
            if _found:
                cursor.close()
                if _eid:
                    return jsonify({'success': True, 'id': _eid, 'return_id': _eid, 'duplicate': True, 'credit_note': True})
                return jsonify({'success': False, 'message': 'جارٍ تنفيذ نفس المرتجع — انتظر إتمام العملية'}), 409

        cursor.execute(f"SELECT * FROM pos_sales WHERE id = {p} AND company_id = {p} LIMIT 1", (sale_id, current_user['company_id']))
        sale = dict_fetchone(cursor, db_type)
        if not sale:
            cursor.close(); return jsonify({'success': False, 'message': 'البيع غير موجود.'}), 404
        cursor.execute(f"SELECT * FROM pos_sale_items WHERE sale_id = {p} ORDER BY id", (sale_id,))
        original_lines = dict_fetchall(cursor, db_type)
        if not original_lines:
            cursor.close(); return jsonify({'success': False, 'message': 'لا توجد بنود بيع يمكن إرجاعها.'}), 400
        original_by_id = {int(r['id']): r for r in original_lines if r.get('id') is not None}

        cursor.execute(f"""SELECT sri.sale_item_id, COALESCE(SUM(sri.quantity),0) AS returned_qty
            FROM sales_return_items sri JOIN sales_returns sr ON sr.id = sri.return_id
            WHERE sr.sale_id = {p} AND sr.company_id = {p} GROUP BY sri.sale_item_id""", (sale_id, current_user['company_id']))
        returned = {int(r['sale_item_id']): float(r.get('returned_qty') or 0) for r in dict_fetchall(cursor, db_type) if r.get('sale_item_id') is not None}

        requested_by_line = {}
        raw_items = data.get('items')
        if raw_items is None:
            if data.get('sale_item_id') is not None:
                raw_items = [{'sale_item_id': data.get('sale_item_id'), 'quantity': data.get('quantity')}]
            else:
                raw_items = 'ALL_REMAINING'
        if raw_items == 'ALL_REMAINING':
            for original in original_lines:
                oid = int(original['id']); sold = float(original.get('quantity') or 0); remaining = max(0.0, sold - returned.get(oid, 0.0))
                if remaining > 1e-9:
                    requested_by_line[oid] = remaining
        elif not isinstance(raw_items, list) or not raw_items:
            cursor.close(); return jsonify({'success': False, 'message': 'اختر بندًا واحدًا على الأقل وكمية مرتجعة أكبر من صفر.'}), 400
        else:
            for req in raw_items:
                if not isinstance(req, dict):
                    cursor.close(); return jsonify({'success': False, 'message': 'بيانات المرتجع غير صحيحة.'}), 400
                try:
                    original_id = int(req.get('sale_item_id') or req.get('id') or 0)
                except (TypeError, ValueError):
                    original_id = 0
                if original_id not in original_by_id:
                    cursor.close(); return jsonify({'success': False, 'message': 'بند البيع غير موجود داخل هذه الفاتورة.'}), 400
                try:
                    qty = _positive_float(req.get('quantity'), 'كمية المرتجع')
                except ValueError as e:
                    cursor.close(); return jsonify({'success': False, 'message': _safe_user_error(e, 'كمية المرتجع يجب أن تكون أكبر من صفر.')}), 400
                requested_by_line[original_id] = requested_by_line.get(original_id, 0.0) + qty

        if not requested_by_line:
            cursor.close(); return jsonify({'success': False, 'message': 'لا توجد كمية متبقية يمكن إرجاعها.'}), 400
        for original_id, requested_qty in requested_by_line.items():
            original = original_by_id[original_id]
            sold_qty = float(original.get('quantity') or 0)
            already_returned = returned.get(original_id, 0.0)
            remaining = max(0.0, sold_qty - already_returned)
            if sold_qty <= 0 or requested_qty <= 0 or not math.isfinite(requested_qty):
                cursor.close(); return jsonify({'success': False, 'message': 'كمية المرتجع يجب أن تكون أكبر من صفر.'}), 400
            if requested_qty > remaining + 1e-6:
                cursor.close(); return jsonify({'success': False, 'message': f'الكمية المرتجعة للبند {original_id} تتجاوز المتبقي. المبيع {sold_qty:g}، المرتجع سابقًا {already_returned:g}، المتبقي {remaining:g}.'}), 400

        _return_raw = str(data.get('return_date') or data.get('sale_date') or _riyadh_now().replace(tzinfo=None).isoformat())
        return_date = _return_raw
        _return_day_input = data.get('return_date') or data.get('sale_date')
        if _return_day_input:
            try:
                _required_iso_day(str(_return_day_input)[:10], 'تاريخ المرتجع')
            except ValueError as e:
                cursor.close(); return jsonify({'success': False, 'message': _safe_user_error(e, 'تاريخ المرتجع غير صحيح.')}), 400
        if is_period_closed(cursor, db_type, return_date, current_user['company_id']):
            cursor.close(); return jsonify({'success': False, 'message': 'الفترة المحاسبية مغلقة'}), 400

        cursor.execute(f"""SELECT * FROM inventory_movements WHERE company_id = {p} AND reference_doc_id = {p}
            AND movement_type = 'out' AND COALESCE(reference_type,'') IN ('pos_sale','pos_recipe') ORDER BY id""",
            (current_user['company_id'], sale_id))
        original_inventory = dict_fetchall(cursor, db_type)

        return_number = data.get('return_number') or data.get('credit_note_number') or _unique_number('CN')
        reason = str(data.get('reason') or data.get('notes') or 'مرتجع مبيعات').strip()
        return_lines = []
        for original_id, requested_qty in requested_by_line.items():
            original = original_by_id[original_id]
            money = _sales_return_line_money(original, sale, original_lines, requested_qty)
            return_lines.append({'sale_item_id': original_id, 'line_type': original.get('line_type') or 'item',
                                 'item_id': original.get('item_id'), 'recipe_id': original.get('recipe_id'),
                                 'quantity': requested_qty, 'unit_price': float(original.get('unit_price') or 0),
                                 'unit_cost': float(original.get('unit_cost') or 0), 'original': original, **money})

        return_total_amount = round(sum(x['total_price'] for x in return_lines), 2)
        return_net_amount = round(sum(x['net_amount'] for x in return_lines), 2)
        return_vat_amount = round(sum(x['vat_amount'] for x in return_lines), 2)
        return_total_cost = round(sum(x['total_cost'] for x in return_lines), 2)
        if abs(return_total_amount - return_net_amount - return_vat_amount) > 0.01:
            return_vat_amount = round(return_total_amount - return_net_amount, 2)

        _idem_reserved = False
        if _idem_key:
            try:
                cursor.execute(f"INSERT INTO idempotency_keys (company_id,idem_key,entity_type,entity_id) VALUES ({p},{p},'sales_return',NULL)",
                               (current_user['company_id'], _idem_key))
                _idem_reserved = True
            except Exception:
                conn.rollback()
                _found, _eid = _doc_idem_lookup(cursor, db_type, current_user['company_id'], _idem_key, 'sales_return')
                cursor.close()
                if _found and _eid:
                    return jsonify({'success': True, 'id': _eid, 'return_id': _eid, 'duplicate': True, 'credit_note': True})
                return jsonify({'success': False, 'message': 'جارٍ تنفيذ نفس المرتجع'}), 409

        common_return = [return_number, sale_id, sale.get('customer_id'), sale.get('cost_center_id'), return_date, reason,
                         return_total_amount, return_net_amount, return_vat_amount, return_total_cost,
                         (sale.get('payment_method') or 'cash'), 'posted', current_user.get('username'), current_user['company_id']]
        if db_type == 'postgres':
            cursor.execute(f"""INSERT INTO sales_returns (return_number,sale_id,customer_id,cost_center_id,return_date,reason,total_amount,net_amount,vat_amount,total_cost,payment_method,status,created_by,company_id)
                VALUES ({','.join([p] * 14)}) RETURNING id""", tuple(common_return))
            return_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"""INSERT INTO sales_returns (return_number,sale_id,customer_id,cost_center_id,return_date,reason,total_amount,net_amount,vat_amount,total_cost,payment_method,status,created_by,company_id)
                VALUES ({','.join([p] * 14)})""", tuple(common_return))
            return_id = cursor.lastrowid
        if _idem_reserved:
            cursor.execute(f"UPDATE idempotency_keys SET entity_id = {p} WHERE company_id = {p} AND idem_key = {p} AND entity_type = 'sales_return'", (return_id, current_user['company_id'], _idem_key))

        for line in return_lines:
            cursor.execute(f"""INSERT INTO sales_return_items (return_id,sale_item_id,line_type,item_id,recipe_id,quantity,unit_price,unit_cost,total_price,total_cost,net_amount,vat_amount)
                VALUES ({','.join([p] * 12)})""",
                (return_id, line['sale_item_id'], line['line_type'], line['item_id'], line['recipe_id'], line['quantity'],
                 line['unit_price'], line['unit_cost'], line['total_price'], line['total_cost'], line['net_amount'], line['vat_amount']))
            _restore_sales_return_stock(cursor, db_type, current_user, sale, line['original'], line['quantity'], return_id, return_number, return_date, original_inventory)

        cost_center_id = sale.get('cost_center_id')
        # Returns inherit the ORIGINAL sale's package allocation (if any) so
        # reversal journals mirror the sale journals center by center.
        cursor.execute(f"SELECT cost_center_id, percent FROM package_allocations WHERE sale_id = {p}", (sale_id,))
        _ret_allocs = [a for a in dict_fetchall(cursor, db_type) if a.get('cost_center_id') and float(a.get('percent') or 0) > 0]
        _ret_use = bool(_ret_allocs) and abs(sum(float(a.get('percent') or 0) for a in _ret_allocs) - 100) <= 0.01
        def _ret_parts(amount):
            if not _ret_use:
                return [(round(float(amount), 2), cost_center_id)]
            parts = []; remaining = round(float(amount), 2)
            for i, a in enumerate(_ret_allocs):
                if i == len(_ret_allocs) - 1:
                    amt = remaining
                else:
                    amt = round(float(amount) * float(a.get('percent') or 0) / 100.0, 2); remaining = round(remaining - amt, 2)
                parts.append((amt, a.get('cost_center_id')))
            return parts
        if return_total_amount > 0.005:
            source_account = _pos_debit_account(sale.get('payment_method') or 'cash')
            sale_reversal = []
            for _amt, _cc in _ret_parts(return_net_amount):
                if _amt > 0:
                    sale_reversal.append({'account_code': '4110', 'debit': _amt, 'credit': 0, 'cost_center_id': _cc, 'description': return_number})
            if return_vat_amount > 0.005:
                for _amt, _cc in _ret_parts(return_vat_amount):
                    if _amt > 0:
                        sale_reversal.append({'account_code': '2130', 'debit': _amt, 'credit': 0, 'cost_center_id': _cc, 'description': return_number})
            sale_reversal.append({'account_code': source_account, 'debit': 0, 'credit': round(return_total_amount, 2), 'cost_center_id': cost_center_id, 'description': return_number})
            _ret_jid = post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), return_date,
                         f"Sales return {return_number} - Credit note", 'sales_return', return_id, sale_reversal)
            # Mirror the return into the guest folio subledger when the original
            # room_charge sale was folio-linked (folio must stay open).
            if str(sale.get('payment_method') or '') == 'room_charge' and _ret_jid:
                _ofid = _folio_id_for_pos_sale(cursor, db_type, current_user['company_id'], sale_id)
                if _ofid:
                    _pp = _ph(db_type)
                    cursor.execute(f"SELECT status FROM hotel_folios WHERE id = {_pp} AND company_id = {_pp} LIMIT 1", (_ofid, current_user['company_id']))
                    _frow = dict_fetchone(cursor, db_type) or {}
                    if str(_frow.get('status') or '') == 'open':
                        _insert_pos_folio_item(cursor, db_type, current_user['company_id'], {'id': _ofid},
                                               f"Sales return {return_number}", return_net_amount, return_vat_amount,
                                               float(sale.get('vat_rate') or 0), _ret_jid, sign=-1)
        if return_total_cost > 0.005:
            cost_account = '5130' if sale.get('sale_type') in ('complimentary', 'staff_meal') else '5110'
            _cogs_lines = [{'account_code': '1310', 'debit': round(return_total_cost, 2), 'credit': 0, 'cost_center_id': cost_center_id, 'description': return_number}]
            for _amt, _cc in _ret_parts(return_total_cost):
                if _amt > 0:
                    _cogs_lines.append({'account_code': cost_account, 'debit': 0, 'credit': _amt, 'cost_center_id': _cc, 'description': return_number})
            post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), return_date,
                         f"Sales return COGS {return_number}", 'sales_return_cogs', return_id, _cogs_lines)
        _sales_return_audit = {'sale_id': sale_id, 'return_number': return_number, 'total_amount': return_total_amount,
                      'vat_amount': return_vat_amount, 'total_cost': return_total_cost, 'lines': len(return_lines)}
        if data.get('_document_reversal_transaction'):
            cursor.execute(
                f"INSERT INTO audit_log (user_id,username,action,entity,entity_id,before_json,after_json,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
                (current_user.get('id'), current_user.get('username'), 'sales_return', 'sales_return', return_id, None,
                 json.dumps(_sales_return_audit, default=str), current_user['company_id']))
        else:
            audit_insert(cursor, db_type, current_user, 'sales_return', 'sales_return', return_id, None, _sales_return_audit)
        if data.get('_document_reversal_transaction'):
            # Caller owns one transaction + will append document_reversals + audit + commit.
            pass
        else:
            conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': return_id, 'return_id': return_id, 'return_number': return_number,
                        'credit_note_number': return_number, 'credit_note': True, 'sale_id': sale_id,
                        'total_amount': return_total_amount, 'net_amount': return_net_amount, 'vat_amount': return_vat_amount,
                        'total_cost': return_total_cost, 'reason': reason, 'return_date': return_date})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر تسجيل المرتجع بدون تغيير المخزون أو القيود.')}), 400


@app.route('/api/sales-returns', methods=['GET'])
@token_required
def get_sales_returns(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT sr.*, ps.sale_number, ps.sale_date, c.name_ar AS customer_name, cc.name_ar AS center_name
        FROM sales_returns sr JOIN pos_sales ps ON ps.id = sr.sale_id
        LEFT JOIN customers c ON c.id = sr.customer_id LEFT JOIN cost_centers cc ON cc.id = sr.cost_center_id
        WHERE sr.company_id = {p} ORDER BY sr.id DESC""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type)
    return_ids = [r['id'] for r in rows if r.get('id') is not None]
    items_by_return = {}
    if return_ids:
        marks = ','.join([p] * len(return_ids))
        cursor.execute(f"SELECT * FROM sales_return_items WHERE return_id IN ({marks}) ORDER BY id", tuple(return_ids))
        for item in dict_fetchall(cursor, db_type):
            items_by_return.setdefault(item.get('return_id'), []).append(item)
    for row in rows:
        row['items'] = items_by_return.get(row.get('id'), [])
        row['credit_note'] = True
        row['credit_note_number'] = row.get('return_number')
        for key in ('total_amount','net_amount','vat_amount','total_cost'):
            row[key] = round(float(row.get(key) or 0), 2)
    cursor.close()
    return jsonify({'success': True, 'sales_returns': rows, 'returns': rows, 'credit_notes': rows})


@app.route('/api/sales-returns', methods=['POST'])
@app.route('/api/pos-sales/<int:sale_id>/returns', methods=['POST'])
@require_roles('admin', 'store_keeper', 'cost_controller', 'executive_chef', 'general_manager')
def add_sales_return(current_user, sale_id=None):
    """Partial/full sales return + credit note + inventory + reverse journal."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب فارغ أو غير صالح.'}), 400
    if sale_id is None:
        sale_id = data.get('sale_id') or data.get('pos_sale_id') or data.get('original_sale_id')
    return _process_sales_return(current_user, sale_id, data)


@app.route('/api/internal-transfers', methods=['GET'])
@token_required
def get_internal_transfers(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM internal_transfers WHERE company_id = {p} ORDER BY id DESC", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'transfers': rows})

@app.route('/api/internal-transfers', methods=['POST'])
@require_roles('admin', 'store_keeper', 'executive_chef')
def add_internal_transfer(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    transfer_number = data.get('transfer_number') or (_unique_number('TR'))
    try:
        item = get_item_cost_row(cursor, db_type, data.get('item_id'))
        if not item:
            return jsonify({'success': False, 'message': 'Item not found'}), 400
        qty = float(data.get('quantity', 0) or 0)
        if qty <= 0:
            return jsonify({'success': False, 'message': 'كمية التحويل يجب أن تكون أكبر من صفر.'}), 400
        unit_cost = float(item.get('current_cost') or 0)
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO internal_transfers (transfer_number,item_id,quantity,from_store_id,to_store_id,from_center_id,to_center_id,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (transfer_number, item['id'], qty, data.get('from_store_id'), data.get('to_store_id'), data.get('from_center_id'), data.get('to_center_id'), data.get('notes',''), current_user['company_id']))
            tid = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO internal_transfers (transfer_number,item_id,quantity,from_store_id,to_store_id,from_center_id,to_center_id,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (transfer_number, item['id'], qty, data.get('from_store_id'), data.get('to_store_id'), data.get('from_center_id'), data.get('to_center_id'), data.get('notes',''), current_user['company_id']))
            tid = cursor.lastrowid
        record_movement(cursor, db_type, current_user['company_id'], item['id'], 'out', qty, unit_cost,
                        store_id=data.get('from_store_id'), cost_center_id=data.get('from_center_id'),
                        reference_type='internal_transfer', reference_id=tid, notes=transfer_number)
        record_movement(cursor, db_type, current_user['company_id'], item['id'], 'in', qty, unit_cost,
                        store_id=data.get('to_store_id'), cost_center_id=data.get('to_center_id'),
                        reference_type='internal_transfer', reference_id=tid, notes=transfer_number)
        audit_insert(cursor, db_type, current_user, 'create', 'internal_transfer', tid, None,
                     {'transfer_number': transfer_number, 'item_id': item['id'], 'quantity': qty,
                      'from_store_id': data.get('from_store_id'), 'to_store_id': data.get('to_store_id'),
                      'from_center_id': data.get('from_center_id'), 'to_center_id': data.get('to_center_id'),
                      'notes': data.get('notes', '')})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': tid, 'transfer_number': transfer_number})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/accommodation-units', methods=['GET'])
@token_required
def get_accommodation_units(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT u.*, cc.name_ar AS center_name FROM accommodation_units u
        LEFT JOIN cost_centers cc ON u.cost_center_id = cc.id WHERE u.company_id = {p} ORDER BY u.id""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'units': rows})

@app.route('/api/accommodation-units', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def add_accommodation_unit(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO accommodation_units (code,name_ar,unit_type,cost_center_id,capacity,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('code'), data.get('name_ar'), data.get('unit_type',''), data.get('cost_center_id'), int(data.get('capacity',2)), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO accommodation_units (code,name_ar,unit_type,cost_center_id,capacity,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                           (data.get('code'), data.get('name_ar'), data.get('unit_type',''), data.get('cost_center_id'), int(data.get('capacity',2)), current_user['company_id']))
            new_id = cursor.lastrowid
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/occupancy', methods=['GET'])
@token_required
def get_occupancy(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT o.*, u.code AS unit_code, u.name_ar AS unit_name, u.unit_type FROM occupancy_records o
        LEFT JOIN accommodation_units u ON o.unit_id = u.id WHERE o.company_id = {p} ORDER BY o.record_date DESC LIMIT 200""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'occupancy': rows})

@app.route('/api/occupancy', methods=['POST'])
@token_required
def add_occupancy(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if not data.get('unit_id'):
        cursor.close()
        return jsonify({'success': False, 'message': 'اختر الوحدة السكنية أولًا — لا يمكن تسجيل إشغال بدون وحدة'}), 400
    # record_date is mandatory: reject empty/invalid dates up front with a
    # clear message instead of a generic DB error ('' fails on Postgres).
    _rec_date_raw = str(data.get('record_date') or '').strip()[:10]
    try:
        datetime.date.fromisoformat(_rec_date_raw)
    except Exception:
        cursor.close()
        return jsonify({'success': False, 'message': 'تاريخ الإشغال إلزامي — اختر تاريخًا صحيحًا قبل التسجيل.'}), 400
    cursor.execute(f"SELECT id FROM accommodation_units WHERE id = {p} AND company_id = {p} LIMIT 1", (data.get('unit_id'), current_user['company_id']))
    if not cursor.fetchone():
        cursor.close()
        return jsonify({'success': False, 'message': 'الوحدة السكنية غير موجودة — اختر وحدة من القائمة'}), 400
    _nights = float(data.get('occupied_nights', 0) or 0)
    _rec_raw = data.get('record_date')
    if _rec_raw and _nights > 0:
        try:
            _new_start = datetime.date.fromisoformat(str(_rec_raw)[:10]).toordinal()
        except Exception:
            _new_start = None
        if _new_start is not None:
            _new_end = _new_start + _nights
            cursor.execute(f"SELECT record_date, occupied_nights FROM occupancy_records WHERE unit_id = {p} AND company_id = {p}", (data.get('unit_id'), current_user['company_id']))
            for _ex in dict_fetchall(cursor, db_type):
                try:
                    _ex_start = datetime.date.fromisoformat(str(_ex.get('record_date'))[:10]).toordinal()
                except Exception:
                    continue
                _ex_nights = float(_ex.get('occupied_nights') or 0)
                if _ex_nights <= 0:
                    continue
                if _ex_start < _new_end and _new_start < _ex_start + _ex_nights:
                    cursor.close()
                    return jsonify({'success': False, 'message': 'الوحدة محجوزة في هذا التاريخ — يوجد إشغال متداخل مع الحجز المطلوب'}), 400
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO occupancy_records (unit_id,record_date,occupied_nights,guests,company_id) VALUES ({p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('unit_id'), _rec_date_raw, float(data.get('occupied_nights',0) or 0), int(data.get('guests',0) or 0), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO occupancy_records (unit_id,record_date,occupied_nights,guests,company_id) VALUES ({p},{p},{p},{p},{p})",
                           (data.get('unit_id'), _rec_date_raw, float(data.get('occupied_nights',0) or 0), int(data.get('guests',0) or 0), current_user['company_id']))
            new_id = cursor.lastrowid
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

def _date_where(col, from_date, to_date, db_type, params):
    if from_date:
        col_sql = f"substr(CAST({col} AS TEXT),1,10)" if db_type != 'postgres' else f"to_char({col},'YYYY-MM-DD')"
        return f" AND {col_sql} >= {_ph(db_type)}", params + [from_date]
    return "", params

@app.route('/api/reports/flash', methods=['GET'])
@token_required
def flash_report(current_user):
    _day = _parse_iso_date(request.args.get('date')) or _today_riyadh()
    date_q = _day.isoformat()
    _next_day = (_day + datetime.timedelta(days=1)).isoformat()
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    # One grouped query for the whole day (sales + item costs joined in SQL,
    # raw-column date range so idx_pos_sales_company_date applies) instead of
    # fetching every sale and then batch-fetching its items.
    cursor.execute(f"""SELECT ps.cost_center_id, cc.name_ar AS center_name, ps.sale_type,
        COALESCE(SUM(CASE WHEN COALESCE(ps.net_amount,0) > 0 THEN ps.net_amount
                          ELSE COALESCE(ps.total_amount,0) - COALESCE(ps.vat_amount,0) END),0) AS net_revenue,
        COALESCE(SUM(psi.total_cost),0) AS sale_cost
        FROM pos_sales ps
        LEFT JOIN cost_centers cc ON ps.cost_center_id = cc.id
        LEFT JOIN pos_sale_items psi ON psi.sale_id = ps.id
        WHERE ps.company_id = {p} AND ps.sale_date >= {p} AND ps.sale_date < {p}
        GROUP BY ps.cost_center_id, cc.name_ar, ps.sale_type""", (current_user['company_id'], date_q, _next_day))
    _agg_rows = dict_fetchall(cursor, db_type)
    by_center = {}
    fb_revenue = 0.0; fb_cost = 0.0; comp_cost = 0.0; staff_cost = 0.0
    total_revenue = 0.0; total_cost = 0.0
    for s in _agg_rows:
        cst = float(s.get('sale_cost') or 0)
        rev = float(s.get('net_revenue') or 0)
        key = s.get('center_name') or f"Center {s.get('cost_center_id')}"
        b = by_center.setdefault(key, {'center': key, 'revenue': 0.0, 'cost': 0.0})
        b['cost'] += cst
        if s.get('sale_type') == 'complimentary':
            comp_cost += cst
        elif s.get('sale_type') == 'staff_meal':
            staff_cost += cst
        else:
            b['revenue'] += rev; total_revenue += rev
            if s.get('sale_type') in ('food', 'beverage'):
                fb_revenue += rev; fb_cost += cst
        total_cost += cst
    # Subtract sales returns / credit notes in their return period.
    cursor.execute(f"""SELECT sr.cost_center_id, cc.name_ar AS center_name, ps.sale_type,
        COALESCE(SUM(sr.net_amount),0) AS revenue_return, COALESCE(SUM(sr.total_cost),0) AS cost_return
        FROM sales_returns sr JOIN pos_sales ps ON ps.id = sr.sale_id LEFT JOIN cost_centers cc ON sr.cost_center_id = cc.id
        WHERE sr.company_id = {p} AND sr.return_date >= {p} AND sr.return_date < {p}
        GROUP BY sr.cost_center_id, cc.name_ar, ps.sale_type""", (current_user['company_id'], date_q, _next_day))
    for s in dict_fetchall(cursor, db_type):
        rev_ret = float(s.get('revenue_return') or 0); cost_ret = float(s.get('cost_return') or 0)
        key = s.get('center_name') or f"Center {s.get('cost_center_id')}"
        b = by_center.setdefault(key, {'center': key, 'revenue': 0.0, 'cost': 0.0})
        b['cost'] -= cost_ret; total_cost -= cost_ret
        if s.get('sale_type') == 'complimentary':
            comp_cost -= cost_ret
        elif s.get('sale_type') == 'staff_meal':
            staff_cost -= cost_ret
        else:
            b['revenue'] -= rev_ret; total_revenue -= rev_ret
            if s.get('sale_type') in ('food', 'beverage'):
                fb_revenue -= rev_ret; fb_cost -= cost_ret
    cursor.execute(f"""SELECT cc.name_ar AS center_name, COALESCE(SUM(ce.amount),0) AS amt FROM cost_entries ce
        LEFT JOIN cost_centers cc ON ce.cost_center_id = cc.id
        WHERE ce.company_id = {p} AND ce.entry_date >= {p} AND ce.entry_date < {p} GROUP BY cc.name_ar""", (current_user['company_id'], date_q, _next_day))
    direct_expenses = dict_fetchall(cursor, db_type)
    # Spoilage for the day from the GL (same source as the departmental P&L; includes deleted-item write-offs)
    _sp_by_center = _spoilage_by_center(cursor, db_type, current_user['company_id'], date_q, date_q)
    _cc_names = {}
    _sp_center_ids = [cid for cid in _sp_by_center.keys() if cid is not None]
    if _sp_center_ids:
        _marks = ','.join([p] * len(_sp_center_ids))
        cursor.execute(f"SELECT id, name_ar FROM cost_centers WHERE company_id = {p} AND id IN ({_marks})", tuple([current_user['company_id']] + _sp_center_ids))
        for _r in dict_fetchall(cursor, db_type):
            _cc_names[_r['id']] = _r['name_ar']
    spoilage_total = sum(_sp_by_center.values())
    for _cid, _amt in _sp_by_center.items():
        _k = _cc_names.get(_cid) or 'بدون مركز'
        _b = by_center.setdefault(_k, {'center': _k, 'revenue': 0.0, 'cost': 0.0})
        _b['cost'] += float(_amt or 0)
    cursor.close()
    return jsonify({'date': date_q, 'by_center': list(by_center.values()), 'total_revenue': round(total_revenue, 2),
                    'theoretical_cost': round(total_cost, 2), 'food_cost_pct': round((fb_cost / fb_revenue * 100) if fb_revenue else 0, 2),
                    'complimentary_cost': round(comp_cost, 2), 'staff_meal_cost': round(staff_cost, 2),
                    'spoilage_cost': round(spoilage_total, 2),
                    'direct_expenses': direct_expenses})

@app.route('/api/reports/variance', methods=['GET'])
@token_required
def variance_report(current_user):
    from_date = request.args.get('from') or ''
    to_date = request.args.get('to') or ''
    counts_q = request.args.get('counts') or ''
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    # Theoretical (gross) consumption from recipe POS sales — quantities are
    # aggregated per recipe in SQL, then each recipe is exploded only once.
    theoretical = {}
    _from_d = _parse_iso_date(from_date); _to_d = _parse_iso_date(to_date)
    _to_excl = (_to_d + datetime.timedelta(days=1)).isoformat() if _to_d else None
    q = f"SELECT psi.recipe_id, COALESCE(SUM(psi.quantity),0) AS quantity FROM pos_sale_items psi JOIN pos_sales ps ON psi.sale_id = ps.id WHERE ps.company_id = {p} AND psi.recipe_id IS NOT NULL"
    params = [current_user['company_id']]
    if _from_d:
        q += f" AND ps.sale_date >= {p}"; params.append(_from_d.isoformat())
    if _to_excl:
        q += f" AND ps.sale_date < {p}"; params.append(_to_excl)
    q += " GROUP BY psi.recipe_id"
    cursor.execute(q, tuple(params))
    _explosion_cache = {}
    for row in dict_fetchall(cursor, db_type):
        _rid = row['recipe_id']
        if _rid not in _explosion_cache:
            _, _explosion_cache[_rid] = compute_recipe_cost(cursor, db_type, _rid)
        for iid, gq in _explosion_cache[_rid].items():
            theoretical[iid] = theoretical.get(iid, 0) + gq * float(row['quantity'] or 0)
    # Actual consumption = independent kitchen/manual issues only. POS-driven
    # deductions (pos_recipe ingredients + pos_sale retail lines) are the same
    # consumption already counted as theoretical from sales, so including them
    # here double-counts (tour found actual=3 vs 2 manual issues). Spoilage is
    # reported separately too. Breakdown quantities are returned per item so
    # every unit's source is visible: issued = actual + sales deductions + spoilage.
    def _out_qty_by_item(ref_types):
        marks = ','.join([p] * len(ref_types))
        qq = f"""SELECT im.item_id, COALESCE(SUM(im.quantity),0) AS qty FROM inventory_movements im
            WHERE im.company_id = {p} AND im.movement_type = 'out' AND im.reference_type IN ({marks})"""
        pp = [current_user['company_id']] + list(ref_types)
        if _from_d:
            qq += f" AND im.movement_date >= {p}"; pp.append(_from_d.isoformat())
        if _to_excl:
            qq += f" AND im.movement_date < {p}"; pp.append(_to_excl)
        qq += " GROUP BY im.item_id"
        cursor.execute(qq, tuple(pp))
        return {r['item_id']: float(r['qty'] or 0) for r in dict_fetchall(cursor, db_type)}
    q2 = f"""SELECT im.item_id, COALESCE(SUM(im.quantity),0) AS qty FROM inventory_movements im
        WHERE im.company_id = {p} AND im.movement_type = 'out' AND COALESCE(im.reference_type,'') NOT IN ('spoilage','pos_sale','pos_recipe')"""
    params2 = [current_user['company_id']]
    if _from_d:
        q2 += f" AND im.movement_date >= {p}"; params2.append(_from_d.isoformat())
    if _to_excl:
        q2 += f" AND im.movement_date < {p}"; params2.append(_to_excl)
    q2 += " GROUP BY im.item_id"
    cursor.execute(q2, tuple(params2))
    actual = {r['item_id']: float(r['qty'] or 0) for r in dict_fetchall(cursor, db_type)}
    sales_deductions = _out_qty_by_item(('pos_recipe', 'pos_sale'))
    spoilage_qtys = _out_qty_by_item(('spoilage',))
    physical = {}
    for part in counts_q.split(','):
        if ':' in part:
            k, v = part.split(':', 1)
            try:
                physical[int(k)] = float(v)
            except Exception:
                pass
    rows = []
    _all_item_ids = list(set(list(theoretical.keys()) + list(actual.keys()) + list(sales_deductions.keys()) + list(spoilage_qtys.keys()) + list(physical.keys())))
    _items_by_id = {}
    if _all_item_ids:
        _marks = ','.join([p] * len(_all_item_ids))
        cursor.execute(f"SELECT * FROM items WHERE id IN ({_marks}) AND company_id = {p}", tuple(_all_item_ids + [current_user['company_id']]))
        _items_by_id = {r['id']: r for r in dict_fetchall(cursor, db_type)}
    for iid in _all_item_ids:
        item = _items_by_id.get(iid)
        if not item:
            continue
        th = theoretical.get(iid, 0.0); ac = actual.get(iid, 0.0)
        cost = float(item.get('current_cost') or 0)
        row = {'item_id': iid, 'sku': item.get('sku'), 'item_name': item.get('name_ar'),
               'theoretical_qty': round(th, 3), 'actual_qty': round(ac, 3),
               'sales_deduction_qty': round(float(sales_deductions.get(iid, 0) or 0), 3),
               'spoilage_qty': round(float(spoilage_qtys.get(iid, 0) or 0), 3),
               'variance_qty': round(ac - th, 3), 'variance_value': round((ac - th) * cost, 2),
               'physical_qty': physical.get(iid), 'book_stock': float(item.get('current_stock') or 0)}
        if iid in physical:
            row['stock_variance'] = round(physical[iid] - row['book_stock'], 3)
        rows.append(row)
    rows.sort(key=lambda r: abs(r['variance_value']), reverse=True)
    cursor.close()
    return jsonify({'from': from_date, 'to': to_date, 'variance': rows})

@app.route('/api/reports/cpor', methods=['GET'])
@token_required
def cpor_report(current_user):
    from_date = request.args.get('from') or ''
    to_date = request.args.get('to') or ''
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    _from_d = _parse_iso_date(from_date); _to_d = _parse_iso_date(to_date)
    _to_excl = (_to_d + datetime.timedelta(days=1)).isoformat() if _to_d else None
    _oq = f"""SELECT cc.id AS center_id, cc.name_ar AS center_name, COALESCE(SUM(o.occupied_nights),0) AS nights
        FROM occupancy_records o JOIN accommodation_units u ON o.unit_id = u.id
        LEFT JOIN cost_centers cc ON u.cost_center_id = cc.id WHERE o.company_id = {p}"""
    _op = [current_user['company_id']]
    if _from_d:
        _oq += f" AND o.record_date >= {p}"; _op.append(_from_d.isoformat())
    if _to_excl:
        _oq += f" AND o.record_date < {p}"; _op.append(_to_excl)
    _oq += " GROUP BY cc.id, cc.name_ar"
    cursor.execute(_oq, tuple(_op))
    nights_by_center = {r['center_id']: float(r['nights'] or 0) for r in dict_fetchall(cursor, db_type)}
    cursor.execute(f"SELECT id, name_ar FROM cost_centers WHERE company_id = {p}", (current_user['company_id'],))
    centers = dict_fetchall(cursor, db_type)
    # CPOR is housing-only: restrict to centers that actually have accommodation units
    # (or recorded occupancy), so operating centers like the bazaar never appear here.
    cursor.execute(f"SELECT DISTINCT cost_center_id FROM accommodation_units WHERE company_id = {p} AND cost_center_id IS NOT NULL", (current_user['company_id'],))
    housing_ids = {(r.get('cost_center_id') if isinstance(r, dict) else r[0]) for r in dict_fetchall(cursor, db_type)}
    allowed_ids = housing_ids | set(nights_by_center.keys())
    if allowed_ids:
        centers = [c for c in centers if c['id'] in allowed_ids]
    # Batched per-center totals (2 grouped queries instead of 2 per center).
    entry_costs = {}; issue_costs = {}
    _allowed_list = [c['id'] for c in centers]
    if _allowed_list:
        _marks = ','.join([p] * len(_allowed_list))
        _q = f"SELECT cost_center_id, COALESCE(SUM(amount),0) AS amt FROM cost_entries WHERE company_id = {p} AND cost_center_id IN ({_marks})"
        _prm = [current_user['company_id']] + _allowed_list
        if _from_d:
            _q += f" AND entry_date >= {p}"; _prm.append(_from_d.isoformat())
        if _to_excl:
            _q += f" AND entry_date < {p}"; _prm.append(_to_excl)
        _q += " GROUP BY cost_center_id"
        cursor.execute(_q, tuple(_prm))
        entry_costs = {r['cost_center_id']: float(r['amt'] or 0) for r in dict_fetchall(cursor, db_type)}
        _q2 = f"SELECT cost_center_id, COALESCE(SUM(total_cost),0) AS amt FROM inventory_movements WHERE company_id = {p} AND movement_type='out' AND cost_center_id IN ({_marks})"
        _prm2 = [current_user['company_id']] + _allowed_list
        if _from_d:
            _q2 += f" AND movement_date >= {p}"; _prm2.append(_from_d.isoformat())
        if _to_excl:
            _q2 += f" AND movement_date < {p}"; _prm2.append(_to_excl)
        _q2 += " GROUP BY cost_center_id"
        cursor.execute(_q2, tuple(_prm2))
        issue_costs = {r['cost_center_id']: float(r['amt'] or 0) for r in dict_fetchall(cursor, db_type)}
    rows = []
    for c in centers:
        cid = c['id']
        entry_cost = float(entry_costs.get(cid, 0) or 0)
        issue_cost = float(issue_costs.get(cid, 0) or 0)
        nights = nights_by_center.get(cid, 0)
        total = entry_cost + issue_cost
        if nights > 0 or total > 0:
            rows.append({'center_id': cid, 'center_name': c['name_ar'], 'occupied_nights': nights,
                         'direct_costs': round(entry_cost, 2), 'issue_costs': round(issue_cost, 2),
                         'total_cost': round(total, 2), 'cpor': round(total / nights, 2) if nights else None})
    cursor.close()
    return jsonify({'from': from_date, 'to': to_date, 'cpor': rows})

@app.route('/api/reports/departmental-pl', methods=['GET'])
@token_required
def departmental_pl(current_user):
    from_date = request.args.get('from') or ''
    to_date = request.args.get('to') or ''
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM cost_centers WHERE company_id = {p}", (current_user['company_id'],))
    centers = dict_fetchall(cursor, db_type)
    # Raw-column ranges (from inclusive, to exclusive) so date indexes apply.
    _from_d = _parse_iso_date(from_date); _to_d = _parse_iso_date(to_date)
    _to_excl = (_to_d + datetime.timedelta(days=1)).isoformat() if _to_d else None
    revenue = {}; cogs = {}; comp_costs = {}
    q = f"SELECT * FROM pos_sales ps WHERE ps.company_id = {p}"
    params = [current_user['company_id']]
    if _from_d:
        q += f" AND ps.sale_date >= {p}"; params.append(_from_d.isoformat())
    if _to_excl:
        q += f" AND ps.sale_date < {p}"; params.append(_to_excl)
    cursor.execute(q, tuple(params))
    sales = dict_fetchall(cursor, db_type)
    sale_ids = [s['id'] for s in sales if s.get('id') is not None]
    cost_by_sale = {}
    allocations_by_sale = {}
    if sale_ids:
        marks = ','.join([p] * len(sale_ids))
        cursor.execute(f"SELECT sale_id, COALESCE(SUM(total_cost),0) AS tc FROM pos_sale_items WHERE sale_id IN ({marks}) GROUP BY sale_id", tuple(sale_ids))
        for _c in dict_fetchall(cursor, db_type):
            cost_by_sale[_c.get('sale_id')] = float(_c.get('tc') or 0)
        package_ids = [s['id'] for s in sales if s.get('id') is not None]  # any sale may carry allocations
        if package_ids:
            pmarks = ','.join([p] * len(package_ids))
            cursor.execute(f"SELECT sale_id, cost_center_id, percent FROM package_allocations WHERE sale_id IN ({pmarks})", tuple(package_ids))
            for a in dict_fetchall(cursor, db_type):
                allocations_by_sale.setdefault(a.get('sale_id'), []).append(a)
    for s in sales:
        amt = _sale_net_amount(s)
        sale_cost = cost_by_sale.get(s.get('id'), 0.0)
        if s.get('sale_type') in ('complimentary', 'staff_meal'):
            if s.get('cost_center_id'):
                comp_costs[s['cost_center_id']] = comp_costs.get(s['cost_center_id'], 0) + sale_cost
            continue
        if allocations_by_sale.get(s.get('id')):
            for a in allocations_by_sale[s.get('id')]:
                revenue[a['cost_center_id']] = revenue.get(a['cost_center_id'], 0) + amt * float(a.get('percent') or 0) / 100.0
        elif s.get('cost_center_id'):
            revenue[s['cost_center_id']] = revenue.get(s['cost_center_id'], 0) + amt
        if allocations_by_sale.get(s.get('id')):
            for a in allocations_by_sale[s.get('id')]:
                cogs[a['cost_center_id']] = cogs.get(a['cost_center_id'], 0) + sale_cost * float(a.get('percent') or 0) / 100.0
        elif s.get('cost_center_id'):
            cogs[s['cost_center_id']] = cogs.get(s['cost_center_id'], 0) + sale_cost
    # Credit notes / sales returns reduce revenue + COGS in the return period.
    # Returns of allocated package sales inherit the ORIGINAL sale's allocation
    # (same percentages as the sale journals), not the single return center.
    return_q = f"""SELECT sr.id, sr.sale_id, sr.cost_center_id, sr.net_amount, sr.total_cost
        FROM sales_returns sr JOIN pos_sales ps ON ps.id = sr.sale_id
        WHERE sr.company_id = {p} AND sr.cost_center_id IS NOT NULL AND ps.sale_type NOT IN ('complimentary','staff_meal')"""
    return_params = [current_user['company_id']]
    if _from_d:
        return_q += f" AND sr.return_date >= {p}"; return_params.append(_from_d.isoformat())
    if _to_excl:
        return_q += f" AND sr.return_date < {p}"; return_params.append(_to_excl)
    cursor.execute(return_q, tuple(return_params))
    _ret_rows = dict_fetchall(cursor, db_type)
    _ret_allocs = {}
    _ret_sale_ids = sorted({r.get('sale_id') for r in _ret_rows if r.get('sale_id') is not None})
    if _ret_sale_ids:
        _rmarks = ','.join([p] * len(_ret_sale_ids))
        cursor.execute(f"SELECT sale_id, cost_center_id, percent FROM package_allocations WHERE sale_id IN ({_rmarks})", tuple(_ret_sale_ids))
        for _a in dict_fetchall(cursor, db_type):
            _ret_allocs.setdefault(_a.get('sale_id'), []).append(_a)
    for r in _ret_rows:
        _allocs_r = _ret_allocs.get(r.get('sale_id')) or []
        _use_r = bool(_allocs_r) and abs(sum(float(a.get('percent') or 0) for a in _allocs_r) - 100) <= 0.01
        if _use_r:
            for a in _allocs_r:
                _cid = a.get('cost_center_id'); _pct = float(a.get('percent') or 0) / 100.0
                revenue[_cid] = revenue.get(_cid, 0) - float(r.get('net_amount') or 0) * _pct
                cogs[_cid] = cogs.get(_cid, 0) - float(r.get('total_cost') or 0) * _pct
        else:
            cid = r.get('cost_center_id')
            revenue[cid] = revenue.get(cid, 0) - float(r.get('net_amount') or 0)
            cogs[cid] = cogs.get(cid, 0) - float(r.get('total_cost') or 0)
    # Complimentary/staff returns affect cost, not revenue. They carry
    # net_amount=0 but need their original cost bucket corrected rather than COGS.
    return_comp_q = f"""SELECT sr.cost_center_id, COALESCE(SUM(sr.total_cost),0) AS cost_return
        FROM sales_returns sr JOIN pos_sales ps ON ps.id = sr.sale_id
        WHERE sr.company_id = {p} AND sr.cost_center_id IS NOT NULL AND ps.sale_type IN ('complimentary','staff_meal')"""
    return_comp_params = [current_user['company_id']]
    if _from_d:
        return_comp_q += f" AND sr.return_date >= {p}"; return_comp_params.append(_from_d.isoformat())
    if _to_excl:
        return_comp_q += f" AND sr.return_date < {p}"; return_comp_params.append(_to_excl)
    return_comp_q += " GROUP BY sr.cost_center_id"
    cursor.execute(return_comp_q, tuple(return_comp_params))
    for r in dict_fetchall(cursor, db_type):
        cid = r.get('cost_center_id')
        comp_costs[cid] = comp_costs.get(cid, 0) - float(r.get('cost_return') or 0)
    direct = {}
    q2 = f"SELECT ce.cost_center_id, COALESCE(SUM(ce.amount),0) AS amt FROM cost_entries ce WHERE ce.company_id = {p} AND ce.cost_center_id IS NOT NULL"
    prm2 = [current_user['company_id']]
    if _from_d:
        q2 += f" AND ce.entry_date >= {p}"; prm2.append(_from_d.isoformat())
    if _to_excl:
        q2 += f" AND ce.entry_date < {p}"; prm2.append(_to_excl)
    q2 += " GROUP BY ce.cost_center_id"
    cursor.execute(q2, tuple(prm2))
    for r in dict_fetchall(cursor, db_type):
        direct[r['cost_center_id']] = float(r['amt'] or 0)
    # Breakdown of direct_costs (entries + petty + POS COGS) so a combined
    # figure like 20 (=10 cost entry + 10 COGS) is never a mystery number.
    entry_costs_map = dict(direct)
    petty_costs_map = {}
    # Petty-cash expenses are posted directly to GL 5130 (not duplicated in cost_entries).
    petty_q = f"""SELECT jl.cost_center_id, COALESCE(SUM(jl.debit - jl.credit),0) AS amt
        FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
        JOIN chart_of_accounts a ON a.id = jl.account_id
        WHERE je.company_id = {p} AND a.code = '5130' AND je.reference_type = 'petty_cash'
        AND jl.cost_center_id IS NOT NULL"""
    petty_params = [current_user['company_id']]
    if _from_d:
        petty_q += f" AND je.entry_date >= {p}"; petty_params.append(_from_d.isoformat())
    if _to_excl:
        petty_q += f" AND je.entry_date < {p}"; petty_params.append(_to_excl)
    petty_q += " GROUP BY jl.cost_center_id"
    cursor.execute(petty_q, tuple(petty_params))
    for r in dict_fetchall(cursor, db_type):
        petty_costs_map[r['cost_center_id']] = float(r['amt'] or 0)
        direct[r['cost_center_id']] = direct.get(r['cost_center_id'], 0) + float(r['amt'] or 0)
    # Spoilage expense per center: same GL source as the flash report (includes deleted-item write-offs)
    spoilage_costs = _spoilage_by_center(cursor, db_type, current_user['company_id'], from_date, to_date)
    service_pool = sum(direct.get(c['id'], 0) for c in centers if c.get('center_type') == 'service')
    profit_centers = [c for c in centers if c.get('center_type') == 'profit']
    total_hc = sum(float(c.get('headcount') or 0) for c in profit_centers) or 1
    rows = []
    for c in profit_centers:
        cid = c['id']
        allocated = service_pool * float(c.get('headcount') or 0) / total_hc
        rev = revenue.get(cid, 0)
        dc = direct.get(cid, 0) + cogs.get(cid, 0)
        comp_c = comp_costs.get(cid, 0)
        sp_c = spoilage_costs.get(cid, 0)
        rows.append({'center_id': cid, 'center_name': c['name_ar'], 'revenue': round(rev, 2),
                     'direct_costs': round(dc, 2),
                     'entry_costs': round(float(entry_costs_map.get(cid, 0) or 0), 2),
                     'petty_costs': round(float(petty_costs_map.get(cid, 0) or 0), 2),
                     'cogs_costs': round(float(cogs.get(cid, 0) or 0), 2),
                     'complimentary_staff_cost': round(comp_c, 2),
                     'spoilage_cost': round(sp_c, 2),
                     'allocated_overhead': round(allocated, 2),
                     'net_profit': round(rev - dc - comp_c - sp_c - allocated, 2)})
    cursor.close()
    return jsonify({'from': from_date, 'to': to_date, 'service_pool': round(service_pool, 2), 'departmental_pl': rows,
                    'spoilage_total': round(sum(spoilage_costs.values()), 2),
                    'spoilage_not_in_profit_centers': round(sum(spoilage_costs.values()) - sum(spoilage_costs.get(c['id'], 0) for c in profit_centers), 2)})

@app.route('/api/inventory/stock-card/<int:item_id>', methods=['GET'])
@token_required
def stock_card(current_user, item_id):
    store_id = request.args.get('store_id')
    from_date = request.args.get('from') or ''
    to_date = request.args.get('to') or ''
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    item = get_item_cost_row(cursor, db_type, item_id)
    if not item or str(item.get('company_id')) != str(current_user['company_id']):
        return jsonify({'success': False, 'message': 'Item not found'}), 404
    q = f"SELECT * FROM inventory_movements WHERE company_id = {p} AND item_id = {p}"
    params = [current_user['company_id'], item_id]
    if store_id:
        q += f" AND store_id = {p}"; params.append(int(store_id))
    mdate = "to_char(movement_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(movement_date AS TEXT),1,10)"
    if from_date:
        q += f" AND {mdate} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {mdate} <= {p}"; params.append(to_date)
    q += " ORDER BY id ASC"
    cursor.execute(q, tuple(params))
    movements = dict_fetchall(cursor, db_type)
    balance_qty = 0.0; avg = float(item.get('standard_cost') or item.get('current_cost') or 0)
    rows = []
    for m in movements:
        qty = float(m.get('quantity') or 0)
        mtype = m.get('movement_type')
        if mtype == 'in':
            avg = float(m.get('unit_cost') or avg)
            balance_qty += qty
            rows.append({**m, 'qty_in': qty, 'qty_out': 0, 'balance_qty': round(balance_qty, 3), 'avg_cost': round(avg, 4), 'balance_value': round(balance_qty * avg, 2)})
        elif mtype == 'out':
            balance_qty -= qty
            rows.append({**m, 'qty_in': 0, 'qty_out': qty, 'balance_qty': round(balance_qty, 3), 'avg_cost': round(avg, 4), 'balance_value': round(balance_qty * avg, 2)})
        else:
            balance_qty += qty
            rows.append({**m, 'qty_in': qty if qty > 0 else 0, 'qty_out': -qty if qty < 0 else 0, 'balance_qty': round(balance_qty, 3), 'avg_cost': round(avg, 4), 'balance_value': round(balance_qty * avg, 2)})
    cursor.close()
    return jsonify({'item': {'id': item['id'], 'sku': item.get('sku'), 'name_ar': item.get('name_ar')}, 'stock_card': rows, 'current_stock': float(item.get('current_stock') or 0)})

# ============================================================
# TOURISM: EXCEL IMPORT / EXPORT
# ============================================================
def _clean_cell(v):
    # openpyxl cannot write Decimal/datetime objects (PostgreSQL returns them) - normalize to float/str
    from decimal import Decimal as _Dec
    if isinstance(v, bool):
        return 'نعم' if v else 'لا'
    if isinstance(v, _Dec):
        return float(v)
    if isinstance(v, (datetime.datetime, datetime.date)):
        return str(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return v

# Professional Excel styling shared by every export (and the PR document).
_XL_TITLES = {
    'items.xlsx': 'الأصناف والمخزون', 'recipes-cost.xlsx': 'تكاليف الوصفات',
    'stock-card.xlsx': 'كارت صنف — حركات المخزون', 'departmental-pl.xlsx': 'قائمة الدخل القطاعية',
    'cpor.xlsx': 'تكلفة الليلة المشغولة CPOR', 'variance.xlsx': 'انحرافات الاستهلاك (نظري مقابل فعلي)',
    'trial-balance.xlsx': 'ميزان المراجعة', 'balance-sheet.xlsx': 'الميزانية العمومية',
    'cash-flow.xlsx': 'قائمة التدفقات النقدية', 'cost-summary.xlsx': 'ملخص التكاليف حسب الحساب',
    'inventory-value.xlsx': 'قيمة المخزون', 'depreciation.xlsx': 'إهلاك الأصول',
    'receivables.xlsx': 'ذمم العملاء', 'payables.xlsx': 'ذمم الموردين',
    'pos-sales.xlsx': 'المبيعات (نقاط البيع)', 'sales-returns.xlsx': 'مرتجعات المبيعات — الإشعارات الدائنة',
    'purchase-requisitions.xlsx': 'طلبات الشراء', 'income-statement.xlsx': 'قائمة الدخل',
    'changes-in-equity.xlsx': 'قائمة التغيرات في حقوق الملكية', 'general-ledger.xlsx': 'دفتر الأستاذ العام',
    'ledger.xlsx': 'دفتر الأستاذ العام', 'tourism-fee.xlsx': 'تقرير رسم الإشغال السياحي',
    'shams.xlsx': 'تصدير شموس — بيانات النزلاء', 'template-items.xlsx': 'قالب استيراد الأصناف',
    'template-occupancy.xlsx': 'قالب استيراد الإشغال',
}
_XL_LABELS = {
    'sku': 'كود الصنف', 'name_ar': 'الاسم', 'name_en': 'الاسم (EN)', 'category': 'التصنيف', 'type': 'النوع',
    'purchase_uom': 'وحدة الشراء', 'issue_uom': 'وحدة الصرف', 'conversion_factor': 'معامل التحويل',
    'yield_percent': 'العائد %', 'execution_type': 'نوع التنفيذ', 'current_stock': 'الرصيد الحالي',
    'current_cost': 'التكلفة الحالية', 'last_purchase_price': 'آخر سعر شراء', 'reorder_point': 'حد إعادة الطلب',
    'max_stock': 'الحد الأقصى للمخزون', 'code': 'الكود', 'selling_price': 'سعر البيع',
    'computed_cost': 'التكلفة المحسوبة', 'cost_pct': 'نسبة التكلفة %', 'target_cost_pct': 'المستهدف %',
    'over_target': 'تجاوز المستهدف', 'date': 'التاريخ', 'reference': 'المرجع', 'reference_doc_id': 'المرجع',
    'qty_in': 'وارد', 'qty_out': 'منصرف', 'balance_qty': 'الرصيد', 'unit_cost': 'تكلفة الوحدة',
    'total_cost': 'إجمالي التكلفة', 'center': 'المركز', 'sale_type': 'نوع البيع', 'revenue': 'الإيراد',
    'cost': 'التكلفة', 'credit_note_number': 'رقم الإشعار الدائن', 'original_sale': 'البيع الأصلي',
    'return_date': 'تاريخ المرتجع', 'customer': 'العميل', 'reason': 'السبب', 'payment_method': 'طريقة الدفع',
    'total_amount': 'الإجمالي', 'net_amount': 'الصافي', 'vat_amount': 'الضريبة', 'returned_lines': 'بنود مرتجعة',
    'gross': 'الإجمالي شامل الضريبة', 'vat': 'الضريبة', 'net': 'الصافي', 'description': 'البيان',
    'unit_code': 'كود الوحدة', 'record_date': 'التاريخ', 'occupied_nights': 'ليالي مشغولة', 'guests': 'النزلاء',
    'standard_cost': 'التكلفة القياسية', 'pr_number': 'رقم الطلب', 'requested_by': 'مقدّم الطلب',
    'created_at': 'تاريخ الإنشاء', 'center_name': 'المركز', 'item_name': 'الصنف', 'uom': 'الوحدة',
    'quantity': 'الكمية', 'estimated_price': 'السعر التقديري', 'total_price': 'الإجمالي',
    'status': 'الحالة', 'notes': 'ملاحظات',
}

def _pr_status_label(v):
    return {'requested': 'بانتظار الاعتماد', 'pending': 'قيد الانتظار', 'approved': 'معتمد',
            'rejected': 'مرفوض', 'completed': 'مكتمل', 'closed': 'مغلق', 'cancelled': 'ملغي',
            'canceled': 'ملغي', 'open': 'مفتوح'}.get(str(v or '').strip().lower(), v)
_XL_HEADER_FILL = None  # built lazily inside _xlsx_response (openpyxl import there)

def _xl_title_for(filename):
    base = str(filename or '').rsplit('/', 1)[-1]
    if base in _XL_TITLES:
        return _XL_TITLES[base]
    for prefix, title in (('vat-', 'تقرير ضريبة القيمة المضافة'), ('flash-', 'الفلاش ريبورت اليومي')):
        if base.startswith(prefix):
            return title
    stem = base[:-5] if base.endswith('.xlsx') else base
    return stem.replace('-', ' ').replace('_', ' ').strip() or 'تقرير'

def _xl_number_format(key, label):
    text = f"{key} {label}".lower()
    if 'pct' in str(key).lower() or 'percent' in str(key).lower() or '%' in str(label) or '٪' in str(label):
        return '#,##0.00"%"'
    if any(w in text for w in ('عدد', 'بنود', 'سطور', 'count', 'returned_lines', 'source_count', 'entry_count', 'leg_id', 'line_id')):
        return '#,##0'
    if any(w in text for w in ('quantity', 'qty', 'stock', 'nights', 'guests', 'كمية', 'ليالي', 'نزلاء')):
        return '#,##0.###_);[Red](#,##0.###)'
    return '#,##0.00_);[Red](#,##0.00)'

def _xl_print_setup(ws, title, ncols, header_row=4):
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = 'landscape' if ncols > 6 else 'portrait'
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = f'1:{header_row}'
    ws.page_margins.left = ws.page_margins.right = 0.4
    ws.page_margins.top = ws.page_margins.bottom = 0.5
    ws.oddHeader.center.text = title
    ws.oddHeader.center.size = 11
    ws.oddFooter.center.text = 'صفحة &P من &N'
    ws.oddFooter.right.text = '&D'

def _xlsx_response(rows, filename, headers=None, title=None, totals=None, plain=False):
    """Professional workbook: title + meta subtitle, dark-blue header row,
    banded bordered data, formatted numbers/dates, frozen panes, filters,
    fitted column widths, RTL sheet and print setup. `totals` lists column
    keys/labels to sum into a styled grand-total row."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    rows = rows or []
    # Columns = explicit headers, else union of row keys in first-seen order
    # (ledger/SCE rows have varying keys; union avoids silently dropping them).
    columns = list(headers) if headers else []
    if not columns:
        seen = set()
        for r in rows:
            for k in (r.keys() if isinstance(r, dict) else []):
                if k not in seen:
                    seen.add(k); columns.append(k)
    if not columns:
        columns = ['البيان']
    labels = [_XL_LABELS.get(str(c), str(c).replace('_', ' ')) for c in columns]
    title = title or _xl_title_for(filename)
    ncols = len(columns)
    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r'[\[\]:*?/\\]', ' ', title)[:31] or 'تقرير'
    ws.sheet_view.rightToLeft = True
    dark = '1F3864'
    header_fill = PatternFill('solid', fgColor=dark)
    band_fill = PatternFill('solid', fgColor='F2F2F2')
    total_fill = PatternFill('solid', fgColor='DDEBF7')
    thin = Side(style='thin', color='BFBFBF')
    cell_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    last_col = get_column_letter(ncols)
    # Plain mode (import templates): header in row 1, no title/preamble rows,
    # so the file round-trips through our own import preview unchanged.
    header_row = 1 if plain else 4
    if not plain:
        # --- Title + subtitle ---
        ws.merge_cells(f'A1:{last_col}1')
        c1 = ws['A1']; c1.value = title
        c1.font = Font(name='Calibri', bold=True, size=16, color=dark)
        c1.alignment = Alignment(horizontal='center', vertical='center')
        ws.row_dimensions[1].height = 26
        ws.merge_cells(f'A2:{last_col}2')
        generated = _today_riyadh().strftime('%Y-%m-%d %H:%M')
        meta = f'تم الإنشاء: {generated} | عدد السجلات: {len(rows)}'
        _stem = str(filename or '').rsplit('/', 1)[-1]
        if _stem.startswith('vat-') and len(_stem) > 9:
            meta += f" | الفترة: {_stem[4:-5] if _stem.endswith('.xlsx') else _stem[4:]}"
        elif _stem.startswith('flash-') and len(_stem) > 11:
            meta += f" | تاريخ اليوم: {_stem[6:-5] if _stem.endswith('.xlsx') else _stem[6:]}"
        c2 = ws['A2']; c2.value = meta
        c2.font = Font(name='Calibri', size=10, color='595959')
        c2.alignment = Alignment(horizontal='center', vertical='center')
        ws.row_dimensions[2].height = 17
        ws.row_dimensions[3].height = 6
    # --- Header row ---
    for ci, label in enumerate(labels, start=1):
        cell = ws.cell(row=header_row, column=ci, value=label)
        cell.font = Font(name='Calibri', bold=True, size=11, color='FFFFFF')
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        cell.border = cell_border
    ws.row_dimensions[header_row].height = 30
    # --- Data rows ---
    def _date_value(v):
        if isinstance(v, datetime.datetime):
            return v, 'yyyy-mm-dd hh:mm'
        if isinstance(v, datetime.date):
            return v, 'yyyy-mm-dd'
        if isinstance(v, str):
            m = re.match(r'^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?', v.strip())
            if m:
                try:
                    if m.group(2):
                        return datetime.datetime.fromisoformat(v.strip().replace(' ', 'T')), 'yyyy-mm-dd hh:mm'
                    return datetime.date.fromisoformat(m.group(1)), 'yyyy-mm-dd'
                except Exception:
                    return v, None
        return v, None
    first_data_row = header_row + 1
    for ri, r in enumerate(rows):
        row_idx = first_data_row + ri
        banded = (ri % 2 == 1)
        for ci, col in enumerate(columns, start=1):
            raw = r.get(col) if isinstance(r, dict) else None
            cell = ws.cell(row=row_idx, column=ci)
            key_text = str(col); label_text = labels[ci - 1]
            is_date_col = any(w in f"{key_text} {label_text}".lower() for w in ('date', 'تاريخ', 'التاريخ'))
            if isinstance(raw, bool):
                cell.value = 'نعم' if raw else 'لا'
            elif is_date_col:
                converted, fmt = _date_value(raw)
                cell.value = converted
                if fmt:
                    cell.number_format = fmt
            else:
                cell.value = _clean_cell(raw)
            if isinstance(raw, bool):
                pass
            elif isinstance(cell.value, (int, float)):
                cell.number_format = _xl_number_format(col, label_text)
            cell.font = Font(name='Calibri', size=11, color='262626')
            if banded:
                cell.fill = band_fill
            cell.border = cell_border
            txt_len = len(str(cell.value or ''))
            cell.alignment = Alignment(horizontal='right', vertical='center', wrap_text=txt_len > 60)
        ws.row_dimensions[row_idx].height = 18
    last_row = first_data_row + len(rows) - 1 if rows else header_row
    if not rows:
        ws.cell(row=first_data_row, column=1, value='لا توجد بيانات').font = Font(name='Calibri', size=11, color='595959')
        last_row = first_data_row
    # --- Optional grand-total row ---
    if totals and rows:
        total_row = last_row + 1
        total_keys = set(totals)
        for ci, col in enumerate(columns, start=1):
            cell = ws.cell(row=total_row, column=ci)
            cell.font = Font(name='Calibri', bold=True, size=11, color='1F3864')
            cell.fill = total_fill
            cell.border = Border(left=thin, right=thin, top=Side(style='double', color=dark), bottom=Side(style='double', color=dark))
            cell.alignment = Alignment(horizontal='right', vertical='center')
            if ci == 1:
                cell.value = 'الإجمالي'
            elif col in total_keys or labels[ci - 1] in total_keys:
                ssum = 0.0; seen_num = False
                for r in rows:
                    v = r.get(col) if isinstance(r, dict) else None
                    if isinstance(v, bool):
                        continue
                    try:
                        ssum += float(v); seen_num = True
                    except (TypeError, ValueError):
                        continue
                if seen_num:
                    cell.value = round(ssum, 2)
                    cell.number_format = _xl_number_format(col, labels[ci - 1])
        ws.row_dimensions[total_row].height = 21
        last_row = total_row
    # --- Widths, freeze, filter, print ---
    for ci, col in enumerate(columns, start=1):
        letter = get_column_letter(ci)
        width = len(str(labels[ci - 1])) + 4
        for r in rows[:60]:
            v = r.get(col) if isinstance(r, dict) else None
            width = max(width, min(len(str(v or '')), 45) + 3)
        ws.column_dimensions[letter].width = max(11, min(width, 46))
    ws.freeze_panes = f'A{header_row + 1}'
    ws.auto_filter.ref = f'A{header_row}:{last_col}{last_row}'
    _xl_print_setup(ws, title, ncols, header_row)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=filename,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

def _call_view_json(view, current_user):
    """Call an existing report view (unwrapped from token_required) and return its JSON dict."""
    fn = getattr(view, '__wrapped__', view)
    resp = fn(current_user)
    try:
        return resp.get_json() or {}
    except Exception:
        return {}

@app.route('/api/export/items.xlsx', methods=['GET'])
@token_required
def export_items_xlsx(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT sku,name_ar,name_en,category,type,purchase_uom,issue_uom,conversion_factor,yield_percent,execution_type,current_stock,current_cost,last_purchase_price,reorder_point,max_stock FROM items WHERE company_id = {p} ORDER BY sku", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return _xlsx_response(rows, 'items.xlsx')

@app.route('/api/export/recipes-cost.xlsx', methods=['GET'])
@token_required
def export_recipes_xlsx(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM recipes WHERE company_id = {p} ORDER BY code", (current_user['company_id'],))
    recipes = dict_fetchall(cursor, db_type)
    rows = []
    for r in recipes:
        cost, _ = compute_recipe_cost(cursor, db_type, r['id'])
        price = float(r.get('selling_price') or 0)
        rows.append({'code': r.get('code'), 'name_ar': r.get('name_ar'), 'type': r.get('recipe_type'),
                     'selling_price': price, 'computed_cost': round(cost, 2),
                     'cost_pct': round(cost / price * 100, 2) if price else 0,
                     'target_cost_pct': float(r.get('target_cost_pct') or 0),
                     'over_target': bool(price and (cost / price * 100) > float(r.get('target_cost_pct') or 30))})
    cursor.close()
    return _xlsx_response(rows, 'recipes-cost.xlsx')

@app.route('/api/export/stock-card.xlsx', methods=['GET'])
@token_required
def export_stock_card_xlsx(current_user):
    item_id = request.args.get('item_id')
    if not item_id:
        return jsonify({'success': False, 'message': 'item_id required'}), 400
    # Reuse stock-card logic by calling the view logic inline via test context is messy;
    # recompute quickly from movements.
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM inventory_movements WHERE company_id = {p} AND item_id = {p} ORDER BY id ASC", (current_user['company_id'], int(item_id)))
    movements = dict_fetchall(cursor, db_type); cursor.close()
    rows = []
    bal = 0.0
    for m in movements:
        qty = float(m.get('quantity') or 0)
        if m.get('movement_type') == 'in':
            bal += qty
        elif m.get('movement_type') == 'out':
            bal -= qty
        else:
            bal += qty
        rows.append({'date': str(m.get('movement_date')), 'type': m.get('movement_type'), 'reference': m.get('reference_doc_id'),
                     'qty_in': qty if m.get('movement_type') == 'in' else 0, 'qty_out': qty if m.get('movement_type') == 'out' else 0,
                     'balance_qty': round(bal, 3), 'unit_cost': float(m.get('unit_cost') or 0), 'total_cost': float(m.get('total_cost') or 0)})
    return _xlsx_response(rows, 'stock-card.xlsx')

@app.route('/api/export/flash.xlsx', methods=['GET'])
@token_required
def export_flash_xlsx(current_user):
    # Same source as the on-screen flash report (net of returns, spoilage in
    # center cost) so screen and Excel can never diverge again.
    data = _call_view_json(flash_report, current_user) or {}
    rows = [{'التاريخ': data.get('date'), 'المركز': r.get('center'),
             'الإيراد الصافي بعد المرتجعات': round(float(r.get('revenue') or 0), 2),
             'التكلفة بعد المرتجعات وشاملة الهالك': round(float(r.get('cost') or 0), 2)}
            for r in (data.get('by_center') or [])]
    return _xlsx_response(rows, f"flash-{data.get('date')}.xlsx",
                          totals=['الإيراد الصافي بعد المرتجعات', 'التكلفة بعد المرتجعات وشاملة الهالك'])

# ============================================================
# v3.4.6: EXPORT CENTER — every report/screen can be pulled as Excel,
# and a single purchase requisition can be pulled as a sendable document.
# ============================================================
@app.route('/api/export/purchase-requisition.xlsx', methods=['GET'])
@token_required
def export_purchase_requisition_xlsx(current_user):
    """Sendable PR document: header info + item lines + totals, approvals on sheet 2."""
    pr_id = request.args.get('id')
    if not pr_id:
        return jsonify({'success': False, 'message': 'id required'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT pr.*, cc.name_ar AS center_name FROM purchase_requisitions pr
        LEFT JOIN cost_centers cc ON pr.beneficiary_center_id = cc.id
        WHERE pr.id = {p} AND pr.company_id = {p}""", (int(pr_id), current_user['company_id']))
    pr = dict_fetchone(cursor, db_type)
    if not pr:
        cursor.close()
        return jsonify({'success': False, 'message': 'Purchase requisition not found'}), 404
    cursor.execute(f"SELECT name_ar FROM companies WHERE id = {p}", (current_user['company_id'],))
    _crow = dict_fetchone(cursor, db_type) or {}
    _settings = get_company_settings(cursor, db_type, current_user['company_id'])
    curr_label = _settings.get('currency_symbol') or _settings.get('base_currency') or ''
    cursor.execute(f"""SELECT pi.*, i.sku AS sku FROM pr_items pi LEFT JOIN items i ON i.id = pi.item_id
        WHERE pi.pr_id = {p} ORDER BY pi.id""", (pr['id'],))
    lines = dict_fetchall(cursor, db_type)
    cursor.execute(f"SELECT * FROM pr_approvals WHERE pr_id = {p} ORDER BY id", (pr['id'],))
    approvals = dict_fetchall(cursor, db_type)
    cursor.close()
    food_total = round(sum(float(l['total_price'] or 0) for l in lines if l.get('execution_type') == 'food'), 2)
    general_total = round(sum(float(l['total_price'] or 0) for l in lines if l.get('execution_type') != 'food'), 2)
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    wb = Workbook()
    ws = wb.active
    ws.title = "طلب الشراء"
    ws.sheet_view.rightToLeft = True
    bold = Font(bold=True, size=13)
    _hdr_fill = PatternFill('solid', fgColor='1F3864')
    _hdr_font = Font(name='Calibri', bold=True, size=11, color='FFFFFF')
    _thin = Side(style='thin', color='BFBFBF')
    _border = Border(left=_thin, right=_thin, top=_thin, bottom=_thin)
    _band = PatternFill('solid', fgColor='F2F2F2')
    _tot_fill = PatternFill('solid', fgColor='DDEBF7')
    _money_fmt = '#,##0.00_);[Red](#,##0.00)'
    ws['A1'] = _crow.get('name_ar') or 'Z Cust Man ERP'; ws['A1'].font = Font(bold=True, size=16, color='1F3864')
    ws['A2'] = 'طلب شراء'; ws['A2'].font = bold
    info = [
        ('رقم الطلب', pr.get('pr_number')),
        ('المستفيد', pr.get('center_name') or '-'),
        ('الحالة', _pr_status_label(pr.get('status'))),
        ('مقدّم الطلب', pr.get('requested_by') or '-'),
        ('تاريخ الطلب', str(pr.get('created_at') or '')[:19]),
        ('ملاحظات', pr.get('notes') or '-'),
    ]
    r = 4
    for label, val in info:
        ws.cell(row=r, column=1, value=label).font = bold
        ws.cell(row=r, column=2, value=_clean_cell(val))
        r += 1
    r += 1
    headers = ['م', 'كود الصنف', 'الصنف', f'الكمية المطلوبة', 'الوحدة', 'الرصيد الحالي', f'السعر التقديري ({curr_label})', f'الإجمالي ({curr_label})', 'النوع']
    _hdr_row = r
    for c, h in enumerate(headers, start=1):
        cell = ws.cell(row=r, column=c, value=h)
        cell.font = _hdr_font
        cell.fill = _hdr_fill
        cell.border = _border
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    ws.row_dimensions[_hdr_row].height = 30
    r += 1
    _first_line_row = r
    for i, l in enumerate(lines, start=1):
        _vals = [i, l.get('sku') or '', l.get('item_name') or '', float(l.get('quantity') or 0),
                 l.get('uom') or '', float(l.get('current_stock') or 0),
                 float(l.get('estimated_price') or 0), float(l.get('total_price') or 0), l.get('execution_type') or '']
        for c, _v in enumerate(_vals, start=1):
            cell = ws.cell(row=r, column=c, value=_v)
            cell.font = Font(name='Calibri', size=11, color='262626')
            cell.border = _border
            cell.alignment = Alignment(horizontal='right', vertical='center')
            if c in (7, 8):
                cell.number_format = _money_fmt
            if i % 2 == 0:
                cell.fill = _band
        r += 1
    r += 1
    for label, val in [('إجمالي أغذية', food_total), ('إجمالي عمومي', general_total), ('الإجمالي العام', round(food_total + general_total, 2))]:
        _lc = ws.cell(row=r, column=7, value=label); _lc.font = bold; _lc.fill = _tot_fill; _lc.border = _border
        _vc = ws.cell(row=r, column=8, value=val); _vc.font = bold; _vc.fill = _tot_fill; _vc.border = _border
        _vc.number_format = _money_fmt
        r += 1
    for col, w in zip('ABCDEFGHI', [6, 14, 34, 16, 10, 15, 20, 18, 12]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = f'A{_hdr_row + 1}'
    ws.auto_filter.ref = f'A{_hdr_row}:I{max(_first_line_row, r - 4)}'
    _xl_print_setup(ws, 'طلب شراء', 9, _hdr_row)
    ws2 = wb.create_sheet("الاعتمادات")
    ws2.sheet_view.rightToLeft = True
    ws2.append(['رقم الطلب', pr.get('pr_number')])
    ws2.append([])
    ws2.append(['الخطوة', 'الإجراء', 'المستخدم', 'الدور', 'التاريخ', 'ملاحظة'])
    for c in range(1, 7):
        _hc = ws2.cell(row=3, column=c)
        _hc.font = _hdr_font; _hc.fill = _hdr_fill; _hc.border = _border
        _hc.alignment = Alignment(horizontal='center', vertical='center')
    for a in approvals:
        ws2.append([a.get('step'), a.get('action'), a.get('username'), a.get('role'), str(a.get('created_at') or '')[:19], a.get('note') or ''])
    for col, w in zip('ABCDEF', [18, 14, 18, 18, 22, 34]):
        ws2.column_dimensions[col].width = w
    _xl_print_setup(ws2, 'اعتمادات طلب الشراء', 6, 3)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=f"{pr.get('pr_number') or ('PR-' + str(pr['id']))}.xlsx",
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/api/export/purchase-requisitions.xlsx', methods=['GET'])
@token_required
def export_purchase_requisitions_xlsx(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT pr.pr_number, pr.status, pr.requested_by, pr.created_at, cc.name_ar AS center_name,
        pi.item_name, i.sku, pi.uom, pi.current_stock, pi.quantity, pi.estimated_price, pi.total_price, pi.execution_type
        FROM purchase_requisitions pr
        LEFT JOIN cost_centers cc ON pr.beneficiary_center_id = cc.id
        LEFT JOIN pr_items pi ON pi.pr_id = pr.id
        LEFT JOIN items i ON i.id = pi.item_id
        WHERE pr.company_id = {p} ORDER BY pr.id DESC, pi.id""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    out = [{'pr_number': r.get('pr_number'), 'المستفيد': r.get('center_name'), 'الحالة': _pr_status_label(r.get('status')),
            'مقدّم الطلب': r.get('requested_by'), 'تاريخ الطلب': str(r.get('created_at') or '')[:19],
            'كود الصنف': r.get('sku'), 'الصنف': r.get('item_name'), 'الوحدة': r.get('uom'),
            'الرصيد الحالي': float(r.get('current_stock') or 0), 'الكمية المطلوبة': float(r.get('quantity') or 0),
            'السعر التقديري': float(r.get('estimated_price') or 0), 'الإجمالي': float(r.get('total_price') or 0),
            'النوع': r.get('execution_type')} for r in rows]
    return _xlsx_response(out, 'purchase-requisitions.xlsx')

@app.route('/api/export/departmental-pl.xlsx', methods=['GET'])
@token_required
def export_departmental_pl_xlsx(current_user):
    data = _call_view_json(departmental_pl, current_user)
    rows = [{'المركز': r.get('center_name'), 'الإيراد': r.get('revenue'), 'التكاليف المباشرة + COGS': r.get('direct_costs'),
             'ضيافة/عاملين': r.get('complimentary_staff_cost'), 'هالك': r.get('spoilage_cost'),
             'المُحمّل': r.get('allocated_overhead'), 'صافي الربح': r.get('net_profit')} for r in data.get('departmental_pl', [])]
    return _xlsx_response(rows, 'departmental-pl.xlsx', totals=['الإيراد', 'التكاليف المباشرة + COGS', 'ضيافة/عاملين', 'هالك', 'المُحمّل', 'صافي الربح'])

@app.route('/api/export/cpor.xlsx', methods=['GET'])
@token_required
def export_cpor_xlsx(current_user):
    data = _call_view_json(cpor_report, current_user)
    rows = [{'المركز': r.get('center_name'), 'ليالي مشغولة': r.get('occupied_nights'), 'تكاليف مباشرة': r.get('direct_costs'),
             'تكاليف صرف مخزون': r.get('issue_costs'), 'إجمالي التكلفة': r.get('total_cost'), 'CPOR': r.get('cpor')} for r in data.get('cpor', [])]
    return _xlsx_response(rows, 'cpor.xlsx', totals=['ليالي مشغولة', 'تكاليف مباشرة', 'تكاليف صرف مخزون', 'إجمالي التكلفة'])

@app.route('/api/export/variance.xlsx', methods=['GET'])
@token_required
def export_variance_xlsx(current_user):
    data = _call_view_json(variance_report, current_user)
    rows = [{'كود الصنف': r.get('sku'), 'الصنف': r.get('item_name'), 'نظري': r.get('theoretical_qty'),
             'فعلي': r.get('actual_qty'), 'خصم مبيعات POS': r.get('sales_deduction_qty'), 'هالك': r.get('spoilage_qty'),
             'فرق الكمية (استهلاك)': r.get('variance_qty'), 'فرق القيمة (استهلاك)': r.get('variance_value'),
             'جرد فعلي': r.get('physical_qty'), 'رصيد دفتري': r.get('book_stock'), 'فرق الجرد': r.get('stock_variance')} for r in data.get('variance', [])]
    return _xlsx_response(rows, 'variance.xlsx', totals=['نظري', 'فعلي', 'خصم مبيعات POS', 'هالك', 'فرق الكمية (استهلاك)', 'فرق القيمة (استهلاك)', 'فرق الجرد'])

@app.route('/api/export/trial-balance.xlsx', methods=['GET'])
@token_required
def export_trial_balance_xlsx(current_user):
    data = _call_view_json(trial_balance, current_user)
    rows = [{'الكود': r.get('code'), 'الحساب': r.get('name_ar'), 'النوع': r.get('account_type'),
             'إجمالي مدين': float(r.get('total_debit') or 0), 'إجمالي دائن': float(r.get('total_credit') or 0),
             'رصيد مدين': r.get('balance_debit'), 'رصيد دائن': r.get('balance_credit')} for r in data.get('trial_balance', [])]
    return _xlsx_response(rows, 'trial-balance.xlsx', totals=['إجمالي مدين', 'إجمالي دائن', 'رصيد مدين', 'رصيد دائن'])

@app.route('/api/export/balance-sheet.xlsx', methods=['GET'])
@token_required
def export_balance_sheet_xlsx(current_user):
    data = _call_view_json(balance_sheet, current_user)
    rows = []
    for atype, items in (data.get('sections') or {}).items():
        for it in items:
            rows.append({'النوع': atype, 'الكود': it.get('code'), 'الحساب': it.get('name_ar'), 'المبلغ': it.get('balance')})
    for label, key in [('إجمالي الأصول', 'asset'), ('إجمالي الالتزامات', 'liability'), ('حقوق الملكية', 'equity'),
                       ('الإيرادات', 'income'), ('المصروفات', 'expense')]:
        rows.append({'النوع': 'إجمالي', 'الكود': '', 'الحساب': label, 'المبلغ': (data.get('totals') or {}).get(key)})
    rows.append({'النوع': 'إجمالي', 'الكود': '', 'الحساب': 'ربح الفترة الحالي', 'المبلغ': data.get('current_profit')})
    rows.append({'النوع': 'إجمالي', 'الكود': '', 'الحساب': 'إجمالي الأصول', 'المبلغ': data.get('assets_total')})
    rows.append({'النوع': 'إجمالي', 'الكود': '', 'الحساب': 'إجمالي الالتزامات وحقوق الملكية والربح', 'المبلغ': data.get('liabilities_equity_profit_total')})
    return _xlsx_response(rows, 'balance-sheet.xlsx')

@app.route('/api/export/cash-flow.xlsx', methods=['GET'])
@token_required
def export_cash_flow_xlsx(current_user):
    data = _call_view_json(cash_flow, current_user)
    rows = [{'البند': k, 'المبلغ': v} for k, v in [
        ('الرصيد الافتتاحي', data.get('opening_cash')), ('التشغيل', data.get('operating')),
        ('الاستثمار', data.get('investing')), ('التمويل', data.get('financing')),
        ('صافي التغير', data.get('net_change')), ('الرصيد الختامي', data.get('closing_cash'))]]
    return _xlsx_response(rows, 'cash-flow.xlsx')

@app.route('/api/export/cost-summary.xlsx', methods=['GET'])
@token_required
def export_cost_summary_xlsx(current_user):
    data = _call_view_json(cost_summary_report, current_user)
    rows = [{'الحساب': r.get('account_name'), 'النوع': r.get('account_type'),
             'الإجمالي': float(r.get('total_amount') or 0), 'عدد القيود': r.get('entry_count')} for r in data.get('summary', [])]
    return _xlsx_response(rows, 'cost-summary.xlsx', headers=['الحساب', 'النوع', 'الإجمالي', 'عدد القيود'], totals=['الإجمالي', 'عدد القيود'])

@app.route('/api/export/inventory-value.xlsx', methods=['GET'])
@token_required
def export_inventory_value_xlsx(current_user):
    data = _call_view_json(inventory_value_report, current_user)
    rows = [{'كود الصنف': r.get('sku'), 'الصنف': r.get('name_ar'), 'الرصيد': float(r.get('current_stock') or 0),
             'التكلفة الحالية': float(r.get('current_cost') or 0), 'القيمة': float(r.get('total_value') or 0)} for r in data.get('inventory', [])]
    return _xlsx_response(rows, 'inventory-value.xlsx', headers=['كود الصنف', 'الصنف', 'الرصيد', 'التكلفة الحالية', 'القيمة'], totals=['القيمة'])

@app.route('/api/export/depreciation.xlsx', methods=['GET'])
@token_required
def export_depreciation_xlsx(current_user):
    data = _call_view_json(depreciation_report, current_user)
    rows = [{'كود الأصل': r.get('asset_code'), 'الأصل': r.get('name_ar'), 'التكلفة': r.get('purchase_cost'),
             'القسط الشهري': r.get('monthly'), 'المُرحّل': r.get('posted'), 'المتبقي ترحيله': r.get('pending'),
             'القيمة الدفترية': r.get('book_value')} for r in data.get('depreciation', [])]
    return _xlsx_response(rows, 'depreciation.xlsx', totals=['التكلفة', 'القسط الشهري', 'المُرحّل', 'المتبقي ترحيله', 'القيمة الدفترية'])

@app.route('/api/export/receivables.xlsx', methods=['GET'])
@token_required
def export_receivables_xlsx(current_user):
    data = _call_view_json(receivables_report, current_user)
    rows = [{'العميل': r.get('customer_name'), 'المُحمّل': r.get('charged'), 'المحصّل': r.get('paid'),
             'المرتجعات': round(float(r.get('returns') or 0), 2),
             'المتبقي': r.get('outstanding')} for r in data.get('receivables', [])]
    return _xlsx_response(rows, 'receivables.xlsx', headers=['العميل', 'المُحمّل', 'المحصّل', 'المرتجعات', 'المتبقي'], totals=['المُحمّل', 'المحصّل', 'المرتجعات', 'المتبقي'])

@app.route('/api/export/customer-statement.xlsx', methods=['GET'])
@token_required
def export_customer_statement_xlsx(current_user):
    """Chronological customer statement of account with running balance;
    closing balance ties to the receivables report outstanding."""
    cid_raw = request.args.get('customer_id')
    if not cid_raw:
        return jsonify({'success': False, 'message': 'customer_id مطلوب.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        customer_id = int(cid_raw)
        cursor.execute(f"SELECT id, name_ar FROM customers WHERE id = {p} AND company_id = {p} LIMIT 1", (customer_id, current_user['company_id']))
        cust = dict_fetchone(cursor, db_type)
        if not cust:
            cursor.close()
            return jsonify({'success': False, 'message': 'العميل غير موجود.'}), 404
        events = []
        cursor.execute(f"SELECT sale_date AS dt, sale_number AS ref, total_amount AS amt, id AS seq FROM pos_sales WHERE company_id = {p} AND customer_id = {p} AND payment_method IN ('room_charge','credit')", (current_user['company_id'], customer_id))
        for r in dict_fetchall(cursor, db_type):
            events.append({'date': str(r.get('dt') or '')[:10], 'desc': 'فاتورة بيع آجلة', 'ref': r.get('ref'), 'debit': float(r.get('amt') or 0), 'credit': 0.0})
        cursor.execute(f"SELECT return_date AS dt, return_number AS ref, total_amount AS amt FROM sales_returns WHERE company_id = {p} AND customer_id = {p}", (current_user['company_id'], customer_id))
        for r in dict_fetchall(cursor, db_type):
            events.append({'date': str(r.get('dt') or '')[:10], 'desc': 'مرتجع مبيعات', 'ref': r.get('ref'), 'debit': 0.0, 'credit': float(r.get('amt') or 0)})
        cursor.execute(f"SELECT payment_date AS dt, amount AS amt FROM customer_settlements WHERE company_id = {p} AND customer_id = {p}", (current_user['company_id'], customer_id))
        for r in dict_fetchall(cursor, db_type):
            events.append({'date': str(r.get('dt') or '')[:10], 'desc': 'تحصيل', 'ref': '', 'debit': 0.0, 'credit': float(r.get('amt') or 0)})
        events.sort(key=lambda e: e['date'])
        rows = []; running = 0.0
        for e in events:
            running = round(running + e['debit'] - e['credit'], 2)
            rows.append({'التاريخ': e['date'], 'البيان': e['desc'], 'المرجع': e['ref'] or '',
                         'مدين': round(e['debit'], 2) if e['debit'] else '', 'دائن': round(e['credit'], 2) if e['credit'] else '',
                         'الرصيد': running})
        return _xlsx_response(rows, f"customer-statement-{customer_id}.xlsx", title=f"كشف حساب — {cust.get('name_ar') or customer_id}",
                              totals=['مدين', 'دائن'])
    finally:
        try: conn.rollback()
        except Exception: pass
        cursor.close()

@app.route('/api/export/supplier-statement.xlsx', methods=['GET'])
@token_required
def export_supplier_statement_xlsx(current_user):
    """Chronological supplier statement (receipts gross + payments) with
    running payable balance tying to the payables report."""
    supplier = str(request.args.get('supplier') or '').strip()
    if not supplier:
        return jsonify({'success': False, 'message': 'اسم المورد مطلوب.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        events = []
        cursor.execute(f"""SELECT gr.receipt_date AS dt, gr.grn_number AS ref,
            COALESCE(SUM(gi.quantity_purchase * gi.unit_cost_purchase),0) AS amt
            FROM goods_receipts gr JOIN grn_items gi ON gi.grn_id = gr.id
            WHERE gr.company_id = {p} AND gr.supplier_name = {p}
            GROUP BY gr.id, gr.receipt_date, gr.grn_number""", (current_user['company_id'], supplier))
        for r in dict_fetchall(cursor, db_type):
            events.append({'date': str(r.get('dt') or '')[:10], 'desc': 'استلام مشتريات', 'ref': r.get('ref'), 'debit': float(r.get('amt') or 0), 'credit': 0.0})
        cursor.execute(f"SELECT payment_date AS dt, amount AS amt FROM supplier_payments WHERE company_id = {p} AND supplier_name = {p}", (current_user['company_id'], supplier))
        for r in dict_fetchall(cursor, db_type):
            events.append({'date': str(r.get('dt') or '')[:10], 'desc': 'دفعة مورد', 'ref': '', 'debit': 0.0, 'credit': float(r.get('amt') or 0)})
        events.sort(key=lambda e: e['date'])
        rows = []; running = 0.0
        for e in events:
            running = round(running + e['debit'] - e['credit'], 2)
            rows.append({'التاريخ': e['date'], 'البيان': e['desc'], 'المرجع': e['ref'] or '',
                         'مشتريات': round(e['debit'], 2) if e['debit'] else '', 'مدفوع': round(e['credit'], 2) if e['credit'] else '',
                         'المتبقي': running})
        return _xlsx_response(rows, 'supplier-statement.xlsx', title=f"كشف حساب مورد — {supplier}",
                              totals=['مشتريات', 'مدفوع'])
    finally:
        try: conn.rollback()
        except Exception: pass
        cursor.close()

@app.route('/api/payroll/pay-salaries', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def pay_salaries(current_user):
    """Pay accrued salaries (2150) from treasury; amount defaults to the
    full accrued balance and can never exceed it."""
    data = request.json or {}
    try:
        pay_day = _required_iso_day(data.get('payment_date') or _today_riyadh().isoformat(), 'تاريخ الصرف')
    except Exception as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تاريخ الصرف غير صحيح.')}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if is_period_closed(cursor, db_type, pay_day.isoformat(), current_user['company_id']):
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'الفترة المحاسبية مغلقة'}), 400
        accrued = round(-_cash_account_balance(cursor, db_type, current_user['company_id'], '2150'), 2)
        if accrued <= 0.005:
            cursor.close()
            return jsonify({'success': True, 'already_paid': True, 'amount_paid': 0, 'remaining_accrued': 0})
        if data.get('amount') not in (None, ''):
            try:
                amount = _positive_float(data.get('amount'), 'مبلغ الصرف')
            except ValueError as e:
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': str(e)}), 400
        else:
            amount = accrued
        amount = round(float(amount), 2)
        if amount > accrued + 0.005:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': f'المبلغ يتجاوز الرواتب المستحقة. المستحق الآن: {accrued:.2f}.',
                            'accrued_salaries': accrued}), 400
        _ok, _override, _err = _cash_guard(cursor, db_type, current_user['company_id'], '1110', amount, data, current_user)
        if not _ok:
            conn.rollback(); cursor.close()
            return jsonify(_err), 400
        jid = post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), pay_day.isoformat(),
                           'Salary payment', 'salary_payment', None,
                           [{'account_code': '2150', 'debit': amount, 'credit': 0},
                            {'account_code': '1110', 'debit': 0, 'credit': amount}])
        audit_insert(cursor, db_type, current_user, 'pay_salaries', 'salary_payment', jid, None,
                     {'amount': amount, 'journal_id': jid, 'cash_override': _override, 'payment_date': pay_day.isoformat()})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'amount_paid': amount, 'remaining_accrued': round(accrued - amount, 2),
                        'journal_id': jid, 'cash_override': _override})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/export/audit-log.xlsx', methods=['GET'])
@require_roles('admin', 'cost_controller', 'general_manager')
def export_audit_log_xlsx(current_user):
    data = _call_view_json(get_audit_log, current_user)
    rows = [{'المستخدم': r.get('username'), 'الإجراء': r.get('action'), 'الكيان': r.get('entity'),
             'رقم الكيان': r.get('entity_id'), 'التاريخ': str(r.get('created_at') or '')} for r in data.get('audit_log', [])]
    return _xlsx_response(rows, 'audit-log.xlsx', headers=['المستخدم', 'الإجراء', 'الكيان', 'رقم الكيان', 'التاريخ'])

@app.route('/api/export/payables.xlsx', methods=['GET'])
@token_required
def export_payables_xlsx(current_user):
    data = _call_view_json(payables_report, current_user)
    rows = [{'المورد': r.get('supplier'), 'مشتريات': r.get('purchases_gross'), 'مدفوع': r.get('paid'),
             'المتبقي': r.get('outstanding')} for r in data.get('payables', [])]
    return _xlsx_response(rows, 'payables.xlsx', headers=['المورد', 'مشتريات', 'مدفوع', 'المتبقي'], totals=['مشتريات', 'مدفوع', 'المتبقي'])

@app.route('/api/export/pos-sales.xlsx', methods=['GET'])
@token_required
def export_pos_sales_xlsx(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT ps.*, cc.name_ar AS center_name FROM pos_sales ps
        LEFT JOIN cost_centers cc ON ps.cost_center_id = cc.id
        WHERE ps.company_id = {p} ORDER BY ps.id DESC""", (current_user['company_id'],))
    sales = dict_fetchall(cursor, db_type)
    rows = []
    for s in sales:
        cursor.execute(f"SELECT COALESCE(SUM(total_cost),0) AS tc FROM pos_sale_items WHERE sale_id = {p}", (s['id'],))
        tc = dict_fetchone(cursor, db_type) or {}
        rows.append({'رقم البيع': s.get('sale_number'), 'التاريخ': str(s.get('sale_date') or '')[:19],
                     'المركز': s.get('center_name'), 'النوع': s.get('sale_type'), 'طريقة الدفع': s.get('payment_method'),
                     'الإجمالي': float(s.get('total_amount') or 0), 'الصافي (بدون ضريبة)': round(_sale_net_amount(s), 2),
                     'الضريبة': float(s.get('vat_amount') or 0), 'التكلفة': float(tc.get('tc') or 0)})
    cursor.close()
    return _xlsx_response(rows, 'pos-sales.xlsx', totals=['الإجمالي', 'الصافي (بدون ضريبة)', 'الضريبة', 'التكلفة'])

def _parse_tabular(upload):
    fname = (upload.filename or '').lower()
    if fname.endswith('.csv'):
        text = upload.read().decode('utf-8-sig', 'replace')
        sample = text[:2048]
        try:
            dialect = csv.Sniffer().sniff(sample)
        except Exception:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        columns = [c.strip() for c in (reader.fieldnames or []) if c is not None]
        rows = []
        for raw in reader:
            rows.append({(k.strip() if k else k): (v.strip() if isinstance(v, str) else v) for k, v in raw.items() if k is not None})
        return columns, rows
    from openpyxl import load_workbook
    wb = load_workbook(upload, read_only=True, data_only=True)
    ws = wb.active
    all_rows = list(ws.iter_rows(values_only=True))
    if not all_rows:
        return [], []
    # Skip title/preamble rows (professional exports) until the real header:
    # first row within the first 6 holding at least two known header tokens.
    _known = {_norm_header(k) for k in list(_IMPORT_CANONICAL) + ['unit_code', 'record_date', 'occupied_nights', 'guests', 'guest_name', 'checkin_date', 'checkout_date', 'amount']}
    _known |= {a for _vals in _IMPORT_ALIASES.values() for a in _vals}
    try:
        for _names in _OCCUPANCY_ALIASES.values():
            _known |= {_norm_header(n) for n in _names}
    except Exception:
        pass
    _hi = 0
    for _i, _row in enumerate(all_rows[:6]):
        _toks = {_norm_header(c) for c in (_row or []) if c is not None}
        if len(_toks & _known) >= 2:
            _hi = _i; break
    columns = [str(c).strip() if c is not None else f'col{i}' for i, c in enumerate(all_rows[_hi])]
    rows = []
    for vals in all_rows[_hi + 1:]:
        if vals is None or all(v is None for v in vals):
            continue
        rows.append({columns[i]: ('' if v is None else v) for i, v in enumerate(vals) if i < len(columns)})
    return columns, rows

def _fval(row, *keys, default=0.0):
    for k in keys:
        if k in row and row.get(k) not in (None, ''):
            try:
                return float(row.get(k))
            except Exception:
                return default
    return default

# --- Import header aliases (v3.4.7): accept sheets exported from other systems
# (Arabic or English column titles) without forcing the user to rename columns.
_IMPORT_CANONICAL = ['sku', 'name_ar', 'name_en', 'category', 'type', 'purchase_uom', 'issue_uom', 'uom',
                     'conversion_factor', 'yield_percent', 'execution_type', 'reorder_point', 'max_stock',
                     'current_cost', 'standard_cost', 'current_stock']
_IMPORT_ALIASES = {
    'sku': ['itemcode', 'code', 'كود', 'كودالصنف', 'رقم', 'رقمالصنف', 'الكود', 'كودالمخزن'],
    'name_ar': ['itemname', 'name', 'اسم', 'الاسم', 'الصنف', 'اسمصنف', 'اسمالصنف', 'اسمّالصنف', 'بیان', 'بيان', 'البيان', 'وصفالصنف', 'الوصف', 'وصف', 'اسمالمخزون'],
    'name_en': ['englishname', 'الاسماالاجنبي', 'الاسماالإنجليزي', 'الاسمEN', 'الاسم(EN)', 'الاسمالانجليزي', 'الاسمالإنجليزي'],
    'reorder_point': ['حدإعادةالطلب', 'حداعادةالطلب', 'نقطةإعادةالطلب', 'نقطهاعادهالطلب', 'حداعادهالطلب', 'نقطةاعادهالطلب'],
    'category': ['group', 'المجموعة', 'المجموعه', 'الفئة', 'الفئه', 'التصنيف'],
    'type': ['النوع', 'نوعالصنف'],
    'purchase_uom': ['وحدةالشراء', 'وحدهالشراء'],
    'issue_uom': ['uom', 'الوحدة', 'وحدهالصرف', 'وحدةالصرف', 'وحدةالاستخدام', 'وحدهالاستخدام', 'وحدةالتعامل'],
    'current_cost': ['cost', 'price', 'التكلفة', 'التكلفه', 'سعرالتكلفة', 'سعرالتكلفه', 'التكلفةالحالية', 'سعرالوحدة', 'تكلفةالوحدة', 'السعر'],
    'current_stock': ['stock', 'qty', 'quantity', 'الرصيد', 'الرصيدالحالي', 'رصيد', 'المخزون', 'الكمية', 'الكميه'],
    'conversion_factor': ['معاملالتحويل'],
    'yield_percent': ['العائد', 'نسبةالعائد', 'نسبهالعائد'],
    'reorder_point': ['حدإعادةالطلب', 'حداعادةالطلب', 'نقطةإعادةالطلب', 'نقطهاعادهالطلب'],
    'max_stock': ['الحدالأقصى', 'الحدالاقصى', 'الحدالأعلي', 'الحدالأقصىللمخزون', 'الحدالاقصىللمخزون', 'الحدالأقصي', 'اقصىحد', 'الحدالاعلىللرصيد'],
    'execution_type': ['نوعالتنفيذ'],
}

def _norm_header(h):
    return ''.join(ch for ch in str(h).strip().lower() if ch not in (' ', '_', '-', '　', '%'))

def _sku_str(v):
    if v is None:
        return ''
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else str(v).strip()
    if isinstance(v, int):
        return str(v)
    s = str(v).strip()
    if s.endswith('.0') and s[:-2].replace('-', '').isdigit():
        s = s[:-2]
    return s

def _alias_row(row):
    """Map a spreadsheet row (any known Arabic/English headers) to canonical item fields."""
    out = {}
    for k in _IMPORT_CANONICAL:
        if k in row and row.get(k) not in (None, ''):
            out[k] = row.get(k)
    norm = {}
    for k, v in (row or {}).items():
        if k is None:
            continue
        nk = _norm_header(k)
        if nk and nk not in norm:
            norm[nk] = v
    for canon, aliases in _IMPORT_ALIASES.items():
        if canon not in out:
            for a in aliases:
                na = _norm_header(a)
                if na in norm and norm[na] not in (None, ''):
                    out[canon] = norm[na]
                    break
    if 'sku' in out:
        out['sku'] = _sku_str(out['sku'])
    if 'issue_uom' not in out and out.get('uom'):
        out['issue_uom'] = out['uom']
    return out

_OCCUPANCY_ALIASES = {
    'unit_code': ('كود الوحدة', 'كودالوحدة', 'unitcode', 'code', 'الكود'),
    'record_date': ('التاريخ', 'تاريخالإشغال', 'recorddate', 'date', 'تاريخ'),
    'occupied_nights': ('ليالي مشغولة', 'لياليمشغولة', 'occupiednights', 'nights', 'اليالي'),
    'guests': ('النزلاء', 'guests', 'الضيوف', 'عددالنزلاء'),
}

def _alias_occupancy_row(row):
    """Map occupancy import rows (Arabic/English headers) to canonical keys."""
    norm = {}
    for k, v in (row or {}).items():
        if k is None:
            continue
        nk = _norm_header(k)
        if nk and nk not in norm:
            norm[nk] = v
    out = {}
    for canon, names in _OCCUPANCY_ALIASES.items():
        if (row or {}).get(canon) not in (None, ''):
            out[canon] = row.get(canon)
            continue
        for n in names:
            nv = _norm_header(n)
            if nv in norm and norm[nv] not in (None, ''):
                out[canon] = norm[nv]
                break
    if 'record_date' in out and hasattr(out['record_date'], 'isoformat'):
        out['record_date'] = out['record_date'].isoformat()[:10]
    elif isinstance(out.get('record_date'), str):
        out['record_date'] = out['record_date'][:10]
    return out

@app.route('/api/import/preview', methods=['POST'])
@token_required
def import_preview(current_user):
    upload = request.files.get('file')
    kind = request.form.get('kind', 'items')
    if not upload:
        return jsonify({'success': False, 'message': 'file is required'}), 400
    try:
        columns, rows = _parse_tabular(upload)
    except Exception as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر قراءة الملف. تأكد من صحة التنسيق والبيانات.')}), 400
    total_rows = len(rows)
    if kind == 'items':
        rows = [_alias_row(r) for r in rows]
    if kind == 'occupancy':
        rows = [_alias_occupancy_row(r) for r in rows]
    errors = []
    numeric_fields = ['conversion_factor', 'yield_percent', 'reorder_point', 'max_stock', 'current_cost', 'standard_cost', 'current_stock', 'quantity', 'occupied_nights', 'unit_price', 'amount']
    for idx, row in enumerate(rows, start=2):
        if kind == 'items':
            sku = row.get('sku') or row.get('item_code') or row.get('code')
            name = row.get('name_ar') or row.get('name') or row.get('item_name')
            if not sku:
                errors.append({'row': idx, 'message': 'missing sku'})
            if not name:
                errors.append({'row': idx, 'message': 'missing name_ar'})
        if kind == 'occupancy':
            if not (row.get('unit_code') or row.get('unit_id')):
                errors.append({'row': idx, 'message': 'missing unit_code'})
            if not (row.get('record_date') or row.get('date')):
                errors.append({'row': idx, 'message': 'missing record_date'})
        for f in numeric_fields:
            if f in row and row.get(f) not in (None, ''):
                try:
                    float(row.get(f))
                except Exception:
                    errors.append({'row': idx, 'message': f'invalid number in {f}'})
    # Validate EVERY row, but only ship a sample back to the browser (a 4000-row
    # sheet must not be squeezed through a JSON preview). Items are confirmed
    # by re-uploading the file to /api/import/items/file (v3.4.7).
    sample = rows[:100] if kind == 'items' else rows[:1000]
    return jsonify({'success': True, 'kind': kind, 'columns': columns, 'rows': sample,
                    'errors': errors[:100], 'errors_count': len(errors), 'total': total_rows})

@app.route('/api/import/items/confirm', methods=['POST'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def import_items_confirm(current_user):
    data = request.json or {}
    rows = data.get('rows', []) or []
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    inserted = 0; updated = 0; errors = []
    for idx, row in enumerate(rows, start=2):
        try:
            row = _alias_row(row)
            sku = str(row.get('sku') or row.get('item_code') or row.get('code') or '').strip()
            name_ar = str(row.get('name_ar') or row.get('name') or row.get('item_name') or '').strip()
            if not sku or not name_ar:
                errors.append({'row': idx, 'message': 'missing sku/name_ar'}); continue
            issue_uom = row.get('issue_uom') or row.get('uom') or 'piece'
            cursor.execute(f"SELECT id FROM items WHERE sku = {p} AND company_id = {p} LIMIT 1", (sku, current_user['company_id']))
            existing = cursor.fetchone()
            if existing:
                eid = existing['id'] if isinstance(existing, dict) else existing[0]
                cursor.execute(f"""UPDATE items SET name_ar={p}, name_en={p}, category={p}, purchase_uom={p}, issue_uom={p},
                    conversion_factor={p}, yield_percent={p}, execution_type={p}, reorder_point={p}, max_stock={p}
                    WHERE id={p}""",
                    (name_ar, row.get('name_en',''), row.get('category') or row.get('group'),
                     row.get('purchase_uom') or issue_uom, issue_uom, _fval(row, 'conversion_factor', default=1) or 1,
                     _fval(row, 'yield_percent', default=100) or 100, row.get('execution_type','general'),
                     _fval(row, 'reorder_point'), _fval(row, 'max_stock'), eid))
                updated += 1
            else:
                cur_cost = _fval(row, 'current_cost', 'standard_cost')
                if db_type == 'postgres':
                    cursor.execute(f"""INSERT INTO items (sku,name_ar,name_en,type,uom,standard_cost,current_cost,current_stock,category,purchase_uom,issue_uom,conversion_factor,yield_percent,execution_type,reorder_point,max_stock,last_purchase_price,company_id)
                        VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id""",
                        (sku, name_ar, row.get('name_en',''), row.get('type','product'), issue_uom, cur_cost, cur_cost, 0,
                         row.get('category') or row.get('group'), row.get('purchase_uom') or issue_uom, issue_uom,
                         _fval(row, 'conversion_factor', default=1) or 1, _fval(row, 'yield_percent', default=100) or 100,
                         row.get('execution_type','general'), _fval(row, 'reorder_point'), _fval(row, 'max_stock'), 0, current_user['company_id']))
                    new_id = cursor.fetchone()['id']
                else:
                    cursor.execute(f"""INSERT INTO items (sku,name_ar,name_en,type,uom,standard_cost,current_cost,current_stock,category,purchase_uom,issue_uom,conversion_factor,yield_percent,execution_type,reorder_point,max_stock,last_purchase_price,company_id)
                        VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})""",
                        (sku, name_ar, row.get('name_en',''), row.get('type','product'), issue_uom, cur_cost, cur_cost, 0,
                         row.get('category') or row.get('group'), row.get('purchase_uom') or issue_uom, issue_uom,
                         _fval(row, 'conversion_factor', default=1) or 1, _fval(row, 'yield_percent', default=100) or 100,
                         row.get('execution_type','general'), _fval(row, 'reorder_point'), _fval(row, 'max_stock'), 0, current_user['company_id']))
                    new_id = cursor.lastrowid
                stock_in = _fval(row, 'current_stock')
                if stock_in > 0:
                    _mid = record_movement(cursor, db_type, current_user['company_id'], new_id, 'in', stock_in, cur_cost, reference_type='import_opening')
                    _opening_amount = round(float(stock_in or 0) * float(cur_cost or 0), 2)
                    if _mid and _opening_amount > 0.005:
                        safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), _today_riyadh().isoformat(),
                                          f"Opening stock {sku}", 'opening_inventory', _mid,
                                          [{'account_code': '1310', 'debit': _opening_amount, 'credit': 0},
                                           {'account_code': '3120', 'debit': 0, 'credit': _opening_amount}])
                inserted += 1
        except Exception as e:
            errors.append({'row': idx, 'message': _safe_user_error(e)})
            try:
                conn.rollback()
            except Exception:
                pass
            # Reopen cursor after rollback on some drivers
            cursor = conn.cursor()
    try:
        audit_insert(cursor, db_type, current_user, 'import_items', 'items', None, None, {'inserted': inserted, 'updated': updated})
    except Exception:
        pass
    conn.commit(); cursor.close()
    return jsonify({'success': True, 'inserted': inserted, 'updated': updated, 'errors': errors})

@app.route('/api/import/items/file', methods=['POST'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def import_items_file(current_user):
    """Bulk items import straight from the uploaded file (v3.4.7).

    Designed for thousands of rows: server-side parse of the whole sheet,
    one existing-SKU lookup, batched INSERT/UPDATE, and opening-stock
    movements/layers written with executemany — all in one transaction.
    Re-importing the same sheet updates descriptive fields and never
    double-counts stock (existing SKUs take the update path)."""
    upload = request.files.get('file')
    if not upload:
        return jsonify({'success': False, 'message': 'file is required'}), 400
    try:
        _columns, raw_rows = _parse_tabular(upload)
    except Exception as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر قراءة الملف. تأكد من صحة التنسيق والبيانات.')}), 400
    if len(raw_rows) > 50000:
        return jsonify({'success': False, 'message': f'File has {len(raw_rows)} rows — maximum 50000 per import'}), 400
    errors = []
    by_sku = {}
    dup_in_file = 0
    for idx, raw in enumerate(raw_rows, start=2):
        row = _alias_row(raw)
        sku = _sku_str(row.get('sku'))
        name_ar = str(row.get('name_ar') or '').strip()
        if not sku or not name_ar:
            errors.append({'row': idx, 'message': 'missing sku/name_ar'})
            continue
        if sku in by_sku:
            dup_in_file += 1
        by_sku[sku] = (idx, row)
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    company_id = current_user['company_id']
    try:
        cursor.execute(f"SELECT sku, id FROM items WHERE company_id = {p}", (company_id,))
        existing = {r['sku']: r['id'] for r in dict_fetchall(cursor, db_type)}
        insert_rows = []
        update_params = []
        for sku, (_idx, row) in by_sku.items():
            issue_uom = row.get('issue_uom') or row.get('uom') or 'piece'
            if sku in existing:
                update_params.append((str(row.get('name_ar') or '').strip(), row.get('name_en', '') or '',
                                      row.get('category') or row.get('group'), row.get('purchase_uom') or issue_uom,
                                      issue_uom, _fval(row, 'conversion_factor', default=1) or 1,
                                      _fval(row, 'yield_percent', default=100) or 100,
                                      row.get('execution_type', 'general') or 'general',
                                      _fval(row, 'reorder_point'), _fval(row, 'max_stock'), existing[sku]))
            else:
                insert_rows.append(row)
        updated = 0
        if update_params:
            cursor.executemany(f"""UPDATE items SET name_ar={p}, name_en={p}, category={p}, purchase_uom={p}, issue_uom={p},
                conversion_factor={p}, yield_percent={p}, execution_type={p}, reorder_point={p}, max_stock={p}
                WHERE id={p}""", update_params)
            updated = len(update_params)
        inserted = 0
        stock_rows = []
        if insert_rows:
            cols = "(sku,name_ar,name_en,type,uom,standard_cost,current_cost,current_stock,category,purchase_uom,issue_uom,conversion_factor,yield_percent,execution_type,reorder_point,max_stock,last_purchase_price,company_id)"
            chunk = 300
            for start in range(0, len(insert_rows), chunk):
                part = insert_rows[start:start + chunk]
                params = []
                value_groups = []
                for row in part:
                    cur_cost = _fval(row, 'current_cost', 'standard_cost')
                    stock_in = _fval(row, 'current_stock')
                    issue_uom = row.get('issue_uom') or row.get('uom') or 'piece'
                    params.extend((_sku_str(row.get('sku')), str(row.get('name_ar') or '').strip(),
                                   row.get('name_en', '') or '', row.get('type', 'product') or 'product', issue_uom,
                                   cur_cost, cur_cost, stock_in, row.get('category') or row.get('group'),
                                   row.get('purchase_uom') or issue_uom, issue_uom,
                                   _fval(row, 'conversion_factor', default=1) or 1,
                                   _fval(row, 'yield_percent', default=100) or 100,
                                   row.get('execution_type', 'general') or 'general',
                                   _fval(row, 'reorder_point'), _fval(row, 'max_stock'), cur_cost, company_id))
                    value_groups.append("(" + ",".join([p] * 18) + ")")
                    if stock_in > 0:
                        stock_rows.append((_sku_str(row.get('sku')), stock_in, cur_cost))
                cursor.execute(f"INSERT INTO items {cols} VALUES " + ",".join(value_groups), tuple(params))
            inserted = len(insert_rows)
        # Opening-stock movements + FIFO layers for newly inserted items with stock (batched).
        # Item rows already carry current_stock/cost; these movements are the auditable
        # opening trail that the GL backfill uses (reference_type='import_opening').
        openings = 0
        if stock_rows:
            idmap = {}
            skus = [s for s, _q, _c in stock_rows]
            for start in range(0, len(skus), 500):
                part = skus[start:start + 500]
                marks = ",".join([p] * len(part))
                cursor.execute(f"SELECT sku, id FROM items WHERE company_id = {p} AND sku IN ({marks})", tuple([company_id] + part))
                for r in dict_fetchall(cursor, db_type):
                    idmap[r['sku']] = r['id']
            mv_params = []
            layer_params = []
            for sku, qty, ucost in stock_rows:
                iid = idmap.get(sku)
                if iid is None:
                    continue
                mv_params.append((iid, 'in', qty, ucost, round(qty * ucost, 2), 'import_opening', None, None, None, None, None, None, company_id))
                layer_params.append((iid, None, qty, ucost, None, None, 'import_opening', None, company_id))
            if mv_params:
                cursor.executemany("""INSERT INTO inventory_movements
                    (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, store_id, cost_center_id, batch_no, expiry_date, company_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""" if db_type == 'postgres' else """INSERT INTO inventory_movements
                    (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, store_id, cost_center_id, batch_no, expiry_date, company_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", mv_params)
                openings = len(mv_params)
                # Opening physical stock must also be opened in the general ledger.
                # Item rows already contain the stock; only the journal is added.
                for sku, qty, ucost in stock_rows:
                    iid = idmap.get(sku)
                    if iid is None:
                        continue
                    opening_amount = round(float(qty or 0) * float(ucost or 0), 2)
                    if opening_amount <= 0.005:
                        continue
                    cursor.execute(f"""SELECT id FROM inventory_movements
                        WHERE item_id = {p} AND company_id = {p} AND reference_type = 'import_opening'
                        ORDER BY id DESC LIMIT 1""", (iid, company_id))
                    _mid_row = dict_fetchone(cursor, db_type) or {}
                    _mid = _mid_row.get('id')
                    if not _mid:
                        continue
                    safe_post_journal(cursor, db_type, company_id, current_user.get('username'), _today_riyadh().isoformat(),
                                      f"Opening stock {sku}", 'opening_inventory', _mid,
                                      [{'account_code': '1310', 'debit': opening_amount, 'credit': 0},
                                       {'account_code': '3120', 'debit': 0, 'credit': opening_amount}])
            if layer_params:
                cursor.executemany("""INSERT INTO inventory_layers (item_id,store_id,qty_remaining,unit_cost,batch_no,expiry_date,reference_type,reference_id,company_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""" if db_type == 'postgres' else """INSERT INTO inventory_layers (item_id,store_id,qty_remaining,unit_cost,batch_no,expiry_date,reference_type,reference_id,company_id)
                    VALUES (?,?,?,?,?,?,?,?,?)""", layer_params)
        try:
            audit_insert(cursor, db_type, current_user, 'import_items_file', 'items', None, None,
                         {'inserted': inserted, 'updated': updated, 'openings': openings})
        except Exception:
            pass
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'total': len(raw_rows), 'inserted': inserted, 'updated': updated,
                        'openings': openings, 'skipped_duplicates_in_file': dup_in_file,
                        'errors_count': len(errors), 'errors': errors[:100]})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/import/occupancy/confirm', methods=['POST'])
@token_required
def import_occupancy_confirm(current_user):
    data = request.json or {}
    rows = data.get('rows', []) or []
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    inserted = 0; errors = []
    for idx, row in enumerate(rows, start=2):
        try:
            row = _alias_occupancy_row(row)
            unit_code = str(row.get('unit_code') or '').strip()
            unit_id = row.get('unit_id')
            if not unit_id and unit_code:
                cursor.execute(f"SELECT id FROM accommodation_units WHERE code = {p} AND company_id = {p} LIMIT 1", (unit_code, current_user['company_id']))
                urow = cursor.fetchone()
                unit_id = (urow['id'] if isinstance(urow, dict) else urow[0]) if urow else None
            if not unit_id:
                errors.append({'row': idx, 'message': 'unknown unit_code'}); continue
            cursor.execute(f"INSERT INTO occupancy_records (unit_id,record_date,occupied_nights,guests,company_id) VALUES ({p},{p},{p},{p},{p})",
                           (int(unit_id), row.get('record_date') or row.get('date'), _fval(row, 'occupied_nights'), int(_fval(row, 'guests')), current_user['company_id']))
            inserted += 1
        except Exception as e:
            errors.append({'row': idx, 'message': _safe_user_error(e)})
            try:
                conn.rollback()
            except Exception:
                pass
            cursor = conn.cursor()
    conn.commit(); cursor.close()
    return jsonify({'success': True, 'inserted': inserted, 'errors': errors})

# ============================================================
# COUNTRY / CURRENCY / VAT SETTINGS
# ============================================================
COUNTRY_PRESETS = [
    {'country_code': 'EG', 'country_name_ar': 'مصر', 'base_currency': 'EGP', 'currency_name_ar': 'جنيه مصري', 'currency_symbol': 'ج.م', 'vat_rate': 14},
    {'country_code': 'SA', 'country_name_ar': 'السعودية', 'base_currency': 'SAR', 'currency_name_ar': 'ريال سعودي', 'currency_symbol': 'ر.س', 'vat_rate': 15},
    {'country_code': 'AE', 'country_name_ar': 'الإمارات', 'base_currency': 'AED', 'currency_name_ar': 'درهم إماراتي', 'currency_symbol': 'د.إ', 'vat_rate': 5},
    {'country_code': 'QA', 'country_name_ar': 'قطر', 'base_currency': 'QAR', 'currency_name_ar': 'ريال قطري', 'currency_symbol': 'ر.ق', 'vat_rate': 0},
    {'country_code': 'KW', 'country_name_ar': 'الكويت', 'base_currency': 'KWD', 'currency_name_ar': 'دينار كويتي', 'currency_symbol': 'د.ك', 'vat_rate': 0},
    {'country_code': 'JO', 'country_name_ar': 'الأردن', 'base_currency': 'JOD', 'currency_name_ar': 'دينار أردني', 'currency_symbol': 'د.أ', 'vat_rate': 16},
    {'country_code': 'MA', 'country_name_ar': 'المغرب', 'base_currency': 'MAD', 'currency_name_ar': 'درهم مغربي', 'currency_symbol': 'د.م.', 'vat_rate': 20},
    {'country_code': 'US', 'country_name_ar': 'أمريكا', 'base_currency': 'USD', 'currency_name_ar': 'دولار أمريكي', 'currency_symbol': '$', 'vat_rate': 0},
    {'country_code': 'DE', 'country_name_ar': 'ألمانيا', 'base_currency': 'EUR', 'currency_name_ar': 'يورو', 'currency_symbol': '€', 'vat_rate': 19},
    {'country_code': 'FR', 'country_name_ar': 'فرنسا', 'base_currency': 'EUR', 'currency_name_ar': 'يورو', 'currency_symbol': '€', 'vat_rate': 20},
]

def get_company_settings(cursor, db_type, company_id):
    p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM company_settings WHERE company_id = {p} LIMIT 1", (company_id,))
        row = dict_fetchone(cursor, db_type)
    except Exception:
        row = None
    if row:
        return row
    # Fall back to the company's currency column / Saudi defaults
    try:
        cursor.execute(f"SELECT currency FROM companies WHERE id = {p} LIMIT 1", (company_id,))
        crow = dict_fetchone(cursor, db_type)
        cur = (crow or {}).get('currency') or 'SAR'
    except Exception:
        cur = 'SAR'
    for preset in COUNTRY_PRESETS:
        if preset['base_currency'] == cur:
            return dict(preset)
    return {'country_code': 'SA', 'country_name_ar': 'السعودية', 'base_currency': cur, 'currency_name_ar': cur, 'currency_symbol': cur, 'vat_rate': 15}

def get_default_currency(company_id):
    try:
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
        settings = get_company_settings(cursor, db_type, company_id)
        cursor.close()
        return settings.get('base_currency') or 'SAR'
    except Exception:
        return 'SAR'

@app.route('/api/settings', methods=['GET'])
@token_required
def get_settings(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    settings = get_company_settings(cursor, db_type, current_user['company_id'])
    try:
        cursor.execute(f"SELECT id, name_ar, name_en, code, currency FROM companies WHERE id = {p} LIMIT 1", (current_user['company_id'],))
        company = dict_fetchone(cursor, db_type)
    except Exception:
        company = None
    cursor.close()
    return jsonify({'settings': settings, 'presets': COUNTRY_PRESETS, 'company': company})

@app.route('/api/settings', methods=['PUT'])
@require_roles('admin', 'cost_controller', 'general_manager')
def update_settings(current_user):
    data = request.json or {}
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    existing_settings = get_company_settings(cursor, db_type, current_user['company_id']) or {}
    country_code = ((data.get('country_code') or existing_settings.get('country_code') or '')).upper().strip()
    preset = next((x for x in COUNTRY_PRESETS if x['country_code'] == country_code), None)
    # Only apply preset defaults when a country was explicitly sent in this request
    preset = preset if data.get('country_code') else None
    base_currency = (data.get('base_currency') or (preset or {}).get('base_currency') or existing_settings.get('base_currency') or 'SAR').upper()
    merged = dict(existing_settings)
    merged.update(preset or {})
    merged.update({
        'country_code': country_code or (preset or {}).get('country_code', 'SA'),
        'country_name_ar': data.get('country_name_ar') or merged.get('country_name_ar', ''),
        'base_currency': base_currency,
        'currency_name_ar': data.get('currency_name_ar') or merged.get('currency_name_ar', base_currency),
        'currency_symbol': data.get('currency_symbol') or merged.get('currency_symbol', base_currency),
        'vat_rate': float(data['vat_rate']) if data.get('vat_rate') is not None else float(merged.get('vat_rate', 0) or 0),
        'tax_number': str(data.get('tax_number') if data.get('tax_number') is not None else (merged.get('tax_number') or '')).strip(),
        'city': str(data.get('city') if data.get('city') is not None else (merged.get('city') or '')).strip(),
        'postal_code': str(data.get('postal_code') if data.get('postal_code') is not None else (merged.get('postal_code') or '')).strip(),
        'address': str(data.get('address') if data.get('address') is not None else (merged.get('address') or '')).strip(),
        'commercial_register': str(data.get('commercial_register') if data.get('commercial_register') is not None else (merged.get('commercial_register') or '')).strip(),
        'zatca_status': (str(data.get('zatca_status')).strip() if str(data.get('zatca_status') or '').strip() in ('not_configured', 'generation_ready', 'onboarding_pending') else (merged.get('zatca_status') or 'not_configured')),
    })
    try:
        cursor.execute(f"SELECT company_id FROM company_settings WHERE company_id = {p} LIMIT 1", (current_user['company_id'],))
        existing = cursor.fetchone()
        if existing:
            cursor.execute(f"""UPDATE company_settings SET country_code={p}, country_name_ar={p}, base_currency={p},
                currency_name_ar={p}, currency_symbol={p}, vat_rate={p}, tax_number={p}, city={p}, postal_code={p}, address={p}, commercial_register={p}, zatca_status={p} WHERE company_id={p}""",
                (merged['country_code'], merged['country_name_ar'], merged['base_currency'], merged['currency_name_ar'],
                 merged['currency_symbol'], merged['vat_rate'], merged['tax_number'], merged['city'],
                 merged['postal_code'], merged['address'], merged.get('commercial_register', ''), merged.get('zatca_status', 'not_configured'), current_user['company_id']))
        else:
            cursor.execute(f"INSERT INTO company_settings (company_id,country_code,country_name_ar,base_currency,currency_name_ar,currency_symbol,vat_rate,tax_number,city,postal_code,address,commercial_register,zatca_status) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (current_user['company_id'], merged['country_code'], merged['country_name_ar'], merged['base_currency'],
                            merged['currency_name_ar'], merged['currency_symbol'], merged['vat_rate'],
                            merged['tax_number'], merged['city'], merged['postal_code'], merged['address'], merged.get('commercial_register', ''), merged.get('zatca_status', 'not_configured')))
        cursor.execute(f"UPDATE companies SET currency = {p} WHERE id = {p}", (merged['base_currency'], current_user['company_id']))
        if data.get('company_name_ar') or data.get('company_name_en'):
            cursor.execute(f"UPDATE companies SET name_ar = COALESCE({p}, name_ar), name_en = COALESCE({p}, name_en) WHERE id = {p}",
                           (data.get('company_name_ar') or None, data.get('company_name_en') or None, current_user['company_id']))
        audit_insert(cursor, db_type, current_user, 'update_settings', 'company_settings', current_user['company_id'], None, merged)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'settings': merged})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

# ============================================================
# ACCOUNTING: CHART / JOURNALS / STATEMENTS / VAT / DEPRECIATION
# ============================================================
@app.route('/api/accounts', methods=['GET'])
@token_required
def get_accounts(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT a.*, COALESCE(SUM(jl.debit),0) AS total_debit, COALESCE(SUM(jl.credit),0) AS total_credit,
        COALESCE(SUM(jl.debit),0) - COALESCE(SUM(jl.credit),0) AS balance
        FROM chart_of_accounts a
        LEFT JOIN journal_lines jl ON jl.account_id = a.id
        LEFT JOIN journal_entries je ON je.id = jl.journal_id AND je.company_id = {p}
        WHERE a.company_id = {p}
        GROUP BY a.id ORDER BY a.code""", (current_user['company_id'], current_user['company_id']))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    # Display-safe balance signs + normal balance + abnormal + direction + currency;
    # retain raw `balance` (debit-positive) for backwards compatibility.
    currency = 'SAR'
    try:
        settings = get_company_settings(get_db(), get_db_type(), current_user['company_id']) or {}
        currency = settings.get('base_currency') or settings.get('currency') or 'SAR'
    except Exception:
        pass
    credit_types = {'liability', 'equity', 'income'}; debit_types = {'asset', 'expense'}
    for r in rows:
        raw = round(float(r.get('total_debit') or 0) - float(r.get('total_credit') or 0), 2); atype = (r.get('account_type') or '').lower()
        normal_signed = -raw if atype in credit_types else raw
        direction = 'credit' if raw < -0.005 else 'debit' if raw > 0.005 else 'zero'
        normal_direction = 'credit' if atype in credit_types else 'debit'
        r.update({
            'balance': raw, 'raw_balance': raw, 'balance_raw': raw,
            'signed_balance': raw, 'balance_signed': raw,
            'normal_balance': round(normal_signed, 2), 'balance_normal': round(normal_signed, 2), 'normal_balance_amount': round(abs(raw), 2),
            'credit_balance': round(max(-raw, 0.0), 2), 'debit_balance': round(max(raw, 0.0), 2),
            'credit': round(max(-raw, 0.0), 2), 'debit': round(max(raw, 0.0), 2), 'absolute_balance': round(abs(raw), 2),
            'balance_direction': direction, 'direction': direction, 'normal_direction': normal_direction, 'normal_balance_direction': normal_direction,
            'is_credit': raw < -0.005, 'is_debit': raw > 0.005, 'credit_balance_direction': direction == 'credit',
            'is_abnormal': bool(raw < -0.005 if atype in debit_types else raw > 0.005 if atype in credit_types else False),
            'is_normal_balance': bool(raw < -0.005 if atype in credit_types else raw > 0.005 if atype in debit_types else True),
            'currency': currency,
        })
    return jsonify({'accounts': rows})

@app.route('/api/accounts', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def add_account(current_user):
    data = request.json or {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب غير صالح.'}), 400
    # ---- Standard chart validation (no invalid account can be created) ----
    code = str(data.get('code') or '').strip()
    name_ar = str(data.get('name_ar') or '').strip()
    name_en = str(data.get('name_en') or '').strip()
    atype = str(data.get('account_type') or '').strip().lower()
    if not re.fullmatch(r'\d{4}', code):
        return jsonify({'success': False, 'message': 'كود الحساب يجب أن يكون 4 أرقام (مثال: 5131).'}), 400
    if not name_ar or len(name_ar) > 200:
        return jsonify({'success': False, 'message': 'اسم الحساب بالعربية إلزامي (حتى 200 حرف).'}), 400
    if atype not in _ACCOUNT_TYPE_BY_PREFIX.values():
        return jsonify({'success': False, 'message': 'نوع الحساب غير صالح. الأنواع المسموحة: asset, liability, equity, income, expense.'}), 400
    expected_type = _ACCOUNT_TYPE_BY_PREFIX.get(code[0])
    if expected_type != atype:
        return jsonify({'success': False,
                        'message': f'تعارض تصنيف: الكود {code} يبدأ بـ {code[0]} ({expected_type}) ولا يطابق النوع {atype}.'}), 400
    parent_id = data.get('parent_id') or None
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT id FROM chart_of_accounts WHERE code = {p} AND company_id = {p} LIMIT 1", (code, current_user['company_id']))
        if cursor.fetchone():
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': f'كود الحساب {code} مستخدم بالفعل في هذه الشركة.'}), 400
        if parent_id not in (None, ''):
            try:
                parent_id = int(parent_id)
            except (TypeError, ValueError):
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': 'الحساب الأب غير صحيح.'}), 400
            if parent_id <= 0:
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': 'الحساب الأب غير صحيح.'}), 400
            cursor.execute(f"SELECT account_type FROM chart_of_accounts WHERE id = {p} AND company_id = {p} LIMIT 1", (parent_id, current_user['company_id']))
            prow = dict_fetchone(cursor, db_type)
            if not prow:
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': 'الحساب الأب غير موجود في هذه الشركة.'}), 400
            if (prow.get('account_type') or '').lower() != atype:
                conn.rollback(); cursor.close()
                return jsonify({'success': False, 'message': 'نوع الحساب الفرعي يجب أن يطابق نوع الحساب الأب.'}), 400
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO chart_of_accounts (code,name_ar,name_en,account_type,parent_id,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (code, name_ar, name_en, atype, parent_id, current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO chart_of_accounts (code,name_ar,name_en,account_type,parent_id,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                           (code, name_ar, name_en, atype, parent_id, current_user['company_id']))
            new_id = cursor.lastrowid
        audit_insert(cursor, db_type, current_user, 'create', 'account', new_id, None,
                     {'code': code, 'name_ar': name_ar, 'account_type': atype, 'parent_id': parent_id})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/journal-entries', methods=['GET'])
@token_required
def get_journal_entries(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    from_date = request.args.get('from') or ''
    to_date = request.args.get('to') or ''
    date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
    q = f"SELECT je.* FROM journal_entries je WHERE je.company_id = {p}"
    params = [current_user['company_id']]
    if from_date:
        q += f" AND {date_expr} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {date_expr} <= {p}"; params.append(to_date)
    q += " ORDER BY je.id DESC LIMIT 200"
    cursor.execute(q, tuple(params))
    rows = dict_fetchall(cursor, db_type)
    for je in rows:
        cursor.execute(f"""SELECT jl.*, a.code AS account_code, a.name_ar AS account_name FROM journal_lines jl
            LEFT JOIN chart_of_accounts a ON jl.account_id = a.id WHERE jl.journal_id = {p}""", (je['id'],))
        je['lines'] = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'journal_entries': rows})

@app.route('/api/journal-entries', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def add_journal_entry(current_user):
    data = request.json or {}
    entry_date = data.get('entry_date') or datetime.date.today().isoformat()
    lines = data.get('lines', []) or []
    if len(lines) < 2:
        return jsonify({'success': False, 'message': 'أضف سطرين على الأقل للقيد'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if is_period_closed(cursor, db_type, entry_date, current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'الفترة المحاسبية مغلقة'}), 400
    try:
        journal_id = post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'),
                                  entry_date, data.get('description', ''), data.get('reference_type', 'manual'),
                                  data.get('reference_id'), lines)
        audit_insert(cursor, db_type, current_user, 'create', 'journal_entry', journal_id, None, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': journal_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        _raw = str(e)
        _msg = _safe_user_error(e)
        if 'not balanced' in _raw:
            _td = round(sum(float(l.get('debit', 0) or 0) for l in lines if isinstance(l, dict)), 2)
            _tc = round(sum(float(l.get('credit', 0) or 0) for l in lines if isinstance(l, dict)), 2)
            _msg = f'القيد غير متوازن — المدين {_td} والدائن {_tc}، يجب تساويهما'
        return jsonify({'success': False, 'message': _msg}), 400

def _account_balances(cursor, db_type, company_id, from_date='', to_date=''):
    # Normalize date/datetime params to ISO strings: on Postgres the compared
    # expression is to_char(...) (text), and text <= date raises an operator
    # error that aborted the Statement of Changes in Equity report.
    if isinstance(from_date, (datetime.date, datetime.datetime)):
        from_date = from_date.isoformat()[:10]
    if isinstance(to_date, (datetime.date, datetime.datetime)):
        to_date = to_date.isoformat()[:10]
    p = _ph(db_type)
    date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
    q = f"""SELECT a.id AS account_id, a.code, a.name_ar, a.account_type,
        COALESCE(SUM(jl.debit),0) AS total_debit, COALESCE(SUM(jl.credit),0) AS total_credit
        FROM chart_of_accounts a
        LEFT JOIN journal_lines jl ON jl.account_id = a.id
        LEFT JOIN journal_entries je ON je.id = jl.journal_id AND je.company_id = {p}
        WHERE a.company_id = {p}"""
    params = [company_id, company_id]
    if from_date:
        q += f" AND {date_expr} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {date_expr} <= {p}"; params.append(to_date)
    q += " GROUP BY a.id, a.code, a.name_ar, a.account_type ORDER BY a.code"
    cursor.execute(q, tuple(params))
    return dict_fetchall(cursor, db_type)

@app.route('/api/reports/trial-balance', methods=['GET'])
@token_required
def trial_balance(current_user):
    from_date = request.args.get('from') or ''
    to_date = request.args.get('to') or ''
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
    rows = _account_balances(cursor, db_type, current_user['company_id'], from_date, to_date)
    cursor.close()
    total_debit = sum(float(r['total_debit'] or 0) for r in rows)
    total_credit = sum(float(r['total_credit'] or 0) for r in rows)
    out = []
    for r in rows:
        bal_dr = float(r['total_debit'] or 0) - float(r['total_credit'] or 0)
        out.append({**r, 'balance_debit': round(bal_dr, 2) if bal_dr > 0 else 0,
                    'balance_credit': round(-bal_dr, 2) if bal_dr < 0 else 0})
    return jsonify({'from': from_date, 'to': to_date, 'trial_balance': out,
                    'total_debit': round(total_debit, 2), 'total_credit': round(total_credit, 2),
                    'balanced': abs(total_debit - total_credit) <= 0.01})

@app.route('/api/admin/cleanup-test-data', methods=['POST'])
@require_roles('admin')
def cleanup_test_data(current_user):
    """Owner-authorized cleanup (Tour 25 decision): archive every row it
    deletes into test_data_archive (JSON + timestamp), then delete TEST tour
    records and their GL journals. dry_run=true reports scope only."""
    data = request.json or {}
    dry_run = bool(data.get('dry_run'))
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)

    def _is_test(v):
        return isinstance(v, str) and v.strip().upper().startswith('TEST')

    def _all(table):
        cursor.execute(f"SELECT * FROM {table}")
        return dict_fetchall(cursor, db_type)

    def _all_opt(table):
        try:
            return _all(table)
        except Exception:
            conn.rollback()
            return []

    def _ids(rows, fields):
        return [r['id'] for r in rows if any(_is_test(r.get(f)) for f in fields)]

    def _uncertain(table, rows, fields):
        out = []
        for r in rows:
            vals = [str(r.get(f) or '') for f in fields]
            if any('TEST' in v.upper() for v in vals) and not any(_is_test(r.get(f)) for f in fields):
                out.append({'table': table, 'id': r.get('id'), 'label': ' / '.join(v for v in vals if v)[:120]})
        return out

    counts = {}
    try:
        items = _all('items'); item_ids = _ids(items, ('sku', 'name_ar', 'name_en'))
        recipes = _all('recipes'); recipe_ids = _ids(recipes, ('code', 'name_ar', 'name_en'))
        assets = _all('assets'); asset_ids = _ids(assets, ('asset_code', 'name_ar'))
        units = _all('accommodation_units'); unit_ids = _ids(units, ('code', 'name_ar'))
        customers = _all('customers'); customer_ids = _ids(customers, ('code', 'name_ar', 'name_en'))
        customer_names = {r.get('name_ar') for r in customers if r.get('id') in customer_ids}
        custody = _all('staff_custody')
        custody_ids = [r['id'] for r in custody if _is_test(r.get('employee_name')) or r.get('asset_id') in asset_ids]
        petty = _all('petty_cash_expenses'); petty_ids = _ids(petty, ('employee_name', 'description'))
        supplier_payments_all = _all_opt('supplier_payments')
        supplier_payment_ids = _ids(supplier_payments_all, ('supplier_name', 'notes'))
        cost_entries = _all('cost_entries'); cost_entry_ids = _ids(cost_entries, ('description',))
        boms = _all_opt('production_boms'); bom_ids = _ids(boms, ('code', 'name_ar'))
        work_orders_all = _all('work_orders')
        work_order_ids = [r['id'] for r in work_orders_all
                          if any(_is_test(r.get(f)) for f in ('wo_number', 'product_name_ar', 'product_sku')) or r.get('bom_id') in bom_ids]
        sale_items = _all('pos_sale_items')
        sale_ids = sorted({r['sale_id'] for r in sale_items if r.get('item_id') in item_ids or r.get('recipe_id') in recipe_ids})
        sales_all = _all('pos_sales')
        sale_ids += [r['id'] for r in sales_all if (_is_test(r.get('sale_number')) or r.get('customer_id') in customer_ids) and r['id'] not in sale_ids]
        spoilage = _all('spoilage_log')
        spoilage_ids = [r['id'] for r in spoilage if r.get('item_id') in item_ids or _is_test(r.get('reason'))]
        movements = _all('inventory_movements')
        movement_ids = [r['id'] for r in movements if r.get('item_id') in item_ids]
        layers = _all_opt('inventory_layers')
        occupancy = _all('occupancy_records'); occupancy_ids = [r['id'] for r in occupancy if r.get('unit_id') in unit_ids]
        maintenance = _all('maintenance_orders'); maintenance_ids = [r['id'] for r in maintenance if r.get('asset_id') in asset_ids]
        grn_items = _all_opt('grn_items'); grn_ids = sorted({r['grn_id'] for r in grn_items if r.get('item_id') in item_ids and r.get('grn_id') is not None})
        grn_ids += [r['id'] for r in _all_opt('goods_receipts')
                    if (_is_test(r.get('grn_number')) or _is_test(r.get('supplier_name')) or _is_test(r.get('notes'))) and r['id'] not in grn_ids]
        pr_items_all = _all_opt('pr_items')
        pr_ids = sorted({r['pr_id'] for r in pr_items_all if r.get('item_id') in item_ids and r.get('pr_id') is not None})
        prs_all = _all_opt('purchase_requisitions')
        pr_ids += [r['id'] for r in prs_all if _is_test(r.get('pr_number')) and r['id'] not in pr_ids]
        deposits = _all_opt('customer_deposits')
        deposit_ids = [r['id'] for r in deposits if r.get('customer_name') in customer_names]
        settlements_all = _all_opt('customer_settlements')
        settlement_ids = [r['id'] for r in settlements_all if r.get('customer_id') in set(customer_ids)]
        transfers_all = _all_opt('internal_transfers')
        transfer_ids = [r['id'] for r in transfers_all if r.get('item_id') in set(item_ids)]
        goods_all = _all_opt('goods_receipts')
        supplier_payment_ids += [r['id'] for r in supplier_payments_all if r.get('grn_id') in grn_ids and r['id'] not in supplier_payment_ids]
        pr_approvals_all = _all_opt('pr_approvals')
        bom_items_all = _all_opt('production_bom_items')
        journal_lines_all = _all('journal_lines')
        ing_all = _all('recipe_ingredients')
        journals = _all('journal_entries')
        sales_returns_all = _all_opt('sales_returns')
        sales_return_items_all = _all_opt('sales_return_items')
        sales_return_ids = _ids(sales_returns_all, ('return_number', 'reason'))
        for _sr in sales_returns_all:
            if _sr.get('sale_id') in set(sale_ids) or _sr.get('customer_id') in set(customer_ids):
                if _sr.get('id') not in sales_return_ids: sales_return_ids.append(_sr['id'])
        for _sri in sales_return_items_all:
            if (_sri.get('item_id') in set(item_ids) or _sri.get('recipe_id') in set(recipe_ids)) and _sri.get('return_id') not in sales_return_ids:
                sales_return_ids.append(_sri['return_id'])
        _ref_map = {'pos_sale': sale_ids, 'pos_cogs': sale_ids, 'spoilage': spoilage_ids, 'petty_cash': petty_ids,
                    'asset_purchase': asset_ids, 'depreciation': asset_ids, 'inventory_movement': movement_ids,
                    'goods_receipt': grn_ids, 'item_writeoff': item_ids,
                    'sales_return': sales_return_ids, 'sales_return_cogs': sales_return_ids,
                    'supplier_payment': supplier_payment_ids, 'supplier_payment_reversal': supplier_payment_ids,
                    'customer_settlement': settlement_ids, 'customer_settlement_reversal': settlement_ids,
                    'customer_deposit': deposit_ids, 'customer_deposit_recognition': deposit_ids,
                    'opening_inventory': list(item_ids) + list(movement_ids)}
        journal_ids = [r['id'] for r in journals
                       if _is_test(r.get('description')) or r.get('reference_id') in _ref_map.get(r.get('reference_type'), [])]
        uncertain = []
        uncertain += _uncertain('items', items, ('sku', 'name_ar', 'name_en'))
        uncertain += _uncertain('recipes', recipes, ('code', 'name_ar', 'name_en'))
        uncertain += _uncertain('assets', assets, ('asset_code', 'name_ar'))
        uncertain += _uncertain('accommodation_units', units, ('code', 'name_ar'))
        uncertain += _uncertain('customers', customers, ('code', 'name_ar', 'name_en'))

        if not dry_run:
            if db_type == 'postgres':
                cursor.execute("CREATE TABLE IF NOT EXISTS test_data_archive (id SERIAL PRIMARY KEY, source_table VARCHAR(100) NOT NULL, row_json TEXT NOT NULL, archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            else:
                cursor.execute("CREATE TABLE IF NOT EXISTS test_data_archive (id INTEGER PRIMARY KEY AUTOINCREMENT, source_table TEXT NOT NULL, row_json TEXT NOT NULL, archived_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")

        def _purge(label, rows, sql, params_list):
            counts[label] = len(rows)
            if dry_run or not rows:
                return
            for _r in rows:
                cursor.execute(f"INSERT INTO test_data_archive (source_table, row_json) VALUES ({p},{p})", (label, json.dumps(_r, default=str)))
            for _pr in params_list:
                cursor.execute(sql, _pr)
            print(f"cleanup-test-data [{label}]: {len(rows)} row(s) archived and deleted")

        def _by_ids(rows, ids):
            idset = set(ids)
            return [r for r in rows if r.get('id') in idset]

        journal_lines = [r for r in journal_lines_all if r.get('journal_id') in set(journal_ids)]
        _purge('journal_lines', journal_lines, f"DELETE FROM journal_lines WHERE journal_id = {p}", [(j,) for j in journal_ids])
        _purge('journal_entries', _by_ids(journals, journal_ids), f"DELETE FROM journal_entries WHERE id = {p}", [(i,) for i in journal_ids])
        _purge('sales_return_items', [r for r in sales_return_items_all if r.get('return_id') in set(sales_return_ids)], f"DELETE FROM sales_return_items WHERE id = {p}", [(r['id'],) for r in sales_return_items_all if r.get('return_id') in set(sales_return_ids)])
        _purge('sales_returns', _by_ids(sales_returns_all, sales_return_ids), f"DELETE FROM sales_returns WHERE id = {p}", [(i,) for i in sales_return_ids])
        _purge('pos_sale_items', [r for r in sale_items if r.get('sale_id') in set(sale_ids)], f"DELETE FROM pos_sale_items WHERE sale_id = {p}", [(i,) for i in sale_ids])
        _psi_ref_rows = [r for r in sale_items if r.get('sale_id') not in set(sale_ids) and (r.get('item_id') in set(item_ids) or r.get('recipe_id') in set(recipe_ids))]
        _purge('pos_sale_items_by_ref', _psi_ref_rows, f"DELETE FROM pos_sale_items WHERE id = {p}", [(r['id'],) for r in _psi_ref_rows])
        _purge('pos_sales', _by_ids(sales_all, sale_ids), f"DELETE FROM pos_sales WHERE id = {p}", [(i,) for i in sale_ids])
        _purge('spoilage_log', _by_ids(spoilage, spoilage_ids), f"DELETE FROM spoilage_log WHERE id = {p}", [(i,) for i in spoilage_ids])
        _purge('supplier_payments', _by_ids(supplier_payments_all, supplier_payment_ids), f"DELETE FROM supplier_payments WHERE id = {p}", [(i,) for i in supplier_payment_ids])
        _purge('inventory_layers', [r for r in layers if r.get('item_id') in set(item_ids)], f"DELETE FROM inventory_layers WHERE item_id = {p}", [(i,) for i in item_ids])
        _purge('inventory_movements', _by_ids(movements, movement_ids), f"DELETE FROM inventory_movements WHERE id = {p}", [(i,) for i in movement_ids])
        _purge('grn_items', [r for r in grn_items if r.get('item_id') in set(item_ids) or r.get('grn_id') in set(grn_ids)],
               f"DELETE FROM grn_items WHERE id = {p}",
               [(r['id'],) for r in grn_items if r.get('item_id') in set(item_ids) or r.get('grn_id') in set(grn_ids)])
        _purge('goods_receipts', _by_ids(goods_all, grn_ids), f"DELETE FROM goods_receipts WHERE id = {p}", [(i,) for i in grn_ids])
        _purge('pr_items', [r for r in pr_items_all if r.get('item_id') in set(item_ids) or r.get('pr_id') in set(pr_ids)], f"DELETE FROM pr_items WHERE id = {p}", [(r['id'],) for r in pr_items_all if r.get('item_id') in set(item_ids) or r.get('pr_id') in set(pr_ids)])
        _purge('pr_approvals', [r for r in pr_approvals_all if r.get('pr_id') in set(pr_ids)], f"DELETE FROM pr_approvals WHERE pr_id = {p}", [(i,) for i in pr_ids])
        _purge('purchase_requisitions', _by_ids(prs_all, pr_ids), f"DELETE FROM purchase_requisitions WHERE id = {p}", [(i,) for i in pr_ids])
        ing_recipe_rows = [r for r in ing_all if r.get('recipe_id') in set(recipe_ids)]
        ing_sub_rows = [r for r in ing_all if r.get('recipe_id') not in set(recipe_ids) and r.get('sub_recipe_id') in set(recipe_ids)]
        _purge('recipe_ingredients', ing_recipe_rows, f"DELETE FROM recipe_ingredients WHERE recipe_id = {p}", [(i,) for i in recipe_ids])
        _purge('recipe_ingredients_sub', ing_sub_rows, f"DELETE FROM recipe_ingredients WHERE sub_recipe_id = {p}", [(i,) for i in recipe_ids])
        _purge('recipes', _by_ids(recipes, recipe_ids), f"DELETE FROM recipes WHERE id = {p}", [(i,) for i in recipe_ids])
        _purge('work_orders', _by_ids(work_orders_all, work_order_ids), f"DELETE FROM work_orders WHERE id = {p}", [(i,) for i in work_order_ids])
        _wo_item_rows = [r for r in work_orders_all if r.get('id') not in set(work_order_ids) and r.get('product_item_id') in set(item_ids)]
        _purge('work_orders_by_item', _wo_item_rows, f"DELETE FROM work_orders WHERE id = {p}", [(r['id'],) for r in _wo_item_rows])
        _purge('production_bom_items', [r for r in bom_items_all if r.get('bom_id') in set(bom_ids)], f"DELETE FROM production_bom_items WHERE bom_id = {p}", [(i,) for i in bom_ids])
        _bom_item_rows = [r for r in bom_items_all if r.get('bom_id') not in set(bom_ids) and r.get('item_id') in set(item_ids)]
        _purge('production_bom_items_by_item', _bom_item_rows, f"DELETE FROM production_bom_items WHERE id = {p}", [(r['id'],) for r in _bom_item_rows])
        _purge('production_boms', _by_ids(boms, bom_ids), f"DELETE FROM production_boms WHERE id = {p}", [(i,) for i in bom_ids])
        _purge('occupancy_records', _by_ids(occupancy, occupancy_ids), f"DELETE FROM occupancy_records WHERE id = {p}", [(i,) for i in occupancy_ids])
        _purge('accommodation_units', _by_ids(units, unit_ids), f"DELETE FROM accommodation_units WHERE id = {p}", [(i,) for i in unit_ids])
        _purge('staff_custody', _by_ids(custody, custody_ids), f"DELETE FROM staff_custody WHERE id = {p}", [(i,) for i in custody_ids])
        _purge('petty_cash_expenses', _by_ids(petty, petty_ids), f"DELETE FROM petty_cash_expenses WHERE id = {p}", [(i,) for i in petty_ids])
        _purge('cost_entries', _by_ids(cost_entries, cost_entry_ids), f"DELETE FROM cost_entries WHERE id = {p}", [(i,) for i in cost_entry_ids])
        _purge('maintenance_orders', _by_ids(maintenance, maintenance_ids), f"DELETE FROM maintenance_orders WHERE id = {p}", [(i,) for i in maintenance_ids])
        _purge('assets', _by_ids(assets, asset_ids), f"DELETE FROM assets WHERE id = {p}", [(i,) for i in asset_ids])
        _purge('customer_deposits', _by_ids(deposits, deposit_ids), f"DELETE FROM customer_deposits WHERE id = {p}", [(i,) for i in deposit_ids])
        _purge('customer_settlements', _by_ids(settlements_all, settlement_ids), f"DELETE FROM customer_settlements WHERE id = {p}", [(i,) for i in settlement_ids])
        _purge('customers', _by_ids(customers, customer_ids), f"DELETE FROM customers WHERE id = {p}", [(i,) for i in customer_ids])
        _purge('internal_transfers', _by_ids(transfers_all, transfer_ids), f"DELETE FROM internal_transfers WHERE id = {p}", [(i,) for i in transfer_ids])
        _ing_item_rows = [r for r in ing_all if r.get('recipe_id') not in set(recipe_ids) and r.get('item_id') in set(item_ids)]
        _purge('recipe_ingredients_by_item', _ing_item_rows, f"DELETE FROM recipe_ingredients WHERE id = {p}", [(r['id'],) for r in _ing_item_rows])
        _purge('items', _by_ids(items, item_ids), f"DELETE FROM items WHERE id = {p}", [(i,) for i in item_ids])

        cursor.execute("SELECT COALESCE(SUM(debit),0) AS d, COALESCE(SUM(credit),0) AS c FROM journal_lines")
        _gltot = dict_fetchone(cursor, db_type) or {}
        _gl_d = float(_gltot.get('d') or 0); _gl_c = float(_gltot.get('c') or 0)
        archived_total = sum(counts.values())
        print(f"cleanup-test-data {'(dry run)' if dry_run else 'done'}: archived={archived_total} counts={counts} gl_debit={_gl_d} gl_credit={_gl_c}")
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
        cursor.close()
        return jsonify({'success': True, 'dry_run': dry_run, 'counts': counts, 'archived_total': archived_total,
                        'uncertain': uncertain,
                        'gl': {'total_debit': round(_gl_d, 2), 'total_credit': round(_gl_c, 2), 'balanced': abs(_gl_d - _gl_c) <= 0.01}})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400


# ============================================================
# CLEAR SYSTEM / تصفير النظام (Company-scoped, users + settings + chart kept)
# ============================================================
def _clear_system_tables(cursor, db_type, p, company_id):
    """Delete ALL operational data for one company in FK-safe order.
    Keeps: companies, company_settings, users, chart_of_accounts,
           cost_centers, stores, cost_accounts, password_resets,
           welcome_messages, welcome_template_settings.
    Returns per-table deleted counts."""
    counts = {}

    def _purge(table, where_clause, params, optional=False):
        # Postgres aborts the whole transaction on any statement error, so
        # probe optional tables inside a savepoint (SQLite needs none: a
        # failed statement there does not abort the transaction, and an
        # outermost RELEASE would commit early and break atomicity).
        use_sp = db_type == 'postgres'
        if use_sp:
            cursor.execute("SAVEPOINT clear_purge")
        try:
            cursor.execute(f"SELECT COUNT(*) AS c FROM {table} WHERE {where_clause}", tuple(params))
            row = cursor.fetchone()
            n = int(row['c'] if isinstance(row, dict) else row[0])
            counts[table] = n
            if n:
                cursor.execute(f"DELETE FROM {table} WHERE {where_clause}", tuple(params))
            if use_sp:
                cursor.execute("RELEASE SAVEPOINT clear_purge")
            return n
        except Exception as e:
            if use_sp:
                try:
                    cursor.execute("ROLLBACK TO SAVEPOINT clear_purge")
                    cursor.execute("RELEASE SAVEPOINT clear_purge")
                except Exception:
                    raise e
            msg = str(e).lower(); tname = type(e).__name__
            missing = (tname in ('UndefinedTable', 'UndefinedColumn')
                       or 'no such table' in msg or 'does not exist' in msg
                       or 'no such column' in msg)
            if optional and missing:
                counts[table] = 0
                return 0
            raise

    # 1. Journal lines + entries (financial core)
    _purge('journal_lines', f"journal_id IN (SELECT id FROM journal_entries WHERE company_id = {p})", [company_id])
    _purge('journal_entries', f"company_id = {p}", [company_id])

    # 2. Sales returns + package allocations BEFORE sales (FK: sales_returns.sale_id,
    #    sales_return_items.sale_item_id, package_allocations.sale_id -> pos_sales/pos_sale_items)
    _purge('sales_return_items', f"return_id IN (SELECT id FROM sales_returns WHERE company_id = {p})", [company_id])
    _purge('sales_returns', f"company_id = {p}", [company_id])
    _purge('package_allocations', f"sale_id IN (SELECT id FROM pos_sales WHERE company_id = {p})", [company_id], optional=True)
    _purge('pos_sale_fingerprints', f"company_id = {p}", [company_id], optional=True)

    # 3. Sales / POS items then sales
    _purge('pos_sale_items', f"sale_id IN (SELECT id FROM pos_sales WHERE company_id = {p})", [company_id])
    _purge('pos_sales', f"company_id = {p}", [company_id])

    # 4. Customer settlements (collections)
    _purge('customer_settlements', f"company_id = {p}", [company_id])

    # 5. Supplier payments
    _purge('supplier_payments', f"company_id = {p}", [company_id])

    # 6. Petty cash
    _purge('petty_cash_expenses', f"company_id = {p}", [company_id])

    # 7. Customer deposits
    _purge('customer_deposits', f"company_id = {p}", [company_id])

    # 8. Cost entries
    _purge('cost_entries', f"company_id = {p}", [company_id])

    # 9. GRN items + goods receipts
    _purge('grn_items', f"grn_id IN (SELECT id FROM goods_receipts WHERE company_id = {p})", [company_id])
    _purge('goods_receipts', f"company_id = {p}", [company_id])

    # 10. Purchase requisitions + items + approvals
    _purge('pr_items', f"pr_id IN (SELECT id FROM purchase_requisitions WHERE company_id = {p})", [company_id])
    _purge('pr_approvals', f"pr_id IN (SELECT id FROM purchase_requisitions WHERE company_id = {p})", [company_id])
    _purge('purchase_requisitions', f"company_id = {p}", [company_id])

    # 11. Work orders
    _purge('work_orders', f"company_id = {p}", [company_id])

    # 12. Production BOMs + items
    _purge('production_bom_items', f"bom_id IN (SELECT id FROM production_boms WHERE company_id = {p})", [company_id])
    _purge('production_boms', f"company_id = {p}", [company_id])

    # 13. Inventory layers + movements
    _purge('inventory_layers', f"company_id = {p}", [company_id])
    _purge('inventory_movements', f"company_id = {p}", [company_id])

    # 14. Recipe ingredients + recipes
    _purge('recipe_ingredients', f"recipe_id IN (SELECT id FROM recipes WHERE company_id = {p})", [company_id])
    _purge('recipes', f"company_id = {p}", [company_id])

    # 14b. Item/asset dependents BEFORE items/assets (FK: spoilage_log.item_id,
    #      internal_transfers.item_id -> items; staff_custody.asset_id,
    #      maintenance_orders.asset_id -> assets)
    _purge('spoilage_log', f"company_id = {p}", [company_id])
    _purge('internal_transfers', f"company_id = {p}", [company_id])
    _purge('staff_custody', f"company_id = {p}", [company_id])
    _purge('maintenance_orders', f"company_id = {p}", [company_id])

    # 15. Assets then items (after bom_items/recipe_ingredients referenced them)
    _purge('assets', f"company_id = {p}", [company_id])
    _purge('items', f"company_id = {p}", [company_id])

    # 16. Sales orders then customers
    _purge('sales_orders', f"company_id = {p}", [company_id], optional=True)
    _purge('customers', f"company_id = {p}", [company_id])

    # 18. Accommodation + occupancy
    _purge('occupancy_records', f"company_id = {p}", [company_id])
    _purge('accommodation_units', f"company_id = {p}", [company_id])

    # 22. Labor timesheets
    _purge('labor_timesheets', f"company_id = {p}", [company_id])

    # 23. Budgets
    _purge('budgets', f"company_id = {p}", [company_id])

    # 24. Periods (fresh start) + price lists + platform notifications for this company
    _purge('accounting_periods', f"company_id = {p}", [company_id])
    _purge('price_lists', f"company_id = {p}", [company_id], optional=True)
    _purge('platform_notifications', f"ref_company_id = {p}", [company_id], optional=True)

    # 25. Document reversals + idempotency (no FK to documents; safe anytime)
    _purge('document_reversals', f"company_id = {p}", [company_id])
    _purge('idempotency_keys', f"company_id = {p}", [company_id])
    # NOTE: test_data_archive is intentionally KEPT — it holds the verified backup
    # archive written by clear_system just before deletion. Purging it would destroy
    # the only restore copy (and earlier code purged everything incl. other companies).

    # 25a. Payroll payments (salary disbursements; keep timesheets/accruals above)
    _purge('payroll_payments', f"company_id = {p}", [company_id], optional=True)

    # 25b. Hotels unit (optional tables: older DBs may not have them yet).
    # FK-safe order: invoice lines/payments -> invoices -> outlet items/orders
    # -> folio items/folios -> stays -> tasks/requests/audits -> reservations
    # -> rooms -> rate overrides/plans/types -> outlets/services -> properties.
    _purge('hotel_company_invoice_lines', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_company_invoice_payments', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_company_invoices', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_outlet_order_items', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_outlet_orders', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_folio_items', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_folios', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_stays', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_housekeeping_tasks', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_maintenance_requests', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_night_audits', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_reservations', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_rooms', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_rate_overrides', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_rate_plans', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_room_types', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_outlets', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_services', f"company_id = {p}", [company_id], optional=True)
    _purge('hotel_properties', f"company_id = {p}", [company_id], optional=True)

    # 26. Alerts
    _purge('alerts_tbl', f"company_id = {p}", [company_id])

    return counts


@app.route('/api/admin/clear-system', methods=['POST'])
@require_roles('admin')
def clear_system(current_user):
    """Clear ALL operational data for the current company only.

    Keeps: users + permissions, company_settings (SAR, 15% VAT),
    chart_of_accounts, cost_centers, stores, cost_accounts.
    Multi-company safe: only current_user's company is touched.
    Requires explicit confirm=true + reason. Archives every deleted row
    into test_data_archive before deletion (verified backup).
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب غير صالح.'}), 400

    # Explicit safety confirmations
    if data.get('confirm') is not True:
        return jsonify({'success': False,
                        'message': 'التأكيد الصريح مطلوب. أرسل confirm=true معreason.'}), 400

    reason = str(data.get('reason') or '').strip()
    if len(reason) < 3 or len(reason) > 500:
        return jsonify({'success': False, 'message': 'سبب المسح إلزامي (3–500 حرف).'}), 400

    dry_run = bool(data.get('dry_run'))
    company_id = current_user['company_id']
    conn = None; cursor = None
    try:
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)

        # ---- 1. Verified backup: row counts + sha256 of all operational tables ----
        backup_tables = [
            'companies','company_settings','users','chart_of_accounts','cost_centers','stores','cost_accounts',
            'items','cost_entries','inventory_movements','inventory_layers','recipes','recipe_ingredients',
            'assets','maintenance_orders','spoilage_log','staff_custody','purchase_requisitions','pr_items',
            'pr_approvals','goods_receipts','grn_items','pos_sales','pos_sale_items','package_allocations',
            'accommodation_units','occupancy_records','internal_transfers','journal_entries','journal_lines',
            'supplier_payments','customer_deposits','labor_timesheets','budgets','accounting_periods',
            'audit_log','sales_returns','sales_return_items','customer_settlements','petty_cash_expenses',
            'work_orders','production_boms','production_bom_items','test_data_archive','idempotency_keys',
            'password_resets','alerts_tbl','welcome_messages','welcome_template_settings','document_reversals',
            'pos_sale_fingerprints','sales_orders','price_lists','platform_notifications',
            'hotel_properties','hotel_room_types','hotel_rooms','hotel_rate_plans','hotel_rate_overrides',
            'hotel_services','hotel_reservations','hotel_stays','hotel_folios','hotel_folio_items',
            'hotel_night_audits','hotel_housekeeping_tasks','hotel_maintenance_requests','payroll_payments',
            'hotel_outlets','hotel_outlet_orders','hotel_outlet_order_items',
            'hotel_company_invoices','hotel_company_invoice_lines','hotel_company_invoice_payments'
        ]
        # Child tables have NO company_id column: scope them via their parent
        # (probing them with WHERE company_id raises on Postgres and ABORTS the
        # whole transaction, which made the production clear fail outright).
        _child_where = {
            'journal_lines': f"journal_id IN (SELECT id FROM journal_entries WHERE company_id = {p})",
            'pos_sale_items': f"sale_id IN (SELECT id FROM pos_sales WHERE company_id = {p})",
            'package_allocations': f"sale_id IN (SELECT id FROM pos_sales WHERE company_id = {p})",
            'sales_return_items': f"return_id IN (SELECT id FROM sales_returns WHERE company_id = {p})",
            'grn_items': f"grn_id IN (SELECT id FROM goods_receipts WHERE company_id = {p})",
            'pr_items': f"pr_id IN (SELECT id FROM purchase_requisitions WHERE company_id = {p})",
            'pr_approvals': f"pr_id IN (SELECT id FROM purchase_requisitions WHERE company_id = {p})",
            'production_bom_items': f"bom_id IN (SELECT id FROM production_boms WHERE company_id = {p})",
            'recipe_ingredients': f"recipe_id IN (SELECT id FROM recipes WHERE company_id = {p})",
            'platform_notifications': f"ref_company_id = {p}",
        }
        _kept_global = {'users','chart_of_accounts','cost_centers','stores','cost_accounts','companies',
                        'company_settings','password_resets','welcome_messages','welcome_template_settings',
                        'test_data_archive'}
        _operational_tables = [t for t in backup_tables
                               if t not in _kept_global and t != 'audit_log']

        def _spec(table):
            if table in _child_where:
                return _child_where[table], [company_id]
            if table in _kept_global:
                return "1=1", []
            return f"company_id = {p}", [company_id]

        def _safe_rows(sql, params):
            # Postgres: wrap probes in a savepoint so a missing optional table
            # cannot abort the whole clear transaction.
            if db_type == 'postgres':
                cursor.execute("SAVEPOINT clear_probe")
            try:
                cursor.execute(sql, tuple(params))
                rows = dict_fetchall(cursor, db_type)
                if db_type == 'postgres':
                    cursor.execute("RELEASE SAVEPOINT clear_probe")
                return rows
            except Exception as e:
                if db_type == 'postgres':
                    try:
                        cursor.execute("ROLLBACK TO SAVEPOINT clear_probe")
                        cursor.execute("RELEASE SAVEPOINT clear_probe")
                    except Exception:
                        raise e
                msg = str(e).lower(); tname = type(e).__name__
                if tname in ('UndefinedTable', 'UndefinedColumn') or 'no such table' in msg or 'does not exist' in msg or 'no such column' in msg:
                    return []
                raise

        def _count_for(table):
            where, params = _spec(table)
            rows = _safe_rows(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}", params)
            if not rows:
                return 0
            r0 = rows[0]
            return int(r0['c'] if isinstance(r0, dict) else r0[0])

        def _rows_for(table):
            where, params = _spec(table)
            return _safe_rows(f"SELECT * FROM {table} WHERE {where}", params)

        before_counts = {t: _count_for(t) for t in backup_tables}

        # sha256 of all operational row data (company-scoped)
        import hashlib, json as _json
        all_rows = []
        for t in backup_tables:
            for r in _rows_for(t):
                all_rows.append({'t': t, 'r': r})
        backup_sha = hashlib.sha256(_json.dumps(all_rows, ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')).hexdigest()

        if dry_run:
            conn.rollback()
            cursor.close()
            return jsonify({'success': True, 'dry_run': True,
                            'message': 'نطاق المسح فقط (لا شيء حُذف)',
                            'before_counts': before_counts,
                            'backup_sha256': backup_sha,
                            'company_id': company_id,
                            'will_keep': ['users','company_settings','chart_of_accounts','cost_centers','stores','cost_accounts']})

        # ---- 2. Archive every row about to be deleted (operational tables of
        # THIS company only; kept tables and other companies are excluded) ----
        archive_rows = []
        for t in _operational_tables:
            for r in _rows_for(t):
                archive_rows.append((t, _json.dumps(r, default=str)))
        if archive_rows:
            if db_type == 'postgres':
                from psycopg2.extras import execute_values
                execute_values(cursor,
                    "INSERT INTO test_data_archive (source_table, row_json) VALUES %s",
                    archive_rows, page_size=200)
            else:
                for t2, rj in archive_rows:
                    cursor.execute(f"INSERT INTO test_data_archive (source_table, row_json) VALUES ({p},{p})", (t2, rj))

        # ---- 3. Delete all operational data (FK-safe order) ----
        deleted_counts = _clear_system_tables(cursor, db_type, p, company_id)

        # ---- 4. Verify: trial balance must be zero ----
        cursor.execute(f"SELECT COALESCE(SUM(debit),0) AS d, COALESCE(SUM(credit),0) AS c FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id WHERE je.company_id = {p}", (company_id,))
        gt = dict_fetchone(cursor, db_type) or {}
        gl_d = float(gt.get('d') or 0); gl_c = float(gt.get('c') or 0)

        # After-deletion counts
        after_counts = {t: _count_for(t) for t in backup_tables}

        # Strict audit row inside the same transaction (direct insert; the
        # swallow-errors audit_insert helper would mask a real failure here).
        cursor.execute(
            f"INSERT INTO audit_log (user_id,username,action,entity,entity_id,before_json,after_json,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
            (current_user.get('id'), current_user.get('username'), 'clear_system', 'company', company_id, None,
             _json.dumps({'reason': reason, 'backup_sha256': backup_sha,
                          'deleted_counts': deleted_counts, 'archived_rows': len(archive_rows)}, default=str),
             company_id))

        conn.commit()
        cursor.close()

        return jsonify({
            'success': True, 'dry_run': False,
            'message': 'تم مسح جميع بيانات الشركة التشغيلية بنجاح',
            'company_id': company_id,
            'reason': reason,
            'backup_sha256': backup_sha,
            'before_counts': before_counts,
            'deleted_counts': deleted_counts,
            'after_counts': after_counts,
            'gl': {'total_debit': round(gl_d, 2), 'total_credit': round(gl_c, 2),
                   'balanced': abs(gl_d - gl_c) <= 0.01, 'trial_balance_zero': abs(gl_d - gl_c) <= 0.01},
            'kept_tables': ['users','company_settings','chart_of_accounts','cost_centers','stores','cost_accounts'],
            'archived_rows': len(archive_rows)
        })
    except Exception as e:
        try:
            from flask import current_app
            current_app.logger.exception('Clear system failed (company=%s)', company_id)
        except Exception:
            pass
        if conn:
            try: conn.rollback()
            except Exception: pass
        try:
            if cursor is not None: cursor.close()
        except Exception: pass
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400


@app.route('/api/reports/balance-sheet', methods=['GET'])
@token_required
def balance_sheet(current_user):
    as_of = request.args.get('as_of') or datetime.date.today().isoformat()
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
    rows = _account_balances(cursor, db_type, current_user['company_id'], '', as_of)
    cursor.close()
    sections = {'asset': [], 'liability': [], 'equity': [], 'income': [], 'expense': []}
    totals = {'asset': 0.0, 'liability': 0.0, 'equity': 0.0, 'income': 0.0, 'expense': 0.0}
    for r in rows:
        net_dr = float(r['total_debit'] or 0) - float(r['total_credit'] or 0)
        atype = r.get('account_type') or 'expense'
        presented = net_dr if atype in ('asset', 'expense') else -net_dr
        sections.setdefault(atype, []).append({'code': r['code'], 'name_ar': r['name_ar'], 'balance': round(presented, 2)})
        totals[atype] = totals.get(atype, 0) + presented
    profit = totals['income'] - totals['expense']
    assets_total = totals['asset']
    liab_eq_total = totals['liability'] + totals['equity'] + profit
    return jsonify({'as_of': as_of, 'sections': sections,
                    'totals': {k: round(v, 2) for k, v in totals.items()},
                    'current_profit': round(profit, 2), 'assets_total': round(assets_total, 2),
                    'liabilities_equity_profit_total': round(liab_eq_total, 2),
                    'balanced': abs(assets_total - liab_eq_total) <= 0.01,
                    'difference': round(assets_total - liab_eq_total, 2)})

@app.route('/api/reports/cash-flow', methods=['GET'])
@token_required
def cash_flow(current_user):
    from_date = request.args.get('from') or ''
    to_date = request.args.get('to') or ''
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
    # Opening cash (before from_date)
    opening = 0.0
    if from_date:
        cursor.execute(f"""SELECT COALESCE(SUM(jl.debit),0) - COALESCE(SUM(jl.credit),0) AS bal
            FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
            JOIN chart_of_accounts a ON a.id = jl.account_id
            WHERE je.company_id = {p} AND a.code IN ('1110','1120') AND {date_expr} < {p}""", (current_user['company_id'], from_date))
        orow = dict_fetchone(cursor, db_type)
        opening = float((orow or {}).get('bal') or 0)
    q = f"""SELECT je.id AS journal_id FROM journal_entries je WHERE je.company_id = {p}"""
    params = [current_user['company_id']]
    if from_date:
        q += f" AND {date_expr} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {date_expr} <= {p}"; params.append(to_date)
    cursor.execute(q, tuple(params))
    entry_ids = [r['journal_id'] for r in dict_fetchall(cursor, db_type)]
    flows = {'operating': 0.0, 'investing': 0.0, 'financing': 0.0}
    for jid in entry_ids:
        cursor.execute(f"""SELECT jl.*, a.code AS account_code, a.account_type FROM journal_lines jl
            LEFT JOIN chart_of_accounts a ON jl.account_id = a.id WHERE jl.journal_id = {p}""", (jid,))
        lines = dict_fetchall(cursor, db_type)
        cash_net = sum(float(l['debit'] or 0) - float(l['credit'] or 0) for l in lines if l.get('account_code') in ('1110', '1120'))
        if abs(cash_net) < 0.005:
            continue
        others = [l for l in lines if l.get('account_code') not in ('1110', '1120')]
        codes = {l.get('account_code') for l in others}
        # Guest/corporate receivables (1150/1160) and hotel folios are operating
        # activity — classify before the income/expense operating branch too.
        if codes & {'1150', '1160', '1210', '2110', '2120'}:
            flows['operating'] += cash_net
        elif any(l.get('account_type') in ('income', 'expense') for l in others):
            flows['operating'] += cash_net
        elif any(l.get('account_type') in ('liability', 'equity') for l in others):
            flows['financing'] += cash_net
        elif any(l.get('account_type') == 'asset' for l in others):
            flows['investing'] += cash_net
        else:
            flows['operating'] += cash_net
    cursor.close()
    net_change = sum(flows.values())
    return jsonify({'from': from_date, 'to': to_date,
                    'operating': round(flows['operating'], 2), 'investing': round(flows['investing'], 2),
                    'financing': round(flows['financing'], 2), 'net_change': round(net_change, 2),
                    'opening_cash': round(opening, 2), 'closing_cash': round(opening + net_change, 2)})

def _vat_ledger_amount(cursor, db_type, company_id, account_code, direction,
                       from_date='', to_date='', reference_type=None):
    """Signed VAT amount from actual posted journal lines, never source-only inference."""
    p = _ph(db_type)
    date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
    q = f"""SELECT COALESCE(SUM(jl.debit),0) AS total_debit, COALESCE(SUM(jl.credit),0) AS total_credit
        FROM journal_lines jl
        JOIN journal_entries je ON je.id=jl.journal_id
        JOIN chart_of_accounts a ON a.id=jl.account_id
        WHERE je.company_id={p} AND a.company_id={p} AND a.code={p}"""
    params = [company_id, company_id, account_code]
    if from_date:
        q += f" AND {date_expr} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {date_expr} <= {p}"; params.append(to_date)
    if reference_type:
        q += f" AND COALESCE(je.reference_type,'')={p}"; params.append(reference_type)
    cursor.execute(q, tuple(params)); row = dict_fetchone(cursor, db_type) or {}
    dr = float(row.get('total_debit') or 0); cr = float(row.get('total_credit') or 0)
    return round((cr - dr) if direction == 'credit_debit' else (dr - cr), 2)


def _income_ledger_amount(cursor, db_type, company_id, from_date='', to_date=''):
    """Net revenue (credit-debit) across all income accounts from journal lines.

    This is the GL twin of the Income Statement revenue total, so the VAT
    report's taxable base can never disagree with the ledger when documents
    are reversed (including reversing a sales return itself).
    """
    p = _ph(db_type)
    date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
    q = f"""SELECT COALESCE(SUM(jl.credit),0) - COALESCE(SUM(jl.debit),0) AS amt
        FROM journal_lines jl
        JOIN journal_entries je ON je.id=jl.journal_id
        JOIN chart_of_accounts a ON a.id=jl.account_id
        WHERE je.company_id={p} AND a.company_id={p} AND a.account_type='income'"""
    params = [company_id, company_id]
    if from_date:
        q += f" AND {date_expr} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {date_expr} <= {p}"; params.append(to_date)
    cursor.execute(q, tuple(params)); row = dict_fetchone(cursor, db_type) or {}
    return round(float(row.get('amt') or 0), 2)


@app.route('/api/reports/vat', methods=['GET'])
@token_required
def vat_report(current_user):
    period = (request.args.get('period') or '').strip()
    period_from = period_to = ''
    try:
        if period:
            period_from, period_to = _month_period_bounds(period)
        from_raw = (request.args.get('from') or request.args.get('from_date') or request.args.get('start_date') or request.args.get('date_from') or '').strip()
        to_raw = (request.args.get('to') or request.args.get('to_date') or request.args.get('end_date') or request.args.get('date_to') or request.args.get('as_of') or '').strip()
        from_date = from_raw or period_from
        to_date = to_raw or period_to
        from_day = _required_iso_day(from_date, 'تاريخ البداية') if from_date else None
        to_day = _required_iso_day(to_date, 'تاريخ النهاية') if to_date else None
        if from_day and to_day and from_day > to_day:
            raise ValueError('تاريخ البداية لا يمكن أن يكون بعد تاريخ النهاية.')
    except ValueError as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'فترة تقرير الضريبة غير صحيحة.')}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    settings = get_company_settings(cursor, db_type, current_user['company_id'])
    sdate = "to_char(ps.sale_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(ps.sale_date AS TEXT),1,10)"
    q = f"SELECT COALESCE(ps.vat_rate,0) AS rate, COALESCE(SUM(ps.total_amount),0) AS gross, COALESCE(SUM(ps.vat_amount),0) AS vat FROM pos_sales ps WHERE ps.company_id = {p}"
    params = [current_user['company_id']]
    if from_date:
        q += f" AND {sdate} >= {p}"; params.append(from_date)
    if to_date:
        q += f" AND {sdate} <= {p}"; params.append(to_date)
    q += " GROUP BY COALESCE(ps.vat_rate,0)"
    cursor.execute(q, tuple(params))
    output_by_rate = dict_fetchall(cursor, db_type)
    gdate = "to_char(gr.receipt_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(gr.receipt_date AS TEXT),1,10)"
    q2 = f"""SELECT gr.vat_rate AS rate, gr.supplier_name,
        COALESCE(SUM(gi.quantity_purchase * gi.unit_cost_purchase),0) AS gross
        FROM goods_receipts gr JOIN grn_items gi ON gi.grn_id = gr.id
        WHERE gr.company_id = {p}"""
    params2 = [current_user['company_id']]
    if from_date:
        q2 += f" AND {gdate} >= {p}"; params2.append(from_date)
    if to_date:
        q2 += f" AND {gdate} <= {p}"; params2.append(to_date)
    q2 += " GROUP BY gr.vat_rate, gr.supplier_name"
    cursor.execute(q2, tuple(params2))
    input_rows = dict_fetchall(cursor, db_type)
    # Sales returns reverse output VAT in the return period (including returns
    # on sales originally invoiced in an earlier period). Returns that were
    # themselves reversed must NOT be subtracted again: their mirror journals
    # already reinstated the revenue/VAT in the GL.
    reversed_return_ids = set()
    try:
        cursor.execute(f"SELECT doc_id FROM document_reversals WHERE company_id={p} AND doc_type='sales_return' AND mode='reverse'", (current_user['company_id'],))
        reversed_return_ids = {int(r['doc_id'] if isinstance(r, dict) else r[0]) for r in cursor.fetchall()}
    except Exception:
        try: conn.rollback()
        except Exception: pass
        cursor = conn.cursor(); reversed_return_ids = set()
    rdate = "to_char(sr.return_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(sr.return_date AS TEXT),1,10)"
    return_query = f"""SELECT COALESCE(ps.vat_rate,0) AS rate,
        COALESCE(SUM(sr.total_amount),0) AS gross_return, COALESCE(SUM(sr.vat_amount),0) AS vat_return
        FROM sales_returns sr JOIN pos_sales ps ON ps.id = sr.sale_id WHERE sr.company_id = {p}"""
    return_params = [current_user['company_id']]
    if reversed_return_ids:
        marks = ','.join([p] * len(reversed_return_ids))
        return_query += f" AND sr.id NOT IN ({marks})"; return_params.extend(sorted(reversed_return_ids))
    if from_date:
        return_query += f" AND {rdate} >= {p}"; return_params.append(from_date)
    if to_date:
        return_query += f" AND {rdate} <= {p}"; return_params.append(to_date)
    return_query += " GROUP BY COALESCE(ps.vat_rate,0)"
    cursor.execute(return_query, tuple(return_params))
    return_rows = dict_fetchall(cursor, db_type)

    def _subtract_by_rate(rows):
        for ret in rows:
            rate = float(ret.get('rate') or 0); gross_ret = float(ret.get('gross_return', ret.get('gross')) or 0); vat_ret = float(ret.get('vat_return', ret.get('vat')) or 0)
            for out_row in output_by_rate:
                if abs(float(out_row.get('rate') or 0) - rate) < 0.0001:
                    out_row['gross'] = float(out_row.get('gross') or 0) - gross_ret
                    out_row['vat'] = float(out_row.get('vat') or 0) - vat_ret
                    break
            else:
                output_by_rate.append({'rate': rate, 'gross': -gross_ret, 'vat': -vat_ret})

    _subtract_by_rate(return_rows)

    # Sales reversed directly as journals (journal_entry_reversal mirrors of the
    # pos_sale journal) have no sales_returns document: subtract them here so
    # the per-rate detail reconciles with the GL totals below.
    jrev_query = f"""SELECT COALESCE(ps.vat_rate,0) AS rate,
        COALESCE(SUM(ps.total_amount),0) AS gross, COALESCE(SUM(ps.vat_amount),0) AS vat
        FROM pos_sales ps
        JOIN journal_entries orig ON orig.reference_type='pos_sale' AND orig.reference_id=ps.id AND orig.company_id={p}
        JOIN journal_entries rev ON rev.reference_type='journal_entry_reversal' AND rev.reference_id=orig.id AND rev.company_id={p}
        WHERE ps.company_id={p}
          AND NOT EXISTS (SELECT 1 FROM sales_returns sr WHERE sr.sale_id=ps.id)"""
    jrev_params = [current_user['company_id'], current_user['company_id'], current_user['company_id']]
    if from_date:
        jrev_query += f" AND {sdate} >= {p}"; jrev_params.append(from_date)
    if to_date:
        jrev_query += f" AND {sdate} <= {p}"; jrev_params.append(to_date)
    jrev_query += " GROUP BY COALESCE(ps.vat_rate,0)"
    try:
        cursor.execute(jrev_query, tuple(jrev_params))
        _subtract_by_rate(dict_fetchall(cursor, db_type))
    except Exception:
        try: conn.rollback()
        except Exception: pass
        cursor = conn.cursor()

    # Hotel folio VAT (rooms/services) is standard-rated output like POS VAT:
    # fold it into the per-rate detail by folio-item rate so the detail
    # reconciles with the GL total without a residual for normal hotel sales.
    try:
        _hdate = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
        _hq = f"""SELECT COALESCE(fi.vat_rate,0) AS rate, COALESCE(SUM(fi.amount),0) AS net_amt, COALESCE(SUM(fi.vat_amount),0) AS vat_amt
            FROM hotel_folio_items fi JOIN journal_entries je ON je.id = fi.journal_id
            WHERE fi.company_id = {p} AND COALESCE(fi.vat_amount,0) <> 0 AND fi.item_type IN ('room','service','penalty')"""
        _hp = [current_user['company_id']]
        if from_date:
            _hq += f" AND {_hdate} >= {p}"; _hp.append(from_date)
        if to_date:
            _hq += f" AND {_hdate} <= {p}"; _hp.append(to_date)
        _hq += " GROUP BY COALESCE(fi.vat_rate,0)"
        cursor.execute(_hq, tuple(_hp))
        for _hr in dict_fetchall(cursor, db_type):
            _rate = float(_hr.get('rate') or 0)
            _gnet = round(float(_hr.get('net_amt') or 0) + float(_hr.get('vat_amt') or 0), 2)
            _gvat = round(float(_hr.get('vat_amt') or 0), 2)
            for _orow in output_by_rate:
                if not _orow.get('residual') and abs(float(_orow.get('rate') or 0) - _rate) < 0.0001:
                    _orow['gross'] = round(float(_orow.get('gross') or 0) + _gnet, 2)
                    _orow['vat'] = round(float(_orow.get('vat') or 0) + _gvat, 2)
                    break
            else:
                output_by_rate.append({'rate': _rate, 'gross': _gnet, 'vat': _gvat})
    except Exception:
        try: conn.rollback()
        except Exception: pass
        cursor = conn.cursor()

    # Company-direct outlet orders (no folio, so no folio items) carry VAT in
    # their order lines with the posted journal — fold those by rate too.
    try:
        _oq = f"""SELECT COALESCE(ioi.vat_rate,0) AS rate, COALESCE(SUM(ioi.amount),0) AS net_amt, COALESCE(SUM(ioi.vat_amount),0) AS vat_amt
            FROM hotel_outlet_order_items ioi
            JOIN hotel_outlet_orders o ON o.id = ioi.order_id
            JOIN journal_entries je ON je.id = o.journal_id
            WHERE o.company_id = {p} AND o.status = 'posted' AND o.folio_id IS NULL AND COALESCE(ioi.vat_amount,0) <> 0"""
        _op = [current_user['company_id']]
        if from_date:
            _oq += f" AND {_hdate} >= {p}"; _op.append(from_date)
        if to_date:
            _oq += f" AND {_hdate} <= {p}"; _op.append(to_date)
        _oq += " GROUP BY COALESCE(ioi.vat_rate,0)"
        cursor.execute(_oq, tuple(_op))
        for _or2 in dict_fetchall(cursor, db_type):
            _rate = float(_or2.get('rate') or 0)
            _gnet = round(float(_or2.get('net_amt') or 0) + float(_or2.get('vat_amt') or 0), 2)
            _gvat = round(float(_or2.get('vat_amt') or 0), 2)
            for _orow in output_by_rate:
                if not _orow.get('residual') and abs(float(_orow.get('rate') or 0) - _rate) < 0.0001:
                    _orow['gross'] = round(float(_orow.get('gross') or 0) + _gnet, 2)
                    _orow['vat'] = round(float(_orow.get('vat') or 0) + _gvat, 2)
                    break
            else:
                output_by_rate.append({'rate': _rate, 'gross': _gnet, 'vat': _gvat})
    except Exception:
        try: conn.rollback()
        except Exception: pass
        cursor = conn.cursor()

    # Accounting-standard totals come from the GL control accounts, exactly
    # like the Income Statement: net sales = income accounts (Cr-Dr),
    # output VAT = account 2130 (Cr-Dr), gross = net + VAT. Document totals
    # alone go stale when a return (or its reversal) is journal-mirrored.
    output_vat = _vat_ledger_amount(cursor, db_type, current_user['company_id'], '2130', 'credit_debit', from_date, to_date)
    output_net = _income_ledger_amount(cursor, db_type, current_user['company_id'], from_date, to_date)
    output_gross = round(output_net + output_vat, 2)
    # Per-rate detail is document-based (POS sales minus returns/reversals);
    # hotel folio and other journal-only VAT is not in any sales document.
    # Append it as an explicit residual row so detail always reconciles to
    # the GL totals instead of silently understating them.
    _detail_gross = round(sum(float(r.get('gross') or 0) for r in output_by_rate), 2)
    _detail_vat = round(sum(float(r.get('vat') or 0) for r in output_by_rate), 2)
    _res_gross = round(output_gross - _detail_gross, 2); _res_vat = round(output_vat - _detail_vat, 2)
    if abs(_res_gross) > 0.005 or abs(_res_vat) > 0.005:
        output_by_rate.append({'rate': None, 'gross': _res_gross, 'vat': _res_vat,
                               'label': 'فواليو فنادق وقيود أخرى (تسوية مع الدفتر)', 'residual': True})
    input_details = []
    # Source rows retain supplier + rate detail; totals reconcile to journal VAT + reversal.
    input_vat = _vat_ledger_amount(cursor, db_type, current_user['company_id'], '1130', 'debit_credit', from_date, to_date)
    input_gross = 0.0
    for r in input_rows:
        rate = float(r.get('rate') or 0)
        gross = float(r['gross'] or 0)
        net = gross / (1 + rate / 100.0) if rate > 0 else gross
        vat = gross - net
        input_details.append({'supplier': r.get('supplier_name'), 'vat_rate': rate, 'gross': round(gross, 2), 'net': round(net, 2), 'vat': round(vat, 2)})
        input_gross += gross
    reversal_payable = _vat_ledger_amount(cursor, db_type, current_user['company_id'], '2110', 'debit_credit',
                                           from_date, to_date, reference_type='goods_receipt_reversal')
    reversal_vat = _vat_ledger_amount(cursor, db_type, current_user['company_id'], '1130', 'credit_debit',
                                       from_date, to_date, reference_type='goods_receipt_reversal')
    if abs(reversal_payable) > 0.005 or abs(reversal_vat) > 0.005:
        reversal_net = reversal_payable - reversal_vat
        reversal_rate = (reversal_vat / reversal_net * 100.0) if reversal_net else 0.0
        input_details.append({'supplier': 'عكس / تصحيح مشتريات', 'vat_rate': round(reversal_rate, 4),
                              'gross': round(-reversal_payable, 2), 'net': round(-reversal_net, 2),
                              'vat': round(-reversal_vat, 2), 'reversal': True})
    input_gross -= reversal_payable
    cursor.close()
    return jsonify({'from': from_date, 'to': to_date, 'period': period,
                    'currency': settings.get('base_currency'), 'default_vat_rate': settings.get('vat_rate'),
                    'output': {'gross': round(output_gross, 2), 'vat': round(output_vat, 2),
                               'net': round(output_net, 2),
                               'by_rate': [{'vat_rate': float(r.get('rate') or 0), 'gross': round(float(r['gross'] or 0), 2), 'vat': round(float(r['vat'] or 0), 2), 'label': r.get('label'), 'residual': bool(r.get('residual'))} for r in output_by_rate]},
                    'input': {'gross': round(input_gross, 2), 'vat': round(input_vat, 2),
                              'net': round(input_gross - input_vat, 2), 'details': input_details},
                    'net_vat_payable': round(output_vat - input_vat, 2)})

@app.route('/api/export/sales-returns.xlsx', methods=['GET'])
@token_required
def export_sales_returns_xlsx(current_user):
    """Credit notes + returned lines; printable/exportable alongside POS and VAT."""
    data = _call_view_json(get_sales_returns, current_user)
    source = data.get('sales_returns') or data.get('returns') or []
    rows = []
    for r in source:
        rows.append({
            'credit_note_number': r.get('return_number') or r.get('credit_note_number'),
            'original_sale': r.get('sale_number'),
            'return_date': str(r.get('return_date') or ''),
            'customer': r.get('customer_name') or '', 'center': r.get('center_name') or '',
            'reason': r.get('reason') or '', 'payment_method': r.get('payment_method') or '',
            'total_amount': round(float(r.get('total_amount') or 0), 2),
            'net_amount': round(float(r.get('net_amount') or 0), 2),
            'vat_amount': round(float(r.get('vat_amount') or 0), 2),
            'total_cost': round(float(r.get('total_cost') or 0), 2),
            'returned_lines': len(r.get('items') or []),
        })
    return _xlsx_response(rows, 'sales-returns.xlsx', totals=['total_amount', 'net_amount', 'vat_amount', 'total_cost'])


@app.route('/api/export/vat.xlsx', methods=['GET'])
@token_required
def export_vat_xlsx(current_user):
    period = (request.args.get('period') or datetime.date.today().strftime('%Y-%m')).strip()
    try:
        _month_period_bounds(period)  # validate; aggregation itself is shared with vat_report
    except ValueError as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'فترة تقرير الضريبة غير صحيحة.')}), 400
    # Excel + screen + printable output all use exactly the same VAT source/reversal logic.
    data = _call_view_json(vat_report, current_user) or {}
    output = data.get('output') or {}; inp = data.get('input') or {}
    rows = [
        {'type': 'ضريبة مخرجات', 'description': 'ضريبة المبيعات (مخرجات)', 'gross': output.get('gross', 0), 'vat': output.get('vat', 0), 'net': output.get('net', 0)},
        {'type': 'ضريبة مدخلات', 'description': 'ضريبة المشتريات (مدخلات)', 'gross': inp.get('gross', 0), 'vat': inp.get('vat', 0), 'net': inp.get('net', 0)},
        {'type': 'صافي مستحق', 'description': 'صافي الضريبة المستحقة', 'gross': '', 'vat': data.get('net_vat_payable', 0), 'net': ''},
    ]
    for _r in (output.get('by_rate') or []):
        _lbl = _r.get('label') or f"تفصيل مخرجات — نسبة {_r.get('vat_rate')}%"
        rows.append({'type': 'تفصيل نسبة', 'description': _lbl, 'gross': _r.get('gross'), 'vat': _r.get('vat'),
                     'net': round(float(_r.get('gross') or 0) - float(_r.get('vat') or 0), 2)})
    return _xlsx_response(rows, f'vat-{period}.xlsx')

# ============================================================
# ZATCA e-invoicing Phase 1 (generation): UBL 2.1 XML + QR (TLV).
# Phase 2 clearance/signing needs ZATCA onboarding credentials and is a
# separate integration; nothing here claims live clearance.
# ============================================================
def _zatca_tlv_b64(seller_name, seller_tax, timestamp_iso, total, vat):
    import base64 as _b64
    def _enc(tag, value):
        b = str(value).encode('utf-8')
        return bytes([tag, len(b)]) + b
    payload = b''.join([
        _enc(1, seller_name or ''), _enc(2, seller_tax or ''), _enc(3, timestamp_iso),
        _enc(4, f"{float(total):.2f}"), _enc(5, f"{float(vat):.2f}")])
    return _b64.b64encode(payload).decode('ascii')

def _zatca_sale_payload(cursor, db_type, company_id, sale_id):
    p = _ph(db_type)
    cursor.execute(f"""SELECT ps.*, cu.name_ar AS customer_name FROM pos_sales ps
        LEFT JOIN customers cu ON cu.id = ps.customer_id
        WHERE ps.id = {p} AND ps.company_id = {p} LIMIT 1""", (sale_id, company_id))
    sale = dict_fetchone(cursor, db_type)
    if not sale:
        raise ValueError('فاتورة البيع غير موجودة في هذه الشركة.')
    cursor.execute(f"""SELECT psi.*, i.name_ar AS item_name, r.name_ar AS recipe_name
        FROM pos_sale_items psi
        LEFT JOIN items i ON i.id = psi.item_id
        LEFT JOIN recipes r ON r.id = psi.recipe_id
        WHERE psi.sale_id = {p} ORDER BY psi.id""", (sale['id'],))
    items = dict_fetchall(cursor, db_type)
    cursor.execute(f"SELECT name_ar FROM companies WHERE id = {p}", (company_id,))
    crow = dict_fetchone(cursor, db_type) or {}
    settings = get_company_settings(cursor, db_type, company_id) or {}
    gross = round(float(sale.get('total_amount') or 0), 2)
    vat = round(float(sale.get('vat_amount') or 0), 2)
    net = round(float(sale.get('net_amount') or (gross - vat)), 2)
    vat_rate = float(sale.get('vat_rate') or 0)
    raw_ts = str(sale.get('sale_date') or '')
    issue_date = raw_ts[:10] or datetime.date.today().isoformat()
    time_part = raw_ts[11:19] if len(raw_ts) > 11 else '00:00:00'
    if len(time_part) == 5:
        time_part += ':00'
    timestamp_iso = f"{issue_date}T{time_part}"
    seller_name = crow.get('name_ar') or settings.get('company_name_ar') or 'الشركة'
    seller_tax = str(settings.get('tax_number') or '').strip()
    lines = []
    for it in items:
        qty = float(it.get('quantity') or 0)
        line_net = float(it.get('net_amount') or 0)
        if line_net <= 0:
            line_net = round(float(it.get('total_price') or 0) - float(it.get('vat_amount') or 0), 2)
        lines.append({'name': it.get('item_name') or it.get('recipe_name') or 'بند',
                      'quantity': qty, 'line_net': round(line_net, 2),
                      'unit_net': round(line_net / qty, 2) if qty else round(line_net, 2),
                      'vat_amount': float(it.get('vat_amount') or 0)})
    return {
        'sale': sale, 'lines': lines, 'net': net, 'vat': vat, 'gross': gross, 'vat_rate': vat_rate,
        'currency': sale.get('currency') or settings.get('base_currency') or 'SAR',
        'seller_name': seller_name, 'seller_tax': seller_tax,
        'city': str(settings.get('city') or '').strip(), 'postal_code': str(settings.get('postal_code') or '').strip(),
        'address': str(settings.get('address') or '').strip(),
        'customer_name': sale.get('customer_name') or 'عميل نقدي',
        'issue_date': issue_date, 'issue_time': time_part, 'timestamp_iso': timestamp_iso,
        'qr_b64': _zatca_tlv_b64(seller_name, seller_tax, timestamp_iso, gross, vat),
    }

def _zatca_xml(payload):
    import xml.etree.ElementTree as ET
    NS = {'inv': 'urn:oasis:names:specification:ubl:schema:xsd:Invoice-2',
          'cac': 'urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2',
          'cbc': 'urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2'}
    for prefix, uri in NS.items():
        ET.register_namespace('' if prefix == 'inv' else prefix, uri)
    def q(ns, tag):
        return f"{{{NS[ns]}}}{tag}"
    def sub(parent, ns, tag, text=None, attrib=None):
        el = ET.SubElement(parent, q(ns, tag), attrib or {})
        if text is not None:
            el.text = str(text)
        return el
    cur = payload['currency']
    def amt(parent, ns, tag, value):
        return sub(parent, ns, tag, f"{float(value):.2f}", {'currencyID': cur})
    root = ET.Element(q('inv', 'Invoice'))
    sale = payload['sale']
    sub(root, 'cbc', 'ID', sale.get('sale_number') or sale.get('id'))
    sub(root, 'cbc', 'IssueDate', payload['issue_date'])
    sub(root, 'cbc', 'IssueTime', payload['issue_time'])
    sub(root, 'cbc', 'InvoiceTypeCode', '388', {'name': '0200000'})
    sub(root, 'cbc', 'DocumentCurrencyCode', cur)
    sub(root, 'cbc', 'TaxCurrencyCode', cur)
    # QR reference (TLV payload, base64) — printed as scannable QR on invoices.
    adr = sub(root, 'cac', 'AdditionalDocumentReference')
    sub(adr, 'cbc', 'ID', 'QR')
    att = sub(adr, 'cac', 'Attachment')
    sub(att, 'cbc', 'EmbeddedDocumentBinaryObject', payload['qr_b64'], {'mimeCode': 'text/plain', 'filename': 'QR.txt'})
    def party(parent, tag, name, tax, city, postal, address):
        wrap = sub(parent, 'cac', tag)
        party_el = sub(wrap, 'cac', 'Party')
        pn = sub(party_el, 'cac', 'PartyName')
        sub(pn, 'cbc', 'Name', name)
        if tax:
            pts = sub(party_el, 'cac', 'PartyTaxScheme')
            sub(pts, 'cbc', 'CompanyID', tax)
            ts = sub(pts, 'cac', 'TaxScheme')
            sub(ts, 'cbc', 'ID', 'VAT')
        if city or postal or address:
            pa = sub(party_el, 'cac', 'PostalAddress')
            if city:
                sub(pa, 'cbc', 'CityName', city)
            if postal:
                sub(pa, 'cbc', 'PostalZone', postal)
            if address:
                sub(pa, 'cbc', 'StreetName', address)
        return party_el
    party(root, 'AccountingSupplierParty', payload['seller_name'], payload['seller_tax'],
          payload['city'], payload['postal_code'], payload['address'])
    party(root, 'AccountingCustomerParty', payload['customer_name'], '', '', '', '')
    pm = sub(root, 'cac', 'PaymentMeans')
    method = str(sale.get('payment_method') or 'cash').lower()
    sub(pm, 'cbc', 'PaymentMeansCode', '10' if method == 'cash' else '48')
    ac = sub(root, 'cac', 'AllowanceCharge')
    sub(ac, 'cbc', 'ChargeIndicator', 'false')
    amt(ac, 'cbc', 'Amount', payload['vat'])
    tc = sub(ac, 'cac', 'TaxCategory')
    sub(tc, 'cbc', 'ID', 'S' if payload['vat_rate'] > 0 else 'E')
    sub(tc, 'cbc', 'Percent', f"{float(payload['vat_rate']):.2f}")
    ts = sub(tc, 'cac', 'TaxScheme')
    sub(ts, 'cbc', 'ID', 'VAT')
    lmt = sub(root, 'cac', 'LegalMonetaryTotal')
    amt(lmt, 'cbc', 'LineExtensionAmount', payload['net'])
    amt(lmt, 'cbc', 'TaxExclusiveAmount', payload['net'])
    amt(lmt, 'cbc', 'TaxInclusiveAmount', payload['gross'])
    amt(lmt, 'cbc', 'PayableAmount', payload['gross'])
    for i, ln in enumerate(payload['lines'], start=1):
        line = sub(root, 'cac', 'InvoiceLine')
        sub(line, 'cbc', 'ID', i)
        sub(line, 'cbc', 'InvoicedQuantity', f"{float(ln['quantity']):g}", {'unitCode': 'PCE'})
        amt(line, 'cbc', 'LineExtensionAmount', ln['line_net'])
        item_el = sub(line, 'cac', 'Item')
        sub(item_el, 'cbc', 'Name', ln['name'])
        ltc = sub(item_el, 'cac', 'ClassifiedTaxCategory')
        sub(ltc, 'cbc', 'ID', 'S' if payload['vat_rate'] > 0 else 'E')
        sub(ltc, 'cbc', 'Percent', f"{float(payload['vat_rate']):.2f}")
        lts = sub(ltc, 'cac', 'TaxScheme')
        sub(lts, 'cbc', 'ID', 'VAT')
        price = sub(line, 'cac', 'Price')
        amt(price, 'cbc', 'PriceAmount', ln['unit_net'])
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)

@app.route('/api/export/zatca-invoice.xml', methods=['GET'])
@token_required
def export_zatca_xml(current_user):
    sale_id = request.args.get('sale_id')
    if not sale_id:
        return jsonify({'success': False, 'message': 'sale_id مطلوب — حدد فاتورة البيع.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
    try:
        payload = _zatca_sale_payload(cursor, db_type, current_user['company_id'], int(sale_id))
    except ValueError as e:
        cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400
    finally:
        try: cursor.close()
        except Exception: pass
    xml_bytes = _zatca_xml(payload)
    fname = f"zatca-{payload['sale'].get('sale_number') or sale_id}.xml"
    return app.response_class(xml_bytes, mimetype='application/xml',
                              headers={'Content-Disposition': f'attachment; filename="{fname}"'})

@app.route('/api/export/zatca-qr.png', methods=['GET'])
@token_required
def export_zatca_qr(current_user):
    sale_id = request.args.get('sale_id')
    if not sale_id:
        return jsonify({'success': False, 'message': 'sale_id مطلوب — حدد فاتورة البيع.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
    try:
        payload = _zatca_sale_payload(cursor, db_type, current_user['company_id'], int(sale_id))
    except ValueError as e:
        cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400
    finally:
        try: cursor.close()
        except Exception: pass
    try:
        import segno
    except ImportError:
        return jsonify({'success': False, 'message': 'مكتبة QR غير مثبتة على الخادم (segno).'}), 503
    qr = segno.make_qr(payload['qr_b64'])
    buf = io.BytesIO()
    qr.save(buf, kind='png', scale=8, border=2)
    buf.seek(0)
    return send_file(buf, mimetype='image/png', download_name='zatca-qr.png')

def _add_months(d, months):
    month = d.month - 1 + months
    year = d.year + month // 12
    month = month % 12 + 1
    day = min(d.day, 28)
    return datetime.date(year, month, day)

def _months_elapsed(start, as_of):
    if as_of < start:
        return 0
    months = (as_of.year - start.year) * 12 + (as_of.month - start.month)
    if as_of.day >= start.day:
        months += 1
    return months

def _depreciation_target(asset, as_of):
    life = int(asset.get('useful_life_months') or 60) or 60
    cost = float(asset.get('purchase_cost') or 0)
    residual = float(asset.get('residual_value') or 0)
    depreciable = max(cost - residual, 0)
    monthly = depreciable / life if life else 0
    purchase = None
    if asset.get('purchase_date'):
        try:
            purchase = datetime.date.fromisoformat(str(asset['purchase_date'])[:10])
        except Exception:
            purchase = None
    elapsed = _months_elapsed(purchase, as_of) if purchase else 0
    elapsed = min(elapsed, life)
    return round(monthly * elapsed, 2), round(monthly, 2), elapsed

@app.route('/api/assets/<int:asset_id>/depreciation-schedule', methods=['GET'])
@token_required
def depreciation_schedule(current_user, asset_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM assets WHERE id = {p} AND company_id = {p} LIMIT 1", (asset_id, current_user['company_id']))
    asset = dict_fetchone(cursor, db_type)
    cursor.close()
    if not asset:
        return jsonify({'success': False, 'message': 'Asset not found'}), 404
    life = int(asset.get('useful_life_months') or 60)
    try:
        purchase = datetime.date.fromisoformat(str(asset['purchase_date'])[:10])
    except Exception:
        purchase = None
    _, monthly, _ = _depreciation_target(asset, purchase or datetime.date.today())
    rows = []
    if purchase:
        for i in range(1, life + 1):
            accum = round(monthly * i, 2)
            rows.append({'month': i, 'date': _add_months(purchase, i - 1).isoformat(),
                         'monthly': round(monthly, 2), 'accumulated': accum,
                         'book_value': round(float(asset.get('purchase_cost') or 0) - accum, 2)})
    return jsonify({'asset': asset, 'monthly_depreciation': round(monthly, 2), 'schedule': rows})

@app.route('/api/assets/<int:asset_id>/depreciate', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def post_depreciation(current_user, asset_id):
    data = request.json or {}
    as_of_raw = data.get('as_of') or datetime.date.today().isoformat()
    try:
        as_of = datetime.date.fromisoformat(str(as_of_raw)[:10])
    except Exception:
        return jsonify({'success': False, 'message': 'Invalid as_of date'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if is_period_closed(cursor, db_type, as_of.isoformat(), current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    try:
        cursor.execute(f"SELECT * FROM assets WHERE id = {p} AND company_id = {p} LIMIT 1", (asset_id, current_user['company_id']))
        asset = dict_fetchone(cursor, db_type)
        if not asset:
            return jsonify({'success': False, 'message': 'Asset not found'}), 404
        target, monthly, elapsed = _depreciation_target(asset, as_of)
        posted = float(asset.get('depreciation_posted_amount') or 0)
        delta = round(target - posted, 2)
        if delta <= 0.005:
            cursor.close()
            return jsonify({'success': True, 'already_posted': True, 'posted_total': round(posted, 2), 'target': target, 'journal_id': None})
        journal_id = post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'),
                                  as_of.isoformat(), f"Depreciation {asset.get('asset_code')} ({elapsed} months)",
                                  'depreciation', asset_id,
                                  [{'account_code': '5120', 'debit': delta, 'credit': 0, 'cost_center_id': asset.get('cost_center_id')},
                                   {'account_code': '1420', 'debit': 0, 'credit': delta}])
        cursor.execute(f"UPDATE assets SET depreciation_posted_amount = {p} WHERE id = {p}", (round(posted + delta, 2), asset_id))
        audit_insert(cursor, db_type, current_user, 'depreciation', 'asset', asset_id, {'posted': posted}, {'delta': delta, 'journal_id': journal_id})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'posted_delta': delta, 'posted_total': round(posted + delta, 2), 'journal_id': journal_id, 'monthly': monthly})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/reports/depreciation', methods=['GET'])
@token_required
def depreciation_report(current_user):
    as_of_raw = request.args.get('as_of') or datetime.date.today().isoformat()
    try:
        as_of = datetime.date.fromisoformat(str(as_of_raw)[:10])
    except Exception:
        as_of = datetime.date.today()
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM assets WHERE company_id = {p} ORDER BY id", (current_user['company_id'],))
    assets = dict_fetchall(cursor, db_type); cursor.close()
    rows = []
    for a in assets:
        target, monthly, elapsed = _depreciation_target(a, as_of)
        posted = float(a.get('depreciation_posted_amount') or 0)
        rows.append({'asset_id': a['id'], 'asset_code': a.get('asset_code'), 'name_ar': a.get('name_ar'),
                     'purchase_cost': float(a.get('purchase_cost') or 0), 'monthly': monthly, 'elapsed_months': elapsed,
                     'accumulated_target': target, 'posted': round(posted, 2), 'pending': round(target - posted, 2),
                     'book_value': round(float(a.get('purchase_cost') or 0) - target, 2)})
    return jsonify({'as_of': as_of.isoformat(), 'depreciation': rows})

# ============================================================
# V3.3: PUBLIC REGISTRATION / PASSWORD / ALERTS / AP / DEPOSITS / LABOR / BUDGETS / BACKUP
# ============================================================
@app.route('/api/settings/presets', methods=['GET'])
def get_presets_public():
    return jsonify({'presets': COUNTRY_PRESETS})

@app.route('/api/auth/register-public', methods=['POST'])
def register_public():
    # Self-registration = a brand-new, EMPTY company owned by this user (role: admin of their own company).
    # No items, no stock, no balances - only the standard structure (centers/stores/chart) is seeded.
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'Facility/company name is required'}), 400
    def _clean(v):
        return v.strip() if isinstance(v, str) else ''
    username = _clean(data.get('username'))
    password = data.get('password') if isinstance(data.get('password'), str) else ''
    full_name = _clean(data.get('full_name_ar'))
    facility_name = _clean(data.get('company_name'))
    email = _clean(data.get('email'))
    country_code = _clean(data.get('country_code')).upper()
    if not facility_name:
        return jsonify({'success': False, 'message': 'Facility/company name is required'}), 400
    if not username or len(password) < 8:
        return jsonify({'success': False, 'message': 'Username is required and password must be at least 8 characters'}), 400
    if not email or '@' not in email:
        return jsonify({'success': False, 'message': 'A valid email is required (it is your ownership/recovery address)'}), 400
    preset = next((x for x in COUNTRY_PRESETS if x['country_code'] == country_code), COUNTRY_PRESETS[1])  # default SA
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT id FROM users WHERE username = {p} LIMIT 1", (username,))
        if cursor.fetchone():
            cursor.close()
            return jsonify({'success': False, 'message': 'Username already exists'}), 409
        cursor.execute(f"SELECT id FROM users WHERE email = {p} LIMIT 1", (email,))
        if cursor.fetchone():
            cursor.close()
            return jsonify({'success': False, 'message': 'This email is already registered - log in instead'}), 409
        # Unique company code
        company_code = None
        for _try in range(5):
            cand = 'CO' + str(int(time.time() * 1000))[-8:] + uuid.uuid4().hex[:4].upper()
            cursor.execute(f"SELECT id FROM companies WHERE code = {p} LIMIT 1", (cand,))
            if not cursor.fetchone():
                company_code = cand
                break
        if not company_code:
            cursor.close()
            return jsonify({'success': False, 'message': 'Could not allocate a company code - try again'}), 500
        _trial_ends_at = (datetime.date.today() + datetime.timedelta(days=TRIAL_DAYS)).isoformat()
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO companies (name_ar, name_en, code, currency, plan, trial_ends_at) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (facility_name, data.get('company_name_en', ''), company_code, preset['base_currency'], 'trial', _trial_ends_at))
            company_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO companies (name_ar, name_en, code, currency, plan, trial_ends_at) VALUES ({p},{p},{p},{p},{p},{p})",
                           (facility_name, data.get('company_name_en', ''), company_code, preset['base_currency'], 'trial', _trial_ends_at))
            company_id = cursor.lastrowid
        cursor.execute(f"INSERT INTO company_settings (company_id,country_code,country_name_ar,base_currency,currency_name_ar,currency_symbol,vat_rate) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                       (company_id, preset['country_code'], preset['country_name_ar'], preset['base_currency'],
                        preset['currency_name_ar'], preset['currency_symbol'], preset['vat_rate']))
        _seed_company_defaults(cursor, db_type, conn, company_id)
        password_hash = generate_password_hash(password)
        try:
            if db_type == 'postgres':
                cursor.execute(f"INSERT INTO users (username,password_hash,full_name_ar,email,role,company_id,must_change_password) VALUES ({p},{p},{p},{p},{p},{p},FALSE) RETURNING id",
                               (username, password_hash, full_name, email, 'admin', company_id))
                user_id = cursor.fetchone()['id']
            else:
                cursor.execute(f"INSERT INTO users (username,password_hash,full_name_ar,email,role,company_id,must_change_password) VALUES ({p},{p},{p},{p},{p},{p},0)",
                               (username, password_hash, full_name, email, 'admin', company_id))
                user_id = cursor.lastrowid
        except Exception:
            conn.rollback()
            if db_type == 'postgres':
                cursor.execute(f"INSERT INTO users (username,password_hash,full_name_ar,email,role,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                               (username, password_hash, full_name, email, 'admin', company_id))
                user_id = cursor.fetchone()['id']
            else:
                cursor.execute(f"INSERT INTO users (username,password_hash,full_name_ar,email,role,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                               (username, password_hash, full_name, email, 'admin', company_id))
                user_id = cursor.lastrowid
        audit_insert(cursor, db_type, {'id': user_id, 'username': username, 'company_id': company_id}, 'register_new_company', 'company', company_id, None, {'facility': facility_name, 'country': preset['country_code']})
        # v3.4.8: notify the platform owner about every new company registration
        _owner_email = None
        try:
            cursor.execute(f"INSERT INTO platform_notifications (type,title,body,ref_company_id) VALUES ({p},{p},{p},{p})",
                           ('new_company', f'تسجيل شركة جديدة: {facility_name}',
                            f'سجّلت شركة جديدة «{facility_name}» بمالك {full_name} ({email}). الفترة التجريبية تنتهي في {_trial_ends_at} — تابعها من قسم «إدارة المنصة».',
                            company_id))
            cursor.execute("SELECT MIN(id) AS mid FROM companies")
            _mrow = dict_fetchone(cursor, db_type)
            if _mrow and _mrow.get('mid'):
                cursor.execute(f"SELECT email FROM users WHERE company_id = {p} AND role = 'admin' AND email IS NOT NULL AND email <> '' ORDER BY id LIMIT 1", (_mrow['mid'],))
                _orow = dict_fetchone(cursor, db_type)
                if _orow:
                    _owner_email = _orow.get('email')
        except Exception:
            pass
        conn.commit(); cursor.close()
        if _owner_email:
            try:
                import threading as _threading
                _threading.Thread(target=_send_simple_email, args=(
                    _owner_email, f'شركة جديدة سجلت في Z Cust Man ERP: {facility_name}',
                    f'مرحبًا،\n\nسجّلت شركة جديدة في نظامك:\nالشركة: {facility_name}\nالمالك: {full_name} ({email})\nحساب الدخول: {username}\nالفترة التجريبية (45 يوم) تنتهي في: {_trial_ends_at}\n\nراجعها من حسابك الرئيسي ← «إدارة المنصة (المالك)».\n'), daemon=True).start()
            except Exception:
                pass
        token = jwt.encode({
            'user_id': user_id, 'username': username, 'role': 'admin', 'company_id': company_id,
            'exp': datetime.datetime.utcnow() + datetime.timedelta(hours=app.config['JWT_EXPIRATION_HOURS'])
        }, app.config['SECRET_KEY'], algorithm="HS256")
        return jsonify({'success': True, 'token': token,
                        'user': {'id': user_id, 'username': username, 'full_name_ar': full_name, 'role': 'admin', 'email': email},
                        'company_id': company_id, 'company_name': facility_name,
                        'plan': 'trial', 'trial_ends_at': _trial_ends_at})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

# ============================================================
# v3.4.8: PLATFORM OWNER endpoints (main company admin only)
# ============================================================
_WELCOME_DEFAULT_SUBJECT = 'أهلاً بك في Z Cust Man ERP'
_WELCOME_DEFAULT_BODY = """أهلًا {name}،

يسعدنا انضمامك إلى نظام Z Cust Man ERP — منصة إدارة التكاليف والمحاسبة والمخزون والمبيعات لمنشأتك.

تم إنشاء حسابك على منشأة «{company}» بنجاح.
اسم المستخدم للدخول: {username}
{subscription_line}
رابط تسجيل الدخول: {login_url}

ابدأ بتسجيل الدخول وإعداد منشأتك: راجع بيانات المنشأة والعملة والضرائب من الإعدادات، ثم أضف الأصناف والمخازن ومراكز التكلفة.

احتفظ بهذا البريد لأن عنوانه هو عنوان استعادة كلمة المرور إذا نسيتها. لو واجهتك أي مشكلة، رد على هذه الرسالة وهنساعدك.

أهلًا بك في Z Cust Man ERP"""

def _welcome_values(user, login_url=''):
    user = user or {}
    display_name = user.get('full_name_ar') or user.get('full_name_en') or user.get('username') or 'بك'
    trial_ends_at = str(user.get('trial_ends_at') or '')[:10]
    paid_until = str(user.get('paid_until') or '')[:10]
    if trial_ends_at and str(user.get('company_id')) != '':
        subscription_line = f'الفترة التجريبية المجانية (45 يوم) تنتهي في: {trial_ends_at}'
    elif paid_until:
        subscription_line = f'اشتراكك المدفوع ساري حتى: {paid_until}'
    else:
        subscription_line = 'حسابك جاهز للاستخدام الآن.'
    return {
        'name': str(display_name),
        'full_name': str(display_name),
        'username': str(user.get('username') or ''),
        'email': str(user.get('email') or ''),
        'company': str(user.get('company_name') or user.get('company_name_en') or 'منشأتك'),
        'company_code': str(user.get('company_code') or ''),
        'trial_ends_at': trial_ends_at or '—',
        'paid_until': paid_until or '—',
        'subscription_line': subscription_line,
        'login_url': str(login_url or '').rstrip('/'),
    }

def _render_welcome_template(text, values):
    out = str(text or '')
    for key, value in (values or {}).items():
        out = out.replace('{' + key + '}', str(value))
    return out

def _get_welcome_template(cursor, db_type):
    """Saved welcome template (singleton row id=1), falling back to the
    built-in defaults when the owner has never pressed Save."""
    fallback = {'subject': _WELCOME_DEFAULT_SUBJECT, 'body': _WELCOME_DEFAULT_BODY,
                'is_custom': False, 'updated_by': None, 'updated_at': None}
    try:
        cursor.execute("SELECT subject, body, updated_by, updated_at FROM welcome_template_settings WHERE id = 1 LIMIT 1")
        row = dict_fetchone(cursor, db_type)
    except Exception:
        try:
            cursor.execute("ROLLBACK")
        except Exception:
            pass
        return fallback
    if row and str(row.get('subject') or '').strip() and str(row.get('body') or '').strip():
        return {'subject': row.get('subject'), 'body': row.get('body'), 'is_custom': True,
                'updated_by': row.get('updated_by'), 'updated_at': str(row.get('updated_at') or '')[:19] or None}
    return fallback

def _save_welcome_template(cursor, db_type, current_user, subject, body):
    """Persist the singleton welcome template (insert once, then update)."""
    p = _ph(db_type)
    updated_by = (current_user or {}).get('username')
    cursor.execute("SELECT id FROM welcome_template_settings WHERE id = 1 LIMIT 1")
    exists = cursor.fetchone()
    if exists:
        cursor.execute(f"UPDATE welcome_template_settings SET subject = {p}, body = {p}, updated_by = {p}, updated_at = CURRENT_TIMESTAMP WHERE id = 1",
                       (subject, body, updated_by))
    else:
        cursor.execute(f"INSERT INTO welcome_template_settings (id, subject, body, updated_by) VALUES (1, {p}, {p}, {p})",
                       (subject, body, updated_by))
    return True

def _welcome_email_valid(email):
    email = str(email or '').strip()
    return bool(email and '@' in email and ' ' not in email and email.count('@') == 1 and '.' in email.split('@')[-1])

def _record_welcome_message(cursor, db_type, current_user, user, subject, body, sent, error):
    p = _ph(db_type)
    status = 'sent' if sent else 'failed'
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO welcome_messages (user_id,company_id,recipient_email,recipient_name,username,company_name,subject,body,status,error,sent_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (user.get('id'), user.get('company_id'), user.get('email') or '', user.get('full_name_ar') or user.get('full_name_en') or user.get('username'), user.get('username'), user.get('company_name') or user.get('company_name_en'), subject, body, status, (error or '')[:500] or None, (current_user or {}).get('username')))
            row = cursor.fetchone()
            return row.get('id') if isinstance(row, dict) else (row[0] if row else None)
        cursor.execute(f"INSERT INTO welcome_messages (user_id,company_id,recipient_email,recipient_name,username,company_name,subject,body,status,error,sent_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                       (user.get('id'), user.get('company_id'), user.get('email') or '', user.get('full_name_ar') or user.get('full_name_en') or user.get('username'), user.get('username'), user.get('company_name') or user.get('company_name_en'), subject, body, status, (error or '')[:500] or None, (current_user or {}).get('username')))
        return cursor.lastrowid
    except Exception:
        try:
            cursor.execute("ROLLBACK")
        except Exception:
            pass
        return None

def _send_welcome_to_user(cursor, db_type, current_user, user, subject_template, body_template, login_url=''):
    values = _welcome_values(user, login_url)
    subject = _render_welcome_template(subject_template or _WELCOME_DEFAULT_SUBJECT, values).strip()
    body = _render_welcome_template(body_template or _WELCOME_DEFAULT_BODY, values).strip()
    recipient = str(user.get('email') or '').strip()
    if _welcome_email_valid(recipient):
        try:
            sent, error = _send_email_diag(recipient, subject, body)
        except Exception as e:
            sent, error = False, _scrub_mail_err(f'{type(e).__name__}: {e}', recipient)
    else:
        sent, error = False, 'لا يوجد بريد إلكتروني صالح لهذا المستخدم'
    log_id = _record_welcome_message(cursor, db_type, current_user, user, subject, body, bool(sent), error or '')
    return {
        'id': log_id,
        'user_id': user.get('id'),
        'username': user.get('username'),
        'recipient_email': recipient,
        'recipient_name': user.get('full_name_ar') or user.get('full_name_en') or user.get('username'),
        'company_name': user.get('company_name') or user.get('company_name_en'),
        'subject': subject,
        'status': 'sent' if sent else 'failed',
        'sent': bool(sent),
        'error': (error or '')[:500] if not sent else '',
    }

def _platform_guard(current_user):
    """Return (conn, db_type, cursor, p, main_id) or (..., error_response)."""
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if not _is_platform_owner(cursor, db_type, current_user):
        cursor.close()
        return None, jsonify({'success': False, 'message': 'هذه الصلاحية لمالك المنصة (الحساب الرئيسي) فقط'}), 403
    cursor.execute("SELECT MIN(id) AS mid FROM companies")
    _mr = dict_fetchone(cursor, db_type)
    main_id = _mr.get('mid') if _mr else None
    return (conn, db_type, cursor, p, main_id), None, None

@app.route('/api/platform/companies', methods=['GET'])
@token_required
def platform_list_companies(current_user):
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    cursor.execute("SELECT * FROM companies ORDER BY id ASC")
    companies = dict_fetchall(cursor, db_type)
    cursor.execute(f"SELECT company_id, COUNT(*) AS c FROM users GROUP BY company_id")
    counts = {r['company_id']: int(r['c'] or 0) for r in dict_fetchall(cursor, db_type)}
    cursor.execute(f"SELECT company_id, username, full_name_ar, email FROM users WHERE role = 'admin' ORDER BY id ASC")
    owners = {}
    for u in dict_fetchall(cursor, db_type):
        owners.setdefault(u.get('company_id'), u)
    cursor.execute(f"SELECT COUNT(*) AS c FROM platform_notifications WHERE is_read = {'FALSE' if db_type == 'postgres' else '0'}")
    _nr = dict_fetchone(cursor, db_type)
    unread = int((_nr or {}).get('c') or 0)
    cursor.close()
    today = datetime.date.today()
    out = []
    stats = {'total': 0, 'trial': 0, 'trial_expired': 0, 'paid': 0, 'paid_expired': 0, 'suspended': 0, 'new_7d': 0}
    for comp in companies:
        info = _subscription_info(comp)
        created = _parse_iso_date(comp.get('created_at'))
        if created and (today - created).days <= 7:
            stats['new_7d'] += 1
        eff = info['effective']
        stats['total'] += 1
        if eff == 'trial':
            stats['trial'] += 1
        elif eff == 'trial_expired':
            stats['trial_expired'] += 1
        elif eff == 'paid':
            stats['paid'] += 1
        elif eff == 'paid_expired':
            stats['paid_expired'] += 1
        elif eff == 'suspended':
            stats['suspended'] += 1
        ow = owners.get(comp['id']) or {}
        out.append({'id': comp['id'], 'name_ar': comp.get('name_ar'), 'name_en': comp.get('name_en'),
                    'code': comp.get('code'), 'currency': comp.get('currency'),
                    'created_at': str(comp.get('created_at') or '')[:19],
                    'is_main': str(comp['id']) == str(main_id),
                    'owner_username': ow.get('username'), 'owner_name': ow.get('full_name_ar'),
                    'owner_email': ow.get('email'), 'users_count': counts.get(comp['id'], 0),
                    'plan': info['plan'], 'effective': eff, 'days_left': info['days_left'],
                    'plan_tier': (info.get('plan_tier_info') or {}).get('tier'),
                    'plan_tier_info': info.get('plan_tier_info'),
                    'trial_ends_at': info['trial_ends_at'], 'paid_until': info['paid_until'],
                    'last_reminder_sent': comp.get('last_reminder_sent'),
                    'suspended': info['suspended']})
    return jsonify({'success': True, 'main_company_id': main_id, 'companies': out,
                    'stats': stats, 'unread_notifications': unread,
                    'plan_catalog': [{'tier': k, 'name_ar': v.get('name_ar'), 'monthly_price': v.get('monthly_price'),
                                       'yearly_price': v.get('yearly_price'), 'max_users': v.get('max_users'),
                                       'max_items': v.get('max_items'), 'max_stores': v.get('max_stores'),
                                       'features': v.get('features')} for k, v in PLAN_CATALOG.items()],
                    'smtp_configured': _mail_configured()})

@app.route('/api/platform/users', methods=['GET'])
@token_required
def platform_list_users(current_user):
    """Platform-owner user directory across all tenant companies (no secrets)."""
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    cursor.execute(f"""SELECT u.id, u.username, u.full_name_ar, u.full_name_en, u.email, u.role,
            u.company_id, u.is_active, u.must_change_password, u.created_at,
            c.name_ar AS company_name, c.name_en AS company_name_en, c.code AS company_code
        FROM users u LEFT JOIN companies c ON c.id = u.company_id
        ORDER BY u.company_id ASC, u.id ASC""")
    rows = dict_fetchall(cursor, db_type); cursor.close()
    out = []
    for u in rows:
        out.append({k: v for k, v in u.items() if k != 'password_hash'} | {
            'created_at': str(u.get('created_at') or '')[:19],
            'is_active': bool(u.get('is_active')),
            'must_change_password': bool(u.get('must_change_password')),
            'is_platform_owner': str(u.get('company_id')) == str(main_id) and u.get('role') == 'admin',
            'is_main': str(u.get('company_id')) == str(main_id),
        })
    return jsonify({'success': True, 'users': out, 'main_company_id': main_id, 'total': len(out)})

@app.route('/api/platform/users/<int:user_id>/reset-password', methods=['POST'])
@token_required
def platform_reset_user_password(current_user, user_id):
    """Platform owner resets ANY user's password cross-company; temporary password + must_change."""
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        cursor.close(); return jsonify({'success': False, 'message': 'JSON object required'}), 400
    new_password = data.get('new_password') or ''
    if not isinstance(new_password, str) or len(new_password) < 8:
        cursor.close(); return jsonify({'success': False, 'message': 'New password must be at least 8 characters'}), 400
    try:
        cursor.execute(f"SELECT * FROM users WHERE id = {p} LIMIT 1", (user_id,))
        target = dict_fetchone(cursor, db_type)
        if not target:
            cursor.close(); return jsonify({'success': False, 'message': 'User not found'}), 404
        new_hash = generate_password_hash(new_password)
        cursor.execute(f"UPDATE users SET password_hash = {p}, must_change_password = {'TRUE' if db_type == 'postgres' else '1'} WHERE id = {p}", (new_hash, user_id))
        # Any outstanding reset codes must not override this newly set temporary password.
        cursor.execute(f"UPDATE password_resets SET used = {'TRUE' if db_type == 'postgres' else '1'} WHERE user_id = {p} AND used = {'FALSE' if db_type == 'postgres' else '0'}", (user_id,))
        audit_insert(cursor, db_type, current_user, 'platform_reset_password', 'user', user_id, None, {'target_company_id': target.get('company_id')})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'must_change_password': True, 'username': target.get('username'), 'company_name': target.get('company_name')})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/platform/users/<int:user_id>/reset-code', methods=['POST'])
@token_required
def platform_generate_user_reset_code(current_user, user_id):
    """Platform owner generates a single-use 6-digit recovery code for ANY user."""
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    try:
        cursor.execute(f"""SELECT u.*, c.name_ar AS company_name FROM users u LEFT JOIN companies c ON c.id = u.company_id
            WHERE u.id = {p} LIMIT 1""", (user_id,))
        target = dict_fetchone(cursor, db_type)
        if not target:
            cursor.close(); return jsonify({'success': False, 'message': 'User not found'}), 404
        reset_code = _create_reset_code(cursor, db_type, target)
        audit_insert(cursor, db_type, current_user, 'platform_generate_reset_code', 'user', user_id, None, {'target_company_id': target.get('company_id')})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'code': reset_code, 'username': target.get('username'),
                        'company_name': target.get('company_name'), 'expires_minutes': 30})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

def _platform_set_user_active(current_user, user_id, make_active):
    """Soft-delete (deactivate) or restore a user — platform owner only.

    Deletion is a soft delete: is_active flips to false, which immediately
    blocks new logins and every existing token (token_required re-reads the
    DB per request), while history/audit rows are preserved. The owner can
    restore the account with the restore endpoint."""
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    active_lit = 'TRUE' if db_type == 'postgres' else '1'
    inactive_lit = 'FALSE' if db_type == 'postgres' else '0'
    try:
        cursor.execute(f"""SELECT u.*, c.name_ar AS company_name FROM users u LEFT JOIN companies c ON c.id = u.company_id
            WHERE u.id = {p} LIMIT 1""", (user_id,))
        target = dict_fetchone(cursor, db_type)
        if not target:
            cursor.close(); return jsonify({'success': False, 'message': 'المستخدم غير موجود'}), 404
        currently_active = bool(target.get('is_active'))
        if make_active:
            if currently_active:
                cursor.close()
                return jsonify({'success': True, 'is_active': True, 'username': target.get('username'),
                                'company_name': target.get('company_name'), 'message': 'المستخدم نشط بالفعل'})
            cursor.execute(f"UPDATE users SET is_active = {active_lit} WHERE id = {p}", (user_id,))
            audit_insert(cursor, db_type, current_user, 'platform_restore_user', 'user', user_id, None, {'target_company_id': target.get('company_id')})
            conn.commit(); cursor.close()
            return jsonify({'success': True, 'is_active': True, 'username': target.get('username'),
                            'company_name': target.get('company_name'), 'message': 'تمت استعادة المستخدم وتفعيل حسابه'})
        # Soft-delete path: the platform owner may delete ANY user (any role,
        # any company, including a company's only admin — it stays restorable
        # here). The sole exception is deleting your own current account when
        # you are the only active platform-owner admin: that would brick the
        # platform with nobody left able to restore it.
        if not currently_active:
            cursor.close()
            return jsonify({'success': True, 'is_active': False, 'username': target.get('username'),
                            'company_name': target.get('company_name'), 'message': 'المستخدم محذوف (موقوف) بالفعل'})
        if str(target.get('id')) == str(current_user.get('id')):
            cursor.execute(f"SELECT COUNT(*) AS c FROM users WHERE company_id = {p} AND role = 'admin' AND is_active = {active_lit}",
                           (main_id,))
            _crow = dict_fetchone(cursor, db_type) or {}
            if int(_crow.get('c') or 0) <= 1:
                cursor.close(); return jsonify({'success': False, 'message': 'أنت مالك المنصة الوحيد النشط — لا يمكن حذف حسابك الحالي قبل تعيين مالك آخر'}), 400
        cursor.execute(f"UPDATE users SET is_active = {inactive_lit} WHERE id = {p}", (user_id,))
        # Outstanding recovery codes must not resurrect a deleted account's access.
        cursor.execute(f"UPDATE password_resets SET used = {active_lit} WHERE user_id = {p} AND used = {inactive_lit}", (user_id,))
        audit_insert(cursor, db_type, current_user, 'platform_delete_user', 'user', user_id, None, {'target_company_id': target.get('company_id')})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'is_active': False, 'username': target.get('username'),
                        'company_name': target.get('company_name'), 'message': 'تم حذف المستخدم — تم تعطيل حسابه فورًا ويمكن استعادته في أي وقت'})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/platform/users/<int:user_id>/delete', methods=['POST'])
@token_required
def platform_delete_user(current_user, user_id):
    """Platform owner soft-deletes (deactivates) any user in any company."""
    return _platform_set_user_active(current_user, user_id, False)

@app.route('/api/platform/users/<int:user_id>/restore', methods=['POST'])
@token_required
def platform_restore_user(current_user, user_id):
    """Platform owner restores a soft-deleted user account."""
    return _platform_set_user_active(current_user, user_id, True)

@app.route('/api/platform/welcome-messages', methods=['GET'])
@token_required
def platform_list_welcome_messages(current_user):
    """Platform-owner welcome-message log + saved template (v3.4.22/v3.4.24)."""
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    _tpl = _get_welcome_template(cursor, db_type)
    try:
        cursor.execute("SELECT * FROM welcome_messages ORDER BY id DESC LIMIT 100")
        rows = dict_fetchall(cursor, db_type)
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        rows = []
    cursor.close()
    for r in rows:
        r['created_at'] = str(r.get('created_at') or '')[:19]
    return jsonify({'success': True, 'messages': rows, 'smtp_configured': _mail_configured(),
                    'default_subject': _WELCOME_DEFAULT_SUBJECT, 'default_body': _WELCOME_DEFAULT_BODY,
                    'template_subject': _tpl.get('subject'), 'template_body': _tpl.get('body'),
                    'template_is_custom': bool(_tpl.get('is_custom')),
                    'template_updated_by': _tpl.get('updated_by'), 'template_updated_at': _tpl.get('updated_at')})

@app.route('/api/platform/welcome-messages/template', methods=['POST'])
@token_required
def platform_save_welcome_template(current_user):
    """Save the platform welcome template so it survives every login (v3.4.24)."""
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        cursor.close(); return jsonify({'success': False, 'message': 'بيانات القالب غير صالحة'}), 400
    subject = data.get('subject')
    body = data.get('body')
    if not isinstance(subject, str) or not isinstance(body, str) or not subject.strip() or not body.strip():
        cursor.close(); return jsonify({'success': False, 'message': 'اكتب عنوان الرسالة ونصها قبل الحفظ'}), 400
    subject = subject.strip(); body = body.strip()
    if len(subject) > 300 or len(body) > 8000:
        cursor.close(); return jsonify({'success': False, 'message': 'عنوان الرسالة أو نصها أطول من الحد المسموح'}), 400
    try:
        _save_welcome_template(cursor, db_type, current_user, subject, body)
        audit_insert(cursor, db_type, current_user, 'platform_save_welcome_template', 'welcome_template', 1, None,
                     {'subject': subject, 'body_length': len(body)})
        conn.commit()
        _tpl = _get_welcome_template(cursor, db_type)
        cursor.close()
        return jsonify({'success': True, 'message': 'تم حفظ قالب رسالة الترحيب — هيفضل ثابت في كل تسجيل دخول',
                        'subject': _tpl.get('subject'), 'body': _tpl.get('body'),
                        'template_subject': _tpl.get('subject'), 'template_body': _tpl.get('body'),
                        'is_custom': True, 'template_is_custom': True,
                        'updated_by': _tpl.get('updated_by'), 'updated_at': _tpl.get('updated_at')})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        cursor.close()
        return jsonify({'success': False, 'message': 'تعذر حفظ قالب الترحيب: ' + _safe_user_error(e)}), 400

@app.route('/api/platform/welcome-messages/send', methods=['POST'])
@token_required
def platform_send_welcome_messages(current_user):
    """Send a welcome email to one user, or one-click to recent new users.

    Body: {target_type:'user', user_id} or {target_type:'new_users', days:30,
    only_without_welcome:true}. Subject/body are editable templates preserving
    placeholders such as {name}, {company}, {username}, {trial_ends_at},
    {subscription_line} and {login_url}. Every attempt is logged.
    """
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        cursor.close(); return jsonify({'success': False, 'message': 'بيانات الإرسال غير صالحة'}), 400

    def _template(name, limit, default):
        value = data.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()[:limit]
        return default

    _saved_tpl = _get_welcome_template(cursor, db_type)
    subject_template = _template('subject', 300, _saved_tpl.get('subject') or _WELCOME_DEFAULT_SUBJECT)
    body_template = _template('body', 8000, _saved_tpl.get('body') or _WELCOME_DEFAULT_BODY)
    raw_login_url = data.get('login_url') if isinstance(data.get('login_url'), str) else ''
    login_url = raw_login_url.strip() if raw_login_url.strip().startswith(('http://', 'https://')) else request.host_url
    target_type = str(data.get('target_type') or ('user' if data.get('user_id') else 'new_users')).strip().lower()
    user_sql = f"""SELECT u.id, u.username, u.full_name_ar, u.full_name_en, u.email, u.role,
        u.company_id, u.is_active, u.created_at,
        c.name_ar AS company_name, c.name_en AS company_name_en, c.code AS company_code,
        c.trial_ends_at, c.paid_until, c.plan, c.suspended AS company_suspended
        FROM users u LEFT JOIN companies c ON c.id = u.company_id"""

    def _truthy(v):
        return v is True or v == 1 or str(v).lower() in ('1', 'true', 't', 'yes')

    try:
        if target_type == 'user':
            try:
                user_id = int(data.get('user_id') or data.get('id') or 0)
            except Exception:
                cursor.close(); return jsonify({'success': False, 'message': 'اختر مستخدمًا صالحًا'}), 400
            if not user_id:
                cursor.close(); return jsonify({'success': False, 'message': 'اختر مستخدمًا صالحًا'}), 400
            cursor.execute(user_sql + f" WHERE u.id = {p} LIMIT 1", (user_id,))
            target = dict_fetchone(cursor, db_type)
            if not target:
                cursor.close(); return jsonify({'success': False, 'message': 'المستخدم غير موجود'}), 404
            result = _send_welcome_to_user(cursor, db_type, current_user, target, subject_template, body_template, login_url)
            audit_insert(cursor, db_type, current_user, 'platform_send_welcome', 'welcome_message', result.get('id') or user_id, None,
                         {'user_id': user_id, 'recipient_email': result.get('recipient_email'), 'status': result.get('status')})
            conn.commit(); cursor.close()
            return jsonify({'success': True, 'sent': result.get('sent'), 'message_type': 'user',
                            'sent_count': 1 if result.get('sent') else 0, 'failed_count': 0 if result.get('sent') else 1,
                            'skipped_count': 0, 'results': [result],
                            'message': 'تم إرسال رسالة الترحيب' if result.get('sent') else ('تعذّر إرسال رسالة الترحيب: ' + (result.get('error') or 'خطأ غير معروف'))})

        if target_type in ('new_users', 'recent_users'):
            try:
                days = int(data.get('days') or 30)
            except Exception:
                cursor.close(); return jsonify({'success': False, 'message': 'عدد الأيام غير صالح'}), 400
            days = max(1, min(days, 365))
            only_without = data.get('only_without_welcome', True)
            if isinstance(only_without, str):
                only_without = only_without.strip().lower() not in ('0', 'false', 'no', 'off')
            else:
                only_without = bool(only_without)
            welcomed_ids = set()
            if only_without:
                cursor.execute("SELECT user_id FROM welcome_messages WHERE status = 'sent' AND user_id IS NOT NULL")
                welcomed_ids = {r.get('user_id') for r in dict_fetchall(cursor, db_type)}
            cursor.execute(user_sql + " WHERE u.email IS NOT NULL AND u.email <> '' ORDER BY u.created_at DESC, u.id DESC")
            rows = dict_fetchall(cursor, db_type)
            cutoff = _today_riyadh() - datetime.timedelta(days=days - 1)
            candidates = []
            skipped = 0
            for u in rows:
                created = _parse_iso_date(u.get('created_at'))
                if str(u.get('id')) == str(current_user.get('id')):
                    skipped += 1; continue
                if str(u.get('company_id')) == str(main_id) and u.get('role') == 'admin':
                    skipped += 1; continue
                if not _welcome_email_valid(u.get('email')) or not _truthy(u.get('is_active')) or _truthy(u.get('company_suspended')):
                    skipped += 1; continue
                if not created or created < cutoff:
                    skipped += 1; continue
                if only_without and u.get('id') in welcomed_ids:
                    skipped += 1; continue
                candidates.append(u)
            total_matches = len(candidates)
            candidates = candidates[:100]
            results = []
            for u in candidates:
                result = _send_welcome_to_user(cursor, db_type, current_user, u, subject_template, body_template, login_url)
                results.append(result)
                conn.commit()
            sent_count = sum(1 for r in results if r.get('sent'))
            failed_count = len(results) - sent_count
            audit_insert(cursor, db_type, current_user, 'platform_send_welcome_bulk', 'welcome_message', None, None,
                         {'days': days, 'only_without_welcome': only_without, 'sent': sent_count, 'failed': failed_count, 'skipped': skipped})
            conn.commit(); cursor.close()
            return jsonify({'success': True, 'message_type': 'new_users', 'days': days,
                            'sent_count': sent_count, 'failed_count': failed_count, 'skipped_count': skipped,
                            'total_matches': total_matches, 'truncated': total_matches > len(candidates),
                            'only_without_welcome': only_without, 'results': results,
                            'message': f'تم إرسال الترحيب إلى {sent_count} مستخدم' + (f'، وفشل إرسال {failed_count}' if failed_count else '') + (f'، وتم تخطي {skipped}' if skipped else '')})

        cursor.close()
        return jsonify({'success': False, 'message': 'نوع المستلمين غير معروف — اختر مستخدمًا محددًا أو المستخدمين الجدد'}), 400
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        cursor.close()
        return jsonify({'success': False, 'message': 'تعذر إرسال رسائل الترحيب: ' + _safe_user_error(e)}), 400

@app.route('/api/platform/notifications', methods=['GET'])
@token_required
def platform_list_notifications(current_user):
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    cursor.execute("SELECT * FROM platform_notifications ORDER BY id DESC LIMIT 100")
    rows = dict_fetchall(cursor, db_type)
    for r in rows:
        r['is_read'] = bool(r.get('is_read')) if db_type == 'postgres' else bool(r.get('is_read'))
        r['created_at'] = str(r.get('created_at') or '')[:19]
    cursor.execute(f"SELECT COUNT(*) AS c FROM platform_notifications WHERE is_read = {'FALSE' if db_type == 'postgres' else '0'}")
    _nr = dict_fetchone(cursor, db_type)
    unread = int((_nr or {}).get('c') or 0)
    cursor.close()
    return jsonify({'success': True, 'notifications': rows, 'unread_count': unread})

@app.route('/api/platform/notifications/<int:notif_id>/read', methods=['POST'])
@token_required
def platform_mark_notification_read(current_user, notif_id):
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    cursor.execute(f"UPDATE platform_notifications SET is_read = {'TRUE' if db_type == 'postgres' else '1'} WHERE id = {p}", (notif_id,))
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/platform/notifications/read-all', methods=['POST'])
@token_required
def platform_mark_all_read(current_user):
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    cursor.execute(f"UPDATE platform_notifications SET is_read = {'TRUE' if db_type == 'postgres' else '1'}")
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/platform/companies/<int:company_id>/subscription', methods=['PUT'])
@token_required
def platform_set_subscription(current_user, company_id):
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    if str(company_id) == str(main_id):
        cursor.close()
        return jsonify({'success': False, 'message': 'الشركة الرئيسية (مالك المنصة) لا تخضع للتجربة أو الاشتراك'}), 400
    cursor.execute(f"SELECT * FROM companies WHERE id = {p} LIMIT 1", (company_id,))
    comp = dict_fetchone(cursor, db_type)
    if not comp:
        cursor.close()
        return jsonify({'success': False, 'message': 'الشركة غير موجودة'}), 404
    data = request.json or {}
    action = data.get('action', '')
    if action == 'set_plan_tier':
        tier = str(data.get('plan_tier') or '').strip().lower()
        if tier not in PLAN_CATALOG:
            cursor.close()
            return jsonify({'success': False, 'message': 'خطة غير معروفة — اختر من: ' + '، '.join(PLAN_TIERS)}), 400
        try:
            custom_limit = int(data.get('custom_user_limit') or 0)
        except Exception:
            custom_limit = 0
        custom_limit = max(0, min(custom_limit, 100000))
        try:
            cursor.execute(f"UPDATE companies SET plan_tier = {p}, custom_user_limit = {p} WHERE id = {p}", (tier, custom_limit, company_id))
            _note = f'تم إسناد خطة {PLAN_CATALOG[tier]["name_ar"]} للشركة'
            cursor.execute(f"INSERT INTO platform_notifications (type,title,body,ref_company_id) VALUES ({p},{p},{p},{p})",
                           ('subscription_changed', f'{comp.get("name_ar")}: {_note}', _note, company_id))
            audit_insert(cursor, db_type, current_user, 'platform_plan', 'company', company_id, None,
                         {'plan_tier': tier, 'custom_user_limit': custom_limit})
            conn.commit(); cursor.close()
            return jsonify({'success': True, 'message': _note, 'plan': _plan_info({**(comp or {}), 'plan_tier': tier, 'custom_user_limit': custom_limit})})
        except Exception as _e:
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': _safe_user_error(_e)}), 400
    today = datetime.date.today()
    plan = comp.get('plan') or 'paid'
    sets = []
    params = []
    def _set(col, val):
        sets.append(f"{col} = {p}")
        params.append(val)
    note = ''
    if action == 'activate_paid':
        try:
            months = int(data.get('months') or 12)
        except Exception:
            months = 12
        months = max(1, min(months, 36))
        base = today
        if plan == 'paid':
            cur_until = _parse_iso_date(comp.get('paid_until'))
            if cur_until and cur_until > today:
                base = cur_until
        paid_until = (base + datetime.timedelta(days=months * 30)).isoformat()
        _set('plan', 'paid'); _set('paid_until', paid_until); _set('suspended', False if db_type == 'postgres' else 0)
        note = f'تم تفعيل اشتراك مدفوع لمدة {months} شهر حتى {paid_until}'
    elif action == 'start_trial':
        try:
            days = int(data.get('days') or TRIAL_DAYS)
        except Exception:
            days = TRIAL_DAYS
        days = max(1, min(days, 365))
        trial_end = (today + datetime.timedelta(days=days)).isoformat()
        _set('plan', 'trial'); _set('trial_ends_at', trial_end); _set('paid_until', None); _set('suspended', False if db_type == 'postgres' else 0)
        note = f'بدأت فترة تجريبية تنتهي في {trial_end}'
    elif action == 'extend_trial':
        try:
            days = int(data.get('days') or TRIAL_DAYS)
        except Exception:
            days = TRIAL_DAYS
        days = max(1, min(days, 365))
        cur_end = _parse_iso_date(comp.get('trial_ends_at'))
        base = cur_end if (cur_end and cur_end > today) else today
        trial_end = (base + datetime.timedelta(days=days)).isoformat()
        _set('plan', 'trial'); _set('trial_ends_at', trial_end); _set('suspended', False if db_type == 'postgres' else 0)
        note = f'تم تمديد التجربة حتى {trial_end}'
    elif action == 'suspend':
        _set('suspended', True if db_type == 'postgres' else 1)
        note = 'تم إيقاف حساب الشركة'
    elif action == 'unsuspend':
        _set('suspended', False if db_type == 'postgres' else 0)
        note = 'تمت إعادة تفعيل حساب الشركة'
    else:
        cursor.close()
        return jsonify({'success': False, 'message': 'إجراء غير معروف'}), 400
    params.append(company_id)
    cursor.execute(f"UPDATE companies SET {', '.join(sets)} WHERE id = {p}", tuple(params))
    cursor.execute(f"INSERT INTO platform_notifications (type,title,body,ref_company_id) VALUES ({p},{p},{p},{p})",
                   ('subscription_changed', f'{comp.get("name_ar")}: {note}', note, company_id))
    audit_insert(cursor, db_type, current_user, 'platform_subscription', 'company', company_id, None, {'action': action, 'note': note})
    conn.commit(); cursor.close()
    return jsonify({'success': True, 'message': note})

@app.route('/api/platform/test-email', methods=['POST'])
@token_required
def platform_test_email(current_user):
    """Owner-only SMTP smoke test (v3.4.10): sends a test email to the given
    address (defaults to the platform owner's own email) and reports whether
    SMTP accepted it. Requires SMTP_* env vars to actually deliver."""
    ctx, err, code = _platform_guard(current_user)
    if err:
        return err, code
    conn, db_type, cursor, p, main_id = ctx
    data = request.json or {}
    to_email = (data.get('to') or '').strip()
    if not to_email:
        cursor.execute(f"SELECT email FROM users WHERE company_id = {p} AND role = 'admin' AND email IS NOT NULL AND email <> '' ORDER BY id LIMIT 1", (main_id,))
        _row = dict_fetchone(cursor, db_type)
        to_email = ((_row or {}).get('email') or '').strip()
    cursor.close()
    if not to_email or '@' not in to_email:
        return jsonify({'success': False, 'sent': False, 'smtp_configured': _mail_configured(),
                        'message': 'لا يوجد إيميل مستلم — اكتب العنوان صراحة في حقل الاختبار'}), 400
    sent, err = _send_email_diag(to_email, 'إيميل اختبار — Z Cust Man ERP',
                              'مرحبًا،\n\nهذا إيميل تجريبي من نظام Z Cust Man ERP للتأكد أن إعدادات SMTP تعمل.\nلو وصلك، كل التنبيهات (انتهاء التجربة واستعادة كلمة المرور) هتوصلك على هذا العنوان.\n')
    return jsonify({'success': True, 'sent': bool(sent), 'to': to_email, 'error': err if not sent else '',
                    'smtp_configured': _mail_configured(),
                    'message': 'تم إرسال الإيميل التجريبي' if sent else 'تعذّر الإرسال — تأكد من ضبط SMTP_* على Render (docs/email-alerts.md)'})

@app.route('/api/platform/trial-reminders/run', methods=['POST'])
def trial_reminders_run():
    """Daily trial/paid expiry reminders (v3.4.9).

    Auth: X-Cron-Secret header matching CRON_SECRET env (GitHub Actions daily
    workflow), OR a platform-owner JWT. Emails (best effort, SMTP_* env) go to
    the tenant admin and the platform owner; an in-app platform notification
    is always recorded. De-duped per company per day via last_reminder_sent.
    Milestones: 5, 2, 1, 0 days left, and 1 day after expiry."""
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    secret = os.environ.get('CRON_SECRET', '').strip()
    provided = (request.headers.get('X-Cron-Secret') or '').strip()
    authed = bool(secret) and provided == secret
    if not authed:
        try:
            _auth = request.headers.get('Authorization', '')
            _tok = _auth.split(' ')[1]
            _data = jwt.decode(_tok, app.config['SECRET_KEY'], algorithms=['HS256'])
            _cu = {'id': _data['user_id'], 'username': _data['username'], 'role': _data['role'], 'company_id': _data.get('company_id', 1)}
            authed = _is_platform_owner(cursor, db_type, _cu)
        except Exception:
            authed = False
    if not authed:
        cursor.close()
        return jsonify({'success': False, 'message': 'Unauthorized'}), 403
    cursor.execute("SELECT MIN(id) AS mid FROM companies")
    _mr = dict_fetchone(cursor, db_type)
    main_id = _mr.get('mid') if _mr else None
    cursor.execute(f"SELECT * FROM companies WHERE id <> {p}", (main_id,))
    companies = dict_fetchall(cursor, db_type)
    cursor.execute("SELECT company_id, username, full_name_ar, email FROM users WHERE role = 'admin' ORDER BY id ASC")
    owners = {}
    for _u in dict_fetchall(cursor, db_type):
        owners.setdefault(_u.get('company_id'), _u)
    platform_owner_email = (owners.get(main_id) or {}).get('email')
    smtp_on = _mail_configured()
    today = datetime.date.today()
    today_iso = today.isoformat()
    checked = reminded = emailed = 0
    for comp in companies:
        info = _subscription_info(comp)
        checked += 1
        if info['effective'] == 'suspended':
            continue
        days = info['days_left']
        if days is None or days not in (5, 2, 1, 0, -1):
            continue
        if (comp.get('last_reminder_sent') or '')[:10] == today_iso:
            continue
        is_trial = str(info['effective']).startswith('trial')
        kind_ar = 'الفترة التجريبية' if is_trial else 'الاشتراك المدفوع'
        ends = info['trial_ends_at'] if is_trial else info['paid_until']
        if days > 0:
            status_line = f'متبقي {days} يوم على انتهاء {kind_ar} (تنتهي في {ends}).'
        elif days == 0:
            status_line = f'{kind_ar} تنتهي اليوم ({ends}).'
        else:
            status_line = f'{kind_ar} انتهت بالأمس — دخول الشركة متوقف حتى يفعّل مالك النظام الاشتراك.'
        tenant = owners.get(comp['id']) or {}
        tenant_email = tenant.get('email')
        cname = comp.get('name_ar') or f"شركة {comp['id']}"
        sent_here = 0
        if tenant_email:
            if _send_simple_email(tenant_email,
                                  f'تذكير: {kind_ar} لشركتك {cname}',
                                  f'مرحبًا {tenant.get("full_name_ar") or ""},\n\n{status_line}\n'
                                  f'للاستمرار بعد الانتهاء تواصل مع إدارة نظام Z Cust Man ERP لتفعيل الاشتراك المدفوع.\n'):
                sent_here += 1
        if platform_owner_email:
            if _send_simple_email(platform_owner_email,
                                  f'تنبيه منصة: {kind_ar} — {cname}',
                                  f'شركة «{cname}» (المالك: {tenant.get("full_name_ar") or "-"} — {tenant_email or "-"})\n{status_line}\n'
                                  f'تابعها من لوحة «إدارة المنصة».\n'):
                sent_here += 1
        emailed += sent_here
        cursor.execute(f"INSERT INTO platform_notifications (type,title,body,ref_company_id) VALUES ({p},{p},{p},{p})",
                       ('trial_reminder', f'{kind_ar} — {cname}', status_line, comp['id']))
        cursor.execute(f"UPDATE companies SET last_reminder_sent = {p} WHERE id = {p}", (today_iso, comp['id']))
        reminded += 1
    conn.commit(); cursor.close()
    return jsonify({'success': True, 'checked': checked, 'reminded': reminded, 'emailed': emailed, 'smtp_configured': smtp_on})

@app.route('/api/auth/change-password', methods=['POST'])
@token_required
def change_password(current_user):
    data = request.json or {}
    current_pw = data.get('current_password') or ''
    new_pw = data.get('new_password') or ''
    if len(new_pw) < 8:
        return jsonify({'success': False, 'message': 'New password must be at least 8 characters'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT password_hash FROM users WHERE id = {p} LIMIT 1", (current_user['id'],))
        row = dict_fetchone(cursor, db_type)
        if not row or not check_password_hash(row['password_hash'], current_pw):
            cursor.close()
            return jsonify({'success': False, 'message': 'Current password is incorrect'}), 401
        new_hash = generate_password_hash(new_pw)
        try:
            cursor.execute(f"UPDATE users SET password_hash = {p}, must_change_password = FALSE WHERE id = {p}" if db_type == 'postgres' else f"UPDATE users SET password_hash = {p}, must_change_password = 0 WHERE id = {p}", (new_hash, current_user['id']))
        except Exception:
            conn.rollback()
            cursor.execute(f"UPDATE users SET password_hash = {p} WHERE id = {p}", (new_hash, current_user['id']))
        audit_insert(cursor, db_type, current_user, 'change_password', 'user', current_user['id'], None, None)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'message': 'Password changed successfully'})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

def _alert_once(cursor, db_type, company_id, alert_type, title, details, ref_type, ref_id):
    p = _ph(db_type)
    cursor.execute(f"SELECT id FROM alerts_tbl WHERE alert_type = {p} AND reference_id = {p} AND reference_type = {p} AND company_id = {p} AND is_read = {'FALSE' if db_type=='postgres' else '0'} LIMIT 1",
                   (alert_type, ref_id, ref_type, company_id))
    if cursor.fetchone():
        return 0
    cursor.execute(f"INSERT INTO alerts_tbl (alert_type,title,details,reference_type,reference_id,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                   (alert_type, title, details, ref_type, ref_id, company_id))
    return 1

@app.route('/api/alerts/generate', methods=['POST'])
@require_roles('admin', 'cost_controller', 'store_keeper', 'general_manager', 'dive_manager')
def generate_alerts(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    created = 0
    today = datetime.date.today()
    try:
        # Low stock + negative stock
        cursor.execute(f"SELECT * FROM items WHERE company_id = {p} AND reorder_point > 0 AND current_stock <= reorder_point", (current_user['company_id'],))
        for it in dict_fetchall(cursor, db_type):
            created += _alert_once(cursor, db_type, current_user['company_id'], 'low_stock',
                                   'Low stock level', f"{it.get('sku')} - {it.get('name_ar')}: current {it.get('current_stock')} <= reorder point {it.get('reorder_point')}",
                                   'item', it['id'])
        cursor.execute(f"SELECT * FROM items WHERE company_id = {p} AND current_stock < 0", (current_user['company_id'],))
        for it in dict_fetchall(cursor, db_type):
            created += _alert_once(cursor, db_type, current_user['company_id'], 'negative_stock',
                                   'Negative stock', f"{it.get('sku')} - {it.get('name_ar')}: {it.get('current_stock')}",
                                   'item', it['id'])
        # Expiry within 30 days (from GRN batches)
        soon = (today + datetime.timedelta(days=30)).isoformat()
        cursor.execute(f"""SELECT gi.item_id, i.sku, i.name_ar, MIN(gi.expiry_date) AS nearest_expiry, gi.batch_no
            FROM grn_items gi JOIN items i ON i.id = gi.item_id
            WHERE i.company_id = {p} AND gi.expiry_date IS NOT NULL AND gi.expiry_date >= {p} AND gi.expiry_date <= {p}
            GROUP BY gi.item_id, i.sku, i.name_ar, gi.batch_no""", (current_user['company_id'], today.isoformat(), soon))
        for r in dict_fetchall(cursor, db_type):
            created += _alert_once(cursor, db_type, current_user['company_id'], 'expiry_soon',
                                   'Expiry within 30 days', f"{r.get('sku')} - {r.get('name_ar')}: batch {r.get('batch_no') or '-'} expires {r.get('nearest_expiry')}",
                                   'item', r['item_id'])
        # Preventive maintenance due within 7 days
        week = (today + datetime.timedelta(days=7)).isoformat()
        cursor.execute(f"SELECT * FROM assets WHERE company_id = {p} AND next_service_date IS NOT NULL AND next_service_date <= {p} AND status <> 'scrapped'",
                       (current_user['company_id'], week))
        for a in dict_fetchall(cursor, db_type):
            created += _alert_once(cursor, db_type, current_user['company_id'], 'maintenance_due',
                                   'Preventive maintenance due', f"{a.get('asset_code')} - {a.get('name_ar')}: service date {a.get('next_service_date')}",
                                   'asset', a['id'])
        cursor.execute(f"SELECT mo.id, mo.wo_number, mo.scheduled_date FROM maintenance_orders mo WHERE mo.company_id = {p} AND mo.order_type='preventive' AND mo.status='open' AND mo.scheduled_date IS NOT NULL AND mo.scheduled_date <= {p}",
                       (current_user['company_id'], week))
        for m in dict_fetchall(cursor, db_type):
            created += _alert_once(cursor, db_type, current_user['company_id'], 'maintenance_due',
                                   'Preventive work order due', f"{m.get('wo_number')}: scheduled {m.get('scheduled_date')}",
                                   'maintenance_order', m['id'])
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'created': created})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/inventory/fifo/<int:item_id>', methods=['GET'])
@token_required
def get_fifo_layers(current_user, item_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM inventory_layers WHERE item_id = {p} AND company_id = {p} ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END, expiry_date ASC, id ASC",
                   (item_id, current_user['company_id']))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    total_qty = sum(float(r.get('qty_remaining') or 0) for r in rows)
    total_value = sum(float(r.get('qty_remaining') or 0) * float(r.get('unit_cost') or 0) for r in rows)
    return jsonify({'layers': rows, 'total_qty_remaining': round(total_qty, 3), 'total_value_fifo': round(total_value, 2)})

@app.route('/api/supplier-payments', methods=['GET'])
@token_required
def get_supplier_payments(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM supplier_payments WHERE company_id = {p} ORDER BY id DESC LIMIT 200", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'payments': rows})

@app.route('/api/supplier-payments', methods=['POST'])
@require_roles('admin', 'cost_controller', 'purchasing_manager')
def add_supplier_payment(current_user):
    data = request.json or {}
    try:
        amount = _positive_float(data.get('amount', 0), 'المبلغ')
    except ValueError:
        return jsonify({'success': False, 'message': 'Amount must be positive'}), 400
    pay_date = data.get('payment_date') or datetime.date.today().isoformat()
    method = data.get('payment_method', 'cash')
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    company_id = current_user['company_id']
    supplier_name = str(data.get('supplier_name') or '').strip()
    grn_id = data.get('grn_id') or None

    def reject(message, status=400):
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': message}), status

    if is_period_closed(cursor, db_type, pay_date, current_user['company_id']):
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    try:
        if grn_id not in (None, ''):
            try:
                grn_id = int(grn_id)
            except (TypeError, ValueError):
                return reject('سند الاستلام المحدد غير صالح.')
            if grn_id <= 0: return reject('سند الاستلام المحدد غير صالح.')
            cursor.execute(f"SELECT * FROM goods_receipts WHERE id={p} AND company_id={p} LIMIT 1", (grn_id, company_id))
            receipt = dict_fetchone(cursor, db_type)
            if not receipt: return reject('سند الاستلام غير موجود أو لا يخص هذه الشركة.')
            if not supplier_name: supplier_name = str(receipt.get('supplier_name') or '').strip()
            if receipt.get('supplier_name') and supplier_name.strip().casefold() != str(receipt.get('supplier_name')).strip().casefold():
                return reject('اسم المورد لا يطابق سند الاستلام المحدد.')
        else:
            grn_id = None
        if not supplier_name: return reject('اسم المورد إلزامي.')

        # Re-read payables + payments + correcting entries under a per-supplier lock;
        # no payment may push a supplier above its verified outstanding balance.
        if db_type == 'postgres':
            lock_key = f"{company_id}:{supplier_name.casefold()}"
            cursor.execute(f"SELECT pg_advisory_xact_lock(hashtext({p}))", (lock_key,))
        payables_data = _call_view_json(payables_report, current_user) or {}
        payable_rows = payables_data.get('payables') or []
        supplier_key = supplier_name.casefold()
        payable = next((r for r in payable_rows if str(r.get('supplier') or '').strip().casefold() == supplier_key), None)
        outstanding = float((payable or {}).get('outstanding') or 0)
        already_recorded = payable is not None
        if not already_recorded:
            return reject('المورد لا يملك مستحقات قابلة للسداد. لا يمكن السداد الزائد.')
        if outstanding <= 0.005:
            return reject('لا يوجد مبلغ مستحق لهذا المورد. لا يمكن السداد الزائد.')
        if amount > outstanding + 0.005:
            return reject(f'المبلغ أكبر من المستحق. الحد الأقصى المسموح الآن: {round(outstanding, 2)}.')

        # Cash guard: never drive treasury/bank negative silently. A manager
        # may explicitly override with allow_cash_overdraft=true (flagged below).
        _cash_code = '1120' if str(method or 'cash').strip().lower() == 'bank' else '1110'
        _cash_before = _cash_account_balance(cursor, db_type, company_id, _cash_code)
        _ok, _override, _err = _cash_guard(cursor, db_type, company_id, _cash_code, amount, data, current_user)
        if not _ok:
            conn.rollback(); cursor.close()
            return jsonify(_err), 400

        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO supplier_payments (supplier_name,grn_id,amount,payment_date,payment_method,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (supplier_name, grn_id, amount, pay_date, method, data.get('notes',''), company_id, current_user.get('username')))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO supplier_payments (supplier_name,grn_id,amount,payment_date,payment_method,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p})",
                           (supplier_name, grn_id, amount, pay_date, method, data.get('notes',''), company_id, current_user.get('username')))
            new_id = cursor.lastrowid
        post_journal(cursor, db_type, company_id, current_user.get('username'), pay_date,
                     f"Supplier payment {supplier_name}", 'supplier_payment', new_id,
                     [{'account_code': '2110', 'debit': amount, 'credit': 0},
                      {'account_code': _cash_code, 'debit': 0, 'credit': amount}])
        _audit_after = dict(data)
        if _override:
            _audit_after.update({'cash_override': True, 'cash_account': _cash_code,
                                 'cash_balance_before': _cash_before,
                                 'shortfall': round(float(amount) - _cash_before, 2)})
        audit_insert(cursor, db_type, current_user, 'create', 'supplier_payment', new_id, None, _audit_after)
        conn.commit(); cursor.close()
        _resp = {'success': True, 'id': new_id, 'cash_account': _cash_code, 'cash_balance_before': _cash_before}
        if _override:
            _resp.update({'cash_override': True, 'shortfall': round(float(amount) - _cash_before, 2)})
        return jsonify(_resp)
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/reports/payables', methods=['GET'])
@token_required
def payables_report(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT gr.supplier_name, COALESCE(SUM(gi.quantity_purchase * gi.unit_cost_purchase),0) AS purchases
        FROM goods_receipts gr JOIN grn_items gi ON gi.grn_id = gr.id WHERE gr.company_id = {p}
        GROUP BY gr.supplier_name""", (current_user['company_id'],))
    purchases = {r['supplier_name'] or '': float(r['purchases'] or 0) for r in dict_fetchall(cursor, db_type)}
    cursor.execute(f"SELECT supplier_name, COALESCE(SUM(amount),0) AS paid FROM supplier_payments WHERE company_id = {p} GROUP BY supplier_name", (current_user['company_id'],))
    paid = {r['supplier_name'] or '': float(r['paid'] or 0) for r in dict_fetchall(cursor, db_type)}
    # Reversing GRNs reverse original payable + generated + correcting entries;
    # remove original receipt value from source while preserving original + reversal records.
    reversed_grn_ids = set()
    try:
        cursor.execute(f"""SELECT doc_id FROM document_reversals
            WHERE company_id={p} AND doc_type='goods_receipt' AND mode='reverse'""", (current_user['company_id'],))
        reversed_grn_ids = {int(r['doc_id'] if isinstance(r, dict) else r[0]) for r in cursor.fetchall()}
    except Exception:
        reversed_grn_ids = set()
    if reversed_grn_ids:
        reversed_marks = ','.join([p] * len(reversed_grn_ids)); reversed_params = list(reversed_grn_ids)
        cursor.execute(f"""SELECT gr.supplier_name, COALESCE(SUM(gi.quantity_purchase * gi.unit_cost_purchase),0) AS purchases
            FROM goods_receipts gr JOIN grn_items gi ON gi.grn_id = gr.id
            WHERE gr.company_id = {p} AND gr.id IN ({reversed_marks}) GROUP BY gr.supplier_name""",
            (current_user['company_id'], *reversed_params))
        for r in dict_fetchall(cursor, db_type):
            key = r.get('supplier_name') or ''; purchases[key] = purchases.get(key, 0) - float(r['purchases'] or 0)
    # Reconcile to GL 2110: non-GRN accruals (e.g. manual inventory receipts)
    # are shown as an explicit adjustments row so the report always ties.
    cursor.execute(f"""SELECT COALESCE(SUM(jl.credit),0) - COALESCE(SUM(jl.debit),0) AS bal
        FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
        JOIN chart_of_accounts a ON a.id = jl.account_id
        WHERE je.company_id = {p} AND a.code = '2110'""", (current_user['company_id'],))
    _gl_ap = float((dict_fetchone(cursor, db_type) or {}).get('bal') or 0)
    cursor.close()
    keys = set(purchases) | set(paid)
    rows = [{'supplier': k, 'purchases_gross': round(purchases.get(k, 0), 2), 'paid': round(paid.get(k, 0), 2),
             'outstanding': round(purchases.get(k, 0) - paid.get(k, 0), 2)} for k in sorted(keys)]
    _report_total = round(sum(r['outstanding'] for r in rows), 2)
    _residual = round(_gl_ap - _report_total, 2)
    if abs(_residual) > 0.005:
        rows.append({'supplier': 'تسويات أخرى (حركات مخزون يدوية)', 'purchases_gross': 0, 'paid': 0, 'outstanding': _residual})
        _report_total = round(_gl_ap, 2)
    return jsonify({'payables': rows, 'total_outstanding': _report_total, 'gl_2110_balance': round(_gl_ap, 2)})

@app.route('/api/customer-deposits', methods=['GET'])
@token_required
def get_customer_deposits(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT cd.*, cc.name_ar AS center_name FROM customer_deposits cd
        LEFT JOIN cost_centers cc ON cd.cost_center_id = cc.id WHERE cd.company_id = {p} ORDER BY cd.id DESC""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type)
    for r in rows:
        r['remaining'] = round(float(r.get('amount') or 0) - float(r.get('recognized_amount') or 0), 2)
    cursor.close()
    return jsonify({'deposits': rows})

@app.route('/api/customer-deposits', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager', 'dive_manager')
def add_customer_deposit(current_user):
    data = request.json or {}
    amount = float(data.get('amount', 0) or 0)
    if amount <= 0:
        return jsonify({'success': False, 'message': 'Amount must be positive'}), 400
    dep_date = data.get('deposit_date') or datetime.date.today().isoformat()
    method = data.get('payment_method', 'cash')
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if is_period_closed(cursor, db_type, dep_date, current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO customer_deposits (customer_name,amount,cost_center_id,deposit_date,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('customer_name',''), amount, data.get('cost_center_id'), dep_date, data.get('notes',''), current_user['company_id'], current_user.get('username')))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO customer_deposits (customer_name,amount,cost_center_id,deposit_date,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                           (data.get('customer_name',''), amount, data.get('cost_center_id'), dep_date, data.get('notes',''), current_user['company_id'], current_user.get('username')))
            new_id = cursor.lastrowid
        safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), dep_date,
                          f"Customer deposit {data.get('customer_name','')}", 'customer_deposit', new_id,
                          [{'account_code': '1120' if method == 'bank' else '1110', 'debit': amount, 'credit': 0, 'cost_center_id': data.get('cost_center_id')},
                           {'account_code': '2140', 'debit': 0, 'credit': amount, 'cost_center_id': data.get('cost_center_id')}])
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/customer-deposits/<int:deposit_id>/recognize', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def recognize_deposit(current_user, deposit_id):
    data = request.json or {}
    amount = float(data.get('amount', 0) or 0)
    rec_date = data.get('recognition_date') or datetime.date.today().isoformat()
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if is_period_closed(cursor, db_type, rec_date, current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    try:
        cursor.execute(f"SELECT * FROM customer_deposits WHERE id = {p} AND company_id = {p} LIMIT 1", (deposit_id, current_user['company_id']))
        dep = dict_fetchone(cursor, db_type)
        if not dep:
            return jsonify({'success': False, 'message': 'Deposit not found'}), 404
        remaining = float(dep['amount'] or 0) - float(dep['recognized_amount'] or 0)
        if amount <= 0 or amount > remaining + 0.005:
            cursor.close()
            return jsonify({'success': False, 'message': 'Amount exceeds unrecognized deposit balance'}), 400
        cursor.execute(f"UPDATE customer_deposits SET recognized_amount = recognized_amount + {p} WHERE id = {p}", (amount, deposit_id))
        safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), rec_date,
                          f"Deferred revenue recognized (deposit {deposit_id})", 'customer_deposit_recognition', deposit_id,
                          [{'account_code': '2140', 'debit': amount, 'credit': 0, 'cost_center_id': dep.get('cost_center_id')},
                           {'account_code': '4110', 'debit': 0, 'credit': amount, 'cost_center_id': dep.get('cost_center_id')}])
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'remaining': round(remaining - amount, 2)})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/labor-timesheets', methods=['GET'])
@token_required
def get_labor_timesheets(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT lt.*, cc.name_ar AS center_name FROM labor_timesheets lt
        LEFT JOIN cost_centers cc ON lt.cost_center_id = cc.id WHERE lt.company_id = {p} ORDER BY lt.id DESC LIMIT 200""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'timesheets': rows, 'total_cost': round(sum(float(r.get('total_cost') or 0) for r in rows), 2)})

@app.route('/api/labor-timesheets', methods=['POST'])
@require_roles('admin', 'cost_controller', 'dive_manager', 'executive_chef')
def add_labor_timesheet(current_user):
    data = request.json or {}
    hours = float(data.get('hours', 0) or 0)
    rate = float(data.get('hour_rate', 0) or 0)
    total = round(hours * rate, 2)
    work_date = data.get('work_date') or datetime.date.today().isoformat()
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if is_period_closed(cursor, db_type, work_date, current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO labor_timesheets (employee_name,cost_center_id,work_date,hours,hour_rate,total_cost,activity_type,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (data.get('employee_name',''), data.get('cost_center_id'), work_date, hours, rate, total, data.get('activity_type','general'), data.get('notes',''), current_user['company_id'], current_user.get('username')))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO labor_timesheets (employee_name,cost_center_id,work_date,hours,hour_rate,total_cost,activity_type,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                           (data.get('employee_name',''), data.get('cost_center_id'), work_date, hours, rate, total, data.get('activity_type','general'), data.get('notes',''), current_user['company_id'], current_user.get('username')))
            new_id = cursor.lastrowid
        if total > 0:
            safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), work_date,
                              f"Direct labor {data.get('employee_name','')}", 'labor', new_id,
                              [{'account_code': '5210', 'debit': total, 'credit': 0, 'cost_center_id': data.get('cost_center_id')},
                               {'account_code': '2150', 'debit': 0, 'credit': total, 'cost_center_id': data.get('cost_center_id')}])
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id, 'total_cost': total})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/budgets', methods=['GET'])
@token_required
def get_budgets(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT b.*, cc.name_ar AS center_name FROM budgets b
        LEFT JOIN cost_centers cc ON b.cost_center_id = cc.id WHERE b.company_id = {p} ORDER BY b.period DESC, b.id""", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'budgets': rows})

@app.route('/api/budgets', methods=['POST'])
@require_roles('admin', 'cost_controller', 'general_manager')
def add_budget(current_user):
    data = request.json or {}
    period = (data.get('period') or '')[:7]
    center_id = data.get('cost_center_id')
    amount = float(data.get('budget_amount', 0) or 0)
    if len(period) != 7 or not center_id:
        return jsonify({'success': False, 'message': 'period (YYYY-MM) and cost_center_id are required'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT id FROM budgets WHERE cost_center_id = {p} AND period = {p} AND company_id = {p} LIMIT 1",
                       (center_id, period, current_user['company_id']))
        existing = cursor.fetchone()
        if existing:
            eid = existing['id'] if isinstance(existing, dict) else existing[0]
            cursor.execute(f"UPDATE budgets SET budget_amount = {p}, notes = {p} WHERE id = {p}", (amount, data.get('notes',''), eid))
            budget_id = eid
        else:
            if db_type == 'postgres':
                cursor.execute(f"INSERT INTO budgets (cost_center_id,period,budget_amount,notes,company_id) VALUES ({p},{p},{p},{p},{p}) RETURNING id",
                               (center_id, period, amount, data.get('notes',''), current_user['company_id']))
                budget_id = cursor.fetchone()['id']
            else:
                cursor.execute(f"INSERT INTO budgets (cost_center_id,period,budget_amount,notes,company_id) VALUES ({p},{p},{p},{p},{p})",
                               (center_id, period, amount, data.get('notes',''), current_user['company_id']))
                budget_id = cursor.lastrowid
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': budget_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/reports/budget-vs-actual', methods=['GET'])
@token_required
def budget_vs_actual(current_user):
    period = request.args.get('period') or datetime.date.today().strftime('%Y-%m')
    try:
        from_date, to_inclusive = _month_period_bounds(period)
        period = period.strip()
    except ValueError as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'فترة الميزانية غير صحيحة.')}), 400
    # Budget queries use an inclusive last day.
    to_date = to_inclusive
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT b.*, cc.name_ar AS center_name FROM budgets b
        LEFT JOIN cost_centers cc ON b.cost_center_id = cc.id WHERE b.company_id = {p} AND b.period = {p}""",
        (current_user['company_id'], period))
    budgets = dict_fetchall(cursor, db_type)
    date_expr = "to_char(je.entry_date,'YYYY-MM-DD')" if db_type == 'postgres' else "substr(CAST(je.entry_date AS TEXT),1,10)"
    rows = []
    for b in budgets:
        cursor.execute(f"""SELECT COALESCE(SUM(jl.debit - jl.credit),0) AS actual FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.journal_id
            JOIN chart_of_accounts a ON a.id = jl.account_id
            WHERE je.company_id = {p} AND jl.cost_center_id = {p} AND a.account_type = 'expense'
            AND {date_expr} >= {p} AND {date_expr} <= {p}""",
            (current_user['company_id'], b['cost_center_id'], from_date, to_date))
        arow = dict_fetchone(cursor, db_type)
        actual = float((arow or {}).get('actual') or 0)
        budget_amt = float(b.get('budget_amount') or 0)
        rows.append({'center_id': b['cost_center_id'], 'center_name': b.get('center_name'), 'period': period,
                     'budget': round(budget_amt, 2), 'actual': round(actual, 2),
                     'variance': round(budget_amt - actual, 2),
                     'variance_pct': round((budget_amt - actual) / budget_amt * 100, 2) if budget_amt else None})
    cursor.close()
    return jsonify({'period': period, 'budget_vs_actual': rows})

@app.route('/api/export/template-items.xlsx', methods=['GET'])
@token_required
def template_items(current_user):
    rows = [{'sku': 'FB-001', 'name_ar': 'مثال صنف', 'name_en': 'Example Item', 'category': 'أغذية', 'type': 'material',
             'purchase_uom': 'كرتونة', 'issue_uom': 'جرام', 'conversion_factor': 1000, 'yield_percent': 85,
             'execution_type': 'food', 'reorder_point': 10, 'max_stock': 100, 'current_cost': 20, 'current_stock': 50}]
    return _xlsx_response(rows, 'template-items.xlsx', plain=True)

@app.route('/api/export/template-occupancy.xlsx', methods=['GET'])
@token_required
def template_occupancy(current_user):
    rows = [{'unit_code': 'CHALET-01', 'record_date': '2026-12-01', 'occupied_nights': 3, 'guests': 4}]
    return _xlsx_response(rows, 'template-occupancy.xlsx', plain=True)

@app.route('/api/backup/export', methods=['GET'])
@require_roles('admin')
def backup_export(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    tables = ['companies', 'company_settings', 'users', 'items', 'cost_accounts', 'cost_entries', 'cost_centers', 'stores',
              'customers', 'customer_settlements', 'inventory_movements', 'inventory_layers', 'recipes', 'recipe_ingredients', 'assets',
              'maintenance_orders', 'spoilage_log', 'staff_custody', 'purchase_requisitions', 'pr_items', 'pr_approvals',
              'goods_receipts', 'grn_items', 'pos_sales', 'pos_sale_items', 'package_allocations', 'sales_returns', 'sales_return_items',
              'sales_orders', 'accommodation_units', 'occupancy_records', 'internal_transfers', 'chart_of_accounts', 'journal_entries', 'journal_lines',
              'supplier_payments', 'customer_deposits', 'petty_cash_expenses', 'labor_timesheets', 'budgets', 'accounting_periods', 'audit_log', 'support_requests', 'payment_requests', 'readiness_snapshots',
              'work_orders', 'production_boms', 'production_bom_items', 'document_reversals', 'payroll_payments', 'price_lists', 'alerts_tbl',
              'hotel_properties', 'hotel_room_types', 'hotel_rooms', 'hotel_rate_plans', 'hotel_rate_overrides',
              'hotel_services', 'hotel_reservations', 'hotel_stays', 'hotel_folios', 'hotel_folio_items',
              'hotel_night_audits', 'hotel_housekeeping_tasks', 'hotel_maintenance_requests',
              'hotel_outlets', 'hotel_outlet_orders', 'hotel_outlet_order_items',
              'hotel_company_invoices', 'hotel_company_invoice_lines', 'hotel_company_invoice_payments']
    backup = {'exported_at': datetime.datetime.now().isoformat(), 'exported_by': current_user.get('username'), 'tables': {}}
    # de-duplicate while preserving order
    seen = set()
    for t in tables:
        if t in seen:
            continue
        seen.add(t)
        try:
            # Scoped queries only — never fall back to an unscoped full-table
            # dump (child tables have no company_id and would leak other tenants).
            _scoped_joins = {
                'pr_items': f"SELECT pi.* FROM pr_items pi JOIN purchase_requisitions pr ON pr.id = pi.pr_id WHERE pr.company_id = {p}",
                'pr_approvals': f"SELECT pa.* FROM pr_approvals pa JOIN purchase_requisitions pr ON pr.id = pa.pr_id WHERE pr.company_id = {p}",
                'grn_items': f"SELECT gi.* FROM grn_items gi JOIN goods_receipts gr ON gr.id = gi.grn_id WHERE gr.company_id = {p}",
                'pos_sale_items': f"SELECT psi.* FROM pos_sale_items psi JOIN pos_sales ps ON ps.id = psi.sale_id WHERE ps.company_id = {p}",
                'package_allocations': f"SELECT pa.* FROM package_allocations pa JOIN pos_sales ps ON ps.id = pa.sale_id WHERE ps.company_id = {p}",
                'recipe_ingredients': f"SELECT ri.* FROM recipe_ingredients ri JOIN recipes r ON r.id = ri.recipe_id WHERE r.company_id = {p}",
                'journal_lines': f"SELECT jl.* FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id WHERE je.company_id = {p}",
                'production_bom_items': f"SELECT bi.* FROM production_bom_items bi JOIN production_boms pb ON pb.id = bi.bom_id WHERE pb.company_id = {p}",
                'sales_return_items': f"SELECT si.* FROM sales_return_items si JOIN sales_returns sr ON sr.id = si.return_id WHERE sr.company_id = {p}",
                'hotel_outlet_order_items': f"SELECT oi.* FROM hotel_outlet_order_items oi JOIN hotel_outlet_orders o ON o.id = oi.order_id WHERE o.company_id = {p}",
                'hotel_company_invoice_lines': f"SELECT il.* FROM hotel_company_invoice_lines il JOIN hotel_company_invoices i ON i.id = il.invoice_id WHERE i.company_id = {p}",
                'hotel_company_invoice_payments': f"SELECT ipy.* FROM hotel_company_invoice_payments ipy JOIN hotel_company_invoices i ON i.id = ipy.invoice_id WHERE i.company_id = {p}",
            }
            if t == 'companies':
                q = f"SELECT * FROM {t} WHERE id = {p}"
            elif t in _scoped_joins:
                q = _scoped_joins[t]
            else:
                q = f"SELECT * FROM {t} WHERE company_id = {p}"
            cursor.execute(q, (current_user['company_id'],))
            rows = dict_fetchall(cursor, db_type)
            if t == 'users':
                rows = [{k: v for k, v in r.items() if k != 'password_hash'} for r in rows]
            backup['tables'][t] = rows
        except Exception as e:
            _emsg = str(e).lower()
            if 'no such table' in _emsg or 'does not exist' in _emsg or 'undefinedtable' in _emsg:
                backup['tables'][t] = []  # lazily-created table not yet used on this DB
            else:
                backup['tables'][t] = {'error': _safe_user_error(e)}
            try:
                conn.rollback()
            except Exception:
                pass
            cursor = conn.cursor()
    _counts = {t: (len(r) if isinstance(r, list) else 0) for t, r in backup['tables'].items()}
    _sha = hashlib.sha256(json.dumps(backup['tables'], ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')).hexdigest()
    backup['manifest'] = {'format': 1, 'company_id': current_user['company_id'], 'version': '3.4.90',
                          'table_counts': _counts, 'sha256': _sha, 'tables': sorted(_counts.keys())}
    try:
        audit_insert(cursor, db_type, current_user, 'backup_export', 'backup', current_user['company_id'], None,
                     {'sha256': _sha, 'total_rows': sum(_counts.values()), 'tables': len(_counts)})
        conn.commit()
    except Exception:
        try: conn.rollback()
        except Exception: pass
    cursor.close()
    buf = io.BytesIO(json.dumps(backup, ensure_ascii=False, default=str).encode('utf-8'))
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='zcustman-backup.json', mimetype='application/json')

@app.route('/api/backup/verify', methods=['POST'])
@require_roles('admin')
def backup_verify(current_user):
    """Restore drill WITHOUT applying anything: validates a downloaded backup
    file (manifest checksum, table counts, journal balance, no password hashes)."""
    data = request.get_json(silent=True) or {}
    backup = data.get('backup') if isinstance(data.get('backup'), dict) else data
    errors, warnings = [], []
    checks = {'checksum_ok': False, 'counts_ok': False, 'journals_balanced': False, 'tables': 0, 'total_rows': 0}
    if not isinstance(backup, dict) or not isinstance(backup.get('tables'), dict):
        return jsonify({'success': False, 'valid': False, 'errors': ['الملف ليس نسخة احتياطية صالحة (لا توجد جداول).'], 'warnings': warnings, 'checks': checks}), 400
    tables = backup['tables']
    checks['tables'] = len(tables)
    checks['total_rows'] = sum(len(r) for r in tables.values() if isinstance(r, list))
    for _req in ('companies', 'items', 'journal_entries', 'journal_lines', 'chart_of_accounts'):
        if _req not in tables:
            errors.append(f'جدول مطلوب مفقود: {_req}')
    for _t, _r in tables.items():
        if isinstance(_r, dict) and 'error' in _r:
            warnings.append(f'جدول {_t} كان بخطأ عند التصدير: {_r.get("error")}')
    manifest = backup.get('manifest') if isinstance(backup.get('manifest'), dict) else None
    if not manifest:
        errors.append('النسخة قديمة بلا بصمة (manifest) — نزّل نسخة جديدة من الإعدادات ثم تحقق منها.')
    else:
        _sha = hashlib.sha256(json.dumps(tables, ensure_ascii=False, sort_keys=True, default=str).encode('utf-8')).hexdigest()
        checks['checksum_ok'] = (_sha == str(manifest.get('sha256') or ''))
        if not checks['checksum_ok']:
            errors.append('البصمة لا تطابق محتوى الجداول — الملف تالف أو معدّل.')
        _counts = manifest.get('table_counts') or {}
        checks['counts_ok'] = all((len(tables.get(t)) if isinstance(tables.get(t), list) else 0) == _counts.get(t) for t in _counts)
        if not checks['counts_ok']:
            errors.append('عدد صفوف جدول لا يطابق البيان المصاحب للنسخة.')
        _companies = tables.get('companies') if isinstance(tables.get('companies'), list) else []
        if _companies and manifest.get('company_id') is not None and str(_companies[0].get('id')) != str(manifest.get('company_id')):
            errors.append('بيانات الشركة في النسخة لا تطابق بصمتها.')
    _users = tables.get('users') if isinstance(tables.get('users'), list) else []
    if any(isinstance(u, dict) and 'password_hash' in u for u in _users):
        errors.append('النسخة تحتوي كلمات مرور مشفرة — لا تشاركها.')
    _lines = tables.get('journal_lines') if isinstance(tables.get('journal_lines'), list) else []
    if _lines:
        _td = sum(float((l or {}).get('debit') or 0) for l in _lines if isinstance(l, dict))
        _tc = sum(float((l or {}).get('credit') or 0) for l in _lines if isinstance(l, dict))
        checks['journals_balanced'] = abs(round(_td, 2) - round(_tc, 2)) <= 0.01
        if not checks['journals_balanced']:
            errors.append(f'قيود اليومية في النسخة غير متوازنة: مدين {_td:.2f} / دائن {_tc:.2f}.')
    valid = not errors
    try:
        conn = get_db(); _cur = conn.cursor()
        audit_insert(_cur, get_db_type(), current_user, 'backup_verify', 'backup', current_user['company_id'], None,
                     {'valid': valid, 'checksum_ok': checks['checksum_ok'], 'total_rows': checks['total_rows']})
        conn.commit(); _cur.close()
    except Exception:
        pass
    return jsonify({'success': True, 'valid': valid, 'errors': errors, 'warnings': warnings, 'checks': checks,
                    'exported_at': backup.get('exported_at'), 'company_id': (manifest or {}).get('company_id')})

@app.route('/api/admin/system-check', methods=['GET'])
@require_roles('admin')
def system_check(current_user):
    """Integrity + market-readiness self-check (admin): every figure is
    derived live from the GL/reports, never hardcoded."""
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cid = current_user['company_id']
    checks = []
    def add(name, status, detail):
        checks.append({'name': name, 'status': status, 'detail': detail})
    try:
        # 1) Trial balance (all periods)
        _rows = _account_balances(cursor, db_type, cid)
        _td = round(sum(float(r.get('total_debit') or 0) for r in (_rows or [])), 2)
        _tc = round(sum(float(r.get('total_credit') or 0) for r in (_rows or [])), 2)
        add('ميزان المراجعة متوازن', 'pass' if abs(_td - _tc) <= 0.01 else 'fail', f'مدين {_td} / دائن {_tc}')
        # 2) Unbalanced journals
        cursor.execute(f"""SELECT je.id FROM journal_entries je JOIN journal_lines jl ON jl.journal_id = je.id
            WHERE je.company_id = {p} GROUP BY je.id HAVING ABS(COALESCE(SUM(jl.debit),0) - COALESCE(SUM(jl.credit),0)) > 0.01""", (cid,))
        _unbal = cursor.fetchall()
        add('لا قيود غير متوازنة', 'pass' if not _unbal else 'fail',
            'لا توجد قيود غير متوازنة' if not _unbal else f'{len(_unbal)} قيد غير متوازن: {[ (r[0] if not isinstance(r, dict) else r.get("id")) for r in _unbal[:5]]}')
        # 3) Orphan journal lines (account missing)
        cursor.execute(f"""SELECT COUNT(*) AS c FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.journal_id
            LEFT JOIN chart_of_accounts a ON a.id = jl.account_id
            WHERE je.company_id = {p} AND a.id IS NULL""", (cid,))
        _orph = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('لا سطور يتيمة بلا حساب', 'pass' if _orph == 0 else 'fail', f'سطور يتيمة: {_orph}')
        # 4) Negative stock
        cursor.execute(f"SELECT sku, current_stock FROM items WHERE company_id = {p} AND is_active AND current_stock < -0.0001 ORDER BY current_stock LIMIT 6", (cid,))
        _neg = dict_fetchall(cursor, db_type)
        add('لا مخزون سالب', 'pass' if not _neg else 'warn',
            'لا أصناف برصيد سالب' if not _neg else 'أصناف سالبة: ' + '، '.join(f"{r.get('sku')}={r.get('current_stock')}" for r in _neg))
        # 5) Payables tie GL2110
        _pay_gl = round(-_cash_account_balance(cursor, db_type, cid, '2110'), 2)
        _pay_data = _call_view_json(payables_report, current_user) or {}
        _pay_rep = round(float(_pay_data.get('total_outstanding') or 0), 2)
        add('موردون: التقرير يطابق دفتر 2110', 'pass' if abs(_pay_gl - _pay_rep) <= 0.01 else 'warn',
            f'الدفتر {_pay_gl} / التقرير {_pay_rep}')
        # 6) Receivables tie GL1210
        _rec_gl = round(_cash_account_balance(cursor, db_type, cid, '1210'), 2)
        _rec_data = _call_view_json(receivables_report, current_user) or {}
        _rec_rep = round(float(_rec_data.get('total_outstanding') or 0), 2)
        add('عملاء آجل: التقرير يطابق دفتر 1210', 'pass' if abs(_rec_gl - _rec_rep) <= 0.01 else 'warn',
            f'الدفتر {_rec_gl} / التقرير {_rec_rep}')
        # 7) Inventory tie GL1310
        _inv_gl = round(_cash_account_balance(cursor, db_type, cid, '1310'), 2)
        _inv_data = _call_view_json(inventory_value_report, current_user) or {}
        _inv_rep = round(float(_inv_data.get('total_value') or 0), 2)
        add('مخزون: الدفتر 1310 يطابق تقرير القيمة', 'pass' if abs(_inv_gl - _inv_rep) <= 1 else 'warn',
            f'الدفتر {_inv_gl} / التقرير {_inv_rep}')
        # 8) Duplicate sale numbers
        cursor.execute(f"SELECT COUNT(*) AS c FROM (SELECT sale_number FROM pos_sales WHERE company_id = {p} AND sale_number IS NOT NULL GROUP BY sale_number HAVING COUNT(*) > 1) x", (cid,))
        _dups = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('لا أرقام فواتير مكررة', 'pass' if _dups == 0 else 'fail', f'أرقام مكررة: {_dups}')
        # 9) Readiness: tax number (ZATCA invoice header)
        _settings = get_company_settings(cursor, db_type, cid) or {}
        add('الرقم الضريبي مضبوط في الإعدادات', 'pass' if str(_settings.get('tax_number') or '').strip() else 'warn',
            'مضبوط' if str(_settings.get('tax_number') or '').strip() else 'غير مضبوط — أكمله من الإعدادات للفاتورة الإلكترونية')
        # 10) Opening balance exists
        cursor.execute(f"SELECT COUNT(*) AS c FROM journal_entries WHERE company_id = {p} AND reference_type = 'opening_balance'", (cid,))
        _ob = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('يوجد رصيد افتتاحي مسجل', 'pass' if _ob > 0 else 'warn', f'قيود افتتاحية: {_ob}')
        # 11) Closed periods exist
        cursor.execute(f"SELECT COUNT(*) AS c FROM accounting_periods WHERE company_id = {p} AND closed", (cid,))
        _cl = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('توجد فترات مغلقة', 'pass' if _cl > 0 else 'warn', f'فترات مغلقة: {_cl}')
        # 12) Archive/backup exists
        cursor.execute("SELECT COUNT(*) AS c FROM test_data_archive")
        _arch = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('يوجد أرشيف احتياطي للبيانات', 'pass' if _arch > 0 else 'warn', f'صفوف مؤرشفة (أرشيف النظام): {_arch}')
        # 13) Audit trail + active users
        cursor.execute(f"SELECT COUNT(*) AS c FROM audit_log WHERE company_id = {p}", (cid,))
        _aud = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('سجل تدقيق نشط', 'pass' if _aud > 0 else 'warn', f'صفوف تدقيق: {_aud}')
        cursor.execute(f"SELECT COUNT(*) AS c FROM users WHERE company_id = {p} AND is_active", (cid,))
        _usr = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('مستخدمون نشطون', 'pass' if _usr >= 1 else 'fail', f'مستخدمون نشطون: {_usr}')
        # 15) Verified backup lifecycle (export/verify are audited)
        cursor.execute(f"SELECT COUNT(*) AS c FROM audit_log WHERE company_id = {p} AND action IN ('backup_export', 'backup_verify')", (cid,))
        _bk = int((dict_fetchone(cursor, db_type) or {}).get('c') or 0)
        add('نسخة احتياطية مصدّرة موثقة', 'pass' if _bk > 0 else 'warn',
            f'عمليات نسخ/تحقق موثقة: {_bk}' if _bk else 'لم تُصدَّر نسخة كاملة بعد — نزّلها من الإعدادات وتحقق من بصمتها')
        # 16) ZATCA onboarding data completeness (generation only; live signing needs the entity certificate)
        _missing = []
        if not str(_settings.get('tax_number') or '').strip(): _missing.append('الرقم الضريبي')
        if not str(_settings.get('commercial_register') or '').strip(): _missing.append('السجل التجاري')
        if not (str(_settings.get('city') or '').strip() or str(_settings.get('address') or '').strip()): _missing.append('المدينة/العنوان')
        _zst = str(_settings.get('zatca_status') or 'not_configured')
        add('بيانات تهيئة زاتكا مكتملة', 'pass' if not _missing else 'warn',
            ('مكتملة (حالة: ' + _zst + ') — التوقيع والإرسال الحي يحتاجان شهادة المنشأة' if not _missing else 'ينقص: ' + '، '.join(_missing) + ' — أكملها من الإعدادات'))
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر تشغيل فحص السلامة.')}), 400
    finally:
        try: conn.rollback()
        except Exception: pass
        cursor.close()
    summary = {'pass': sum(1 for c in checks if c['status'] == 'pass'),
               'warn': sum(1 for c in checks if c['status'] == 'warn'),
               'fail': sum(1 for c in checks if c['status'] == 'fail'), 'total': len(checks)}
    return jsonify({'success': True, 'generated_at': _today_riyadh().isoformat(), 'company_id': cid,
                    'checks': checks, 'summary': summary})

@app.route('/api/admin/readiness-snapshots', methods=['GET'])
@require_roles('admin')
def list_readiness_snapshots(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM readiness_snapshots WHERE company_id = {p} ORDER BY id DESC LIMIT 20", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    for _r in rows:
        for _k in ('summary_json', 'checks_json'):
            try:
                _r[_k.replace('_json', '')] = json.loads(_r.get(_k) or 'null')
            except Exception:
                _r[_k.replace('_json', '')] = None
            _r.pop(_k, None)
    return jsonify({'success': True, 'snapshots': rows})

@app.route('/api/admin/readiness-snapshots', methods=['POST'])
@require_roles('admin')
def save_readiness_snapshot(current_user):
    _data = _call_view_json(system_check, current_user) or {}
    if not _data.get('success'):
        return jsonify({'success': False, 'message': _data.get('message') or 'تعذر تشغيل فحص الجاهزية.'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO readiness_snapshots (company_id,user_id,username,summary_json,checks_json) VALUES ({p},{p},{p},{p},{p}) RETURNING id",
                           (current_user['company_id'], current_user.get('id'), current_user.get('username'),
                            json.dumps(_data.get('summary') or {}), json.dumps(_data.get('checks') or [], default=str)))
            _id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO readiness_snapshots (company_id,user_id,username,summary_json,checks_json) VALUES ({p},{p},{p},{p},{p})",
                           (current_user['company_id'], current_user.get('id'), current_user.get('username'),
                            json.dumps(_data.get('summary') or {}), json.dumps(_data.get('checks') or [], default=str)))
            _id = cursor.lastrowid
        audit_insert(cursor, db_type, current_user, 'readiness_snapshot', 'readiness_snapshot', _id, None, {'summary': _data.get('summary')})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': _id, 'summary': _data.get('summary')})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e, 'تعذر حفظ لقطة الجاهزية.')}), 400

@app.route('/api/import/pos/confirm', methods=['POST'])
@require_roles('admin', 'cost_controller', 'store_keeper', 'executive_chef')
def import_pos_confirm(current_user):
    data = request.json or {}
    rows = data.get('rows', []) or []
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    settings = get_company_settings(cursor, db_type, current_user['company_id'])
    default_vat = float(settings.get('vat_rate') or 0)
    # Lookup maps
    cursor.execute(f"SELECT id, code FROM cost_centers WHERE company_id = {p}", (current_user['company_id'],))
    centers_by_code = {(r.get('code') or ''): r['id'] for r in dict_fetchall(cursor, db_type)}
    cursor.execute(f"SELECT id, sku, current_cost, yield_percent FROM items WHERE company_id = {p}", (current_user['company_id'],))
    items_by_sku = {(r.get('sku') or ''): r for r in dict_fetchall(cursor, db_type)}
    cursor.execute(f"SELECT id, code, selling_price FROM recipes WHERE company_id = {p}", (current_user['company_id'],))
    recipes_by_code = {(r.get('code') or ''): r for r in dict_fetchall(cursor, db_type)}
    cursor.execute(f"SELECT id, code, name_ar FROM customers WHERE company_id = {p}", (current_user['company_id'],))
    _cust_rows = dict_fetchall(cursor, db_type)
    customers_by_code = {(r.get('code') or ''): r['id'] for r in _cust_rows}
    customers_by_id = {r['id']: r['id'] for r in _cust_rows}

    groups = {}
    group_order = []
    for idx, row in enumerate(rows):
        sale_no = str(row.get('sale_number') or row.get('sale_no') or '').strip()
        date_v = str(row.get('sale_date') or row.get('date') or datetime.date.today().isoformat())[:10]
        center_code = str(row.get('center_code') or row.get('cost_center_code') or '').strip()
        stype = str(row.get('sale_type') or row.get('type') or 'bazaar').strip() or 'bazaar'
        key = sale_no or f"{date_v}|{center_code}|{stype}"
        if key not in groups:
            groups[key] = {'sale_number': sale_no, 'date': date_v, 'center_code': center_code, 'sale_type': stype, 'lines': [], 'payment_method': str(row.get('payment_method') or 'cash').strip().lower(), 'vat_treatment': _vat_treatment(row), 'vat_rate': row.get('vat_rate'), 'customer_code': str(row.get('customer_code') or row.get('customer_id') or '').strip()}
            group_order.append(key)
        groups[key]['lines'].append((idx + 2, row))

    created = 0
    errors = []
    for key in group_order:
        g = groups[key]
        sale_number = g['sale_number'] or _unique_number('POS')
        cursor.execute(f"SELECT id FROM pos_sales WHERE sale_number = {p} LIMIT 1", (sale_number,))
        if cursor.fetchone():
            errors.append({'sale_number': sale_number, 'message': 'duplicate sale_number'})
            continue
        if is_period_closed(cursor, db_type, g['date'], current_user['company_id']):
            errors.append({'sale_number': sale_number, 'message': 'Accounting period is closed'})
            continue
        center_id = centers_by_code.get(g['center_code'])
        plans = []
        group_ok = True
        for ridx, row in g['lines']:
            qty = _fval(row, 'quantity', 'qty')
            if qty <= 0:
                errors.append({'row': ridx, 'message': 'invalid quantity'}); group_ok = False; continue
            priced_zero = g['sale_type'] in ('complimentary', 'staff_meal')
            recipe_code = str(row.get('recipe_code') or '').strip()
            item_code = str(row.get('item_code') or row.get('sku') or '').strip()
            price_raw = row.get('unit_price', row.get('price'))
            if recipe_code and recipe_code in recipes_by_code:
                rec = recipes_by_code[recipe_code]
                cost, explosion = compute_recipe_cost(cursor, db_type, rec['id'])
                price = 0 if priced_zero else (float(price_raw) if price_raw not in (None, '') else float(rec.get('selling_price') or 0))
                _lt = 'exempt' if priced_zero else _vat_treatment(row)
                _lr = 0.0 if _lt == 'exempt' else (float(row['vat_rate']) if row.get('vat_rate') not in (None, '') else default_vat)
                _net_u, _vat_u, _gross_u = _split_amount(price, _lr, _lt)
                plans.append({'line_type': 'recipe', 'recipe_id': rec['id'], 'item_id': None, 'qty': qty, 'unit_price': price, 'unit_cost': cost, 'explosion': explosion, 'gross_total': qty * _gross_u, 'net_total': qty * _net_u, 'vat_total': qty * _vat_u})
            elif item_code and item_code in items_by_sku:
                item = items_by_sku[item_code]
                yld = float(item.get('yield_percent') or 100) or 100
                eff = float(item.get('current_cost') or 0) / (yld / 100.0)
                price = 0 if priced_zero else (float(price_raw) if price_raw not in (None, '') else 0)
                _lt = 'exempt' if priced_zero else _vat_treatment(row)
                _lr = 0.0 if _lt == 'exempt' else (float(row['vat_rate']) if row.get('vat_rate') not in (None, '') else default_vat)
                _net_u, _vat_u, _gross_u = _split_amount(price, _lr, _lt)
                plans.append({'line_type': 'item', 'recipe_id': None, 'item_id': item['id'], 'qty': qty, 'unit_price': price, 'unit_cost': eff, 'gross_qty': qty / (yld / 100.0), 'gross_total': qty * _gross_u, 'net_total': qty * _net_u, 'vat_total': qty * _vat_u})
            else:
                errors.append({'row': ridx, 'message': f'unknown item/recipe code: {item_code or recipe_code}'})
                group_ok = False
        if not group_ok or not plans:
            continue
        total_amount = round(sum(pl.get('gross_total', pl['qty'] * pl['unit_price']) for pl in plans), 2)
        net_amount = round(sum(pl.get('net_total', pl['qty'] * pl['unit_price']) for pl in plans), 2)
        _cost_cache = {}
        for pl in plans:
            pl['_cost_money'] = _pos_line_cost_money(cursor, db_type, pl, _cost_cache)
        total_cost = _money2(sum(pl['_cost_money'] for pl in plans))
        grp_treatment = g.get('vat_treatment') or 'inclusive'
        grp_method = g.get('payment_method') or 'cash'
        _cust_raw = str(g.get('customer_code') or '').strip()
        cust_id = customers_by_id.get(int(_cust_raw)) if _cust_raw.isdigit() else customers_by_code.get(_cust_raw)
        if grp_method in ('room_charge', 'credit') and not cust_id:
            errors.append({'sale_number': sale_number, 'message': 'Customer is required for room charge / credit sales'})
            continue
        if grp_method in ('room_charge', 'credit') and cust_id:
            _cl_err = _customer_credit_check(cursor, db_type, current_user['company_id'], cust_id, total_amount)
            if _cl_err:
                errors.append({'sale_number': sale_number, 'message': _cl_err})
                continue
        vat_rate = 0.0 if grp_treatment == 'exempt' else (float(g['vat_rate']) if g.get('vat_rate') not in (None, '') else default_vat)
        vat_amount = round(sum(pl.get('vat_total', 0) for pl in plans), 2)
        try:
            cursor.execute("SAVEPOINT pos_import")
            if db_type == 'postgres':
                cursor.execute(f"INSERT INTO pos_sales (sale_number,cost_center_id,sale_type,sale_date,total_amount,vat_amount,vat_rate,vat_treatment,net_amount,payment_method,payment_reference,customer_id,currency,exchange_rate,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                               (sale_number, center_id, g['sale_type'], g['date'], total_amount, vat_amount, vat_rate, grp_treatment, net_amount, grp_method, '', cust_id, settings.get('base_currency') or 'SAR', 1, 'imported', current_user['company_id']))
                sale_id = cursor.fetchone()['id']
            else:
                cursor.execute(f"INSERT INTO pos_sales (sale_number,cost_center_id,sale_type,sale_date,total_amount,vat_amount,vat_rate,vat_treatment,net_amount,payment_method,payment_reference,customer_id,currency,exchange_rate,notes,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                               (sale_number, center_id, g['sale_type'], g['date'], total_amount, vat_amount, vat_rate, grp_treatment, net_amount, grp_method, '', cust_id, settings.get('base_currency') or 'SAR', 1, 'imported', current_user['company_id']))
                sale_id = cursor.lastrowid
            for pl in plans:
                cursor.execute(f"INSERT INTO pos_sale_items (sale_id,line_type,item_id,recipe_id,quantity,unit_price,unit_cost,total_price,total_cost,net_amount,vat_amount) VALUES ({p},{p},{p},{p},{p},{p},{p},{p},{p},{p},{p})",
                               (sale_id, pl['line_type'], pl['item_id'], pl['recipe_id'], pl['qty'], pl['unit_price'], pl['unit_cost'], pl.get('gross_total', pl['qty'] * pl['unit_price']), pl.get('_cost_money', _money2(pl['qty'] * pl['unit_cost'])), pl.get('net_total', 0), pl.get('vat_total', 0)))
                if pl['line_type'] == 'item':
                    irow = get_item_cost_row(cursor, db_type, pl['item_id'])
                    record_movement(cursor, db_type, current_user['company_id'], pl['item_id'], 'out', pl['gross_qty'], (irow or {}).get('current_cost'),
                                    cost_center_id=center_id, reference_type='pos_sale', reference_id=sale_id, notes=sale_number)
                else:
                    for iid, gq in pl['explosion'].items():
                        irow = get_item_cost_row(cursor, db_type, iid)
                        record_movement(cursor, db_type, current_user['company_id'], iid, 'out', gq * pl['qty'], (irow or {}).get('current_cost'),
                                        cost_center_id=center_id, reference_type='pos_recipe', reference_id=sale_id, notes=sale_number)
            if total_amount > 0:
                _net = round(net_amount, 2)
                _sl = [{'account_code': _pos_debit_account(grp_method), 'debit': round(total_amount, 2), 'credit': 0, 'cost_center_id': center_id}]
                if _net > 0:
                    _sl.append({'account_code': '4110', 'debit': 0, 'credit': _net, 'cost_center_id': center_id})
                if vat_amount > 0.005:
                    _sl.append({'account_code': '2130', 'debit': 0, 'credit': round(vat_amount, 2), 'cost_center_id': center_id})
                safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), g['date'], f"POS import {sale_number}", 'pos_sale', sale_id, _sl)
            if total_cost > 0:
                safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), g['date'], f"COGS import {sale_number}", 'pos_cogs', sale_id,
                                  [{'account_code': ('5130' if g['sale_type'] in ('complimentary', 'staff_meal') else '5110'), 'debit': round(total_cost, 2), 'credit': 0, 'cost_center_id': center_id},
                                   {'account_code': '1310', 'debit': 0, 'credit': round(total_cost, 2), 'cost_center_id': center_id}])
            cursor.execute("RELEASE SAVEPOINT pos_import")
            created += 1
        except Exception as e:
            try:
                cursor.execute("ROLLBACK TO SAVEPOINT pos_import")
                cursor.execute("RELEASE SAVEPOINT pos_import")
            except Exception:
                pass
            errors.append({'sale_number': sale_number, 'message': _safe_user_error(e)})
    try:
        audit_insert(cursor, db_type, current_user, 'import_pos', 'pos_sales', None, None, {'created': created})
    except Exception:
        pass
    conn.commit(); cursor.close()
    return jsonify({'success': True, 'created': created, 'errors': errors})

# ============================================================
# USER MANAGEMENT (link users to the main account/company)
# ============================================================
def _public_user_row(row):
    return {k: v for k, v in dict(row).items() if k != 'password_hash'}

@app.route('/api/users', methods=['GET'])
@require_roles('admin')
def list_users(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM users WHERE company_id = {p} ORDER BY id", (current_user['company_id'],))
        rows = [_public_user_row(r) for r in dict_fetchall(cursor, db_type)]
        cursor.execute(f"SELECT id, name_ar, name_en, code FROM companies WHERE id = {p} LIMIT 1", (current_user['company_id'],))
        company = dict_fetchone(cursor, db_type)
    finally:
        cursor.close()
    return jsonify({'users': rows, 'main_company_id': current_user['company_id'], 'main_company': company})

@app.route('/api/users', methods=['POST'])
@require_roles('admin')
def create_user_by_admin(current_user):
    data = request.json or {}
    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    role = data.get('role') or 'user'
    if role == 'admin' and current_user.get('role') != 'admin':
        return jsonify({'success': False, 'message': 'Only an admin can create admin users'}), 403
    if not username or len(password) < 8:
        return jsonify({'success': False, 'message': 'Username is required and password must be at least 8 characters'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT id FROM users WHERE username = {p} LIMIT 1", (username,))
        if cursor.fetchone():
            cursor.close()
            return jsonify({'success': False, 'message': 'Username already exists'}), 409
        # Always created inside the main (current) account/company
        password_hash = generate_password_hash(password)
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO users (username,password_hash,full_name_ar,email,role,company_id) VALUES ({p},{p},{p},{p},{p},{p}) RETURNING id",
                           (username, password_hash, data.get('full_name_ar',''), data.get('email') or None, role, current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO users (username,password_hash,full_name_ar,email,role,company_id) VALUES ({p},{p},{p},{p},{p},{p})",
                           (username, password_hash, data.get('full_name_ar',''), data.get('email') or None, role, current_user['company_id']))
            new_id = cursor.lastrowid
        audit_insert(cursor, db_type, current_user, 'create_user', 'user', new_id, None, {'username': username, 'role': role})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/users/<int:user_id>', methods=['PUT'])
@require_roles('admin')
def update_user_by_admin(current_user, user_id):
    data = request.json or {}
    if user_id == current_user.get('id') and ('is_active' in data and not data.get('is_active')):
        return jsonify({'success': False, 'message': 'You cannot deactivate your own account'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM users WHERE id = {p} LIMIT 1", (user_id,))
        target = dict_fetchone(cursor, db_type)
        if not target:
            cursor.close()
            return jsonify({'success': False, 'message': 'User not found'}), 404
        if str(target.get('company_id')) != str(current_user['company_id']):
            cursor.close()
            return jsonify({'success': False, 'message': 'User not found'}), 404
        # Platform-owner protection (v3.4.29): the only active platform-owner
        # admin (admin of the main company) can never be deactivated or
        # demoted through this endpoint either — otherwise any main-company
        # admin flow could brick the platform owner account.
        _deactivating = 'is_active' in data and not data.get('is_active')
        _demoting = 'role' in data and data.get('role') != 'admin' and target.get('role') == 'admin'
        if (_deactivating or _demoting) and target.get('role') == 'admin':
            cursor.execute("SELECT MIN(id) AS mid FROM companies")
            _mr = dict_fetchone(cursor, db_type)
            if _mr and str(target.get('company_id')) == str(_mr.get('mid')):
                _active_lit = 'TRUE' if db_type == 'postgres' else '1'
                cursor.execute(f"SELECT COUNT(*) AS c FROM users WHERE company_id = {p} AND role = 'admin' AND is_active = {_active_lit}", (_mr.get('mid'),))
                _crow = dict_fetchone(cursor, db_type) or {}
                if int(_crow.get('c') or 0) <= 1:
                    cursor.close()
                    return jsonify({'success': False, 'message': 'حساب مالك المنصة الوحيد النشط محمي — لا يمكن إيقافه أو تخفيض صلاحيته'}), 400
        sets = []
        params = []
        if 'role' in data:
            if data['role'] == 'admin' and current_user.get('role') != 'admin':
                return jsonify({'success': False, 'message': 'Only an admin can grant admin role'}), 403
            sets.append(f"role = {p}"); params.append(data['role'])
        if 'full_name_ar' in data:
            sets.append(f"full_name_ar = {p}"); params.append(data['full_name_ar'])
        if 'email' in data:
            sets.append(f"email = {p}"); params.append(data['email'] or None)
        if 'is_active' in data:
            sets.append(f"is_active = {p}"); params.append(data['is_active'])
        if not sets:
            cursor.close()
            return jsonify({'success': False, 'message': 'Nothing to update'}), 400
        params.append(user_id)
        cursor.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = {p}", tuple(params))
        audit_insert(cursor, db_type, current_user, 'update_user', 'user', user_id, {'role': target.get('role')}, data)
        conn.commit(); cursor.close()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/users/<int:user_id>/link-main', methods=['POST'])
@require_roles('admin')
def link_user_to_main(current_user, user_id):
    """Attach an existing user account to the main account/company (the admin's company)."""
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute("SELECT MIN(id) AS mid FROM companies")
        _first = dict_fetchone(cursor, db_type)
        if not _first or str(_first.get('mid')) != str(current_user['company_id']):
            cursor.close()
            return jsonify({'success': False, 'message': 'Only the main platform account can link users from other companies'}), 403
        cursor.execute(f"SELECT * FROM users WHERE id = {p} LIMIT 1", (user_id,))
        target = dict_fetchone(cursor, db_type)
        if not target:
            cursor.close()
            return jsonify({'success': False, 'message': 'User not found'}), 404
        cursor.execute(f"UPDATE users SET company_id = {p} WHERE id = {p}", (current_user['company_id'], user_id))
        audit_insert(cursor, db_type, current_user, 'link_user_to_main', 'user', user_id, {'company_id': target.get('company_id')}, {'company_id': current_user['company_id']})
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'user_id': user_id, 'company_id': current_user['company_id']})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/users/<int:user_id>/reset-password', methods=['POST'])
@require_roles('admin')
def admin_reset_user_password(current_user, user_id):
    data = request.json or {}
    new_password = data.get('new_password') or ''
    if len(new_password) < 8:
        return jsonify({'success': False, 'message': 'New password must be at least 8 characters'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM users WHERE id = {p} LIMIT 1", (user_id,))
        _tgt = dict_fetchone(cursor, db_type)
        if not _tgt or str(_tgt.get('company_id')) != str(current_user['company_id']):
            cursor.close()
            return jsonify({'success': False, 'message': 'User not found'}), 404
        new_hash = generate_password_hash(new_password)
        try:
            cursor.execute(f"UPDATE users SET password_hash = {p}, must_change_password = {'TRUE' if db_type=='postgres' else '1'} WHERE id = {p}", (new_hash, user_id))
        except Exception:
            conn.rollback()
            cursor.execute(f"UPDATE users SET password_hash = {p} WHERE id = {p}", (new_hash, user_id))
        audit_insert(cursor, db_type, current_user, 'reset_password', 'user', user_id, None, None)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'must_change_password': True})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400


# ============================================================
# FORGOT PASSWORD (reset code flow)
# ============================================================
def _create_reset_code(cursor, db_type, user_row):
    import secrets as _secrets
    p = _ph(db_type)
    # Keep earlier unused codes valid until their own 30-minute expiry. A
    # resend must not kill an older email that arrives first; each code remains
    # single-use. Successful reset marks the code used.
    code = f"{_secrets.randbelow(1000000):06d}"
    expires = datetime.datetime.now() + datetime.timedelta(minutes=30)
    cursor.execute(f"INSERT INTO password_resets (user_id,code_hash,expires_at,used,company_id) VALUES ({p},{p},{p},{p},{p})",
                   (user_row['id'], generate_password_hash(code), expires.isoformat(), False if db_type=='postgres' else 0, user_row.get('company_id')))
    return code


def _reset_code_expired(expires_at):
    if expires_at in (None, ''):
        return True
    try:
        exp_dt = datetime.datetime.fromisoformat(str(expires_at).replace(' ', 'T'))
        if exp_dt.tzinfo is not None:
            exp_dt = exp_dt.replace(tzinfo=None)
    except Exception:
        return True
    return datetime.datetime.now() > exp_dt

# ============================================================
# v3.4.8: PLATFORM OWNER — trial (45 days) / paid subscriptions / notifications
# ============================================================
TRIAL_DAYS = 45

def _riyadh_now():
    """Current time in Asia/Riyadh (fixed UTC+3, no DST)."""
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=3)

def _today_riyadh():
    """Today's business date in Asia/Riyadh (fixed UTC+3, no DST) — used for
    spoilage/flash so late-night local entries land on the correct day."""
    return _riyadh_now().date()

def _parse_iso_date(s):
    if not s:
        return None
    try:
        return datetime.date.fromisoformat(str(s)[:10])
    except Exception:
        return None

PLAN_CATALOG = {
    'trial': {'name_ar': 'تجريبية', 'monthly_price': 0, 'yearly_price': 0, 'max_users': 2, 'max_items': 100,
              'max_stores': 1, 'features': ['تجربة كاملة 45 يومًا', 'حتى مستخدمين', 'حتى 100 صنف']},
    'basic': {'name_ar': 'الأساسية', 'monthly_price': 99, 'yearly_price': 990, 'max_users': 3, 'max_items': 500,
              'max_stores': 2, 'features': ['حتى 3 مستخدمين', 'حتى 500 صنف', 'مخزون ومحاسبة وتقارير']},
    'pro': {'name_ar': 'الاحترافية', 'monthly_price': 199, 'yearly_price': 1990, 'max_users': 10, 'max_items': 0,
            'max_stores': 5, 'features': ['حتى 10 مستخدمين', 'أصناف غير محدودة', 'فنادق وتصنيع وZATCA']},
    'business': {'name_ar': 'الأعمال', 'monthly_price': 399, 'yearly_price': 3990, 'max_users': 0, 'max_items': 0,
                 'max_stores': 0, 'features': ['مستخدمون وأصناف ومخازن بلا حدود', 'كل المزايا والمرايا', 'أولوية دعم']},
}
PLAN_TIERS = tuple(PLAN_CATALOG.keys())

def _plan_info(comp):
    """Effective commercial tier for a company row (owner main company = unlimited)."""
    tier = str((comp or {}).get('plan_tier') or 'trial').strip().lower()
    if tier not in PLAN_CATALOG:
        tier = 'trial'
    try:
        custom_limit = int((comp or {}).get('custom_user_limit') or 0)
    except Exception:
        custom_limit = 0
    base = dict(PLAN_CATALOG.get(tier) or PLAN_CATALOG['trial'])
    if custom_limit > 0:
        base['max_users'] = custom_limit
    return {'tier': tier, 'name_ar': base.get('name_ar') or tier,
            'monthly_price': base.get('monthly_price', 0), 'yearly_price': base.get('yearly_price', 0),
            'max_users': base.get('max_users', 0), 'max_items': base.get('max_items', 0),
            'max_stores': base.get('max_stores', 0), 'features': list(base.get('features') or []),
            'custom_user_limit': custom_limit}

def _plan_limit_error(cursor, db_type, company_id, comp, kind):
    """Return an Arabic error message when a plan limit is reached, else None.
    kind: 'users' | 'items' | 'stores'. Limit 0 = unlimited. Owner/main company exempt handled by caller via tier check in _subscription_info('owner')."""
    p = _ph(db_type)
    info = _plan_info(comp)
    if (comp or {}).get('plan') == 'owner':
        return None
    limit = {'users': info['max_users'], 'items': info['max_items'], 'stores': info['max_stores']}.get(kind, 0)
    if not limit or limit <= 0:
        return None
    table = {'users': 'users', 'items': 'items', 'stores': 'stores'}[kind]
    if kind == 'items':
        cursor.execute(f"SELECT COUNT(*) AS c FROM items WHERE company_id = {p} AND is_active", (company_id,))
    elif kind == 'users':
        cursor.execute(f"SELECT COUNT(*) AS c FROM users WHERE company_id = {p} AND is_active", (company_id,))
    else:
        cursor.execute(f"SELECT COUNT(*) AS c FROM stores WHERE company_id = {p} AND is_active", (company_id,))
    try:
        row = dict_fetchone(cursor, db_type) or {}
        count = int(row.get('c') or 0)
    except Exception:
        try: conn.rollback()
        except Exception: pass
        return None
    if count >= limit:
        labels = {'users': 'المستخدمين', 'items': 'الأصناف', 'stores': 'المخازن'}
        return (f'بلغت حد خطة {info["name_ar"]} ({limit} {labels[kind]}). '
                f'رقِّ الخطة من إدارة المنصة لمتابعة الإضافة.')
    return None

def _subscription_info(comp):
    """Effective subscription state for a company row."""
    comp = comp or {}
    plan = (comp.get('plan') or 'paid')
    suspended_raw = comp.get('suspended')
    suspended = suspended_raw is True or suspended_raw == 1 or str(suspended_raw).lower() in ('1', 'true', 't')
    trial_ends = _parse_iso_date(comp.get('trial_ends_at'))
    paid_until = _parse_iso_date(comp.get('paid_until'))
    today = datetime.date.today()
    info = {'plan': plan, 'suspended': bool(suspended),
            'trial_ends_at': trial_ends.isoformat() if trial_ends else None,
            'paid_until': paid_until.isoformat() if paid_until else None,
            'effective': plan, 'days_left': None, 'blocked': False, 'plan_tier_info': _plan_info(comp)}
    if plan == 'owner':
        info['effective'] = 'owner'
        return info
    if suspended:
        info['effective'] = 'suspended'
        info['blocked'] = True
        return info
    if plan == 'trial':
        if trial_ends:
            left = (trial_ends - today).days
            info['days_left'] = left
            if left < 0:
                info['effective'] = 'trial_expired'
                info['blocked'] = True
                return info
        info['effective'] = 'trial'
        return info
    if plan == 'paid':
        if paid_until:
            left = (paid_until - today).days
            info['days_left'] = left
            if left < 0:
                info['effective'] = 'paid_expired'
                info['blocked'] = True
                return info
        info['effective'] = 'paid'
        return info
    return info

def _is_platform_owner(cursor, db_type, current_user):
    try:
        if not current_user or current_user.get('role') != 'admin':
            return False
        cursor.execute("SELECT MIN(id) AS mid FROM companies")
        row = dict_fetchone(cursor, db_type)
        return bool(row and row.get('mid') is not None and str(row.get('mid')) == str(current_user.get('company_id')))
    except Exception:
        return False

def _mail_configured():
    return bool(os.environ.get('BREVO_API_KEY', '').strip() or os.environ.get('SMTP_HOST', '').strip())

def _scrub_mail_err(err, *secrets):
    for secret in secrets:
        if secret:
            err = err.replace(str(secret), '***')
    return err[:300]

def _send_via_brevo_api(to_email, subject, body, api_key):
    """Brevo transactional API over HTTPS (port 443) — works where SMTP ports are blocked."""
    import urllib.request
    import urllib.error
    sender = os.environ.get('BREVO_FROM', '').strip() or os.environ.get('SMTP_FROM', '').strip() or os.environ.get('SMTP_USER', '').strip()
    if not sender:
        return False, 'BREVO_FROM/SMTP_FROM not configured'
    payload = {
        'sender': {'email': sender},
        'to': [{'email': to_email}],
        'subject': subject,
        'textContent': body,
    }
    req = urllib.request.Request('https://api.brevo.com/v3/smtp/email',
                                 data=json.dumps(payload).encode('utf-8'), method='POST')
    req.add_header('api-key', api_key)
    req.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return (200 <= resp.status < 300), '' if 200 <= resp.status < 300 else f'Brevo HTTP {resp.status}'
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode('utf-8', 'replace')[:200]
        except Exception:
            detail = ''
        return False, _scrub_mail_err(f'Brevo HTTP {e.code}: {detail}', api_key, sender, to_email)
    except Exception as e:
        return False, _scrub_mail_err(f'{type(e).__name__}: {e}', api_key, sender, to_email)

def _send_email_diag(to_email, subject, body):
    """Send email. Prefers Brevo HTTPS API (BREVO_API_KEY) since Render blocks
    outbound SMTP ports (Errno 101 proven live); falls back to SMTP_* env.
    Returns (sent: bool, scrubbed_error: str)."""
    if not to_email:
        return False, 'recipient missing'
    brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
    if brevo_key:
        return _send_via_brevo_api(to_email, subject, body, brevo_key)
    host = os.environ.get('SMTP_HOST', '').strip()
    if not host:
        return False, 'No mail transport configured (set BREVO_API_KEY or SMTP_HOST)'
    user = os.environ.get('SMTP_USER', '')
    pw = os.environ.get('SMTP_PASS', '')
    sender = os.environ.get('SMTP_FROM', '') or user or 'no-reply@zcustman.local'
    try:
        import smtplib
        from email.message import EmailMessage
        port = int(os.environ.get('SMTP_PORT', '587') or 587)
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = sender
        msg['To'] = to_email
        msg.set_content(body)
        with smtplib.SMTP(host, port, timeout=25) as smtp:
            if os.environ.get('SMTP_TLS', 'true').lower() != 'false':
                smtp.starttls()
            if user:
                smtp.login(user, pw)
            smtp.send_message(msg)
        return True, ''
    except Exception as e:
        return False, _scrub_mail_err(f'{type(e).__name__}: {e}', pw, user, sender)

def _send_simple_email(to_email, subject, body):
    """Best-effort plain email via the same SMTP_* env used for password resets."""
    sent, _err = _send_email_diag(to_email, subject, body)
    return sent

def _send_reset_email(email, code, username):
    """Best-effort delivery via the configured mail transport (Brevo API preferred, else SMTP)."""
    if not email:
        return False
    try:
        return _send_simple_email(email, 'رمز استعادة كلمة المرور - Z Cust Man ERP',
            f"مرحباً {username},\n\n"
            f"رمز استعادة كلمة مرور حسابك هو: {code}\n"
            f"الرمز صالح لمدة 30 دقيقة فقط. إذا لم تطلب هذا، تجاهل الرسالة.\n\n"
            f"Your password reset code is: {code} (valid for 30 minutes).\n")
    except Exception:
        import traceback
        traceback.print_exc()
        return False

@app.route('/api/auth/forgot-password', methods=['POST'])
def forgot_password():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    identifier = str(data.get('username') or data.get('email') or '').strip().lower()
    # Generic response either way (no account enumeration)
    generic = {'success': True, 'message': 'If this account exists, a reset code has been prepared. If no email arrives, ask the system admin for a reset code from the Users screen.'}
    if not identifier:
        return jsonify(generic)
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM users WHERE (LOWER(TRIM(username)) = {p} OR LOWER(TRIM(email)) = {p}) AND is_active = {'TRUE' if db_type=='postgres' else '1'} ORDER BY id LIMIT 1", (identifier, identifier))
        user = dict_fetchone(cursor, db_type)
        if not user:
            cursor.close()
            return jsonify(generic)
        code = _create_reset_code(cursor, db_type, user)
        conn.commit()
        sent = _send_reset_email(user.get('email'), code, user.get('username'))
        cursor.close()
        if sent:
            return jsonify({'success': True, 'message': 'تم إرسال كود الاستعادة إلى بريدك الإلكتروني - صالح لمدة 30 دقيقة'})
        return jsonify({'success': True, 'message': 'تم تجهيز كود الاستعادة - تواصل مع مدير النظام للحصول عليه من شاشة المستخدمين'})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': True, 'message': 'If this account exists, a reset code has been prepared. If no email arrives, ask the system admin for a reset code from the Users screen.'})

@app.route('/api/auth/reset-password', methods=['POST'])
def reset_password_with_code():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب غير صالح.'}), 400
    identifier = str(data.get('username') or data.get('email') or '').strip().lower()
    code = str(data.get('code') or '').strip()
    new_password = data.get('new_password') or ''
    if not identifier or not code or not isinstance(new_password, str) or len(new_password) < 8:
        return jsonify({'success': False, 'message': 'Username, code and a new password (8+ characters) are required'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM users WHERE (LOWER(TRIM(username)) = {p} OR LOWER(TRIM(email)) = {p}) ORDER BY id LIMIT 1", (identifier, identifier))
        user = dict_fetchone(cursor, db_type)
        if not user:
            cursor.close()
            return jsonify({'success': False, 'message': 'Invalid code'}), 400
        cursor.execute(f"SELECT * FROM password_resets WHERE user_id = {p} AND used = {'FALSE' if db_type=='postgres' else '0'} ORDER BY id DESC", (user['id'],))
        reset_rows = dict_fetchall(cursor, db_type)
        reset_row = None
        matching_expired = None
        for candidate in reset_rows:
            try:
                if not check_password_hash(candidate['code_hash'], code):
                    continue
            except Exception:
                continue
            if _reset_code_expired(candidate.get('expires_at')):
                matching_expired = matching_expired or candidate
            else:
                reset_row = candidate
                break
        if not reset_row:
            cursor.close()
            if matching_expired:
                return jsonify({'success': False, 'message': 'Code has expired - request a new one'}), 400
            return jsonify({'success': False, 'message': 'Invalid code'}), 400
        new_hash = generate_password_hash(new_password)
        cursor.execute(f"UPDATE users SET password_hash = {p}, must_change_password = {'FALSE' if db_type=='postgres' else '0'} WHERE id = {p}" if db_type=='postgres' else f"UPDATE users SET password_hash = {p}, must_change_password = 0 WHERE id = {p}", (new_hash, user['id']))
        if db_type == 'postgres':
            cursor.execute(f"UPDATE password_resets SET used = TRUE WHERE id = {p}", (reset_row['id'],))
        else:
            cursor.execute(f"UPDATE password_resets SET used = 1 WHERE id = {p}", (reset_row['id'],))
        audit_insert(cursor, db_type, {'id': user['id'], 'username': user['username'], 'company_id': user.get('company_id')}, 'reset_password_with_code', 'user', user['id'], None, None)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'message': 'Password has been reset - you can now log in'})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/users/<int:user_id>/reset-code', methods=['POST'])
@require_roles('admin')
def admin_generate_reset_code(current_user, user_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        cursor.execute(f"SELECT * FROM users WHERE id = {p} LIMIT 1", (user_id,))
        target = dict_fetchone(cursor, db_type)
        if not target or str(target.get('company_id')) != str(current_user['company_id']):
            cursor.close()
            return jsonify({'success': False, 'message': 'User not found'}), 404
        code = _create_reset_code(cursor, db_type, target)
        audit_insert(cursor, db_type, current_user, 'generate_reset_code', 'user', user_id, None, None)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'code': code, 'username': target.get('username'), 'expires_minutes': 30})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400


@app.route('/api/accounting/backfill', methods=['POST'])
@require_roles('admin')
def accounting_backfill(current_user):
    """Create missing journals for legacy rows: opening inventory, POS sales/COGS, spoilage. Idempotent per reference."""
    data = request.json or {}
    do_opening = data.get('opening_inventory', True)
    do_pos = data.get('pos_sales', True)
    do_spoilage = data.get('spoilage', True)
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    counts = {'opening_inventory': 0, 'pos_sales': 0, 'pos_cogs': 0, 'spoilage': 0}
    def journal_exists(ref_type, ref_id):
        cursor.execute(f"SELECT id FROM journal_entries WHERE reference_type = {p} AND reference_id = {p} AND company_id = {p} LIMIT 1", (ref_type, ref_id, current_user['company_id']))
        return cursor.fetchone() is not None
    try:
        if do_opening:
            cursor.execute(f"""SELECT im.* FROM inventory_movements im JOIN items i ON i.id = im.item_id
                WHERE im.company_id = {p} AND im.movement_type = 'in' AND i.is_active = {'TRUE' if db_type=='postgres' else '1'}
                AND (im.reference_type IN ('import_opening', 'opening', 'initial') OR im.notes = 'Initial stock') ORDER BY im.id""", (current_user['company_id'],))
            for m in dict_fetchall(cursor, db_type):
                if journal_exists('opening_inventory', m['id']):
                    continue
                amt = round(float(m.get('total_cost') or 0) or float(m.get('quantity') or 0) * float(m.get('unit_cost') or 0), 2)
                if amt <= 0:
                    continue
                jid = safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'),
                                        str(m.get('movement_date') or datetime.date.today())[:10], f"Opening inventory backfill (movement {m['id']})", 'opening_inventory', m['id'],
                                        [{'account_code': '1310', 'debit': amt, 'credit': 0}, {'account_code': '3120', 'debit': 0, 'credit': amt}])
                if jid:
                    counts['opening_inventory'] += 1
        # Legacy seeded items: stock exists but zero movements -> post opening journal once
        cursor.execute(f"SELECT * FROM items WHERE company_id = {p} AND current_stock > 0 AND is_active = {'TRUE' if db_type=='postgres' else '1'}", (current_user['company_id'],))
        for _it in dict_fetchall(cursor, db_type):
            cursor.execute(f"SELECT COUNT(*) AS c FROM inventory_movements WHERE item_id = {p} AND company_id = {p}", (_it['id'], current_user['company_id']))
            _mc = dict_fetchone(cursor, db_type)
            if _mc and int(_mc.get('c') or 0) > 0:
                continue
            if journal_exists('opening_inventory_seed', _it['id']):
                continue
            _amt = round(float(_it.get('current_stock') or 0) * float(_it.get('current_cost') or 0), 2)
            if _amt <= 0:
                continue
            _idate = str(_it.get('created_at') or datetime.date.today())[:10]
            if safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), _idate,
                                 f"Opening seed stock {_it.get('sku','')}", 'opening_inventory_seed', _it['id'],
                                 [{'account_code': '1310', 'debit': _amt, 'credit': 0}, {'account_code': '3120', 'debit': 0, 'credit': _amt}]):
                counts['opening_inventory'] += 1
        if do_pos:
            cursor.execute(f"SELECT * FROM pos_sales WHERE company_id = {p} ORDER BY id", (current_user['company_id'],))
            all_sales = dict_fetchall(cursor, db_type)
            for srow in all_sales:
                sid = srow['id']
                sdate = str(srow.get('sale_date') or datetime.date.today())[:10]
                if is_period_closed(cursor, db_type, sdate, current_user['company_id']):
                    continue
                total = float(srow.get('total_amount') or 0)
                vat = float(srow.get('vat_amount') or 0)
                if total > 0 and not journal_exists('pos_sale', sid):
                    net = _sale_net_amount(srow)
                    lines = [{'account_code': _pos_debit_account(srow.get('payment_method') or 'cash'), 'debit': round(total, 2), 'credit': 0, 'cost_center_id': srow.get('cost_center_id')}]
                    if net > 0:
                        lines.append({'account_code': '4110', 'debit': 0, 'credit': round(net, 2), 'cost_center_id': srow.get('cost_center_id')})
                    if vat > 0.005:
                        lines.append({'account_code': '2130', 'debit': 0, 'credit': round(vat, 2), 'cost_center_id': srow.get('cost_center_id')})
                    if safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), sdate, f"POS backfill {srow.get('sale_number','')}", 'pos_sale', sid, lines):
                        counts['pos_sales'] += 1
                cursor.execute(f"SELECT COALESCE(SUM(total_cost),0) AS tc FROM pos_sale_items WHERE sale_id = {p}", (sid,))
                crow = dict_fetchone(cursor, db_type)
                cogs_amt = round(float((crow or {}).get('tc') or 0), 2)
                if cogs_amt > 0 and not journal_exists('pos_cogs', sid):
                    exp_code = '5130' if srow.get('sale_type') in ('complimentary', 'staff_meal') else '5110'
                    if safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), sdate, f"COGS backfill {srow.get('sale_number','')}", 'pos_cogs', sid,
                                         [{'account_code': exp_code, 'debit': cogs_amt, 'credit': 0, 'cost_center_id': srow.get('cost_center_id')},
                                          {'account_code': '1310', 'debit': 0, 'credit': cogs_amt, 'cost_center_id': srow.get('cost_center_id')}]):
                        counts['pos_cogs'] += 1
        if do_spoilage:
            cursor.execute(f"SELECT * FROM spoilage_log WHERE company_id = {p} ORDER BY id", (current_user['company_id'],))
            for sp in dict_fetchall(cursor, db_type):
                if journal_exists('spoilage', sp['id']):
                    continue
                amt = round(float(sp.get('quantity') or 0) * float(sp.get('unit_cost') or 0), 2)
                if amt <= 0:
                    continue
                sdate = str(sp.get('entry_date') or datetime.date.today())[:10]
                if safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), sdate, f"Spoilage backfill {sp.get('reason','')}", 'spoilage', sp['id'],
                                     [{'account_code': '5130', 'debit': amt, 'credit': 0, 'cost_center_id': sp.get('cost_center_id')},
                                      {'account_code': '1310', 'debit': 0, 'credit': amt}]):
                    counts['spoilage'] += 1
        audit_insert(cursor, db_type, current_user, 'accounting_backfill', 'journal_entries', None, None, counts)
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'created': counts})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400


# ============================================================
# CUSTOMERS / RECEIVABLES / SOFT DELETES (v3.4.5)
# ============================================================
@app.route('/api/customers', methods=['GET'])
@token_required
def get_customers(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM customers WHERE company_id = {p} AND is_active = {'TRUE' if db_type=='postgres' else '1'} ORDER BY name_ar", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'customers': rows})

@app.route('/api/customers', methods=['POST'])
@token_required
def add_customer(current_user):
    data = request.json or {}
    if not (data.get('name_ar') or '').strip():
        return jsonify({'success': False, 'message': 'Customer name is required'}), 400
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    try:
        code = data.get('code') or _unique_number('CUST')
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO customers (code,name_ar,name_en,email,phone,credit_limit,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (code, data.get('name_ar'), data.get('name_en',''), data.get('email') or None, data.get('phone',''), float(data.get('credit_limit',0) or 0), current_user['company_id']))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO customers (code,name_ar,name_en,email,phone,credit_limit,company_id) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                           (code, data.get('name_ar'), data.get('name_en',''), data.get('email') or None, data.get('phone',''), float(data.get('credit_limit',0) or 0), current_user['company_id']))
            new_id = cursor.lastrowid
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/customers/<int:customer_id>', methods=['DELETE'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def delete_customer(current_user, customer_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"UPDATE customers SET is_active = {'FALSE' if db_type=='postgres' else '0'} WHERE id = {p} AND company_id = {p}", (customer_id, current_user['company_id']))
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/customer-settlements', methods=['GET'])
@token_required
def get_customer_settlements(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT * FROM customer_settlements WHERE company_id = {p} ORDER BY id DESC LIMIT 200", (current_user['company_id'],))
    rows = dict_fetchall(cursor, db_type); cursor.close()
    return jsonify({'settlements': rows})

@app.route('/api/customer-settlements', methods=['POST'])
@require_roles('admin', 'cost_controller', 'store_keeper')
def add_customer_settlement(current_user):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': 'الطلب غير صالح.'}), 400
    customer_id = data.get('customer_id')
    if not customer_id:
        return jsonify({'success': False, 'message': 'Customer and a positive amount are required'}), 400
    try:
        customer_id = int(customer_id)
        amount = _positive_float(data.get('amount', 0), 'المبلغ')
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'message': _safe_user_error(e, 'العميل والمبلغ الموجب مطلوبان.')}), 400
    pay_date = data.get('payment_date') or datetime.date.today().isoformat()
    method = data.get('payment_method', 'cash')
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    if is_period_closed(cursor, db_type, pay_date, current_user['company_id']):
        cursor.close()
        return jsonify({'success': False, 'message': 'Accounting period is closed'}), 400
    try:
        cursor.execute(f"SELECT id FROM customers WHERE id = {p} AND company_id = {p} LIMIT 1", (customer_id, current_user['company_id']))
        if not cursor.fetchone():
            conn.rollback(); cursor.close()
            return jsonify({'success': False, 'message': 'Customer not found'}), 404
        # A settlement can collect what is due, but cannot create a customer
        # credit balance or drive receivables negative.
        cursor.execute(f"""SELECT COALESCE(SUM(total_amount),0) AS charged FROM pos_sales
            WHERE company_id = {p} AND customer_id = {p} AND payment_method IN ('room_charge','credit')""",
            (current_user['company_id'], customer_id))
        charged_row = dict_fetchone(cursor, db_type) or {}
        charged = float(charged_row.get('charged') or 0)
        cursor.execute(f"SELECT COALESCE(SUM(amount),0) AS paid FROM customer_settlements WHERE company_id = {p} AND customer_id = {p}",
                       (current_user['company_id'], customer_id))
        paid_row = dict_fetchone(cursor, db_type) or {}
        paid = float(paid_row.get('paid') or 0)
        cursor.execute(f"SELECT COALESCE(SUM(total_amount),0) AS returned FROM sales_returns WHERE company_id = {p} AND customer_id = {p}",
                       (current_user['company_id'], customer_id))
        returned_row = dict_fetchone(cursor, db_type) or {}
        returned = float(returned_row.get('returned') or 0)
        outstanding = max(0.0, round(charged - paid - returned, 2))
        if amount > outstanding + 0.005:
            conn.rollback(); cursor.close()
            return jsonify({'success': False,
                            'message': f'المبلغ يتجاوز الرصيد المستحق. المستحق {outstanding:.2f}، والمبلغ {amount:.2f}.',
                            'outstanding': outstanding}), 400
        if db_type == 'postgres':
            cursor.execute(f"INSERT INTO customer_settlements (customer_id,amount,payment_date,payment_method,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p}) RETURNING id",
                           (customer_id, amount, pay_date, method, data.get('notes',''), current_user['company_id'], current_user.get('username')))
            new_id = cursor.fetchone()['id']
        else:
            cursor.execute(f"INSERT INTO customer_settlements (customer_id,amount,payment_date,payment_method,notes,company_id,created_by) VALUES ({p},{p},{p},{p},{p},{p},{p})",
                           (customer_id, amount, pay_date, method, data.get('notes',''), current_user['company_id'], current_user.get('username')))
            new_id = cursor.lastrowid
        safe_post_journal(cursor, db_type, current_user['company_id'], current_user.get('username'), pay_date,
                          f"Customer settlement {customer_id}", 'customer_settlement', new_id,
                          [{'account_code': '1120' if method == 'bank' else '1110', 'debit': amount, 'credit': 0},
                           {'account_code': '1210', 'debit': 0, 'credit': amount}])
        conn.commit(); cursor.close()
        return jsonify({'success': True, 'id': new_id})
    except Exception as e:
        conn.rollback(); cursor.close()
        return jsonify({'success': False, 'message': _safe_user_error(e)}), 400

@app.route('/api/reports/receivables', methods=['GET'])
@token_required
def receivables_report(current_user):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"""SELECT ps.customer_id, c.name_ar AS customer_name, COALESCE(SUM(ps.total_amount),0) AS charged
        FROM pos_sales ps LEFT JOIN customers c ON c.id = ps.customer_id
        WHERE ps.company_id = {p} AND ps.payment_method IN ('room_charge', 'credit')
        GROUP BY ps.customer_id, c.name_ar""", (current_user['company_id'],))
    sales = dict_fetchall(cursor, db_type)
    cursor.execute(f"SELECT customer_id, COALESCE(SUM(amount),0) AS paid FROM customer_settlements WHERE company_id = {p} GROUP BY customer_id", (current_user['company_id'],))
    paid = {(r.get('customer_id')): float(r['paid'] or 0) for r in dict_fetchall(cursor, db_type)}
    cursor.execute(f"SELECT customer_id, COALESCE(SUM(total_amount),0) AS returned FROM sales_returns WHERE company_id = {p} AND customer_id IS NOT NULL GROUP BY customer_id", (current_user['company_id'],))
    returned = {(r.get('customer_id')): float(r['returned'] or 0) for r in dict_fetchall(cursor, db_type)}
    cursor.close()
    rows = []
    for srow in sales:
        cid = srow.get('customer_id')
        paid_amt = paid.get(cid, 0); returned_amt = returned.get(cid, 0)
        rows.append({'customer_id': cid, 'customer_name': srow.get('customer_name') or 'بدون عميل محدد',
                     'charged': round(float(srow['charged'] or 0), 2), 'paid': round(paid_amt, 2), 'returns': round(returned_amt, 2),
                     'outstanding': round(float(srow['charged'] or 0) - paid_amt - returned_amt, 2)})
    return jsonify({'receivables': rows, 'total_outstanding': round(sum(r['outstanding'] for r in rows), 2)})

@app.route('/api/recipes/<int:recipe_id>', methods=['DELETE'])
@require_roles('admin', 'executive_chef', 'cost_controller')
def delete_recipe(current_user, recipe_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"UPDATE recipes SET is_active = {'FALSE' if db_type=='postgres' else '0'} WHERE id = {p} AND company_id = {p}", (recipe_id, current_user['company_id']))
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/assets/<int:asset_id>', methods=['DELETE'])
@require_roles('admin', 'dive_manager', 'store_keeper')
def delete_asset(current_user, asset_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"UPDATE assets SET status = 'scrapped' WHERE id = {p} AND company_id = {p}", (asset_id, current_user['company_id']))
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/accounts/<int:account_id>', methods=['DELETE'])
@require_roles('admin', 'cost_controller', 'general_manager')
def delete_account(current_user, account_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"SELECT id,code,is_active FROM chart_of_accounts WHERE id = {p} AND company_id = {p} LIMIT 1", (account_id, current_user['company_id']))
    acc = dict_fetchone(cursor, db_type)
    if not acc:
        cursor.close()
        return jsonify({'success': False, 'message': 'الحساب غير موجود.'}), 404
    active_val = acc.get('is_active')
    if active_val in (0, False, '0', 'false', 'FALSE'):
        cursor.close()
        return jsonify({'success': True})  # already inactive: idempotent
    # Standards guard: an account with posted journal lines (hence a balance
    # history) can never be deactivated/deleted — history must stay intact.
    cursor.execute(f"SELECT COUNT(*) AS c FROM journal_lines WHERE account_id = {p}", (account_id,))
    _cnt = dict_fetchone(cursor, db_type) or {}
    if int(_cnt.get('c') or 0) > 0:
        conn.rollback(); cursor.close()
        return jsonify({'success': False,
                        'message': f'لا يمكن تعطيل الحساب {acc.get("code")} لأنه يحتوي على قيود مرحلة. التعطيل مسموح فقط للحسابات غير المستخدمة.'}), 400
    cursor.execute(f"UPDATE chart_of_accounts SET is_active = {'FALSE' if db_type=='postgres' else '0'} WHERE id = {p} AND company_id = {p}", (account_id, current_user['company_id']))
    audit_insert(cursor, db_type, current_user, 'deactivate', 'account', account_id, {'code': acc.get('code')}, {'is_active': False})
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/cost-centers/<int:center_id>', methods=['DELETE'])
@require_roles('admin', 'cost_controller', 'general_manager')
def delete_cost_center(current_user, center_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"UPDATE cost_centers SET is_active = {'FALSE' if db_type=='postgres' else '0'} WHERE id = {p} AND company_id = {p}", (center_id, current_user['company_id']))
    conn.commit(); cursor.close()
    return jsonify({'success': True})

@app.route('/api/stores/<int:store_id>', methods=['DELETE'])
@require_roles('admin', 'store_keeper', 'cost_controller')
def delete_store(current_user, store_id):
    conn = get_db(); db_type = get_db_type(); cursor = conn.cursor(); p = _ph(db_type)
    cursor.execute(f"UPDATE stores SET is_active = {'FALSE' if db_type=='postgres' else '0'} WHERE id = {p} AND company_id = {p}", (store_id, current_user['company_id']))
    conn.commit(); cursor.close()
    return jsonify({'success': True})

# ============================================================
# FRONTEND (served at / and /frontend/...)
# ============================================================
def _frontend_dir():
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'frontend'),
        os.path.join(os.getcwd(), 'frontend'),
        '/opt/render/project/src/frontend',
    ]
    for candidate in candidates:
        if os.path.isfile(os.path.join(candidate, 'index.html')):
            return candidate
    return candidates[0]

@app.route('/')
def serve_index():
    try:
        response = send_from_directory(_frontend_dir(), 'index.html')
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        return response
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Frontend file not found on server',
            'error': _safe_user_error(e),
            'frontend_dir': _frontend_dir(),
            'cwd': os.getcwd(),
        }), 500

@app.route('/frontend/<path:filename>')
def serve_frontend(filename):
    return send_from_directory(_frontend_dir(), filename)

@app.route('/sw.js')
def serve_sw():
    response = send_from_directory(_frontend_dir(), 'sw.js')
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Cache-Control'] = 'no-cache'
    return response

# ============================================================
# RUN APP
# ============================================================
# Platform-wide defense in depth. Individual routes also call _platform_guard;
# this outer boundary makes a forgotten per-route check safe. The only
# exception is the scheduled trial-reminder cron secret for that one operation.
@app.before_request
def _platform_api_request_guard():
    path = request.path or ''
    if path != '/api/platform' and not path.startswith('/api/platform/'):
        return None
    cron_path = path == '/api/platform/trial-reminders/run'
    if cron_path:
        secret = os.environ.get('CRON_SECRET', '').strip()
        provided = (request.headers.get('X-Cron-Secret') or '').strip()
        if secret and provided == secret:
            return None
    conn = None; cursor = None
    try:
        token = ''
        auth_header = request.headers.get('Authorization', '') or ''
        if auth_header.startswith('Bearer '):
            token = auth_header.split(' ', 1)[1].strip()
        decoded = jwt.decode(token, app.config['SECRET_KEY'], algorithms=['HS256']) if token else {}
        current_user = {
            'id': decoded.get('user_id'), 'username': decoded.get('username', ''),
            'role': decoded.get('role', ''), 'company_id': decoded.get('company_id', 1),
        }
        conn = get_db(); db_type = get_db_type(); cursor = conn.cursor()
        if not _is_platform_owner(cursor, db_type, current_user):
            return jsonify({'success': False, 'message': 'هذه الصلاحية لمالك المنصة (الحساب الرئيسي) فقط'}), 403
    except Exception:
        return jsonify({'success': False, 'message': 'هذه الصلاحية لمالك المنصة (الحساب الرئيسي) فقط'}), 403
    finally:
        if cursor is not None:
            try: cursor.close()
            except Exception: pass
        if conn is not None:
            try: conn.rollback()
            except Exception: pass
    return None


# Audited document deletion + reversal APIs (posted documents are preserved + corrected).
try:
    from document_reversal import register_document_reversal
    register_document_reversal(app, require_roles=require_roles)
except ModuleNotFoundError as exc:
    # Tests that copy app.py into an isolated temp directory may not copy the
    # optional extension module; real repository installs always include it.
    if exc.name != 'document_reversal':
        raise

# Period Income Statement + Statement of Changes in Equity (GL source + XLSX + print support).
try:
    from financial_statements import register_financial_statements
    register_financial_statements(app, require_roles=require_roles)
except ModuleNotFoundError as exc:
    # Isolated legacy tests copy app.py alone; real installs include this module.
    if exc.name != 'financial_statements':
        raise

# Accounting periods + opening balances + per-account ledger + XLSX.
try:
    from accounting_cycle import register_accounting_cycle
    register_accounting_cycle(app, require_roles=require_roles)
except ModuleNotFoundError as exc:
    if exc.name != 'accounting_cycle':
        raise

# Hotel / serviced-apartments unit (Phase 1): properties, rooms, reservations,
# reception check-in/out, guest folios, night audit, daily KPIs.
try:
    from hotels import register_hotels
    register_hotels(app, require_roles=require_roles)
except ModuleNotFoundError as exc:
    if exc.name != 'hotels':
        raise


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', 'true').lower() == 'true'
    app.run(host="0.0.0.0", port=port, debug=debug)

