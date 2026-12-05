import sqlite3
import os
import time
import jwt
import datetime
import decimal
import uuid
from functools import wraps
from flask import Flask, request, jsonify, g, send_from_directory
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

@app.errorhandler(500)
def handle_500(error):
    import traceback
    traceback.print_exc()
    if request.path.startswith('/api/'):
        return jsonify({'success': False, 'message': 'Internal server error', 'error': str(error)}), 500
    return jsonify({'success': False, 'message': 'Internal server error', 'error': str(error)}), 500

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
def token_required(f):
    """Decorator to require valid JWT token"""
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
                    current_cost DECIMAL(18,2) DEFAULT 0,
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
                    unit_cost DECIMAL(18,2),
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
                    current_cost DECIMAL(18,2) DEFAULT 0,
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
                    unit_cost DECIMAL(18,2),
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
        
        conn.commit()
        
        # Insert default data
        insert_default_data(cursor, db_type, conn)
        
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
    sample_items = [
        ('ITEM001', 'منتج نهائي أ', 'Final Product A', 'product', 'piece', 100.00, 100.00, 50),
        ('MAT001', 'مادة أولية أ', 'Raw Material A', 'material', 'kg', 20.00, 20.00, 500),
        ('MAT002', 'مادة أولية ب', 'Raw Material B', 'material', 'kg', 15.00, 15.00, 300),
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
# AUTH ROUTES
# ============================================================
@app.route('/api/auth/login', methods=['POST'])
def login():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    
    if not username or not password:
        return jsonify({'success': False, 'message': 'username and password required'}), 400

    def fetch_user():
        conn = get_db()
        db_type = get_db_type()
        cursor = conn.cursor()
        if db_type == 'postgres':
            cursor.execute("SELECT * FROM users WHERE username = %s AND is_active = TRUE", (username,))
        else:
            cursor.execute("SELECT * FROM users WHERE username = ? AND is_active = 1", (username,))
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
            return jsonify({'success': False, 'message': 'Database connection failed', 'error': str(e2)}), 503

    if not user or not check_password_hash(user['password_hash'], password):
        return jsonify({'success': False, 'message': 'Invalid username or password'}), 401
    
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
            'role': user['role']
        }
    })

@app.route('/api/auth/me', methods=['GET'])
@token_required
def get_current_user(current_user):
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
    
    password_hash = generate_password_hash(password)
    
    try:
        conn = get_db()
        db_type = get_db_type()
        cursor = conn.cursor()
        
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
        return jsonify({'success': False, 'message': str(e)}), 400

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
        cursor.execute("SELECT * FROM companies ORDER BY id")
    else:
        cursor.execute("SELECT * FROM companies ORDER BY id")
    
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
        
        if current_user.get('role') != 'admin':
            company_clause = "AND company_id = %s" if db_type == 'postgres' else "AND company_id = ?"
            query = f"SELECT * FROM items WHERE {active_clause} {company_clause} ORDER BY id"
            cursor.execute(query, (current_user['company_id'],))
        else:
            query = f"SELECT * FROM items WHERE {active_clause} ORDER BY id"
            cursor.execute(query)
        
        items = dict_fetchall(cursor, db_type)
        cursor.close()
        return jsonify({'items': items})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'items': [], 'error': str(e)}), 500

@app.route('/api/items', methods=['POST'])
@token_required
def add_item(current_user):
    data = request.json
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO items (sku, name_ar, name_en, type, uom, standard_cost, current_cost, current_stock, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (
                data['sku'], data['name_ar'], data.get('name_en', ''),
                data.get('type', 'product'), data.get('uom', 'piece'),
                data.get('standard_cost', 0), data.get('current_cost', 0),
                data.get('current_stock', 0), current_user['company_id']
            ))
            item_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO items (sku, name_ar, name_en, type, uom, standard_cost, current_cost, current_stock, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                data['sku'], data['name_ar'], data.get('name_en', ''),
                data.get('type', 'product'), data.get('uom', 'piece'),
                data.get('standard_cost', 0), data.get('current_cost', 0),
                data.get('current_stock', 0), current_user['company_id']
            ))
            item_id = cursor.lastrowid
        
        conn.commit()
        cursor.close()
        
        # Log inventory movement if initial stock > 0
        if data.get('current_stock', 0) > 0:
            log_inventory_movement(
                item_id, 'in', data['current_stock'],
                data.get('current_cost', 0),
                data['current_stock'] * data.get('current_cost', 0),
                'Initial stock', current_user['company_id']
            )
        
        return jsonify({'success': True, 'message': 'Item added successfully', 'id': item_id})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400

@app.route('/api/items/<int:item_id>', methods=['PUT'])
@token_required
def update_item(current_user, item_id):
    data = request.json
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        if db_type == 'postgres':
            cursor.execute("""
                UPDATE items SET name_ar = %s, name_en = %s, type = %s, uom = %s,
                standard_cost = %s, current_cost = %s, is_active = %s
                WHERE id = %s AND company_id = %s
            """, (
                data.get('name_ar'), data.get('name_en'), data.get('type'),
                data.get('uom'), data.get('standard_cost'), data.get('current_cost'),
                data.get('is_active', True), item_id, current_user['company_id']
            ))
        else:
            cursor.execute("""
                UPDATE items SET name_ar = ?, name_en = ?, type = ?, uom = ?,
                standard_cost = ?, current_cost = ?, is_active = ?
                WHERE id = ? AND company_id = ?
            """, (
                data.get('name_ar'), data.get('name_en'), data.get('type'),
                data.get('uom'), data.get('standard_cost'), data.get('current_cost'),
                data.get('is_active', True), item_id, current_user['company_id']
            ))
        
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Item updated successfully'})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400

# ============================================================
# INVENTORY MOVEMENTS (Stock Management)
# ============================================================
@app.route('/api/inventory/movements', methods=['GET'])
@token_required
def get_inventory_movements(current_user):
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    query = """
        SELECT im.*, i.sku, i.name_ar as item_name
        FROM inventory_movements im
        LEFT JOIN items i ON im.item_id = i.id
        WHERE im.company_id = %s
    """ if db_type == 'postgres' else """
        SELECT im.*, i.sku, i.name_ar as item_name
        FROM inventory_movements im
        LEFT JOIN items i ON im.item_id = i.id
        WHERE im.company_id = ?
    """
    
    params = (current_user['company_id'],) if db_type == 'postgres' else (current_user['company_id'],)
    cursor.execute(query, params)
    movements = dict_fetchall(cursor, db_type)
    cursor.close()
    return jsonify({'movements': movements})

@app.route('/api/inventory/movements', methods=['POST'])
@token_required
def add_inventory_movement(current_user):
    data = request.json
    item_id = data.get('item_id')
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
        # Insert movement
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO inventory_movements 
                (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_id, notes, current_user['company_id']))
            movement_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO inventory_movements 
                (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_id, notes, current_user['company_id']))
            movement_id = cursor.lastrowid
        
        # Update item stock
        if movement_type == 'in':
            stock_change = quantity
        elif movement_type == 'out':
            stock_change = -quantity
        else:  # adjustment
            stock_change = quantity
        
        if db_type == 'postgres':
            cursor.execute("""
                UPDATE items SET current_stock = current_stock + %s WHERE id = %s
            """, (stock_change, item_id))
        else:
            cursor.execute("""
                UPDATE items SET current_stock = current_stock + ? WHERE id = ?
            """, (stock_change, item_id))
        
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
        return jsonify({'success': False, 'message': str(e)}), 400

def log_inventory_movement(item_id, movement_type, quantity, unit_cost, total_cost, notes, company_id, reference_type='system', reference_id=None):
    """Internal function to log inventory movement"""
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO inventory_movements 
                (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_id, notes, company_id))
            
            stock_change = quantity if movement_type == 'in' else (-quantity if movement_type == 'out' else quantity)
            cursor.execute("UPDATE items SET current_stock = current_stock + %s WHERE id = %s", (stock_change, item_id))
        else:
            cursor.execute("""
                INSERT INTO inventory_movements 
                (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_doc_id, notes, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (item_id, movement_type, quantity, unit_cost, total_cost, reference_type, reference_id, notes, company_id))
            
            stock_change = quantity if movement_type == 'in' else (-quantity if movement_type == 'out' else quantity)
            cursor.execute("UPDATE items SET current_stock = current_stock + ? WHERE id = ?", (stock_change, item_id))
        
        conn.commit()
        cursor.close()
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
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO cost_entries (reference_id, reference_type, cost_account_id, amount, description, company_id)
                VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            """, (
                data.get('reference_id'), data.get('reference_type'),
                data['cost_account_id'], data['amount'],
                data.get('description', ''), current_user['company_id']
            ))
            entry_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO cost_entries (reference_id, reference_type, cost_account_id, amount, description, company_id)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (
                data.get('reference_id'), data.get('reference_type'),
                data['cost_account_id'], data['amount'],
                data.get('description', ''), current_user['company_id']
            ))
            entry_id = cursor.lastrowid
        
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Cost entry added successfully', 'id': entry_id})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400

@app.route('/api/cost-entries/<int:entry_id>', methods=['DELETE'])
@token_required
def delete_cost_entry(current_user, entry_id):
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        if db_type == 'postgres':
            cursor.execute("DELETE FROM cost_entries WHERE id = %s AND company_id = %s", (entry_id, current_user['company_id']))
        else:
            cursor.execute("DELETE FROM cost_entries WHERE id = ? AND company_id = ?", (entry_id, current_user['company_id']))
        
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Cost entry deleted successfully'})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400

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
        return jsonify({'success': False, 'message': str(e)}), 400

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
    data = request.json
    conn = get_db()
    db_type = get_db_type()
    cursor = conn.cursor()
    
    try:
        wo_number = data.get("wo_number", "WO-" + str(int(time.time())))
        
        if db_type == 'postgres':
            cursor.execute("""
                INSERT INTO work_orders (wo_number, bom_id, status, planned_start, planned_end, 
                actual_start, actual_end, quantity_planned, quantity_completed, total_cost, company_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
            """, (
                wo_number, data.get('bom_id'), data.get('status', 'planned'),
                data.get('planned_start'), data.get('planned_end'),
                data.get('actual_start'), data.get('actual_end'),
                data.get('quantity_planned', 1), data.get('quantity_completed', 0),
                data.get('total_cost', 0), current_user['company_id']
            ))
            wo_id = cursor.fetchone()['id']
        else:
            cursor.execute("""
                INSERT INTO work_orders (wo_number, bom_id, status, planned_start, planned_end, 
                actual_start, actual_end, quantity_planned, quantity_completed, total_cost, company_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                wo_number, data.get('bom_id'), data.get('status', 'planned'),
                data.get('planned_start'), data.get('planned_end'),
                data.get('actual_start'), data.get('actual_end'),
                data.get('quantity_planned', 1), data.get('quantity_completed', 0),
                data.get('total_cost', 0), current_user['company_id']
            ))
            wo_id = cursor.lastrowid
        
        # Calculate and update BOM material cost
        if data.get('bom_id'):
            if db_type == 'postgres':
                cursor.execute("SELECT * FROM production_bom_items WHERE bom_id = %s", (data['bom_id'],))
            else:
                cursor.execute("SELECT * FROM production_bom_items WHERE bom_id = ?", (data['bom_id'],))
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
                cursor.execute("UPDATE production_boms SET total_cost = %s WHERE id = %s", (total_mat_cost, data['bom_id']))
            else:
                cursor.execute("UPDATE production_boms SET total_cost = ? WHERE id = ?", (total_mat_cost, data['bom_id']))
        
        conn.commit()
        cursor.close()
        return jsonify({'success': True, 'message': 'Work order added', 'wo_id': wo_id})
    except Exception as e:
        conn.rollback()
        cursor.close()
        return jsonify({'success': False, 'message': str(e)}), 400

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
    
    cursor.close()
    return jsonify({
        'summary': summary,
        'grand_total': grand_total,
        'currency': 'SAR'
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
    
    total_value = sum(float(item['total_value'] or 0) for item in inventory)
    cursor.close()
    return jsonify({'inventory': inventory, 'total_value': total_value})

# ============================================================
# HEALTH CHECK
# ============================================================
@app.route('/api/health', methods=['GET'])
def health():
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
        db_error = str(e)
    return jsonify({
        'status': 'ok',
        'message': 'Z Cust Man ERP System is running',
        'database': 'PostgreSQL' if USE_POSTGRESQL else 'SQLite',
        'db_status': db_status,
        'db_error': db_error,
        'admin_exists': admin_exists,
        'db_initialized': bool(getattr(app, '_db_initialized', False)),
        'init_error': app.config.get('LAST_INIT_ERROR'),
        'version': '2.2.0'
    })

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
        return send_from_directory(_frontend_dir(), 'index.html')
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': 'Frontend file not found on server',
            'error': str(e),
            'frontend_dir': _frontend_dir(),
            'cwd': os.getcwd(),
        }), 500

@app.route('/frontend/<path:filename>')
def serve_frontend(filename):
    return send_from_directory(_frontend_dir(), filename)

# ============================================================
# RUN APP
# ============================================================
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    debug = os.environ.get('FLASK_DEBUG', 'true').lower() == 'true'
    app.run(host="0.0.0.0", port=port, debug=debug)
