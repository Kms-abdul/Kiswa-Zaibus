"""Inventory: stock enquiry, stock ledger, low stock, transfers, adjustments."""
from flask import Blueprint, g, jsonify, request

from .. import db
from ..core.rbac import body, can, in_scope, require, scope_sql
from ..errors import bad, denied, not_found
from ..models import StockAdjustment, Transfer
from ..services import inventory as svc

bp = Blueprint('inventory', __name__, url_prefix='/api/inventory')


def _cos():
    return tuple(g.user['companies']) or ('',)


@bp.get('/stock')
@require('view', 'inv')
def stock_list():
    u = g.user
    br = request.args.get('branch')
    if br and not in_scope(u, br):
        raise denied('This location is outside your access.', 'out_of_scope')
    where, p = scope_sql(u, 's.branch_id')
    cost = ', i.cost, ROUND(s.qty*i.cost,2) AS value' if can(u, 'cost', 'inv') else ''
    sql = f'''SELECT s.branch_id, s.item_id, i.name, i.category, i.size, i.class_name, s.qty, s.reserved, s.qty - s.reserved AS free,
                     i.reorder_level, i.price{cost}, bt.named, bt.list AS batch_list
              FROM stock_balance s JOIN items i ON i.id=s.item_id
              LEFT JOIN (SELECT branch_id, item_id, SUM(qty) AS named,
                                GROUP_CONCAT(CONCAT(batch, ': ', qty) ORDER BY first_in, batch SEPARATOR ' · ') AS list
                         FROM stock_batches WHERE qty <> 0 GROUP BY branch_id, item_id) bt ON bt.branch_id=s.branch_id AND bt.item_id=s.item_id
              WHERE {where} AND i.company IN :c'''
    p['c'] = _cos()
    if br:
        sql += ' AND s.branch_id=:b'
        p['b'] = br
    qs = (request.args.get('q') or '').strip()
    if qs:
        sql += ' AND (i.name LIKE :q OR i.id LIKE :q OR i.barcode=:e OR i.isbn13=:e)'
        p['q'], p['e'] = f'%{qs}%', qs
    if request.args.get('low') == '1':
        sql += ' AND i.reorder_level > 0 AND s.qty <= i.reorder_level'
    if request.args.get('nonzero', '1') == '1':
        sql += ' AND (s.qty <> 0 OR s.reserved <> 0)'
    rows = db.clean(db.q(sql + ' ORDER BY s.branch_id, i.category, i.name LIMIT 2000', **p))
    for r in rows:                                  # batch: "2025-26: 4 · 2026-27: 6 · No batch: 2" (blank when nothing has a batch)
        named, lst = int(r.pop('named') or 0), r.pop('batch_list')
        rest = int(r['qty'] or 0) - named
        r['batch'] = ((lst or '') + (f' · No batch: {rest}' if rest > 0 else '')) if lst else ''
    return jsonify(rows)


@bp.get('/ledger')
@require('view', 'inv')
def stock_ledger():
    br, iid = request.args.get('branch'), request.args.get('item')
    if not br or not iid:
        return jsonify([])
    if not in_scope(g.user, br):
        raise denied('This location is outside your access.', 'out_of_scope')
    rows = db.q('''SELECT txn_date, txn_type, ref, qty, unit_cost, batch, created_at FROM stock_ledger WHERE branch_id=:b AND item_id=:i ORDER BY txn_date, id''', b=br, i=iid)
    bal = 0
    for r in rows:
        bal += r['qty']
        r['balance'] = bal
    return jsonify(db.clean(rows[-500:]))


@bp.get('/batches')
@require('view', 'inv')
def stock_batches():
    """Stock of one item at one location by batch (edition / year), oldest first; batch null = stock without a batch."""
    from ..services import stock
    br, iid = request.args.get('branch'), request.args.get('item')
    if not br or not iid:
        raise bad('Choose the location and the item.', 'invalid')
    if not in_scope(g.user, br):
        raise denied('This location is outside your access.', 'out_of_scope')
    return jsonify(stock.batches(br, iid))


@bp.post('/batches/change')
@require('add', 'inv')
def change_batch():
    """Give stock its batch, or move it to another batch: {branch, item, from (null = no batch), to, qty, reason}."""
    from ..core import audit
    from ..core.numbering import next_no
    from ..services import stock
    from ..services.common import today
    d = body()
    br, iid = d.get('branch'), d.get('item')
    if not br or not in_scope(g.user, br):
        raise denied('This location is outside your access.', 'out_of_scope')
    it = db.one('SELECT id, company, name, cost FROM items WHERE id=:i', i=iid)
    if not it:
        raise not_found('Item not found.', 'unknown_item')
    try:
        qty = int(d.get('qty'))
    except (TypeError, ValueError):
        raise bad('Enter a whole quantity.', 'bad_quantity')
    if not stock.clean_batch(d.get('to')) and not stock.clean_batch(d.get('from')):
        raise bad('Enter the batch to move the stock to.', 'batch_required')
    reason = str(d.get('reason') or '').strip()[:200]
    ref = next_no(it['company'], 'BCH')
    stock.change_batch(it['company'], br, iid, d.get('from'), d.get('to'), qty, ref, today(), it['cost'])
    audit.write('Stock batch changed', ref, old=f"{d.get('from') or 'no batch'}", new=f"{qty} to {stock.clean_batch(d.get('to')) or 'no batch'}",
                reason=reason or None, category='inventory', company=it['company'], branch=br)
    return jsonify({'ref': ref, 'batches': stock.batches(br, iid)})


@bp.get('/transfers')
@require('view', 'inv')
def transfers():
    u = g.user
    rows = db.clean(db.q('SELECT * FROM transfers WHERE company IN :c ORDER BY id DESC LIMIT 300', c=_cos()))
    if u['branches'] != '*':
        rows = [t for t in rows if t['from_branch'] in u['branches'] or t['to_branch'] in u['branches']]
    st = request.args.get('status')
    return jsonify([t for t in rows if not st or t['status'] == st])


@bp.get('/transfers/<int:tid>')
@require('view', 'inv')
def transfer(tid):
    t = db.session().get(Transfer, tid)
    if not t:
        raise not_found('Transfer not found.', 'unknown_transfer')
    out = t.as_dict()
    out['lines'] = [dict(ln.as_dict(), name=db.val('SELECT name FROM items WHERE id=:i', i=ln.item_id)) for ln in t.lines]
    return jsonify(out)


@bp.post('/transfers')
@require('add', 'inv')
def create_transfer():
    t, a = svc.create_transfer(body())
    return jsonify({'id': t.id, 'no': t.no, 'status': t.status, 'value': float(t.value), 'approval': a}), 201


@bp.post('/transfers/<int:tid>/dispatch')
@require('edit', 'inv')
def dispatch(tid):
    t = svc.dispatch_transfer(tid)
    return jsonify({'no': t.no, 'status': t.status})


@bp.post('/transfers/<int:tid>/receive')
@require('edit', 'inv')
def receive(tid):
    t = svc.receive_transfer(tid, body().get('lines'))
    return jsonify({'no': t.no, 'status': t.status, 'note': t.receipt_note})


@bp.post('/transfers/<int:tid>/cancel')
@require('cancel', 'inv')
def cancel(tid):
    t = svc.cancel_transfer(tid, body().get('reason'))
    return jsonify({'no': t.no, 'status': t.status})


@bp.get('/adjustments')
@require('view', 'inv')
def adjustments():
    where, p = scope_sql(g.user, 'branch_id')
    return jsonify(db.clean(db.q(f'SELECT * FROM stock_adjustments WHERE {where} AND company IN :c ORDER BY id DESC LIMIT 300', c=_cos(), **p)))


@bp.get('/adjustments/<int:aid>')
@require('view', 'inv')
def adjustment(aid):
    a = db.session().get(StockAdjustment, aid)
    if not a or not in_scope(g.user, a.branch_id):
        raise not_found('Adjustment not found.', 'unknown_adjustment')
    out = a.as_dict()
    out['lines'] = [dict(ln.as_dict(), name=db.val('SELECT name FROM items WHERE id=:i', i=ln.item_id)) for ln in a.lines]
    return jsonify(out)


@bp.post('/adjustments')
@require('add', 'inv')
def create_adjustment():
    a, ap = svc.create_adjustment(body())
    return jsonify({'id': a.id, 'no': a.no, 'status': a.status, 'value': float(a.value), 'approval': ap}), 201


# ---------------------------------------------------------------- opening stock (stock held before go-live, not through a PO)
def _opening_company():
    from ..core.rbac import company_ok
    co = request.values.get('company') or (request.get_json(silent=True) or {}).get('company')
    if not co or not company_ok(g.user, co):
        raise denied('Choose a company you have access to.', 'company_denied')
    if not can(g.user, 'cost', 'inv'):
        raise denied('Opening stock needs the right to see and enter costs.', 'forbidden')
    return co


@bp.post('/opening-stock/import')
@require('upload', 'inv')
def opening_stock_import():
    """multipart: file, company, date (YYYY-MM-DD, default today), dry_run=1 to check only."""
    from ..services import item_import as ii
    co = _opening_company()
    f = request.files.get('file')
    if not f:
        raise bad('Choose the filled template.', 'no_file')
    dry = request.values.get('dry_run', '1') not in ('0', 'false', '')
    rows = ii.read_rows(f.filename, f.read(ii.MAX_BYTES + 1), ii.STOCK_COLS)
    out = ii.opening_stock(co, rows, ii.parse_date(request.values.get('date')), dry_run=dry, source=f'file {f.filename}'[:60])
    if not dry and not out['saved']:
        db.session().rollback()
    return jsonify(out)


@bp.post('/opening-stock')
@require('upload', 'inv')
def opening_stock_one():
    """JSON {company, date, dry_run, lines: [{location, item_code, qty, unit_cost}]}: the same rules as the upload, typed on screen."""
    from ..services import item_import as ii
    co = _opening_company()
    d = body()
    lines = d.get('lines') or []
    if not lines:
        raise bad('Add at least one item.', 'no_lines')
    out = ii.opening_stock(co, list(enumerate(lines, 1)), ii.parse_date(d.get('date')), dry_run=bool(d.get('dry_run')), source='entered on screen')
    if out['errors']:
        raise bad('; '.join(f'Line {r["row"]}: {r["message"]}' for r in out['rows'] if r['status'] == 'error'), 'invalid', report=out)
    if not d.get('dry_run') and not out['saved']:
        raise bad(out['rows'][0]['message'] if out['rows'] else 'Nothing to post.', 'nothing_to_post', report=out)
    return jsonify(out)
