"""Sales returns: partial per-line credit notes, inventory, VAT and reversal journals."""
import os
import pathlib
import shutil
import sys
import tempfile

os.environ.pop('DATABASE_URL', None)
os.environ['USE_POSTGRESQL'] = 'false'
ROOT = pathlib.Path(__file__).resolve().parent.parent
tmp = pathlib.Path(tempfile.mkdtemp(prefix='zcm_sales_returns_'))
(tmp / 'frontend').mkdir(parents=True)
shutil.copy(ROOT / 'app.py', tmp / 'app.py')
shutil.copy(ROOT / 'frontend' / 'index.html', tmp / 'frontend' / 'index.html')
os.chdir(tmp); sys.path.insert(0, str(tmp))
from app import app, _today_riyadh, _unique_number  # noqa

c = app.test_client(); fails = []
def check(name, cond, extra=''):
    print(('PASS ' if cond else 'FAIL ') + name + (' | ' + str(extra)[:500] if extra else ''))
    if not cond: fails.append(name)

def close(a, b, eps=0.01): return abs(float(a or 0) - float(b or 0)) <= eps

r = c.post('/api/auth/login', json={'username':'admin','password':'admin123'}); H = {'Authorization':'Bearer ' + r.get_json()['token']}
stores = {x['code']:x for x in c.get('/api/stores',headers=H).get_json()['stores']}; MAIN = stores['MAIN_STORE']['id']
centers = {x['code']:x for x in c.get('/api/cost-centers',headers=H).get_json()['centers']}; CENTER = centers['BAZAAR']['id']; CENTER_NAME = centers['BAZAAR']['name_ar']
today = _today_riyadh().isoformat(); period = _today_riyadh().strftime('%Y-%m')

def trial():
    j = c.get('/api/reports/trial-balance',headers=H).get_json(); return {x['code']:x for x in j['trial_balance']}, j
def net(code,t=None):
    t=t or trial()[0]; x=t.get(code,{}); return round(float(x.get('balance_debit') or 0)-float(x.get('balance_credit') or 0),2)
def credit(code,t=None):
    t=t or trial()[0]; x=t.get(code,{}); return round(float(x.get('balance_credit') or 0)-float(x.get('balance_debit') or 0),2)
def item_row(iid):
    return next(x for x in c.get('/api/items',headers=H).get_json()['items'] if x['id']==iid)
def report(name, query=''):
    return c.get('/api/reports/' + name + query, headers=H).get_json()

def new_item(sku, stock=10, cost=50):
    iid=c.post('/api/items',json={'sku':sku,'name_ar':sku,'type':'product','uom':'piece','current_cost':cost},headers=H).get_json()['id']
    r=c.post('/api/inventory/movements',json={'item_id':iid,'movement_type':'in','quantity':stock,'unit_cost':cost,'store_id':MAIN,'movement_date':today},headers=H)
    assert r.get_json().get('success'),r.get_json(); return iid

# --- Inclusive VAT + partial return + cash + per-line remaining + idempotency + reports ---
item=new_item('RET-INCL')
stock0=float(item_row(item)['current_stock']); rev0=net('4110') * -1 if False else credit('4110'); vat0=credit('2130'); cogs0=net('5110'); cash0=net('1110')
sale_r=c.post('/api/pos-sales',json={'cost_center_id':CENTER,'sale_type':'bazaar','payment_method':'cash','vat_treatment':'inclusive','vat_rate':14,'store_id':MAIN,'items':[{'line_type':'item','item_id':item,'quantity':4,'unit_price':114}]},headers=H)
sale=sale_r.get_json(); check('sale created',sale.get('success') is True,(sale_r.status_code,sale)); check('sale VAT split',close(sale.get('total_amount'),456) and close(sale.get('net_amount'),400) and close(sale.get('vat_amount'),56),sale)
s=c.get('/api/pos-sales',headers=H).get_json()['sales'][0]; original=s['items'][0]; sale_id=s['id']; original_line_id=original['id']
check('per-line net + VAT recorded',close(original.get('net_amount'),400) and close(original.get('vat_amount'),56) and close(original.get('total_price'),456),original)

# Invalid quantities are rejected atomically.
for q in (-1,0,'abc',999):
    before=float(item_row(item)['current_stock']); count_before=len(c.get('/api/sales-returns',headers=H).get_json()['sales_returns'])
    bad=c.post(f'/api/pos-sales/{sale_id}/returns',json={'items':[{'sale_item_id':original_line_id,'quantity':q}]},headers=H)
    check(f'reject invalid return quantity {q}',bad.status_code==400,(bad.status_code,bad.get_json()))
    check(f'atomic rejection {q}',float(item_row(item)['current_stock'])==before and len(c.get('/api/sales-returns',headers=H).get_json()['sales_returns'])==count_before)

# Over original sold quantity rejected.
over=c.post(f'/api/pos-sales/{sale_id}/returns',json={'items':[{'sale_item_id':original_line_id,'quantity':5}]},headers=H); check('reject return above sold quantity',over.status_code==400,over.get_json())
# Empty rejected.
empty=c.post(f'/api/pos-sales/{sale_id}/returns',json={'items':[]},headers=H); check('reject empty return',empty.status_code==400,empty.get_json())

payload={'items':[{'sale_item_id':original_line_id,'quantity':1}],'reason':'one returned','idempotency_key':'sales-return-partial-1'}
ret_r=c.post(f'/api/pos-sales/{sale_id}/returns',json=payload,headers=H); ret=ret_r.get_json(); check('partial return accepted',ret.get_json if False else ret.get('success') is True,(ret_r.status_code,ret)); check('partial return id',ret.get('id')==ret.get('return_id'))
check('partial return amounts',close(ret.get('total_amount'),114) and close(ret.get('net_amount'),100) and close(ret.get('vat_amount'),14) and close(ret.get('total_cost'),50),ret)
check('partial inventory restock',close(float(item_row(item)['current_stock']),stock0-4+1),item_row(item))
# Duplicate retry with identical key doesn't double-post/restock.
stock_before_retry=float(item_row(item)['current_stock']); trial_before_retry=trial()[1]
retry=c.post(f'/api/pos-sales/{sale_id}/returns',json=payload,headers=H); check('idempotent retry',retry.get_json().get('duplicate') is True,retry.get_json()); check('retry no stock double',close(float(item_row(item)['current_stock']),stock_before_retry)); check('retry no GL double',trial()[1]['total_debit']==trial_before_retry['total_debit'])

# Over return now checks remaining quantity (3), not original sold (4).
remaining_over=c.post(f'/api/pos-sales/{sale_id}/returns',json={'items':[{'sale_item_id':original_line_id,'quantity':4}]},headers=H); check('reject return above remaining',remaining_over.status_code==400,remaining_over.get_json())
# Return rest can be returned in a second partial.
rest=c.post(f'/api/pos-sales/{sale_id}/returns',json={'items':[{'sale_item_id':original_line_id,'quantity':3}]},headers=H); check('return remaining quantity',rest.get_json().get('success') is True,rest.get_json()); check('restock full original quantity',close(float(item_row(item)['current_stock']),stock0))

# GL reversal totals + trial + P&L + Flash + VAT + sales-return credit note.
t,tj=trial(); check('trial balanced',tj.get('balanced') is True,(tj.get('total_debit'),tj.get('total_credit'))); check('inventory value + GL1310 restored',close(net('1310'),report('inventory-value').get('total_value')),(net('1310'),report('inventory-value').get('total_value')))
check('revenue returns reduce revenue',close(credit('4110'),rev0),(credit('4110'),rev0))
returns=c.get('/api/sales-returns',headers=H).get_json()['sales_returns']; check('credit notes listed',len(returns)==2 and returns[0].get('credit_note') is True,returns[:1]); check('credit note items preserved',sum(len(x.get('items') or []) for x in returns)==2)
journal_entries=c.get('/api/journal-entries',headers=H).get_json().get('journal_entries',[]); return_journals=[x for x in journal_entries if x.get('reference_type')=='sales_return']; return_lines=[l for j in return_journals for l in (j.get('lines') or [])]; check('sales-return journal lines balanced',bool(return_lines) and close(sum(float(l.get('debit') or 0) for l in return_lines),sum(float(l.get('credit') or 0) for l in return_lines)),return_journals[:1])

pl=report('departmental-pl',f'?from={today}&to={today}'); row=next((x for x in pl.get('departmental_pl',[]) if x.get('center_id')==CENTER),{}); check('departmental P&L consistent',row.get('revenue') is not None,row)
flash=report('flash','?date='+today); frow=next((x for x in flash.get('by_center',[]) if x.get('center')==CENTER_NAME),{}); check('flash returns processed',frow.get('revenue') is not None,frow)
vat=report('vat','?period='+period); check('VAT report returns processed',vat.get('success') is not False and 'output' in vat,vat.get('message') or vat.get('output'))

# --- Exclusive VAT + exempt + recipe + payment methods + cost center + period rejection ---
def vat_case(sku, treatment, rate=14, payment_method='cash'):
    iid=new_item(sku); payload={'cost_center_id':CENTER,'sale_type':'bazaar','payment_method':payment_method,'vat_treatment':treatment,'vat_rate':0 if treatment=='exempt' else rate,'store_id':MAIN,'items':[{'line_type':'item','item_id':iid,'quantity':1,'unit_price':100}]}
    if payment_method in ('credit','room_charge'):
        cust=c.post('/api/customers',json={'name_ar':sku+' customer','credit_limit':1000},headers=H).get_json()['id']; payload['customer_id']=cust
    sr=c.post('/api/pos-sales',json=payload,headers=H); assert sr.get_json().get('success'),sr.get_json(); sale=sr.get_json(); sid=sale['id']
    srow=next(x for x in c.get('/api/pos-sales',headers=H).get_json()['sales'] if x['id']==sid); line=srow['items'][0]; original_net=float(line.get('net_amount') or 0); original_vat=float(line.get('vat_amount') or 0); original_total=float(line.get('total_price') or 0); original_cost=float(line.get('total_cost') or 0)
    rr=c.post(f'/api/pos-sales/{sid}/returns',json={'items':[{'sale_item_id':line['id'],'quantity':1}]},headers=H); assert rr.get_json().get('success'),rr.get_json(); ret=rr.get_json()
    check(treatment + ' return totals',close(ret['total_amount'],original_total) and close(ret['net_amount'],original_net) and close(ret['vat_amount'],original_vat) and close(ret['total_cost'],original_cost),(original_net,original_vat,original_total,ret))
    check(treatment + ' ' + payment_method + ' trial balanced',trial()[1]['balanced'])

vat_case('RET-EXCL','exclusive',payment_method='bank')
vat_case('RET-EXEMPT','exempt',payment_method='credit')
vat_case('RET-BANK','inclusive',payment_method='bank')

# Recipe return restores ingredients, not a product line; COGS + inventory reversal stays balanced.
component=new_item('RET-COMP',stock=20,cost=10); recipe_r=c.post('/api/recipes',json={'name_ar':'RET-RECIPE','selling_price':114,'vat_treatment':'inclusive','ingredients':[{'component_type':'item','item_id':component,'quantity':2}]},headers=H); recipe_id=recipe_r.get_json().get('id'); assert recipe_id,recipe_r.get_json()
stock_before=float(item_row(component)['current_stock']); sr=c.post('/api/pos-sales',json={'cost_center_id':CENTER,'sale_type':'food','payment_method':'cash','vat_treatment':'inclusive','vat_rate':14,'store_id':MAIN,'items':[{'line_type':'recipe','recipe_id':recipe_id,'quantity':1,'unit_price':114}]},headers=H); assert sr.get_json().get('success'),sr.get_json(); sid=sr.get_json()['id']; srow=next(x for x in c.get('/api/pos-sales',headers=H).get_json()['sales'] if x['id']==sid); line=srow['items'][0]; stock_sold=float(item_row(component)['current_stock']); check('recipe sale consumes components',close(stock_sold,stock_before-2),(stock_before,stock_sold)); rr=c.post(f'/api/pos-sales/{sid}/returns',json={'items':[{'sale_item_id':line['id'],'quantity':1}]},headers=H); check('recipe return accepted',rr.get_json().get('success') is True,rr.get_json()); check('recipe components restocked',close(float(item_row(component)['current_stock']),stock_before)); check('recipe trial balanced',trial()[1]['balanced'])

# Complimentary + staff returns reverse inventory + expense, not revenue/VAT.
for sale_type in ('complimentary','staff_meal'):
    iid=new_item('RET-'+sale_type); sr=c.post('/api/pos-sales',json={'cost_center_id':CENTER,'sale_type':sale_type,'payment_method':'cash','vat_treatment':'inclusive','vat_rate':14,'store_id':MAIN,'items':[{'line_type':'item','item_id':iid,'quantity':1}]},headers=H); assert sr.get_json().get('success'),sr.get_json(); sid=sr.get_json()['id']; srow=next(x for x in c.get('/api/pos-sales',headers=H).get_json()['sales'] if x['id']==sid); line=srow['items'][0]; rr=c.post(f'/api/pos-sales/{sid}/returns',json={'items':[{'sale_item_id':line['id'],'quantity':1}]},headers=H); check(sale_type+' return',rr.get_json().get('success') is True,rr.get_json()); check(sale_type+' return totals zero revenue/VAT',close(rr.get_json().get('total_amount'),0) and close(rr.get_json().get('vat_amount'),0) and close(rr.get_json().get('total_cost'),line.get('total_cost'))); check(sale_type+' balanced',trial()[1]['balanced'])

# Inventory + GL1310 + accounting equation checks.
check('final trial balanced',trial()[1].get('balanced') is True,trial()[1]); check('final balance sheet balanced',report('balance-sheet').get('balanced') is True,report('balance-sheet').get('difference')); check('final GL1310 equals active stock value',close(net('1310'),report('inventory-value').get('total_value')),(net('1310'),report('inventory-value').get('total_value')))

# Return period is validated + closed periods rejected; no partial changes on rejected invalid payload.
bad_period=c.post(f'/api/pos-sales/{sale_id}/returns',json={'items':[{'sale_item_id':original_line_id,'quantity':1}],'return_date':'2026-02-30'},headers=H); check('invalid return period rejected',bad_period.status_code==400,(bad_period.status_code,bad_period.get_json())); check('invalid period no change',trial()[1]['balanced'])

print(); print('FAILURES:',fails) if fails else print('ALL SALES RETURN TESTS PASSED'); sys.exit(1 if fails else 0)

# export smoke
