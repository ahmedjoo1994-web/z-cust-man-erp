import io, os, pathlib, shutil, sys, tempfile

os.environ.pop('DATABASE_URL', None); os.environ['USE_POSTGRESQL'] = 'false'
ROOT = pathlib.Path(__file__).resolve().parent.parent
tmp = pathlib.Path(tempfile.mkdtemp(prefix='zcm_import_gl_'))
(tmp / 'frontend').mkdir(parents=True)
shutil.copy(ROOT / 'app.py', tmp / 'app.py')
shutil.copy(ROOT / 'frontend' / 'index.html', tmp / 'frontend' / 'index.html')
os.chdir(tmp); sys.path.insert(0, str(tmp))
from app import app  # noqa

c = app.test_client()
r = c.post('/api/auth/login', json={'username': 'admin', 'password': 'admin123'})
H = {'Authorization': 'Bearer ' + r.get_json()['token']}

def gl1310():
    tb = c.get('/api/reports/trial-balance', headers=H).get_json()
    row = next(x for x in tb['trial_balance'] if x['code'] == '1310')
    return round(float(row.get('balance_debit') or 0) - float(row.get('balance_credit') or 0), 2), bool(tb['balanced'])

def stock_value():
    data = c.get('/api/reports/inventory-value', headers=H).get_json()
    return round(float(data.get('total_value') or 0), 2)

def tb_totals():
    tb = c.get('/api/reports/trial-balance', headers=H).get_json()
    return float(tb['total_debit']), float(tb['total_credit']), bool(tb['balanced'])

before_gl, _ = gl1310(); before_stock = stock_value(); before_totals = tb_totals()
csv_data = 'sku,name_ar,current_stock,current_cost,uom\nIMP-GL-1,Opening one,5,20,piece\nIMP-GL-2,Opening two,3,50,piece\n'
r = c.post('/api/import/items/file', data={'file': (io.BytesIO(csv_data.encode('utf-8')), 'opening.csv')}, headers=H, content_type='multipart/form-data')
j = r.get_json()
print('import response', r.status_code, j)
assert r.status_code == 200 and j.get('success') and j.get('inserted') == 2 and j.get('openings') == 2, j
after_gl, balanced = gl1310(); after_stock = stock_value(); after_totals = tb_totals()
print('before', before_gl, before_stock, before_totals)
print('after', after_gl, after_stock, after_totals)
print('new inventory', after_stock - before_stock, 'new gl1310', after_gl - before_gl)
assert abs((after_stock - before_stock) - 250) < 0.01
assert abs((after_gl - before_gl) - 250) < 0.01
assert abs(after_gl - after_stock) < 0.01, (after_gl, after_stock)
assert balanced
# Delete both imported items; inventory and opening exposure are reversed/cleared,
# ledger remains balanced and GL1310 returns to stock value.
items = c.get('/api/items', headers=H).get_json().get('items', [])
for item in items:
    if item.get('sku') in ('IMP-GL-1', 'IMP-GL-2'):
        dr = c.delete(f"/api/items/{item['id']}", headers=H)
        assert dr.get_json().get('success'), dr.get_json()
end_gl, end_balanced = gl1310(); end_stock = stock_value(); end_totals = tb_totals()
print('after delete', end_gl, end_stock, end_totals)
assert abs(end_gl - end_stock) < 0.01, (end_gl, end_stock)
assert end_balanced

# Non-file bulk confirmation uses the same opening-journal rule.
before_gl, _ = gl1310(); before_stock = stock_value(); before_totals = tb_totals()
r = c.post('/api/import/items/confirm', json={'rows': [{
    'sku': 'IMP-GL-3', 'name_ar': 'Opening three', 'current_stock': 4, 'current_cost': 25, 'uom': 'piece'
}]}, headers=H)
j = r.get_json()
print('non-file import response', r.status_code, j)
assert r.get_json().get('inserted') == 1 and not r.get_json().get('errors'), j
after_gl, balanced = gl1310(); after_stock = stock_value(); after_totals = tb_totals()
print('non-file after', after_gl, after_stock, after_totals)
assert abs((after_stock - before_stock) - 100) < 0.01
assert abs((after_gl - before_gl) - 100) < 0.01
assert abs(after_gl - after_stock) < 0.01, (after_gl, after_stock)
assert balanced
print('IMPORT OPENING GL TESTS PASSED')
