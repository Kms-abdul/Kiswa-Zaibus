/* Stock on hand by location, low-stock filter, the movement ledger of one item at one location, opening stock (typed or from
   Excel) and "Correct quantity" (a physical-count adjustment, approved within the user's adjustment limit). */
import { useState } from 'react';
import { api, download } from '../api';
import { useAuth } from '../auth';
import { day, inr, num } from '../format';
import { BulkUpload } from '../ui/BulkUpload';
import { BranchSelect, Btn, DataTable, Empty, Field, Modal, Page, Panel, Pill, Tabs, useAction, useLoad, useUrlState } from '../ui/kit';

export default function Stock() {
  const { can } = useAuth();
  const [branch, setBranch] = useUrlState<string>('branch', '');
  const [q, setQ] = useUrlState<string>('q', '');
  const [lowS, setLowS] = useUrlState<string>('low', '');
  const low = lowS === '1';
  const setLow = (v: boolean) => setLowS(v ? '1' : '');
  const [sel, setSel] = useState<any>(null);
  const [opening, setOpening] = useState(false);
  const { data, reload } = useLoad<any[]>(() => api(`/inventory/stock?branch=${branch}&q=${encodeURIComponent(q)}${low ? '&low=1' : ''}`), [branch, q, low]);
  const showCost = can('cost', 'inv');
  const total = (data || []).reduce((s, r) => s + (r.value || 0), 0);
  return (
    <Page title="Stock" sub={showCost && data ? <>Value at cost {inr(total)}</> : 'On hand, reserved for online orders, and free to sell.'}
      actions={<>{can('upload', 'inv') && showCost && <Btn onClick={() => setOpening(true)}>Opening stock</Btn>}
        {can('view', 'rep') && <Btn onClick={() => download(`/reports/stock-valuation?detail=1&format=csv`, 'stock.csv')}>Export CSV</Btn>}</>}>
      <div className="filters">
        <BranchSelect value={branch} onChange={setBranch} placeholder="All my locations" />
        <input placeholder="Item, code, barcode or ISBN" value={q} onChange={e => setQ(e.target.value)} aria-label="Search stock" />
        <label className="check"><input type="checkbox" checked={low} onChange={e => setLow(e.target.checked)} />At or below reorder level</label>
      </div>
      <Panel><DataTable rows={data} onRow={setSel} keyOf={r => r.branch_id + r.item_id} cols={[
        { key: 'name', label: 'Item', primary: true, render: r => <>{r.name} <span className="muted">{[r.size, r.class_name].filter(Boolean).join(' · ')}</span></> },
        { key: 'branch_id', label: 'Location' }, { key: 'category', label: 'Category', hideSmall: true },
        { key: 'qty', label: 'On hand', align: 'r', render: r => <b className={r.reorder_level && r.qty <= r.reorder_level ? 'warn-text' : ''}>{num(r.qty)}</b> },
        { key: 'reserved', label: 'Reserved', align: 'r', render: r => (r.reserved ? num(r.reserved) : '') },
        { key: 'free', label: 'Free', align: 'r', render: r => num(r.free) },
        { key: 'price', label: 'Price', align: 'r', hideSmall: true, render: r => inr(r.price) },
        ...(showCost ? [{ key: 'value', label: 'Value', align: 'r' as const, hideSmall: true, render: (r: any) => inr(r.value) }] : []),
        ...(can('add', 'inv') ? [{ key: 'edit', label: '', render: (r: any) => <Btn onClick={e => { e.stopPropagation(); setSel({ ...r, edit: true }); }}>Edit stock</Btn> }] : []),
      ]} empty={<Empty title={low ? 'Nothing is at or below its reorder level.' : 'No stock matches.'} hint={q ? 'Try fewer letters, the item code or the barcode.' : undefined}
        action={(q || low || branch) && <Btn onClick={() => { setQ(''); setLow(false); setBranch(''); }}>Clear filters</Btn>} />} /></Panel>
      {data && data.length > 0 && <p className="muted small">Click an item to see its movements at that location, or Edit stock to correct the quantity on hand.</p>}
      {sel && <LedgerModal row={sel} onClose={() => { setSel(null); reload(); }} />}
      {opening && <OpeningStock onClose={() => { setOpening(false); reload(); }} />}
    </Page>
  );
}

function LedgerModal({ row, onClose }: { row: any; onClose: () => void }) {
  const { can } = useAuth();
  const { branch_id: branch, item_id: item, name } = row;
  const { data, reload } = useLoad<any[]>(() => api(`/inventory/ledger?branch=${branch}&item=${item}`), [branch, item]);
  const [fix, setFix] = useState(!!row.edit);
  const [add, setAdd] = useState(false);
  const { data: bats, reload: reloadB } = useLoad<any[]>(() => api(`/inventory/batches?branch=${branch}&item=${item}`), [branch, item]);
  const again = () => { reload(); reloadB(); };
  const [chg, setChg] = useState<{ from: string | null; qty: number } | null>(null);
  const canChg = can('add', 'inv') && (bats || []).length > 0;
  const openChg = (from: string | null, want?: number) => {
    const have = (bats || []).find(b => b.batch === from)?.qty || 0;
    const first = have ? from : (bats || [])[0]?.batch ?? null;
    setChg({ from: first, qty: Math.min(want || Infinity, (bats || []).find(b => b.batch === first)?.qty || 0) }); setAdd(false); setFix(false);
  };
  return <Modal wide title={`${name} · ${branch}`} onClose={onClose}>
    <div className="row"><span>On hand <b>{num(row.qty)}</b>{row.reserved ? <> · reserved {num(row.reserved)}</> : null}</span>
      <span className="grow" />
      {can('upload', 'inv') && can('cost', 'inv') && !add && <Btn kind="pri" onClick={() => { setAdd(true); setFix(false); }}>Add opening stock</Btn>}
      {canChg && !chg && <Btn onClick={() => openChg(null)}>Change batch</Btn>}
      {can('add', 'inv') && !fix && <Btn onClick={() => { setFix(true); setAdd(false); setChg(null); }}>Correct quantity</Btn>}</div>
    {bats && bats.some(b => b.batch) && <p className="row">By batch:&nbsp;{bats.map(b => <Pill key={b.batch ?? ''} s={`${b.batch || 'No batch'}: ${num(b.qty)}`} tone={b.batch ? 'info' : undefined} />)}</p>}
    {add && <AddOpening row={row} onDone={() => { setAdd(false); again(); }} onCancel={() => setAdd(false)} />}
    {chg && bats && <ChangeBatch row={row} batches={bats} start={chg} onDone={() => { setChg(null); again(); }} onCancel={() => setChg(null)} />}
    {fix && <CorrectQty row={row} onDone={() => { setFix(false); again(); }} onCancel={() => setFix(false)} />}
    <DataTable rows={data ? [...data].reverse() : null} keyOf={r => r.created_at + r.ref} cols={[{ key: 'txn_date', label: 'Date', render: r => day(r.txn_date) }, { key: 'txn_type', label: 'Type' },
      { key: 'ref', label: 'Ref', primary: true }, { key: 'batch', label: 'Batch', render: r => (canChg && r.qty > 0 && r.txn_type !== 'Batch change'
        ? <button type="button" className="link" title="Change the batch of this stock" onClick={() => openChg(r.batch ?? null, r.qty)}>{r.batch || 'Set batch'} ✎</button>
        : r.batch || '—') }, { key: 'qty', label: 'Qty', align: 'r', render: r => (r.qty > 0 ? '+' : '') + r.qty }, { key: 'balance', label: 'Balance', align: 'r' }]} empty="No movements." />
  </Modal>;
}

function ChangeBatch({ row, batches, start, onDone, onCancel }: { row: any; batches: any[]; start: { from: string | null; qty: number }; onDone: () => void; onCancel: () => void }) {
  const [from, setFrom] = useState<string>(start.from ?? '');
  const [to, setTo] = useState('');
  const [qty, setQty] = useState(String(start.qty || ''));
  const [reason, setReason] = useState('');
  const [run, busy] = useAction();
  const have = batches.find(b => (b.batch ?? '') === from)?.qty || 0;
  const n = /^\d+$/.test(qty.trim()) ? Number(qty) : 0;
  const ok = n > 0 && n <= have && to.trim() !== from && (to.trim() || from);
  const save = async () => {
    const r = await run(() => api('/inventory/batches/change', { body: { branch: row.branch_id, item: row.item_id, from: from || null, to: to.trim() || null, qty: n, reason } }),
      () => `${n} moved from ${from || 'no batch'} to ${to.trim() || 'no batch'}.`);
    if (r) onDone();
  };
  return <div className="panel-sub">
    <div className="form grid2">
      <Field label="From batch"><select value={from} onChange={e => { setFrom(e.target.value); setQty(String(batches.find(b => (b.batch ?? '') === e.target.value)?.qty || '')); }}>
        {batches.map(b => <option key={b.batch ?? ''} value={b.batch ?? ''}>{b.batch || 'No batch'} ({num(b.qty)})</option>)}</select></Field>
      <Field label="To batch" hint="e.g. 2025-26. Leave blank for “no batch”."><input value={to} maxLength={20} onChange={e => setTo(e.target.value)} placeholder="2025-26" autoFocus /></Field>
      <Field label="Quantity" hint={`Up to ${num(have)}. On hand stays ${num(row.qty)}.`}><input inputMode="numeric" value={qty} onChange={e => setQty(e.target.value)} /></Field>
      <Field label="Reason (optional)"><input value={reason} onChange={e => setReason(e.target.value)} placeholder="e.g. old stock is the 2025-26 edition" /></Field>
    </div>
    <p className="muted small">Shown in the history below as a “Batch change” and kept in the audit trail.</p>
    <div className="row"><Btn onClick={onCancel}>Cancel</Btn><Btn kind="pri" busy={busy} disabled={!ok} onClick={save}>Change batch</Btn></div>
  </div>;
}

function AddOpening({ row, onDone, onCancel }: { row: any; onDone: () => void; onCancel: () => void }) {
  const todayIso = new Date().toISOString().slice(0, 10);
  const [date, setDate] = useState(todayIso);
  const [qty, setQty] = useState('');
  const [cost, setCost] = useState(row.cost ? String(Number(row.cost)) : '');
  const [batch, setBatch] = useState('');
  const [run, busy] = useAction();
  const n = /^\d+$/.test(qty.trim()) ? Number(qty) : 0;
  const save = async () => {
    const company = String(row.item_id).split('-')[0];
    const r = await run(() => api('/inventory/opening-stock', { body: { company, date, lines: [{ location: row.branch_id, item_code: row.item_id, qty: n, unit_cost: Number(cost), batch: batch.trim() || undefined }] } }),
      (x: any) => `Added ${n}${batch.trim() ? ` (batch ${batch.trim()})` : ''} as opening stock on ${day(date)} (${x.ref}).`);
    if (r) onDone();
  };
  return <div className="panel-sub">
    <div className="form grid2">
      <Field label="Date" hint="Today or a past date"><input type="date" value={date} max={todayIso} onChange={e => setDate(e.target.value)} /></Field>
      <Field label="Quantity to add" hint={n ? `On hand becomes ${num(row.qty + n)}` : 'Old stock not yet in the system'}>
        <input inputMode="numeric" value={qty} onChange={e => setQty(e.target.value)} autoFocus /></Field>
      <Field label="Unit cost (₹, excl. GST)" hint={n && cost ? `Value ${inr(n * Number(cost))}` : 'Purchase cost per piece'}>
        <input inputMode="decimal" value={cost} onChange={e => setCost(e.target.value)} /></Field>
      <Field label="Batch / edition" hint="e.g. 2025-26. Optional."><input value={batch} maxLength={20} onChange={e => setBatch(e.target.value)} placeholder="2026-27" /></Field>
    </div>
    <p className="muted small">Shown in the history below as “Opening stock +{n || 'N'}” on that date, and posted to stock value and the opening balance.</p>
    <div className="row"><Btn onClick={onCancel}>Cancel</Btn><Btn kind="pri" busy={busy} disabled={!n || cost === '' || Number(cost) < 0 || !date} onClick={save}>Add {n || ''} to stock</Btn></div>
  </div>;
}

function CorrectQty({ row, onDone, onCancel }: { row: any; onDone: () => void; onCancel: () => void }) {
  const [qty, setQty] = useState(String(row.qty));
  const [reason, setReason] = useState('');
  const [run, busy] = useAction();
  const diff = qty.trim() === '' ? 0 : Number(qty) - row.qty;
  const save = async () => {
    const r = await run(() => api('/inventory/adjustments', { body: { branch_id: row.branch_id, adj_type: 'Physical count', reason, lines: [{ item_id: row.item_id, counted_qty: Number(qty) }] } }),
      (x: any) => (x.status === 'Posted' ? `Stock corrected (${x.no}).` : undefined));
    if (r) onDone();
  };
  return <div className="panel-sub">
    <div className="form grid2">
      <Field label="Correct quantity on hand now" hint={diff ? `${diff > 0 ? '+' : ''}${diff} against the system` : 'Same as the system'}>
        <input inputMode="numeric" value={qty} onChange={e => setQty(e.target.value)} /></Field>
      <Field label="Reason" hint="Required. Kept in the audit trail."><input value={reason} onChange={e => setReason(e.target.value)} placeholder="e.g. counted on 10 Dec, 2 damaged pieces found" /></Field>
    </div>
    <p className="muted small">Posted as a physical-count adjustment ({row.branch_id}); above your adjustment limit it goes for approval first.</p>
    <div className="row"><Btn onClick={onCancel}>Cancel</Btn><Btn kind="pri" busy={busy} disabled={!diff || !reason.trim() || !/^\d+$/.test(qty.trim())} onClick={save}>Save correction</Btn></div>
  </div>;
}

type Line = { location: string; item_code: string; label: string; qty: string; unit_cost: string; batch: string };
const blank = (): Line => ({ location: '', item_code: '', label: '', qty: '', unit_cost: '', batch: '' });

function OpeningStock({ onClose }: { onClose: () => void }) {
  const { org } = useAuth();
  const [company, setCompany] = useState(org?.companies[0]?.code || '');
  const [date, setDate] = useState(new Date().toISOString().slice(0, 10));
  const [tab, setTab] = useState<'enter' | 'upload'>('enter');
  return <Modal wide title="Opening stock" onClose={onClose} footer={<Btn onClick={onClose}>Close</Btn>}>
    <p className="muted">Stock you already had before using this system (not received through a purchase order). It is valued at the unit cost you give
      (excluding GST), added to any purchases and sales already recorded at that location, and posted to stock and the opening balance.
      It is entered once per item and location; to change it afterwards use <b>Correct quantity</b> on that item.</p>
    <div className="form grid2">
      <Field label="Company"><select value={company} onChange={e => setCompany(e.target.value)}>{(org?.companies || []).map(c => <option key={c.code} value={c.code}>{c.name}</option>)}</select></Field>
      <Field label="Opening stock date" hint="Usually the day you start using the system"><input type="date" value={date} max={new Date().toISOString().slice(0, 10)} onChange={e => setDate(e.target.value)} /></Field>
    </div>
    <Tabs tabs={[['enter', 'Enter items'], ['upload', 'Upload Excel']]} value={tab} onChange={setTab} />
    {tab === 'enter' ? <EnterLines key={company} company={company} date={date} />
      : <BulkUpload key={company} company={company} kind="stock" url="/inventory/opening-stock/import" extra={{ date }} />}
  </Modal>;
}

function EnterLines({ company, date }: { company: string; date: string }) {
  const [lines, setLines] = useState<Line[]>([blank()]);
  const [run, busy] = useAction();
  const set = (i: number, k: keyof Line, v: string) => setLines(ls => ls.map((l, j) => (j === i ? { ...l, [k]: v } : l)));
  const total = lines.reduce((s, l) => s + (Number(l.qty) || 0) * (Number(l.unit_cost) || 0), 0);
  const ready = lines.every(l => l.location && l.item_code && /^\d+$/.test(l.qty) && Number(l.qty) > 0 && l.unit_cost !== '' && Number(l.unit_cost) >= 0);
  const post = async () => {
    const r = await run(() => api('/inventory/opening-stock', { body: { company, date, lines: lines.map(({ label, ...l }) => ({ ...l, qty: Number(l.qty), unit_cost: Number(l.unit_cost), batch: l.batch.trim() || undefined })) } }),
      (x: any) => `Opening stock posted: ${x.ref} (${num(x.units)} units, ${inr(x.value)}).`);
    if (r) setLines([blank()]);
  };
  return <>
    {lines.map((l, i) => <div key={i} className="form grid2 line-box">
      <BranchSelect value={l.location} company={company} onChange={v => set(i, 'location', v)} />
      <ItemPick company={company} value={l} onPick={(code, label) => setLines(ls => ls.map((x, j) => (j === i ? { ...x, item_code: code, label } : x)))} />
      <Field label="Quantity"><input inputMode="numeric" value={l.qty} onChange={e => set(i, 'qty', e.target.value)} /></Field>
      <Field label="Batch / edition" hint="e.g. 2025-26. Optional."><input value={l.batch} maxLength={20} onChange={e => set(i, 'batch', e.target.value)} /></Field>
      <Field label="Unit cost (₹, excl. GST)"><div className="row"><input inputMode="decimal" value={l.unit_cost} onChange={e => set(i, 'unit_cost', e.target.value)} />
        {lines.length > 1 && <button className="x" onClick={() => setLines(ls => ls.filter((_, j) => j !== i))} aria-label="Remove line">×</button>}</div></Field>
    </div>)}
    <div className="row"><Btn onClick={() => setLines(ls => [...ls, { ...blank(), location: ls[ls.length - 1]?.location || '', batch: ls[ls.length - 1]?.batch || '' }])}>+ Add item</Btn>
      <span className="muted">Total at cost {inr(total)}</span>
      <Btn kind="pri" busy={busy} disabled={!ready} onClick={post}>Post opening stock</Btn></div>
    <p className="muted small">An item that is not in the system yet: add it on the Items screen first, or use Upload Excel, which can create it.</p>
  </>;
}

function ItemPick({ company, value, onPick }: { company: string; value: Line; onPick: (code: string, label: string) => void }) {
  const [q, setQ] = useState(value.label);
  const searching = q.trim().length >= 2 && q !== value.label;
  const { data, err, loading } = useLoad<any>(() => (searching ? api(`/items?company=${company}&q=${encodeURIComponent(q)}&size=20`) : Promise.resolve(null)), [company, q]);
  const hint = value.item_code ? <span className="mono">{value.item_code}</span>
    : err ? <span className="warn-text">Search failed: {err}</span>
    : searching && !loading && data && !data.rows.length ? 'No item matches. Check the spelling, or add it on the Items screen.'
    : 'Type 2+ letters of the name, code or barcode';
  return <Field label="Item" hint={hint}>
    <div className="pick">
      <input value={q} onChange={e => { setQ(e.target.value); if (value.item_code) onPick('', ''); }} placeholder="Search item" />
      {data?.rows?.length > 0 && <ul className="pick-list">{data.rows.map((r: any) => {
        const label = [r.name, r.size, r.class_name, r.subject].filter(Boolean).join(' · ');
        return <li key={r.id}><button type="button" onClick={() => { setQ(label); onPick(r.id, label); }}><span className="mono">{r.id}</span> {label}</button></li>;
      })}</ul>}
    </div>
  </Field>;
}
