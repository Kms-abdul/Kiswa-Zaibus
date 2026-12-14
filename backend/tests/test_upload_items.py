"""Item master rules (ISBN optional, Subject, no duplicates) and the Excel uploads for items and opening stock."""
import io

from openpyxl import Workbook, load_workbook

from conftest import sign_in, sql


def _xlsx(head, rows):
    wb = Workbook()
    ws = wb.active
    ws.title = 'Items'
    ws.append(head)
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return b.getvalue()


def _post_file(client, url, data, **form):
    form['file'] = (io.BytesIO(data), 'upload.xlsx')
    return client.post(url, data=form, content_type='multipart/form-data')


def test_isbn_optional_subject_and_duplicates(client):
    sign_in(client, 'KZ-WH-030')
    base = {'company': 'ZE', 'name': 'Hindi TextBooks', 'category': 'Book', 'class_name': '6', 'subject': 'Hindi', 'price': 150}
    r = client.post('/api/items', json=base)                                     # no ISBN, no reason: accepted
    assert r.status_code == 201, r.get_json()
    first = r.get_json()
    assert first['subject'] == 'Hindi' and first['isbn13'] is None
    for name in ('Hindi TextBooks', 'hindi  text-books', 'HINDI TEXTBOOKS'):   # same item, however it is typed
        r = client.post('/api/items', json=dict(base, name=name))
        assert r.status_code == 409 and r.get_json()['error'] == 'duplicate_item' and r.get_json()['item'] == first['id']
    assert client.post('/api/items', json=dict(base, class_name='7')).status_code == 201      # another class is another item
    other = client.post('/api/items', json=dict(base, name='Hindi Workbook')).get_json()
    r = client.put(f'/api/items/{other["id"]}', json={'name': 'Hindi Text Books'})              # renaming into a duplicate is refused too
    assert r.status_code == 409 and r.get_json()['error'] == 'duplicate_item'
    assert client.get('/api/items?company=ZE&q=Hindi').get_json()['total'] >= 3


def test_items_template_and_upload(client):
    sign_in(client, 'KZ-WH-030')
    r = client.get('/api/items/template?company=ZE&kind=items')
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.data))
    assert wb.sheetnames == ['Instructions', 'Items', 'Lists']
    head = [c.value for c in wb['Items'][1]]
    assert head[:2] == ['Name *', 'Category *'] and 'Subject' in head and 'ISBN' in head
    assert 'Book' in [c.value for c in wb['Lists']['A']]

    rows = [['Urdu Reader', 'Book', None, None, None, '3', 'Urdu', None, None, None, None, None, None, None, None, None, 120],
            ['Urdu Reader', 'book', None, None, None, '4', 'Urdu', None, None, None, None, None, None, None, None, 'book', 125],
            ['urdu reader', 'Book', None, None, None, '3', 'Urdu', None, None, None, None, None, None, None, None, None, 120],   # same as row 2
            ['Atlas', 'Nope', None, None, None, None, None, None, None, None, None, None, None, None, None, None, None]]
    data = _xlsx(head, rows)
    r = _post_file(client, '/api/items/import', data, company='ZE', dry_run='1')
    rep = r.get_json()
    assert r.status_code == 200 and rep['errors'] == 2 and not rep['saved']
    assert [x['status'] for x in rep['rows']] == ['new', 'new', 'error', 'error']
    assert 'row 2' in rep['rows'][2]['message'] and 'Nope' in rep['rows'][3]['message']
    r = _post_file(client, '/api/items/import', data, company='ZE', dry_run='0')         # any error: nothing saved
    assert not r.get_json()['saved']
    assert sql("SELECT COUNT(*) n FROM items WHERE name='Urdu Reader'")[0]['n'] == 0

    good = _xlsx(head, rows[:2])
    rep = _post_file(client, '/api/items/import', good, company='ZE', dry_run='0').get_json()
    assert rep['saved'] and rep['ok'] == 2
    assert sql("SELECT COUNT(*) n FROM items WHERE name='Urdu Reader' AND subject='Urdu'")[0]['n'] == 2
    assert sql("SELECT uom FROM items WHERE name='Urdu Reader' AND class_name='4'")[0]['uom'] == 'Book'
    rep = _post_file(client, '/api/items/import', good, company='ZE', dry_run='0').get_json()  # same file again: skipped
    assert rep['skipped'] == 2 and rep['errors'] == 0
    assert sql("SELECT COUNT(*) n FROM items WHERE name='Urdu Reader'")[0]['n'] == 2


def test_opening_stock_upload_and_single(client):
    sign_in(client, 'KZ-HO-001')
    r = client.get('/api/items/template?company=ZE&kind=stock')
    assert r.status_code == 200
    head = [c.value for c in load_workbook(io.BytesIO(r.data))['Opening stock'][1]]
    assert head[:4] == ['Location *', 'Item code', 'Quantity *', 'Unit cost *']
    ix = {h.rstrip(' *'): i for i, h in enumerate(head)}

    def row(**k):
        r = [None] * len(head)
        for h, v in k.items():
            r[ix[h]] = v
        return r
    existing = sql("SELECT i.id FROM items i WHERE i.company='ZE' AND NOT EXISTS (SELECT 1 FROM stock_ledger l WHERE l.item_id=i.id AND l.branch_id IN ('ZE-ABD','ZE-MYJ')) LIMIT 1")[0]['id']
    data = _xlsx(head, [row(Location='ZE-ABD', **{'Item code': existing, 'Quantity': 10, 'Unit cost': 40}),
                        row(Location='ze-kph', Quantity=5, **{'Unit cost': 60, 'Name': 'Science Lab Manual', 'Category': 'Book', 'Class': '8', 'Subject': 'Science'}),
                        row(Location='ZE-ABD', Quantity=3, **{'Unit cost': 60, 'Name': 'science lab manual', 'Category': 'Book', 'Class': '8', 'Subject': 'Science'})])
    rep = _post_file(client, '/api/inventory/opening-stock/import', data, company='ZE', dry_run='1').get_json()
    assert rep['errors'] == 0 and rep['units'] == 18 and rep['value'] == 400 + 300 + 180, rep
    assert [x['status'] for x in rep['rows']] == ['ok', 'new', 'new']
    assert sql("SELECT COUNT(*) n FROM items WHERE name='Science Lab Manual'")[0]['n'] == 0

    rep = _post_file(client, '/api/inventory/opening-stock/import', data, company='ZE', dry_run='0', date='2026-12-01').get_json()
    assert rep['saved'] and rep['ref'].startswith('ZE/OPN/'), rep
    new_id = sql("SELECT id FROM items WHERE name='Science Lab Manual'")[0]['id']                 # created once, used at two locations
    assert sql("SELECT qty FROM stock_balance WHERE branch_id='ZE-KPH' AND item_id=%s", new_id)[0]['qty'] == 5
    assert sql("SELECT qty FROM stock_balance WHERE branch_id='ZE-ABD' AND item_id=%s", existing)[0]['qty'] == 10
    led = sql("SELECT txn_type, txn_date FROM stock_ledger WHERE ref=%s LIMIT 1", rep['ref'])[0]
    assert led['txn_type'] == 'Opening stock' and str(led['txn_date']) == '2026-12-01'
    j = sql("SELECT SUM(l.debit) d FROM journal_lines l JOIN journals j ON j.id=l.journal_id WHERE j.ref=%s AND l.account='1300'", rep['ref'])
    assert float(j[0]['d']) == 880
    assert float(sql("SELECT cost FROM items WHERE id=%s", new_id)[0]['cost']) == 60

    rep = _post_file(client, '/api/inventory/opening-stock/import', data, company='ZE', dry_run='0', date='2026-12-01').get_json()   # same file, same date: skipped
    assert rep['skipped'] == 3 and not rep['saved']

    r = client.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-MYJ', 'item_code': existing, 'qty': 4, 'unit_cost': 40}]})
    assert r.status_code == 200 and r.get_json()['saved'], r.get_json()
    r = client.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-MYJ', 'item_code': existing, 'qty': 4, 'unit_cost': 40}]})
    assert r.status_code == 400 and 'not added twice' in r.get_json()['message']        # exact repeat
    r = client.post('/api/inventory/opening-stock', json={'company': 'ZE', 'date': '2026-12-02', 'lines': [{'location': 'ZE-MYJ', 'item_code': existing, 'qty': 4, 'unit_cost': 40}]})
    assert r.status_code == 200 and r.get_json()['saved']                                 # more old stock on another day is added
    assert sql("SELECT qty FROM stock_balance WHERE branch_id='ZE-MYJ' AND item_id=%s", existing)[0]['qty'] == 8
    # an item that already has purchases/sales at a location still takes its old stock there, added on top
    sql("INSERT INTO stock_ledger (company, branch_id, item_id, txn_date, qty, unit_cost, txn_type, ref) VALUES ('ZE','ZE-MSA',%s,CURDATE(),10,40,'GRN','T-GRN')", existing)
    sql("INSERT INTO stock_ledger (company, branch_id, item_id, txn_date, qty, unit_cost, txn_type, ref) VALUES ('ZE','ZE-MSA',%s,CURDATE(),-2,40,'Sale','T-SALE')", existing)
    sql("INSERT INTO stock_balance (branch_id, item_id, qty, reserved) VALUES ('ZE-MSA',%s,8,0) ON DUPLICATE KEY UPDATE qty=8", existing)
    r = client.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-MSA', 'item_code': existing, 'qty': 20, 'unit_cost': 40}]})
    assert r.status_code == 200 and r.get_json()['saved'], r.get_json()
    assert 'adds to 8' in r.get_json()['rows'][0]['message']
    assert sql("SELECT qty FROM stock_balance WHERE branch_id='ZE-MSA' AND item_id=%s", existing)[0]['qty'] == 28
    r = client.post('/api/inventory/opening-stock', json={'company': 'ZE', 'date': '2099-01-01', 'lines': [{'location': 'ZE-KPH', 'item_code': existing, 'qty': 1, 'unit_cost': 1}]})
    assert r.status_code == 400 and r.get_json()['error'] == 'bad_date'


def test_opening_stock_needs_rights(client):
    sign_in(client, 'KZ-AUD-001')                                    # sees costs, but may not load stock
    r = client.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-ABD', 'item_code': 'ZE-0001', 'qty': 1, 'unit_cost': 1}]})
    assert r.status_code == 403, r.get_json()
    bm = client.application.test_client()
    sign_in(bm, 'KZ-ABD-010')                                         # Branch Manager: only their own branch
    r = bm.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-KPH', 'item_code': 'ZE-0001', 'qty': 1, 'unit_cost': 1}]})
    assert r.status_code == 400 and 'outside your access' in r.get_json()['message']
