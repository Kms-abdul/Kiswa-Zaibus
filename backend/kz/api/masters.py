"""Masters: items (ISBN control, price-change approval), categories, suppliers, customers, students, schools, packages, accounts."""
import re

from flask import Blueprint, g, jsonify, request

from .. import db
from ..core import audit
from ..core.approvals import handler, needs_second_person, request as mc_request
from ..core.isbn import check as isbn_check
from ..core.rbac import body, can, company_ok, in_scope, login_required, require
from ..core.routing import route_role
from ..errors import bad, conflict, denied, not_found
from ..models import Customer, Item, Supplier
from ..services.common import money

bp = Blueprint('masters', __name__, url_prefix='/api')
ITEM_FIELDS = ('name', 'category', 'size', 'colour', 'gender', 'class_name', 'subject', 'term', 'academic_year', 'school_id', 'hsn', 'gst_rate',
               'barcode', 'supplier_id', 'reorder_level', 'bin_location', 'uom', 'active')


def _companies(arg=None):
    u = g.user
    if arg:
        if not company_ok(u, arg):
            raise denied('You do not have access to this company.', 'company_denied')
        return [arg]
    return u['companies'] or ['']


def page_args():
    page = max(1, int(request.args.get('page', 1) or 1))
    size = min(200, max(1, int(request.args.get('size', 50) or 50)))
    return page, size


# ---------------------------------------------------------------- items
ITEM_SCREENS = ('inv', 'pos', 'pur', 'onl', 'msea')


def _need_item_access():
    if not any(can(g.user, 'view', k) for k in ITEM_SCREENS):
        raise denied('You do not have access to the item list.', 'forbidden')


@bp.get('/items')
@login_required
def list_items():
    # Counter staff search items by name while billing, buyers while raising requisitions: any of these screens may list items.
    _need_item_access()
    cos = _companies(request.args.get('company'))
    # branch=<id>: add the free quantity there; in_stock=1: only items with free stock there (the counter's item search)
    br = request.args.get('branch')
    if br and not in_scope(g.user, br):
        raise denied('This location is outside your access.', 'out_of_scope')
    sql = 'SELECT * FROM items WHERE company IN :c'
    p = {'c': tuple(cos)}
    if br:
        sql = ('SELECT items.*, COALESCE(sb.qty - sb.reserved, 0) AS free FROM items '
               'LEFT JOIN stock_balance sb ON sb.item_id=items.id AND sb.branch_id=:br WHERE items.company IN :c')
        p['br'] = br
        if request.args.get('in_stock') == '1':
            sql += ' AND sb.qty - sb.reserved > 0'
    qs = (request.args.get('q') or '').strip()
    if qs:
        sql += ' AND (name LIKE :q OR items.id LIKE :q OR barcode=:e OR isbn13=:e OR category LIKE :q OR class_name=:e OR subject LIKE :q)'
        p['q'], p['e'] = f'%{qs}%', re.sub(r'[\s-]', '', qs)
    for f in ('category', 'school_id', 'class_name'):
        if request.args.get(f):
            sql += f' AND {f}=:{f}'
            p[f] = request.args[f]
    if request.args.get('active', '1') == '1':
        sql += ' AND active=1'
    page, size = page_args()
    total = db.val('SELECT COUNT(*) FROM (' + sql + ') x', **p)
    rows = db.clean(db.q(sql + f' ORDER BY items.company, category, name, size LIMIT {size} OFFSET {(page - 1) * size}', **p))
    if not can(g.user, 'cost', 'inv'):
        for r in rows:
            r.pop('cost', None)
    if br:                                         # the counter chooses the batch when an item has more than one there
        from ..services import stock as stock_svc
        for r in rows:
            r['batches'] = [x for x in stock_svc.batches(br, r['id']) if x['qty'] > 0] if (r.get('free') or 0) > 0 else []
    return jsonify({'total': total, 'page': page, 'size': size, 'rows': rows})


@bp.get('/items/lookup')
@login_required
def lookup_item():
    """Barcode / ISBN / code scan at the counter: exact match only."""
    code = re.sub(r'[\s-]', '', request.args.get('code') or '')
    co = request.args.get('company')
    r = db.one('SELECT * FROM items WHERE company IN :c AND active=1 AND (barcode=:x OR isbn13=:x OR isbn=:x OR id=:x) LIMIT 1',
               c=tuple(_companies(co)), x=code)
    if not r:
        raise not_found(f'No item with code {code}.', 'unknown_item')
    r = db.clean(r)
    br = request.args.get('branch')
    if br and in_scope(g.user, br):
        from ..services import stock as stock_svc
        r['free'] = stock_svc.available(br, r['id'])
        r['batches'] = [x for x in stock_svc.batches(br, r['id']) if x['qty'] > 0]
    if not can(g.user, 'cost', 'inv'):
        r.pop('cost', None)
    return jsonify(r)


@bp.get('/items/<iid>')
@login_required
def get_item(iid):
    _need_item_access()
    it = db.session().get(Item, iid)
    if not it or not company_ok(g.user, it.company):
        raise not_found('Item not found.', 'unknown_item')
    out = it.as_dict()
    if not can(g.user, 'cost', 'inv'):
        out.pop('cost', None)
    from ..core.rbac import scope_sql
    where, p = scope_sql(g.user, 's.branch_id')
    out['stock'] = db.clean(db.q(f'SELECT s.branch_id, s.qty, s.reserved FROM stock_balance s WHERE s.item_id=:i AND {where}', i=iid, **p))
    return jsonify(out)


VARIANT = ('name', 'size', 'colour', 'gender', 'class_name', 'subject', 'school_id')


def variant_key(v):
    """Compare item names and variants ignoring case, spaces and punctuation: 'Hindi TextBooks' = 'hindi text-books'."""
    return re.sub(r'[^a-z0-9]', '', str(v or '').lower())


def find_duplicate(company, fields, exclude=''):
    """The item of this company with the same name and the same size, colour, gender, class, subject and school, if any."""
    want = {k: variant_key(fields.get(k)) for k in VARIANT}
    if not want['name']:
        return None
    for r in db.q("SELECT * FROM items WHERE company=:c AND id<>:me AND REGEXP_REPLACE(LOWER(name), '[^a-z0-9]', '')=:n",
                  c=company, me=exclude or '', n=want['name']):
        if all(variant_key(r[k]) == want[k] for k in VARIANT):
            return r
    return None


def _no_duplicate(company, out, existing):
    if existing is not None and not any(k in out for k in VARIANT):
        return
    merged = {k: out[k] if k in out else (getattr(existing, k) if existing is not None else None) for k in VARIANT}
    dup = find_duplicate(company, merged, existing.id if existing is not None else '')
    if dup:
        what = ' · '.join(str(dup[k]) for k in VARIANT[1:] if dup[k])
        state = '' if dup['active'] else ' (inactive: open it and tick Active instead of adding it again)'
        raise conflict(f'This item already exists: {dup["id"]} {dup["name"]}{" · " + what if what else ""}{state}. '
                       'Change the size, class or subject if it is a different item.', 'duplicate_item', item=dup['id'])


def _validate_item(d, company, existing=None):
    cat = db.one('SELECT * FROM item_categories WHERE company=:c AND name=:n', c=company, n=d.get('category') or (existing and existing.category))
    if not cat:
        raise bad('Unknown category for this company.', 'bad_category')
    out = {}
    if 'isbn' in d:
        if d['isbn']:
            clean, isbn13, err = isbn_check(d['isbn'])
            if err:
                raise bad(err, 'bad_isbn')
            dup = db.one('SELECT id, name FROM items WHERE company=:c AND isbn13=:i AND id<>:me', c=company, i=isbn13, me=existing.id if existing else '')
            if dup:
                raise conflict(f'This ISBN is already used by {dup["id"]} {dup["name"]}.', 'duplicate_isbn', item=dup['id'])
            out.update(isbn=clean, isbn13=isbn13, isbn_na_reason=None)
        else:
            out.update(isbn=None, isbn13=None)
    # ISBN is optional for every category (books without one are common); when given it must be valid and unique.
    if d.get('barcode'):
        if db.val('SELECT COUNT(*) FROM items WHERE company=:c AND barcode=:b AND id<>:me', c=company, b=d['barcode'], me=existing.id if existing else ''):
            raise conflict('This barcode is already used by another item.', 'duplicate_barcode')
    for f in ITEM_FIELDS:
        if f in d:
            v = d[f]
            out[f] = (v.strip() or None) if isinstance(v, str) else v
    if 'name' in out and not out['name']:
        raise bad('Name is required.', 'missing_name')
    _no_duplicate(company, out, existing)
    if 'gst_rate' in out and out['gst_rate'] is not None and float(out['gst_rate']) not in (0, 5, 12, 18, 28):
        raise bad('GST rate must be 0, 5, 12, 18 or 28.', 'bad_gst_rate')
    return out


def new_item(company, d, validated=None):
    """Create one item (used by the form and by the Excel upload). Codes run per company: KG-0001, ZE-0001 ..."""
    if not str(d.get('name') or '').strip():
        raise bad('Name is required.', 'missing_name')
    fields = validated if validated is not None else _validate_item(d, company)
    price = money(d.get('price'))
    if price < 0:
        raise bad('Price cannot be negative.', 'bad_price')
    n = (db.val("SELECT MAX(CAST(SUBSTRING_INDEX(id, '-', -1) AS UNSIGNED)) FROM items WHERE company=:c AND id REGEXP CONCAT('^', :c, '-[0-9]+$')", c=company) or 0) + 1
    it = Item(id=f'{company}-{n:04d}', company=company, price=price, unpriced=price == 0, cost=0, **{k: v for k, v in fields.items() if k != 'active'})
    it.name = str(d['name']).strip()
    db.add(it)
    db.session().flush()
    audit.write('Item created', it.id, new=it.as_dict(), category='master', company=company)
    return it


@bp.post('/items')
@require('master', 'inv')
def create_item():
    d = body()
    company = d.get('company')
    if not company or not company_ok(g.user, company):
        raise denied('Choose a company you have access to.', 'company_denied')
    it = new_item(company, d)
    return jsonify(it.as_dict()), 201


@bp.put('/items/<iid>')
@require('master', 'inv')
def update_item(iid):
    it = db.session().get(Item, iid, with_for_update=True)
    if not it or not company_ok(g.user, it.company):
        raise not_found('Item not found.', 'unknown_item')
    d = body()
    if 'price' in d or 'cost' in d:
        raise bad('Prices change through a price-change request (approval), and cost only through purchases.', 'use_price_change')
    old = it.as_dict()
    for k, v in _validate_item(d, it.company, it).items():
        setattr(it, k, v)
    if d.get('name'):
        it.name = d['name'].strip()
    changed = {k: [old[k], v] for k, v in it.as_dict().items() if old.get(k) != v}
    audit.write('Item changed', iid, old={k: v[0] for k, v in changed.items()}, new={k: v[1] for k, v in changed.items()}, category='master', company=it.company)
    return jsonify(it.as_dict())


@handler('mc:price')
def apply_price(p, apr):
    from ..models import ItemPrice
    out = []
    for r in p['rows']:
        it = db.session().get(Item, r['id'], with_for_update=True)
        if not it:
            continue
        if r.get('branches'):                      # location prices: below the standard price at the chosen locations
            for br in r['branches']:
                lp = db.session().get(ItemPrice, (it.id, br))
                old = lp.price if lp else None
                if r['price'] is None:
                    if lp:
                        db.session().delete(lp)
                else:
                    if not lp:
                        lp = ItemPrice(item_id=it.id, branch_id=br, price=money(r['price']))
                        db.add(lp)
                    lp.price, lp.approval_no = money(r['price']), apr.get('no')
                audit.write('Location price changed', f'{it.id} @ {br}', old=str(old) if old is not None else 'standard',
                            new=str(r['price']) if r['price'] is not None else 'standard', reason=apr['reason'], category='master',
                            status='Approved', company=it.company, branch=br)
            out.append(r['id'])
            continue
        old = it.price
        it.price = money(r['price'])
        it.unpriced = False
        if r.get('gst_rate') is not None:
            it.gst_rate = r['gst_rate']
        audit.write('Price changed', r['id'], old=str(old), new=str(it.price), reason=apr['reason'], category='master', status='Approved', company=it.company)
        out.append(r['id'])
    return f'Price changed for {len(out)} item(s)'


@bp.get('/items/<iid>/prices')
@login_required
def item_prices(iid):
    """The item's price at every open location of its company: standard, or the approved location price."""
    _need_item_access()
    it = db.session().get(Item, iid)
    if not it or not company_ok(g.user, it.company):
        raise not_found('Item not found.', 'unknown_item')
    rows = db.q("""SELECT b.id AS branch_id, l.name AS location, p.price AS local_price, p.approval_no, p.updated_at
                   FROM branches b JOIN locations l ON l.code=b.location LEFT JOIN item_prices p ON p.branch_id=b.id AND p.item_id=:i
                   WHERE b.company=:c AND b.active=1 AND l.active=1 ORDER BY l.name""", i=iid, c=it.company)
    std = float(it.price)
    out = []
    for r in db.clean(rows):
        lp = r['local_price']
        r['price'] = min(std, lp) if lp is not None else std
        r['discount'] = round(std - r['price'], 2)
        out.append(r)
    return jsonify({'item_id': it.id, 'standard': std, 'rows': out})


@bp.post('/items/price-change')
@require('edit', 'inv')
def price_change():
    d = body()
    res, status = request_price_change(d.get('rows') or [], str(d.get('reason') or '').strip())
    return jsonify(res), status


def request_price_change(rows, reason):
    """Standard prices ({id, price}) and location prices ({id, price, branches}); approved by the CFO when maker-checker is on.
    Returns (response, http status)."""
    if not rows:
        raise bad('No prices given.', 'invalid')
    if not reason:
        raise bad('Please give a reason for the price change.', 'reason_required')
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise bad('Prices must be a list of {id, price} rows.', 'invalid_input')
    clean, cos = [], set()
    for r in rows:
        it = db.session().get(Item, r.get('id'))
        if not it or not company_ok(g.user, it.company):
            raise bad(f'Unknown item {r.get("id")}.', 'unknown_item')
        branches = r.get('branches') or []
        if branches:
            if not isinstance(branches, list):
                raise bad('Locations must be a list.', 'invalid_input')
            ok = {x['id'] for x in db.q('SELECT id FROM branches WHERE company=:c AND active=1', c=it.company)}
            wrong = [x for x in branches if x not in ok]
            if wrong:
                raise bad(f'{", ".join(map(str, wrong))} is not an open location of this company.', 'unknown_branch')
            branches = sorted(set(branches))
        if branches and r.get('price') in (None, '', 0, '0'):
            price = None                           # back to the standard price at these locations
        else:
            try:
                price = round(float(r.get('price')), 2)
            except (TypeError, ValueError):
                raise bad(f'Price for {it.id} is not a number.', 'bad_price')
            if price <= 0:
                raise bad(f'Price for {it.id} must be more than zero.', 'bad_price')
            if branches and price >= float(it.price):
                raise bad(f'{it.name}: a location price must be lower than the standard price (Rs {it.price}). '
                          'To raise the price everywhere, change the standard price.', 'bad_price')
        row = {'id': it.id, 'name': it.name, 'old': float(it.price), 'price': price, 'gst_rate': r.get('gst_rate')}
        if branches:
            row['branches'] = branches
        clean.append(row)
        cos.add(it.company)
    payload = {'rows': clean}
    if not needs_second_person('price', route_role('mc', None, 0, 'CFO')):
        return {'status': 'Applied', 'result': apply_price(payload, {'reason': reason})}, 200
    res = mc_request('mc', f'Price change · {len(clean)} item(s)', payload, route_role('mc', None, 0, 'CFO'), sub_kind='price',
                     company=cos.pop() if len(cos) == 1 else None, reason=reason,
                     detail='; '.join(f"{r['name']}: " + (f"at {', '.join(r['branches'])}: " + (f"Rs {r['price']} (standard Rs {r['old']})" if r['price'] is not None else 'back to standard')
                                                          if r.get('branches') else f"Rs {r['old']} -> Rs {r['price']}") for r in clean[:6]),
                     signature='price:' + ','.join(f"{r['id']}{'@' + '+'.join(r['branches']) if r.get('branches') else ''}={r['price']}" for r in clean))
    return res, 202


# ---------------------------------------------------------------- simple masters
@bp.get('/categories')
@login_required
def categories():
    return jsonify(db.clean(db.q('SELECT c.*, (SELECT COUNT(*) FROM items i WHERE i.company=c.company AND i.category=c.name) AS items '
                                 'FROM item_categories c WHERE c.company IN :c ORDER BY c.company, c.name', c=tuple(_companies(request.args.get('company'))))))


@bp.post('/categories')
@require('master', 'inv')
def add_category():
    d = body()
    co = d.get('company')
    if not company_ok(g.user, co) or not str(d.get('name') or '').strip():
        raise bad('Company and name are required.', 'invalid')
    if db.val('SELECT COUNT(*) FROM item_categories WHERE company=:c AND name=:n', c=co, n=d['name']):
        raise conflict('This category already exists.', 'duplicate_category')
    db.insert('item_categories', dict(company=co, name=d['name'].strip(), hsn=d.get('hsn'), gst_rate=d.get('gst_rate') or 0,
                                      max_disc=d.get('max_disc'), isbn_required=1 if d.get('isbn_required') else 0))
    audit.write('Category created', f"{co}:{d['name']}", new=d, category='master', company=co)
    return jsonify({'ok': True}), 201


@bp.get('/suppliers')
@login_required
def suppliers():
    return jsonify(db.clean(db.q('SELECT * FROM suppliers WHERE company IN :c ORDER BY name', c=tuple(_companies(request.args.get('company'))))))


@bp.post('/suppliers')
@require('master', 'pur')
def add_supplier():
    d = body()
    co = d.get('company')
    if not company_ok(g.user, co) or not str(d.get('name') or '').strip():
        raise bad('Company and name are required.', 'invalid')
    if d.get('gstin') and not re.fullmatch(r'\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]', d['gstin'].upper()):
        raise bad('GSTIN is not valid (15 characters, e.g. 36AADCD5521K1Z3).', 'bad_gstin')
    if db.val('SELECT COUNT(*) FROM suppliers WHERE company=:c AND name=:n', c=co, n=d['name'].strip()):
        raise conflict('A supplier with this name exists.', 'duplicate_supplier')
    n = (db.val("SELECT COUNT(*) FROM suppliers WHERE company=:c", c=co) or 0) + 1
    sid = f"{co[0]}S{n:03d}"
    while db.val('SELECT COUNT(*) FROM suppliers WHERE id=:i', i=sid):
        n += 1
        sid = f"{co[0]}S{n:03d}"
    s = Supplier(id=sid, company=co, name=d['name'].strip(), gstin=(d.get('gstin') or '').upper() or None, city=d.get('city'),
                 terms_days=int(d.get('terms_days') or 30), contact=d.get('contact'), bank_name=d.get('bank_name'),
                 bank_account=d.get('bank_account'), bank_ifsc=d.get('bank_ifsc'))
    db.add(s)
    audit.write('Supplier created', sid, new=s.as_dict(), category='master', company=co)
    return jsonify(s.as_dict()), 201


@bp.get('/customers')
@login_required
def customers():
    qs = (request.args.get('q') or '').strip()
    sql = 'SELECT * FROM customers WHERE company IN :c'
    p = {'c': tuple(_companies(request.args.get('company')))}
    if qs:
        sql += ' AND (name LIKE :q OR adm_no=:e OR mobile LIKE :q)'
        p['q'], p['e'] = f'%{qs}%', qs
    return jsonify(db.clean(db.q(sql + ' ORDER BY type, name LIMIT 200', **p)))


@bp.post('/customers')
@require('add', 'acc')
def add_customer():
    d = body()
    co = d.get('company')
    if not company_ok(g.user, co) or not str(d.get('name') or '').strip():
        raise bad('Company and name are required.', 'invalid')
    if d.get('type') not in ('Institution', 'Walk-in', 'Staff'):
        raise bad('Type must be Institution, Walk-in or Staff (students are created from the ERP).', 'bad_customer_type')
    n = (db.val('SELECT COUNT(*) FROM customers WHERE company=:c', c=co) or 0) + 1
    c = Customer(id=f'{co}-C{n:05d}', company=co, type=d['type'], name=d['name'].strip(), mobile=d.get('mobile'), gstin=d.get('gstin'),
                 credit_limit=money(d.get('credit_limit')))
    db.add(c)
    audit.write('Customer created', c.id, new=c.as_dict(), category='master', company=co)
    return jsonify(c.as_dict()), 201


@bp.get('/students')
@login_required
def students():
    if not (can(g.user, 'view', 'pos') or can(g.user, 'view', 'msea') or can(g.user, 'view', 'onl')):
        raise denied()
    qs = (request.args.get('q') or '').strip()
    sql = 'SELECT * FROM students WHERE 1=1'
    p = {}
    if qs:
        m = re.search(r'MSA\d{6}', qs.upper())
        if m:
            sql += ' AND adm_no=:a'
            p['a'] = m.group(0)
        else:
            sql += ' AND (name LIKE :q OR adm_no LIKE :q OR parent_mobile LIKE :q OR erp_ref=:e)'
            p['q'], p['e'] = f'%{qs}%', qs
    if request.args.get('category'):
        sql += ' AND category=:cat'
        p['cat'] = request.args['category']
    return jsonify(db.clean(db.q(sql + ' ORDER BY name LIMIT 100', **p)))


@bp.get('/students/<adm>')
@login_required
def student(adm):
    s = db.one('SELECT * FROM students WHERE adm_no=:a', a=adm)
    if not s:
        raise not_found('Student not found. Check the admission number or run the ERP sync.', 'unknown_student')
    s = db.clean(s)
    s['vouchers'] = db.clean(db.q("SELECT * FROM msea_vouchers WHERE adm_no=:a ORDER BY created_at DESC", a=adm))
    s['purchases'] = db.clean(db.q('''SELECT no, company, inv_date, total, status FROM invoices WHERE adm_no=:a ORDER BY id DESC LIMIT 20''', a=adm))
    return jsonify(s)


@bp.get('/schools')
@login_required
def schools():
    return jsonify(db.clean(db.q('SELECT * FROM schools ORDER BY name')))


@bp.get('/packages')
@login_required
def packages():
    cos = tuple(_companies(request.args.get('company')))
    rows = db.clean(db.q('SELECT * FROM packages WHERE company IN :c AND active=1 ORDER BY name', c=cos))
    for r in rows:
        r['lines'] = db.clean(db.q('SELECT * FROM package_lines WHERE package_id=:p ORDER BY line_no', p=r['id']))
    return jsonify(rows)


@bp.get('/accounts')
@login_required
def accounts():
    if not (can(g.user, 'view', 'acc') or can(g.user, 'fin', 'rep')):
        raise denied()
    return jsonify(db.clean(db.q('SELECT * FROM accounts WHERE company IN :c ORDER BY company, code', c=tuple(_companies(request.args.get('company'))))))


# ---------------------------------------------------------------- Excel template and bulk upload
XLSX = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


def _upload_company():
    co = request.values.get('company')
    if not co:
        raise bad('Choose the company.', 'company_required')
    if not company_ok(g.user, co):
        raise denied('You do not have access to this company.', 'company_denied')
    return co


@bp.get('/items/template')
@login_required
def item_template():
    """Blank Excel template: kind=items (item master) or kind=stock (opening stock), with this company's lists."""
    from flask import Response
    from ..services import item_import
    kind = request.args.get('kind', 'items')
    if kind not in ('items', 'stock', 'prices'):
        raise bad('kind must be items, stock or prices.', 'invalid')
    if not any(can(g.user, a, 'inv') for a in ('master', 'upload', 'edit')):
        raise denied()
    co = _upload_company()
    name = f'{co}-{ {"items": "items", "stock": "opening-stock", "prices": "location-prices"}[kind]}-template.xlsx'
    return Response(item_import.template(co, kind), mimetype=XLSX, headers={'Content-Disposition': f'attachment; filename="{name}"'})


@bp.post('/items/import')
@require('master', 'inv')
def import_items():
    """multipart: file (.xlsx/.csv), company, dry_run=1 to check only. Saves nothing unless every row is correct."""
    from ..services import item_import
    co = _upload_company()
    f = request.files.get('file')
    if not f:
        raise bad('Choose the filled template.', 'no_file')
    dry = request.values.get('dry_run', '1') not in ('0', 'false', '')
    out = item_import.import_items(co, f.filename, f.read(item_import.MAX_BYTES + 1), dry_run=dry)
    if not dry and not out['saved']:
        db.session().rollback()
    return jsonify(out)


@bp.post('/items/prices/import')
@require('edit', 'inv')
def import_location_prices():
    """multipart: file, company, reason, dry_run=1 to check only. Sends every row as one price-change request (approval)."""
    from ..services import item_import
    co = _upload_company()
    f = request.files.get('file')
    if not f:
        raise bad('Choose the filled template.', 'no_file')
    dry = request.values.get('dry_run', '1') not in ('0', 'false', '')
    out, rows = item_import.location_prices(co, f.filename, f.read(item_import.MAX_BYTES + 1))
    if dry or out['errors'] or not rows:
        out['saved'] = False
        return jsonify(out)
    reason = str(request.values.get('reason') or '').strip()
    if not reason:
        raise bad('Give a reason for the location prices (e.g. Hyderabad price list 2027).', 'reason_required')
    res, _ = request_price_change(rows, reason)
    out.update(saved=True, dry_run=False, approval=res if res.get('no') else None, result=res.get('result'))
    return jsonify(out)
