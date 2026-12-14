"""Location prices (lower than the standard price at chosen locations), schemes on top of them, packages taking the bigger of
their own discount and the scheme, the location prices Excel upload, and the discount reports."""
import io

from openpyxl import load_workbook

from conftest import as_user, books_balance, ok, sql, stock_consistent

CASHIER, DIRECTOR, CFO, INV_MGR = 'KZ-MSA-021', 'KZ-HO-001', 'KZ-HO-002', 'KZ-WH-030'
STUDENT = 'MSA260104'


def _approve_if_held(app, res):
    if res.get('no') and res.get('status') == 'Pending':
        aid = sql('SELECT id FROM approvals WHERE no=%s', res['no'])[0]['id']
        ok(as_user(app, CFO).post(f'/api/approvals/{aid}/decide', json={'action': 'approve', 'remarks': 'ok'}))


def _price(app, im, rows, reason='Hyderabad price list'):
    r = im.post('/api/items/price-change', json={'rows': rows, 'reason': reason})
    assert r.status_code in (200, 202), r.get_json()
    _approve_if_held(app, r.get_json())


def _quote(c, item, branch=None, qty=2, **ln):
    body = {'company': 'ZE', 'lines': [dict(item_id=item, qty=qty, **ln)]}
    if branch:
        body['branch_id'] = branch
    return ok(c.post('/api/pos/quote', json=body))


def test_location_price_schemes_and_packages(app):
    im = as_user(app, INV_MGR)
    it = ok(im.post('/api/items', json={'company': 'ZE', 'name': 'Location Price Reader', 'category': 'Book', 'class_name': '9', 'price': 500}), 201)
    iid = it['id']
    r = im.post('/api/items/price-change', json={'rows': [{'id': iid, 'price': 600, 'branches': ['ZE-MSA']}], 'reason': 'x'})
    assert r.status_code == 400 and r.get_json()['error'] == 'bad_price'                 # never above the standard price
    r = im.post('/api/items/price-change', json={'rows': [{'id': iid, 'price': 400, 'branches': ['KG-MSA']}], 'reason': 'x'})
    assert r.status_code == 400 and r.get_json()['error'] == 'unknown_branch'            # another company's location
    _price(app, im, [{'id': iid, 'price': 400, 'branches': ['ZE-MSA', 'ZE-ABD']}])
    p = ok(im.get(f'/api/items/{iid}/prices'))
    by = {x['branch_id']: x for x in p['rows']}
    assert p['standard'] == 500 and by['ZE-MSA']['price'] == 400 and by['ZE-ABD']['discount'] == 100 and by['ZE-KPH']['price'] == 500

    c = as_user(app, CASHIER)
    q = _quote(c, iid, 'ZE-MSA')                                              # ₹500 standard, ₹400 here
    ln = q['lines'][0]
    assert ln['rate'] == 400 and ln['std_rate'] == 500 and ln['amount'] == 800
    assert q['totals']['gross'] == 1000 and q['totals']['location_discount'] == 200 and q['totals']['discount'] == 200
    assert _quote(c, iid)['lines'][0]['rate'] == 500                         # no location: standard price
    assert c.post('/api/pos/quote', json={'company': 'ZE', 'branch_id': 'ZE-KPH', 'lines': [{'item_id': iid, 'qty': 1}]}).status_code == 403

    sql("INSERT INTO discount_schemes (company, name, scope, item_id, pct, active, online, auto) VALUES ('ZE', 'Half price test', 'item', %s, 50, 1, 1, 1)", iid)
    q = _quote(c, iid, 'ZE-MSA')                                              # 50 % on the ₹400 location price
    assert q['lines'][0]['amount'] == 400 and q['lines'][0]['scheme'] == 'Half price test' and q['totals']['discount'] == 600
    assert _quote(c, iid)['lines'][0]['amount'] == 500                       # elsewhere: 50 % of ₹500

    sql("INSERT INTO packages (id, company, name, disc_pct, active) VALUES ('ZE-PKG-LPT', 'ZE', 'LP Test Set', 10, 1)")
    q = _quote(c, iid, 'ZE-MSA', package_name='LP Test Set')                  # package 10 % < scheme 50 %: scheme
    assert q['lines'][0]['disc_pct'] == 50 and q['lines'][0]['scheme'] == 'Half price test'
    sql("UPDATE packages SET disc_pct=60 WHERE id='ZE-PKG-LPT'")
    q = _quote(c, iid, 'ZE-MSA', package_name='LP Test Set')                  # package 60 % > scheme: package, never both
    assert q['lines'][0]['disc_pct'] == 60 and q['lines'][0]['scheme'] == 'LP Test Set package' and q['lines'][0]['amount'] == 320

    # a real bill at the location keeps the standard price on the line
    ok(as_user(app, DIRECTOR).post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-MSA', 'item_code': iid, 'qty': 5, 'unit_cost': 200}]}))
    r = c.post('/api/pos/shift/open', json={'location': 'MSA', 'opening': {'KG': 1000, 'ZE': 500}})
    assert r.status_code in (201, 409)
    inv = ok(c.post('/api/pos/invoices', json={'branch_id': 'ZE-MSA', 'adm_no': STUDENT, 'lines': [{'item_id': iid, 'qty': 2}],
                                               'payments': [{'mode': 'cash', 'amount': 400}]}), 201)
    line = sql('SELECT rate, std_rate, amount FROM invoice_lines l JOIN invoices i ON i.id=l.invoice_id WHERE i.no=%s', inv['no'])[0]
    assert (float(line['rate']), float(line['std_rate']), float(line['amount'])) == (400, 500, 400)
    head = sql('SELECT gross, discount, total FROM invoices WHERE no=%s', inv['no'])[0]
    assert (float(head['gross']), float(head['discount']), float(head['total'])) == (1000, 600, 400)

    rep = ok(as_user(app, DIRECTOR).get('/api/reports/library/discount-by-location?company=ZE&branch=ZE-MSA'))
    row = rep['rows'][0]
    assert row[0] == 'ZE-MSA' and row[4] >= 200 and row[5] >= 400
    reg = ok(as_user(app, DIRECTOR).get('/api/reports/library/discount-register?company=ZE&branch=ZE-MSA'))
    mine = [x for x in reg['rows'] if x[1] == inv['no']][0]
    assert mine[5:11] == [500, 400, 200, 50, 400, 600]

    _price(app, im, [{'id': iid, 'price': 0, 'branches': ['ZE-MSA']}])            # back to the standard price at one location
    assert _quote(c, iid, 'ZE-MSA', qty=1)['lines'][0]['std_rate'] is None
    sql("DELETE FROM discount_schemes WHERE name='Half price test'")
    sql("DELETE FROM packages WHERE id='ZE-PKG-LPT'")
    for co, (d, cr) in books_balance().items():
        assert d == cr, co
    assert stock_consistent() == ()


def test_location_prices_upload(app):
    im = as_user(app, INV_MGR)
    it = ok(im.post('/api/items', json={'company': 'ZE', 'name': 'Upload Price Reader', 'category': 'Book', 'class_name': '9', 'price': 300}), 201)
    r = im.get('/api/items/template?company=ZE&kind=prices')
    assert r.status_code == 200
    wb = load_workbook(io.BytesIO(r.data))
    ws = wb['Location prices']
    assert [c.value for c in ws[1]] == ['Item code *', 'Item', 'Standard price', 'Location *', 'Location price *']
    row = next(r_ for r_ in ws.iter_rows(min_row=2) if r_[0].value == it['id'])
    row[3].value, row[4].value = 'ZE-KPH', 250
    ws.append([it['id'], None, None, 'ze-myj', 260])
    ws.append([it['id'], None, None, 'ZE-ABD', 350])                          # above standard: error
    buf = io.BytesIO()
    wb.save(buf)

    def send(**form):
        form['file'] = (io.BytesIO(buf.getvalue()), 'prices.xlsx')
        return im.post('/api/items/prices/import', data=dict(company='ZE', **form), content_type='multipart/form-data').get_json()
    rep = send(dry_run='1')
    assert 'errors' in rep, rep
    assert rep['errors'] == 1 and rep['ok'] == 2 and not rep['saved'], rep
    assert 'not lower' in [x for x in rep['rows'] if x['status'] == 'error'][0]['message']
    ws.delete_rows(ws.max_row)
    buf = io.BytesIO()
    wb.save(buf)
    assert send(dry_run='0')['error'] == 'reason_required'
    rep = send(dry_run='0', reason='Price list 2027')
    assert rep['saved'] and rep['errors'] == 0, rep
    if rep.get('approval'):
        _approve_if_held(app, rep['approval'])
    got = {x['branch_id']: float(x['price']) for x in sql('SELECT branch_id, price FROM item_prices WHERE item_id=%s', it['id'])}
    assert got == {'ZE-KPH': 250.0, 'ZE-MYJ': 260.0}
    rep = send(dry_run='1')                                                    # same file again: nothing to change
    assert rep['skipped'] == 2 and rep['ok'] == 0


def test_counter_search_shows_only_stock_here(app):
    c = as_user(app, CASHIER)                                                   # works at MSA
    have = sql("SELECT i.id, i.name FROM items i JOIN stock_balance s ON s.item_id=i.id WHERE s.branch_id='ZE-MSA' AND s.qty-s.reserved>0 AND i.active=1 LIMIT 1")[0]
    none = sql("""SELECT i.id, i.name, i.barcode FROM items i WHERE i.company='ZE' AND i.active=1 AND i.barcode IS NOT NULL AND NOT EXISTS
                  (SELECT 1 FROM stock_balance s WHERE s.item_id=i.id AND s.branch_id='ZE-MSA' AND s.qty-s.reserved>0) LIMIT 1""")[0]
    rows = ok(c.get(f"/api/items?company=ZE&branch=ZE-MSA&in_stock=1&size=200&q={have['id']}"))['rows']
    assert [r['id'] for r in rows] == [have['id']] and rows[0]['free'] > 0
    assert ok(c.get(f"/api/items?company=ZE&branch=ZE-MSA&in_stock=1&q={none['id']}"))['rows'] == []
    rows = ok(c.get(f"/api/items?company=ZE&branch=ZE-MSA&q={none['id']}"))['rows']     # "Show all items": listed, with 0 free
    assert rows and rows[0]['free'] <= 0
    assert ok(c.get(f"/api/items/lookup?code={none['barcode']}&branch=ZE-MSA"))['free'] <= 0
    assert c.get('/api/items?company=ZE&branch=ZE-KPH&in_stock=1').status_code == 403  # another location's stock


def test_cashier_types_location_price(app):
    hq, c = as_user(app, DIRECTOR), None
    iid = ok(hq.post('/api/items', json={'company': 'ZE', 'name': 'Typed Price Diary', 'category': 'Book', 'class_name': '9', 'price': 500}), 201)['id']
    ok(hq.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-MSA', 'item_code': iid, 'qty': 5, 'unit_cost': 200}]}))
    c = as_user(app, CASHIER)
    q = ok(c.post('/api/pos/quote', json={'company': 'ZE', 'branch_id': 'ZE-MSA', 'lines': [{'item_id': iid, 'qty': 2, 'price': 433}]}))
    ln = q['lines'][0]
    assert float(ln['rate']) == 433 and float(ln['std_rate']) == 500 and float(ln['price_pct']) == 13.4
    assert float(ln['own_pct']) >= 13.4 and float(q['totals']['location_discount']) == 134
    if not ln.get('scheme'):
        assert float(ln['amount']) == 866                              # exactly what the cashier typed, no rounding drift
    for bad_price in (501, 0, 'abc'):
        r = c.post('/api/pos/quote', json={'company': 'ZE', 'branch_id': 'ZE-MSA', 'lines': [{'item_id': iid, 'qty': 1, 'price': bad_price}]})
        assert r.status_code == 400 and r.get_json()['error'] == 'bad_price'
    # a price far below the standard is a big discount: it follows the cashier's discount limit (held for approval)
    r = c.post('/api/pos/shift/open', json={'location': 'MSA', 'opening': {'KG': 1000, 'ZE': 500}})
    assert r.status_code in (201, 409)
    r = c.post('/api/pos/invoices', json={'branch_id': 'ZE-MSA', 'adm_no': STUDENT, 'lines': [{'item_id': iid, 'qty': 1, 'price': 50}],
                                          'payments': [{'mode': 'cash', 'amount': 50}]})
    assert r.status_code == 202, r.get_json()
