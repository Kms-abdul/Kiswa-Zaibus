"""Stock movements. Every change to on-hand quantity goes through move(); it locks the balance row, refuses
negative stock (unless explicitly allowed) and writes the stock ledger, so stock_balance always equals the sum of
the ledger. Costing is moving average per company (receive_cost).

Batches (edition / year, e.g. 2026-27): named batch quantities are kept in stock_batches; stock without a batch is
stock_balance.qty minus the named batches. Stock coming in with a batch is added to it. Stock going out takes the batch
asked for, or, when none is asked for, the stock without a batch first and then the oldest batches."""
import re
from decimal import Decimal

from .. import db
from ..errors import conflict
from ..models import Item, StockBalance, StockBatch, StockLedger
from .common import user_id


def on_hand(branch_id, item_id, lock=False):
    sql = 'SELECT qty, reserved FROM stock_balance WHERE branch_id=:b AND item_id=:i' + (' FOR UPDATE' if lock else '')
    r = db.one(sql, b=branch_id, i=item_id)
    return (r['qty'], r['reserved']) if r else (0, 0)


def available(branch_id, item_id):
    q, r = on_hand(branch_id, item_id)
    return q - r


def clean_batch(v):
    """'2026-27', ' 2026-27 ed.2 ' -> trimmed, max 20; empty -> None."""
    v = re.sub(r'\s+', ' ', str(v or '')).strip()
    if len(v) > 20:
        raise conflict('A batch can be at most 20 characters (e.g. 2026-27).', 'bad_batch')
    return v or None


def batches(branch_id, item_id):
    """[{batch, qty}] at a location, oldest first, with the stock that has no batch as batch None (only when there is some)."""
    total = on_hand(branch_id, item_id)[0]
    rows = db.q('SELECT batch, qty FROM stock_batches WHERE branch_id=:b AND item_id=:i AND qty<>0 ORDER BY first_in, batch', b=branch_id, i=item_id)
    out = [{'batch': r['batch'], 'qty': int(r['qty'])} for r in rows]
    rest = total - sum(r['qty'] for r in out)
    if rest > 0:
        out.insert(0, {'batch': None, 'qty': rest})
    return out


def move(company, branch_id, item_id, qty, txn_type, ref, date, unit_cost, *, allow_negative=False, respect_reserved=False, batch=None, any_batch=True):
    """Add (qty > 0) or remove (qty < 0) stock. Raises negative_stock when there is not enough.
    batch: the batch coming in / going out. Going out with no batch and any_batch=True takes the stock without a batch
    first, then the oldest batches; with any_batch=False it takes only stock without a batch. Returns [(batch, qty)]."""
    if not qty:
        return []
    batch = clean_batch(batch)
    s = db.session()
    bal = s.get(StockBalance, (branch_id, item_id), with_for_update=True)
    if bal is None:
        bal = StockBalance(branch_id=branch_id, item_id=item_id, qty=0, reserved=0)
        s.add(bal)
        s.flush()
    free = bal.qty - (bal.reserved if respect_reserved else 0)
    if qty < 0 and not allow_negative and free + qty < 0:
        it = s.get(Item, item_id)
        name = it.name if it else item_id
        extra = f' ({bal.reserved} reserved for online orders)' if respect_reserved and bal.reserved else ''
        raise conflict(f'Not enough stock of {name} at {branch_id}: {free} available{extra}, {-qty} needed. Negative stock is blocked.',
                       'negative_stock', item=item_id, available=free)
    parts = _batch_parts(branch_id, item_id, qty, batch, any_batch, bal.qty, allow_negative, date)
    bal.qty += qty
    for b_, q_ in parts:
        s.add(StockLedger(company=company, branch_id=branch_id, item_id=item_id, txn_date=date, qty=q_, unit_cost=Decimal(str(unit_cost or 0)),
                          txn_type=txn_type, ref=ref, batch=b_, created_by=user_id()))
    return parts


def _batch_parts(branch_id, item_id, qty, batch, any_batch, total_before, allow_negative, date):
    """Update stock_batches for one movement and return its [(batch, qty)] parts (batch None = stock without a batch)."""
    s = db.session()

    def row(b_):
        r = s.get(StockBatch, (branch_id, item_id, b_), with_for_update=True)
        if r is None:
            r = StockBatch(branch_id=branch_id, item_id=item_id, batch=b_, qty=0, first_in=date)
            s.add(r)
            s.flush()
        return r
    if qty > 0:
        if batch:
            row(batch).qty += qty
        return [(batch, qty)]
    need = -qty
    named = s.query(StockBatch).filter_by(branch_id=branch_id, item_id=item_id).with_for_update().order_by(StockBatch.first_in, StockBatch.batch).all()
    free_unbatched = max(0, total_before - sum(max(0, r.qty) for r in named))
    if batch:
        r = row(batch)
        if r.qty < need and not allow_negative:
            it = s.get(Item, item_id)
            raise conflict(f'Only {max(0, r.qty)} of {it.name if it else item_id} in batch {batch} at {branch_id}; {need} needed. Choose another batch.',
                           'batch_short', item=item_id, batch=batch, available=max(0, r.qty))
        r.qty -= need
        return [(batch, -need)]
    parts = []
    take = min(need, free_unbatched)
    if take:
        parts.append((None, -take))
        need -= take
    if any_batch:
        for r in named:
            if not need:
                break
            t = min(need, max(0, r.qty))
            if t:
                r.qty -= t
                parts.append((r.batch, -t))
                need -= t
    if need:                                   # only with allow_negative (or any_batch=False): the shortfall has no batch
        parts.append((None, -need))
    return parts


def reserve(branch_id, item_id, qty):
    """Hold stock for an online order (qty > 0) or release the hold (qty < 0)."""
    s = db.session()
    bal = s.get(StockBalance, (branch_id, item_id), with_for_update=True)
    if bal is None:
        bal = StockBalance(branch_id=branch_id, item_id=item_id, qty=0, reserved=0)
        s.add(bal)
    if qty > 0 and bal.qty - bal.reserved < qty:
        raise conflict(f'Only {bal.qty - bal.reserved} of {item_id} are free at the warehouse.', 'insufficient_stock', item=item_id)
    bal.reserved = max(0, bal.reserved + qty)


def company_qty(company, item_id):
    return int(db.val('''SELECT COALESCE(SUM(s.qty),0) FROM stock_balance s JOIN branches b ON b.id=s.branch_id
                         WHERE b.company=:c AND s.item_id=:i''', c=company, i=item_id) or 0)


def receive_cost(company, item_id, qty_in, landed_rate):
    """Moving-average cost after receiving qty_in at landed_rate (call BEFORE moving the stock in)."""
    it = db.session().get(Item, item_id, with_for_update=True)
    old_qty = max(0, company_qty(company, item_id))
    old_cost = Decimal(str(it.cost or 0))
    new = (old_cost * old_qty + Decimal(str(landed_rate)) * qty_in) / (old_qty + qty_in) if (old_qty + qty_in) else Decimal(str(landed_rate))
    it.cost = new.quantize(Decimal('0.0001'))
    return it.cost


def change_batch(company, branch_id, item_id, from_batch, to_batch, qty, ref, date, unit_cost):
    """Move qty of stock from one batch to another at a location (e.g. old stock without a batch -> 2025-26). The quantity
    on hand does not change; the ledger gets a -qty / +qty pair of type 'Batch change' so the history shows it."""
    from_batch, to_batch = clean_batch(from_batch), clean_batch(to_batch)
    if from_batch == to_batch:
        raise conflict('Choose a different batch to move the stock to.', 'same_batch')
    s = db.session()
    bal = s.get(StockBalance, (branch_id, item_id), with_for_update=True)
    have = next((b['qty'] for b in batches(branch_id, item_id) if b['batch'] == from_batch), 0)
    if not bal or qty < 1 or qty > have:
        raise conflict(f'Only {have} in {from_batch or "no batch"} here; move between 1 and {have}.', 'batch_short', available=have)

    def row(b_):
        r = s.get(StockBatch, (branch_id, item_id, b_), with_for_update=True)
        if r is None:
            r = StockBatch(branch_id=branch_id, item_id=item_id, batch=b_, qty=0, first_in=date)
            s.add(r)
            s.flush()
        return r
    if from_batch:
        row(from_batch).qty -= qty
    if to_batch:
        row(to_batch).qty += qty
    for b_, q_ in ((from_batch, -qty), (to_batch, qty)):
        s.add(StockLedger(company=company, branch_id=branch_id, item_id=item_id, txn_date=date, qty=q_, unit_cost=Decimal(str(unit_cost or 0)),
                          txn_type='Batch change', ref=ref, batch=b_, created_by=user_id()))
    s.flush()
