"""Cash drawer carry-forward: the next shift opens with what was counted at the last close less what was handed to the
Outdoor Clerk after it; the handover form sees the cash and the notes left."""
import json

from conftest import as_user, ok, sql

DIRECTOR, CASHIER = 'KZ-HO-001', 'KZ-MSA-021'


def test_drawer_carries_closing_cash_less_handover(app):
    # yesterday: Rs 10,000 collected and counted at close (20 x 500 for Kiswa)
    sql("""INSERT INTO cash_shifts (no, location, user_id, shift_date, opened_at, closed_at, status, opening, figures, denominations)
           VALUES ('SH-T-DRAWER', 'MSA', 'KZ-MSA-021', CURDATE(), NOW() - INTERVAL 10 HOUR, NOW(), 'Closed', %s, %s, %s)""",
        json.dumps({'KG': 0, 'ZE': 0}), json.dumps({'KG': {'counted': 10000}, 'ZE': {'counted': 0}}),
        json.dumps({'KG': {'500': 20}, 'ZE': {}}))
    hq = as_user(app, DIRECTOR)
    d = ok(hq.get('/api/cash/drawer?location=MSA'))
    if d['KG']['shift_open']:
        sql("UPDATE cash_shifts SET status='Closed', closed_at=NOW() - INTERVAL 2 MINUTE WHERE location='MSA' AND status='Open'")
        d = ok(hq.get('/api/cash/drawer?location=MSA'))
    assert d['KG']['last_shift'] == 'SH-T-DRAWER' and d['KG']['carry'] == 10000 and d['KG']['notes'] == {'500': 20}

    # the day's cash is in the books (Dr Cash in hand at the counter)
    with app.test_request_context():
        from kz import db
        from kz.services import ledger
        from kz.services.common import today
        ledger.post('KG', today(), 'Opening', 'T-DRAWER', 'test cash', [{'account': '1100', 'branch': 'KG-MSA', 'debit': 10000},
                                                                      {'account': '3000', 'branch': 'KG-MSA', 'credit': 10000}], force=True)
        db.session().commit()
    # Rs 5,000 handed to the clerk after closing
    clerk = sql("SELECT id FROM users WHERE main_role='Outdoor Clerk' AND status='Active' LIMIT 1")[0]['id']
    ok(hq.post('/api/cash/handovers', json={'branch_id': 'KG-MSA', 'clerk_id': clerk, 'amount': 5000, 'denominations': {'500': 10}}), 201)
    d = ok(hq.get('/api/cash/drawer?branch=KG-MSA'))
    assert d['KG']['carry'] == 5000 and d['KG']['handed_after_close'] == 5000 and d['KG']['notes'] == {'500': 10}
    assert d['KG']['now'] == 5000                                       # no shift open: the drawer holds the carry

    c = as_user(app, CASHIER)                                            # the cashier opening the next shift sees it too
    assert ok(c.get('/api/cash/drawer?location=MSA'))['KG']['carry'] == 5000
    assert c.get('/api/cash/drawer?location=KPH').status_code == 403
