"""Excel templates and bulk uploads for the item master and for opening stock.

Both uploads work the same way: download the template, fill it, "Check file" (nothing is saved, every row gets a verdict),
then "Import". A file with any row in error saves nothing, so a half-loaded file never happens. Rows that already exist are
skipped, so the same file can be uploaded again safely.

Opening stock is the stock of an item at a location from before this system (old stock, not through a PO). It is added to
whatever purchases and sales are already recorded there, dated the day it is entered for (today or a past date), so the
item's history shows "Opening stock +N" on that day. It can be added more than once; only an exact repeat (same item,
location, date and quantity) is skipped, so the same file uploaded twice does not double the stock.
"""
import csv
import datetime as dt
import io
from decimal import Decimal, InvalidOperation

from flask import g

from .. import db
from ..core import audit
from ..core.numbering import next_no
from ..core.rbac import can, in_scope
from ..errors import ApiError, bad, denied
from ..models import Item
from . import ledger, stock
from .common import check_lock, money, today

MAX_ROWS = 5000
MAX_BYTES = 5 * 1024 * 1024
GST = (0, 5, 12, 18, 28)
GENDERS = ('Boys', 'Girls', 'Unisex')
UOM = ('Nos', 'Pair', 'Set', 'Pack', 'Book', 'Dozen', 'Metre')

# (key, header, required, note). The header text is what users see; parsing matches it loosely (case, spaces, '*').
ITEM_COLS = [
    ('name', 'Name', True, 'Item name, e.g. Hindi Text Book or Shirt. The same name with the same size, class, subject and school is a duplicate.'),
    ('category', 'Category', True, 'Choose from the list (Setup → Categories).'),
    ('size', 'Size', False, 'Uniforms: 24, 26, S, M ...'),
    ('colour', 'Colour', False, ''),
    ('gender', 'Gender', False, 'Boys, Girls or Unisex.'),
    ('class_name', 'Class', False, 'e.g. 6 or LKG.'),
    ('subject', 'Subject', False, 'Books: Hindi, English, Maths ...'),
    ('school_id', 'School code', False, 'Choose from the list, or leave empty for all schools.'),
    ('hsn', 'HSN', False, 'Leave empty to use the category HSN.'),
    ('gst_rate', 'GST %', False, '0, 5, 12, 18 or 28. Leave empty to use the category rate.'),
    ('barcode', 'Barcode', False, 'Must be unique.'),
    ('isbn', 'ISBN', False, 'Optional. 10 or 13 digits; must be unique.'),
    ('supplier_id', 'Supplier code', False, 'Optional.'),
    ('reorder_level', 'Reorder level', False, 'Whole number.'),
    ('bin_location', 'Bin location', False, ''),
    ('uom', 'Unit', False, 'Nos, Pair, Set, Pack, Book, Dozen or Metre. Empty = Nos.'),
    ('price', 'Selling price', False, 'Rupees including GST. Empty or 0 = not for sale yet.'),
]
STOCK_COLS = [
    ('location', 'Location', True, 'Branch code from the list, e.g. KG-MRN.'),
    ('item_code', 'Item code', False, 'Existing item code (KG-0001). Leave empty for an item that is not in the system yet: fill the item columns and it is created.'),
    ('qty', 'Quantity', True, 'Whole number on hand at that location.'),
    ('unit_cost', 'Unit cost', True, 'Cost per unit in rupees, excluding GST.'),
    ('batch', 'Batch', False, 'Edition / year of this stock, e.g. 2026-27. Optional; the same item can have rows for several batches.'),
] + ITEM_COLS
PRICE_COLS = [
    ('item_code', 'Item code', True, 'Item code, e.g. ZE-0002. The template lists every active item; copy a row for more locations.'),
    ('name', 'Item', False, 'For reference only.'),
    ('standard', 'Standard price', False, 'For reference only. Change it with Price change on the Items screen.'),
    ('location', 'Location', True, 'Branch code from the list, e.g. ZE-MN. Rows without a location are ignored.'),
    ('price', 'Location price', True, 'Rupees including GST, lower than the standard price. 0 = back to the standard price.'),
]


def _norm(h):
    return ''.join(ch for ch in str(h or '').lower() if ch.isalnum())


def _header_map(cols):
    m = {}
    for key, head, _, _ in cols:
        m[_norm(head)] = key
        m[_norm(key)] = key
    m.update({'code': 'item_code', 'itemid': 'item_code', 'branch': 'location', 'branchcode': 'location', 'school': 'school_id',
              'supplier': 'supplier_id', 'gst': 'gst_rate', 'gstrate': 'gst_rate', 'cost': 'unit_cost', 'qtyonhand': 'qty',
              'uom': 'uom', 'unitofmeasure': 'uom', 'price': 'price', 'sellingpriceinclgst': 'price', 'classname': 'class_name'})
    return m


# ---------------------------------------------------------------- template
def template(company, kind):
    """kind = 'items' or 'stock' -> .xlsx bytes with dropdowns, notes and an instructions sheet."""
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    cols = {'items': ITEM_COLS, 'stock': STOCK_COLS, 'prices': PRICE_COLS}[kind]
    co_name = db.val('SELECT name FROM companies WHERE code=:c', c=company) or company
    lists = {
        'category': [r['name'] for r in db.q('SELECT name FROM item_categories WHERE company=:c ORDER BY name', c=company)],
        'gender': list(GENDERS), 'gst_rate': list(GST), 'uom': list(UOM),
        'school_id': [r['id'] for r in db.q('SELECT id FROM schools ORDER BY id')],
        'supplier_id': [r['id'] for r in db.q('SELECT id FROM suppliers WHERE company=:c AND active=1 ORDER BY id', c=company)],
    }
    if kind == 'prices':
        lists = {}
    if kind in ('stock', 'prices'):
        lists['location'] = [r['id'] for r in db.q('SELECT b.id FROM branches b JOIN locations l ON l.code=b.location '
                                                    'WHERE b.company=:c AND b.active=1 AND l.active=1 ORDER BY b.id', c=company)]
    wb = Workbook()
    ws = wb.active
    ws.title = {'items': 'Items', 'stock': 'Opening stock', 'prices': 'Location prices'}[kind]
    ws.append([head + (' *' if req else '') for _, head, req, _ in cols])
    for i, (key, head, req, note) in enumerate(cols, 1):
        c = ws.cell(row=1, column=i)
        c.font = Font(bold=True, color='FFFFFF' if req else '1F2937')
        c.fill = PatternFill('solid', fgColor='8B1E2D' if req else 'E6EEF8')
        c.alignment = Alignment(vertical='center', wrap_text=True)
        if note:
            c.comment = Comment(note, 'Kiswa · Zaibus')
        ws.column_dimensions[get_column_letter(i)].width = max(12, min(30, len(head) + 6))
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = 'A2'
    if kind == 'prices':
        for r in db.q('SELECT id, name, size, class_name, subject, price FROM items WHERE company=:c AND active=1 AND price > 0 ORDER BY category, name, size', c=company):
            ws.append([r['id'], ' · '.join(str(r[k]) for k in ('name', 'size', 'class_name', 'subject') if r[k]), float(r['price']), None, None])

    ls = wb.create_sheet('Lists')
    for j, (key, values) in enumerate(lists.items(), 1):
        ls.cell(row=1, column=j, value=dict((k, h) for k, h, _, _ in cols).get(key, key)).font = Font(bold=True)
        for r, v in enumerate(values, 2):
            ls.cell(row=r, column=j, value=v)
        ls.column_dimensions[get_column_letter(j)].width = 18
        if key in [k for k, *_ in cols] and values:
            col = [k for k, *_ in cols].index(key) + 1
            letter = get_column_letter(j)
            dv = DataValidation(type='list', formula1=f"=Lists!${letter}$2:${letter}${len(values) + 1}", allow_blank=True,
                                showErrorMessage=key in ('category', 'gender', 'gst_rate', 'uom', 'location'),
                                errorTitle='Not in the list', error='Choose a value from the list.')
            ws.add_data_validation(dv)
            dv.add(f'{get_column_letter(col)}2:{get_column_letter(col)}{MAX_ROWS + 1}')

    info = wb.create_sheet('Instructions', 0)
    what = {'items': 'items upload', 'stock': 'opening stock upload', 'prices': 'location prices'}[kind]
    lines = [f'{co_name}: {what}', '',
             'Fill one row per item on the first sheet. Columns marked * (dark red) are required.',
             'Hover a column heading to see what it expects. Dropdowns come from the Lists sheet.',
             'Do not rename, move or delete the column headings. Delete the example rows you do not need.',
             f'Up to {MAX_ROWS} rows per file. Save as .xlsx (or .csv) and upload it on the '
             + {'items': 'Items screen → Upload items.', 'stock': 'Stock screen → Opening stock → Upload.',
                'prices': 'Items screen → Location prices.'}[kind],
             '"Check file" shows every row\'s result and saves nothing. "Import" saves only when every row is correct.',
             'Rows that already exist are skipped, so you can upload the same file again safely.']
    if kind == 'prices':
        lines = lines[:4] + ['Every active item is listed with its standard price. Fill Location and Location price on the rows you need;',
                             'rows left without a location are ignored. Copy a row to give the same item a price at another location.',
                             'A location price must be lower than the standard price. 0 puts the location back on the standard price.',
                             'All the rows are sent as one price-change request; the prices apply once it is approved.',
                             'At the counter the bill shows the standard price and the difference as a location discount;',
                             'discount schemes then apply on the location price.']
    elif kind == 'items':
        lines += ['', 'Duplicates: an item with the same name, size, colour, gender, class, subject and school already in the system',
                  '(ignoring capitals, spaces and punctuation: "Hindi TextBooks" = "hindi text books") is skipped, not added twice.']
    else:
        lines += ['', 'Opening stock is stock you already had before using this system (not received through a purchase order).',
                  'Give the item code of an existing item, or leave it empty and fill the item columns: the item is created first.',
                  'Unit cost is per unit excluding GST; it sets the item\'s cost for margins and stock value.',
                  'The date is chosen on the screen when you upload (for example the day you start using the system).',
                  'The quantity is ADDED to any purchases and sales already recorded at that location.',
                  'A row with the same item, location, date and quantity as opening stock already entered is skipped (no double counting).']
    for ln in lines:
        info.append([ln])
    info['A1'].font = Font(bold=True, size=13)
    info.column_dimensions['A'].width = 120
    wb.active = 1
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------- reading a file
def read_rows(filename, data, cols):
    """-> [(excel_row_no, {key: value})] with empty rows dropped."""
    if len(data) > MAX_BYTES:
        raise bad('The file is larger than 5 MB. Split it into smaller files.', 'file_too_large')
    name = (filename or '').lower()
    if name.endswith('.xlsx') or name.endswith('.xlsm'):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception:
            raise bad('This file could not be opened as Excel. Save it as .xlsx and try again.', 'bad_file')
        ws = (next((wb[s] for s in wb.sheetnames if s.lower() in ('items', 'opening stock', 'location prices')), None)
              or next((wb[s] for s in wb.sheetnames if s.lower() not in ('instructions', 'lists')), None) or wb[wb.sheetnames[0]])
        raw = list(ws.iter_rows(values_only=True))
    elif name.endswith('.csv'):
        raw = list(csv.reader(io.StringIO(data.decode('utf-8-sig', errors='replace'))))
    else:
        raise bad('Upload the filled template as .xlsx or .csv.', 'bad_file')
    if not raw:
        raise bad('The file is empty.', 'empty_file')
    hm = _header_map(cols)
    head = [hm.get(_norm(h)) for h in raw[0]]
    missing = [h for k, h, req, _ in cols if req and k not in head and not (k == 'category' and 'item_code' in head)]
    if missing:
        raise bad(f'These columns are missing: {", ".join(missing)}. Download the template again and copy your rows into it.', 'bad_template')
    out = []
    for n, r in enumerate(raw[1:], 2):
        row = {}
        for k, v in zip(head, r):
            if k is None or v is None:
                continue
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            v = str(v).strip() if not isinstance(v, (int, float)) else v
            if v != '':
                row[k] = v
        if row:
            out.append((n, row))
    if not out:
        raise bad('No rows found under the headings.', 'empty_file')
    if len(out) > MAX_ROWS:
        raise bad(f'{len(out)} rows: the limit is {MAX_ROWS} per file. Split the file.', 'too_many_rows')
    return out


def _item_body(row, company):
    d = {k: row[k] for k, *_ in ITEM_COLS if k in row}
    for k in ('size', 'class_name', 'barcode', 'isbn', 'hsn'):
        if k in d:
            d[k] = str(d[k])
    if 'gender' in d:
        d['gender'] = next((g_ for g_ in GENDERS if g_.lower() == str(d['gender']).lower()), d['gender'])
        if d['gender'] not in GENDERS:
            raise bad('Gender must be Boys, Girls or Unisex.', 'bad_gender')
    if 'uom' in d:
        d['uom'] = next((u for u in UOM if u.lower() == str(d['uom']).lower()), None) or _fail('Unit must be one of ' + ', '.join(UOM) + '.')
    if 'category' in d:
        cat = db.one('SELECT name, hsn, gst_rate FROM item_categories WHERE company=:c AND LOWER(name)=LOWER(:n)', c=company, n=str(d['category']))
        if not cat:
            raise bad(f'Category "{d["category"]}" does not exist for this company (see the Lists sheet).', 'bad_category')
        d['category'] = cat['name']
        d.setdefault('hsn', cat['hsn'])
        d.setdefault('gst_rate', cat['gst_rate'])
    if 'school_id' in d and not db.val('SELECT COUNT(*) FROM schools WHERE id=:s', s=d['school_id']):
        raise bad(f'School code "{d["school_id"]}" does not exist.', 'bad_school')
    if 'supplier_id' in d and not db.val('SELECT COUNT(*) FROM suppliers WHERE company=:c AND id=:s', c=company, s=d['supplier_id']):
        raise bad(f'Supplier code "{d["supplier_id"]}" does not exist.', 'bad_supplier')
    if 'reorder_level' in d:
        d['reorder_level'] = _whole(d['reorder_level'], 'Reorder level', allow_zero=True)
    if 'price' in d:
        d['price'] = _amount(d['price'], 'Selling price')
    return d


def _fail(msg):
    raise bad(msg, 'invalid')


def _whole(v, what, allow_zero=False):
    try:
        f = float(str(v).replace(',', ''))
    except ValueError:
        raise bad(f'{what} must be a whole number.', 'bad_quantity')
    if not f.is_integer() or f < 0 or (f == 0 and not allow_zero):
        raise bad(f'{what} must be a whole number{" of 0 or more" if allow_zero else " more than 0"}.', 'bad_quantity')
    return int(f)


def _amount(v, what):
    try:
        a = Decimal(str(v).replace(',', '').replace('₹', '').strip())
    except InvalidOperation:
        raise bad(f'{what} must be an amount in rupees.', 'bad_amount')
    if a < 0:
        raise bad(f'{what} cannot be negative.', 'bad_amount')
    return a


def _report(rows, dry_run, done):
    errors = sum(1 for r in rows if r['status'] == 'error')
    return {'rows': rows, 'total': len(rows), 'errors': errors,
            'ok': sum(1 for r in rows if r['status'] in ('new', 'ok')), 'skipped': sum(1 for r in rows if r['status'] == 'skipped'),
            'saved': done and not dry_run and not errors, 'dry_run': dry_run}


def _label(row):
    return ' · '.join(str(row[k]) for k in ('name', 'size', 'class_name', 'subject') if row.get(k)) or str(row.get('item_code') or '')


# ---------------------------------------------------------------- items upload
def import_items(company, filename, data, dry_run=True):
    from ..api.masters import _validate_item, new_item, variant_key, VARIANT
    rows = read_rows(filename, data, ITEM_COLS)
    out, seen, codes = [], {}, {}
    for n, row in rows:
        rec = {'row': n, 'item': _label(row)}
        try:
            d = _item_body(row, company)
            if not d.get('category'):
                raise bad('Category is required.', 'bad_category')
            key = tuple(variant_key(d.get(k)) for k in VARIANT)
            if key in seen:
                raise bad(f'Same item as row {seen[key]} of this file.', 'duplicate_in_file')
            for k in ('barcode', 'isbn'):
                if d.get(k):
                    if (k, d[k]) in codes:
                        raise bad(f'{k.upper() if k == "isbn" else "Barcode"} {d[k]} is also on row {codes[(k, d[k])]}.', 'duplicate_in_file')
                    codes[(k, d[k])] = n
            seen[key] = n
            try:
                fields = _validate_item(d, company)
            except ApiError as e:
                if e.code == 'duplicate_item':
                    rec.update(status='skipped', message=e.message.split('. Change')[0] + '.', item_id=e.extra.get('item'))
                    out.append(rec)
                    continue
                raise
            rec.update(status='new', message='Will be added.' if dry_run else 'Added.', _d=d, _f=fields)
        except ApiError as e:
            rec.update(status='error', message=e.message)
        out.append(rec)
    if not dry_run and not any(r['status'] == 'error' for r in out):
        for r in out:
            if r['status'] == 'new':
                it = new_item(company, r['_d'], r['_f'])
                r['item_id'] = it.id
        audit.write('Items uploaded', company, new=f'{sum(r["status"] == "new" for r in out)} added, {sum(r["status"] == "skipped" for r in out)} skipped',
                    category='master', company=company)
    for r in out:
        r.pop('_d', None), r.pop('_f', None)
    return _report(out, dry_run, True)


# ---------------------------------------------------------------- opening stock
def _find_item(company, row):
    from ..api.masters import find_duplicate
    code = str(row.get('item_code') or '').strip()
    if code:
        it = db.one('SELECT * FROM items WHERE id=:i', i=code)
        if not it or it['company'] != company:
            raise bad(f'Item code {code} does not exist for this company.', 'unknown_item')
        return it
    if row.get('barcode'):
        it = db.one('SELECT * FROM items WHERE company=:c AND barcode=:b', c=company, b=str(row['barcode']))
        if it:
            return it
    if row.get('name'):
        return find_duplicate(company, {k: row.get(k) for k in ('name', 'size', 'colour', 'gender', 'class_name', 'subject', 'school_id')})
    raise bad('Give the item code, or the item name and category for a new item.', 'unknown_item')


def opening_stock(company, rows_in, on_date, dry_run=True, source='upload'):
    """rows_in: [(row_no, {location, item_code | item columns, qty, unit_cost})]. Posts stock + journal Dr 1300 / Cr 3000 per location."""
    from ..api.masters import _validate_item, new_item, variant_key, VARIANT
    u = g.user
    if on_date > today():
        raise bad('The opening stock date cannot be in the future.', 'bad_date')
    check_lock(company, on_date)
    branches = {r['id']: r for r in db.q('SELECT b.id, b.active, l.active AS loc_active FROM branches b JOIN locations l ON l.code=b.location WHERE b.company=:c', c=company)}
    out, pairs, new_keys = [], {}, {}
    for n, row in rows_in:
        rec = {'row': n, 'item': _label(row), 'location': row.get('location')}
        try:
            br = str(row.get('location') or '').strip().upper()
            if not br:
                raise bad('Location is required.', 'unknown_branch')
            if br not in branches:
                raise bad(f'Location {br} is not a branch of this company (see the Lists sheet).', 'unknown_branch')
            if not (branches[br]['active'] and branches[br]['loc_active']):
                raise bad(f'Location {br} is closed.', 'branch_closed')
            if not in_scope(u, br):
                raise denied(f'Location {br} is outside your access.', 'out_of_scope')
            rec['location'] = br
            qty = _whole(row.get('qty'), 'Quantity')
            cost = _amount(row.get('unit_cost') if row.get('unit_cost') is not None else '', 'Unit cost') if str(row.get('unit_cost', '')).strip() != '' else None
            it = _find_item(company, row)
            d = fields = None
            if it is None:
                if not can(u, 'master', 'inv'):
                    raise bad(f'"{row.get("name") or row.get("item_code")}" is not in the system, and you cannot add items. Ask for it to be added on the Items screen first.', 'unknown_item')
                d = _item_body(row, company)
                if not d.get('category'):
                    raise bad(f'"{row.get("name")}" is not in the system: give its category so it can be created.', 'bad_category')
                key = tuple(variant_key(d.get(k)) for k in VARIANT)
                if key not in new_keys:
                    fields = _validate_item(d, company)
                    new_keys[key] = {'d': d, 'f': fields, 'id': None}
                item_ref = ('new', key)
                rec['new_item'] = True
            else:
                item_ref = ('id', it['id'])
                rec['item_id'] = it['id']
                rec['item'] = _label(it)
            if cost is None:
                if it is not None and Decimal(str(it['cost'] or 0)) > 0:
                    cost = Decimal(str(it['cost']))
                else:
                    raise bad('Unit cost is required (cost per unit excluding GST).', 'bad_amount')
            bt = stock.clean_batch(row.get('batch'))
            rec['batch'] = bt
            if (br, item_ref, bt) in pairs:
                raise bad(f'Same item, location and batch as row {pairs[(br, item_ref, bt)]} of this file.', 'duplicate_in_file')
            pairs[(br, item_ref, bt)] = n
            if it is not None:
                prev = db.one("SELECT ref FROM stock_ledger WHERE branch_id=:b AND item_id=:i AND txn_type='Opening stock' AND txn_date=:d AND qty=:q "
                              "AND COALESCE(batch, '')=:bt LIMIT 1", b=br, i=it['id'], d=on_date, q=qty, bt=bt or '')
                if prev:
                    rec.update(status='skipped', message=f'The same opening stock ({qty} on {on_date}) was already added at {br} ({prev["ref"]}), '
                                                         'so it is not added twice. Use another date or Edit stock if this is more stock.')
                    out.append(rec)
                    continue
                rec['on_hand'] = int(db.val('SELECT qty FROM stock_balance WHERE branch_id=:b AND item_id=:i', b=br, i=it['id']) or 0)
            rec.update(status='new' if it is None else 'ok', qty=qty, unit_cost=float(cost), value=float(money(cost * qty)), _ref=item_ref, _cost=cost)
            rec['message'] = ('New item + ' if it is None else '') + f'{qty} at {br}' + (f', batch {bt}' if bt else '') + (
                f' (adds to {rec["on_hand"]} already in the system = {rec["on_hand"] + qty})' if rec.get('on_hand') else '')
        except ApiError as e:
            rec.update(status='error', message=e.message)
        out.append(rec)
    report = _report(out, dry_run, True)
    report['value'] = float(money(sum(Decimal(str(r.get('value') or 0)) for r in out if r['status'] in ('new', 'ok'))))
    report['units'] = sum(r.get('qty') or 0 for r in out if r['status'] in ('new', 'ok'))
    if dry_run or report['errors'] or not any(r['status'] in ('new', 'ok') for r in out):
        for r in out:
            r.pop('_ref', None), r.pop('_cost', None)
        report['saved'] = False
        return report
    ref = next_no(company, 'OPN', on_date)
    while db.val('SELECT COUNT(*) FROM stock_ledger WHERE ref=:r', r=ref):      # the go-live seed wrote OPN/0001 without the series
        ref = next_no(company, 'OPN', on_date)
    by_branch = {}
    for r in out:
        if r['status'] not in ('new', 'ok'):
            continue
        kind, k = r.pop('_ref')
        cost = r.pop('_cost')
        if kind == 'new':
            nk = new_keys[k]
            if not nk['id']:
                nk['id'] = new_item(company, nk['d'], nk['f']).id
            iid = nk['id']
        else:
            iid = k
        r['item_id'] = iid
        stock.receive_cost(company, iid, r['qty'], cost)
        stock.move(company, r['location'], iid, r['qty'], 'Opening stock', ref, on_date, cost, batch=r.get('batch'))
        by_branch[r['location']] = by_branch.get(r['location'], Decimal(0)) + cost * r['qty']
    lines = []
    for br, v in sorted(by_branch.items()):
        v = money(v)
        if v:
            lines += [{'account': '1300', 'branch': br, 'debit': v}, {'account': '3000', 'branch': br, 'credit': v}]
    j = ledger.post(company, on_date, 'Opening', ref, f'Opening stock at cost ({source})', lines, skip_if_empty=True)
    audit.write('Opening stock posted', ref, new=f'{report["units"]} units, Rs {report["value"]:,.2f} at {len(by_branch)} location(s)',
                category='inventory', company=company)
    report.update(saved=True, ref=ref, journal=j.no if j else None)
    return report


def parse_date(s):
    if not s:
        return today()
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        raise bad('Give the date as YYYY-MM-DD.', 'bad_date')


# ---------------------------------------------------------------- location prices upload
def location_prices(company, filename, data):
    """-> (report, price-change rows grouped as {id, price, branches}). Rows without a location are ignored (the template lists every item)."""
    raw = read_rows(filename, data, PRICE_COLS)
    branches = {r['id'] for r in db.q('SELECT b.id FROM branches b JOIN locations l ON l.code=b.location WHERE b.company=:c AND b.active=1 AND l.active=1', c=company)}
    out, seen, groups = [], {}, {}
    for n, row in raw:
        if not str(row.get('location') or '').strip():
            continue
        rec = {'row': n, 'item': str(row.get('name') or row.get('item_code') or '')}
        try:
            code = str(row.get('item_code') or '').strip()
            it = db.one('SELECT id, name, size, class_name, subject, price, company FROM items WHERE id=:i', i=code) if code else None
            if not it or it['company'] != company:
                raise bad(f'Item code {code or "(empty)"} does not exist for this company.', 'unknown_item')
            rec.update(item=_label(it), item_id=it['id'])
            br = str(row['location']).strip().upper()
            if br not in branches:
                raise bad(f'Location {br} is not an open location of this company (see the Lists sheet).', 'unknown_branch')
            rec['location'] = br
            std = Decimal(str(it['price']))
            p = _amount(row.get('price') if row.get('price') is not None else 0, 'Location price')
            if p and p >= std:
                raise bad(f'Rs {p} is not lower than the standard price Rs {std}.', 'bad_price')
            if (it['id'], br) in seen:
                raise bad(f'Same item and location as row {seen[(it["id"], br)]}.', 'duplicate_in_file')
            seen[(it['id'], br)] = n
            cur = db.val('SELECT price FROM item_prices WHERE item_id=:i AND branch_id=:b', i=it['id'], b=br)
            new = money(p) if p else None
            if (cur is None and new is None) or (cur is not None and new is not None and Decimal(str(cur)) == new):
                rec.update(status='skipped', message='Already this price.')
            else:
                rec.update(status='ok', standard=float(std), price=float(new) if new else None,
                           message=(f'Rs {new} (Rs {std - new} below standard)' if new else 'Back to the standard price')
                           + (f'; now Rs {cur}' if cur is not None else ''))
                groups.setdefault((it['id'], float(new) if new else None), []).append(br)
        except ApiError as e:
            rec.update(status='error', message=e.message)
        out.append(rec)
    if not out:
        raise bad('No row has a location filled in.', 'empty_file')
    rows = [{'id': iid, 'price': price, 'branches': sorted(brs)} for (iid, price), brs in groups.items()]
    return _report(out, True, False), rows
