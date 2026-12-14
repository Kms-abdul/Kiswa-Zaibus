"""Stock batches (edition / year): given on the PO line and on opening stock, kept per location, chosen by the cashier when
there are several, returned to the batch sold from, and carried by transfers. Named batches never exceed the stock."""
from conftest import as_user, ok, sql, stock_consistent

CASHIER, DIRECTOR, CFO, INV_MGR = 'KZ-MSA-021', 'KZ-HO-001', 'KZ-HO-002', 'KZ-WH-030'
STUDENT = 'MSA260104'


def _batches(branch, item):
    return {r['batch']: int(r['qty']) for r in sql('SELECT batch, qty FROM stock_batches WHERE branch_id=%s AND item_id=%s', branch, item) if r['qty']}


def _batches_fit():
    """Named batch quantities never exceed the stock at a location."""
    return sql('''SELECT b.branch_id, b.item_id, SUM(b.qty) named, s.qty FROM stock_batches b JOIN stock_balance s ON s.branch_id=b.branch_id AND s.item_id=b.item_id
                  GROUP BY b.branch_id, b.item_id, s.qty HAVING SUM(b.qty) > s.qty OR MIN(b.qty) < 0''')


def _approve(app, no, who):
    aid = sql('SELECT id FROM approvals WHERE no=%s', no)[0]['id']
    return ok(as_user(app, who).post(f'/api/approvals/{aid}/decide', json={'action': 'approve', 'remarks': 'ok'}))


def test_batches_from_po_opening_stock_to_sale_return_and_transfer(app):
    im, hq = as_user(app, INV_MGR), as_user(app, DIRECTOR)
    iid = ok(im.post('/api/items', json={'company': 'ZE', 'name': 'Batch Test Atlas', 'category': 'Book', 'class_name': '7', 'price': 300}), 201)['id']

    # opening stock in two batches, plus some without a batch
    rep = ok(hq.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [
        {'location': 'ZE-MSA', 'item_code': iid, 'qty': 4, 'unit_cost': 100, 'batch': '2025-26'},
        {'location': 'ZE-MSA', 'item_code': iid, 'qty': 6, 'unit_cost': 110, 'batch': ' 2026-27 '},
        {'location': 'ZE-MSA', 'item_code': iid, 'qty': 2, 'unit_cost': 100}]}))
    assert rep['saved'] and 'batch 2025-26' in rep['rows'][0]['message']
    assert _batches('ZE-MSA', iid) == {'2025-26': 4, '2026-27': 6}
    got = ok(hq.get(f'/api/inventory/batches?branch=ZE-MSA&item={iid}'))
    assert got == [{'batch': None, 'qty': 2}, {'batch': '2025-26', 'qty': 4}, {'batch': '2026-27', 'qty': 6}]

    # a PO line carries its batch into the GRN
    po = ok(im.post('/api/purchasing/orders', json={'branch_id': 'ZE-MSA', 'lines': [{'item_id': iid, 'qty': 5, 'rate': 120, 'batch': '2026-27'}]}), 201)
    assert po['lines'][0]['batch'] == '2026-27'
    s = ok(im.post(f"/api/purchasing/orders/{po['id']}/submit", json={'supplier_id': 'ZV01', 'reason': 'batch test'}))
    if s.get('approval'):
        _approve(app, s['approval']['no'], CFO)
    ok(im.post(f"/api/purchasing/orders/{po['id']}/receive", json={'lines': [{'line_no': 1, 'received': 5}]}), 201)
    assert _batches('ZE-MSA', iid) == {'2025-26': 4, '2026-27': 11}

    # the counter: several batches -> the cashier must choose; the chosen batch is sold and recorded
    c = as_user(app, CASHIER)
    r = c.post('/api/pos/shift/open', json={'location': 'MSA', 'opening': {'KG': 1000, 'ZE': 500}})
    assert r.status_code in (201, 409)
    rows = ok(c.get(f'/api/items?company=ZE&branch=ZE-MSA&in_stock=1&q={iid}'))['rows']
    assert [x['batch'] for x in rows[0]['batches']] == [None, '2025-26', '2026-27']
    sale = {'branch_id': 'ZE-MSA', 'adm_no': STUDENT, 'lines': [{'item_id': iid, 'qty': 3}], 'payments': [{'mode': 'cash', 'amount': 900}]}
    r = c.post('/api/pos/invoices', json=sale)
    assert r.status_code == 400 and r.get_json()['error'] == 'batch_required' and len(r.get_json()['batches']) == 3
    sale['lines'][0]['batch'] = '2025-26'
    inv = ok(c.post('/api/pos/invoices', json=sale), 201)
    assert _batches('ZE-MSA', iid) == {'2025-26': 1, '2026-27': 11}
    assert sql('SELECT l.batch FROM invoice_lines l JOIN invoices i ON i.id=l.invoice_id WHERE i.no=%s', inv['no'])[0]['batch'] == '2025-26'
    sale['lines'][0].update(batch='2025-26', qty=2)                             # more than that batch has
    r = c.post('/api/pos/invoices', json=dict(sale, payments=[{'mode': 'cash', 'amount': 600}]))
    assert r.status_code == 409 and r.get_json()['error'] == 'batch_short'
    sale['lines'][0].update(batch='', qty=1)                                    # '' = the stock without a batch
    ok(c.post('/api/pos/invoices', json=dict(sale, payments=[{'mode': 'cash', 'amount': 300}])), 201)
    assert ok(hq.get(f'/api/inventory/batches?branch=ZE-MSA&item={iid}'))[0] == {'batch': None, 'qty': 1}

    # a return goes back into the batch it was sold from
    ln = sql('SELECT l.line_no FROM invoice_lines l JOIN invoices i ON i.id=l.invoice_id WHERE i.no=%s', inv['no'])[0]
    r = c.post(f"/api/pos/invoices/{inv['id']}/return", json={'lines': [{'line_no': ln['line_no'], 'qty': 1}], 'reason': 'wrong class', 'refund_mode': 'cash'})
    assert r.status_code in (200, 201, 202), r.get_json()
    if r.status_code != 202:
        assert _batches('ZE-MSA', iid)['2025-26'] == 2

    # a transfer takes stock without a batch first, then the oldest batch, and delivers the same batches
    t = ok(im.post('/api/inventory/transfers', json={'from_branch': 'ZE-MSA', 'to_branch': 'ZE-ABD', 'reason': 'batch test',
                                                     'lines': [{'item_id': iid, 'qty': 3}]}), 201)
    if t['status'] == 'Pending approval':
        _approve(app, t['approval']['no'], DIRECTOR)
    ok(im.post(f"/api/inventory/transfers/{t['id']}/dispatch"))
    ok(as_user(app, DIRECTOR).post(f"/api/inventory/transfers/{t['id']}/receive", json={}))
    moved = sum(_batches('ZE-ABD', iid).values())
    assert moved >= 2 and set(_batches('ZE-ABD', iid)) <= {'2025-26', '2026-27'}

    assert _batches_fit() == ()
    assert stock_consistent() == ()


def test_change_batch_of_existing_stock(app):
    hq = as_user(app, DIRECTOR)
    iid = ok(hq.post('/api/items', json={'company': 'ZE', 'name': 'Batch Change Globe', 'category': 'Book', 'class_name': '6', 'price': 200}), 201)['id']
    ok(hq.post('/api/inventory/opening-stock', json={'company': 'ZE', 'lines': [{'location': 'ZE-MSA', 'item_code': iid, 'qty': 10, 'unit_cost': 50}]}))
    before = sql("SELECT qty FROM stock_balance WHERE branch_id='ZE-MSA' AND item_id=%s", iid)[0]['qty']
    r = ok(hq.post('/api/inventory/batches/change', json={'branch': 'ZE-MSA', 'item': iid, 'from': None, 'to': '2025-26', 'qty': 7, 'reason': 'old edition'}))
    assert r['batches'] == [{'batch': None, 'qty': 3}, {'batch': '2025-26', 'qty': 7}]
    ok(hq.post('/api/inventory/batches/change', json={'branch': 'ZE-MSA', 'item': iid, 'from': '2025-26', 'to': '2026-27', 'qty': 2}))
    assert _batches('ZE-MSA', iid) == {'2025-26': 5, '2026-27': 2}
    bad = hq.post('/api/inventory/batches/change', json={'branch': 'ZE-MSA', 'item': iid, 'from': '2026-27', 'to': '2025-26', 'qty': 3})
    assert bad.status_code == 409 and bad.get_json()['error'] == 'batch_short'
    assert sql("SELECT qty FROM stock_balance WHERE branch_id='ZE-MSA' AND item_id=%s", iid)[0]['qty'] == before
    assert sql("SELECT COUNT(*) n FROM stock_ledger WHERE item_id=%s AND txn_type='Batch change'", iid)[0]['n'] == 4
    assert as_user(app, CASHIER).post('/api/inventory/batches/change', json={'branch': 'ZE-MSA', 'item': iid, 'to': 'x', 'qty': 1}).status_code == 403
    assert _batches_fit() == () and stock_consistent() == ()


def test_rename_and_delete_unused_category(app):
    hq = as_user(app, DIRECTOR)
    ok(hq.post('/api/categories', json={'company': 'ZE', 'name': 'Atlas Tmp', 'gst_rate': 5}), 201)
    cats = {c['name']: c for c in ok(hq.get('/api/categories?company=ZE'))}
    assert cats['Atlas Tmp']['items'] == 0 and cats['Book']['items'] > 0
    ok(hq.put('/api/setup/categories/ZE/Atlas Tmp', json={'name': 'Atlases', 'gst_rate': 12}))
    row = sql("SELECT gst_rate FROM item_categories WHERE company='ZE' AND name='Atlases'")
    assert row and float(row[0]['gst_rate']) == 12
    r = hq.put('/api/setup/categories/ZE/Book', json={'name': 'Books Renamed'})
    assert r.status_code == 409 and r.get_json()['error'] == 'category_in_use'
    assert hq.delete('/api/setup/categories/ZE/Book').status_code == 409
    ok(hq.delete('/api/setup/categories/ZE/Atlases'))
    assert not sql("SELECT 1 FROM item_categories WHERE company='ZE' AND name='Atlases'")
