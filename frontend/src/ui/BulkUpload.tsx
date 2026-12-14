/* Excel bulk upload in three steps: download the template, check the filled file (nothing saved, a verdict per row),
   then import (saved only when no row is in error). Used for the item master and for opening stock. */
import { ReactNode, useRef, useState } from 'react';
import { api, download } from '../api';
import { inr, num } from '../format';
import { Btn, DataTable, Pill, useAction } from './kit';

const TONE: Record<string, string> = { new: 'ok', ok: 'ok', skipped: '', error: 'bad' };
const WORD: Record<string, string> = { new: 'New', ok: 'Ready', skipped: 'Skipped', error: 'Error' };

export function BulkUpload({ company, kind, url, extra, children, onDone }: {
  company: string; kind: 'items' | 'stock' | 'prices'; url: string; extra?: Record<string, string>; children?: ReactNode; onDone?: () => void;
}) {
  const file = useRef<HTMLInputElement>(null);
  const [name, setName] = useState('');
  const [rep, setRep] = useState<any>(null);
  const [only, setOnly] = useState<'all' | 'error'>('all');
  const [run, busy] = useAction();
  const send = async (dry: boolean) => {
    const f = file.current?.files?.[0];
    if (!f) return;
    const fd = new FormData();
    fd.append('file', f); fd.append('company', company); fd.append('dry_run', dry ? '1' : '0');
    Object.entries(extra || {}).forEach(([k, v]) => v && fd.append(k, v));
    const r = await run(() => api(url, { form: fd }), (x: any) => (dry ? undefined
      : !x.saved ? 'Nothing was saved.' : kind === 'items' ? `${x.ok} item(s) added.` : kind === 'stock' ? `Opening stock posted: ${x.ref}.`
      : x.approval?.no ? `Sent for approval (${x.approval.no}). The prices apply once approved.` : 'Location prices applied.'));
    if (r) { setRep(r); setOnly(r.errors ? 'error' : 'all'); if (!dry && r.saved) onDone?.(); }
  };
  const rows = (rep?.rows || []).filter((r: any) => only === 'all' || r.status === 'error');
  return (
    <div className="bulk">
      <ol className="steps">
        <li><b>Download the template</b> for this company. It has dropdowns for categories, schools{kind === 'stock' ? ', locations' : ''} and units, and notes on every column.
          <div><Btn onClick={() => download(`/items/template?company=${company}&kind=${kind}`, `${company}-${{ items: 'items', stock: 'opening-stock', prices: 'location-prices' }[kind]}-template.xlsx`)}>Download Excel template</Btn></div></li>
        <li><b>Fill it in Excel</b>, {kind === 'items' ? 'one row per item' : kind === 'stock' ? 'one row per item at each location' : 'the location and its price on the rows you need (the template lists every item)'}, and save it.</li>
        <li><b>Choose the file and check it.</b> Nothing is saved until every row is correct.
          {children}
          <div className="row">
            <input ref={file} type="file" accept=".xlsx,.csv" aria-label="Filled template" onChange={e => { setName(e.target.files?.[0]?.name || ''); setRep(null); }} />
            <Btn busy={busy} disabled={!name} onClick={() => send(true)}>Check file</Btn>
            <Btn kind="pri" busy={busy} disabled={!rep || rep.dry_run === false || rep.errors > 0 || !rep.ok} onClick={() => send(false)}>
              {kind === 'items' ? `Import ${rep?.ok || ''} item(s)` : kind === 'stock' ? 'Post opening stock' : 'Send for approval'}</Btn>
          </div></li>
      </ol>
      {rep && <>
        <p className={rep.errors ? 'warn-text' : ''}>
          {rep.saved ? <b>Saved. </b> : rep.dry_run ? 'Checked, nothing saved yet. ' : 'Nothing was saved. '}
          {num(rep.total)} row(s): {num(rep.ok)} {rep.saved ? 'saved' : 'ready'}, {num(rep.skipped)} skipped (already there), {num(rep.errors)} with errors.
          {kind === 'stock' && rep.units ? <> {num(rep.units)} units worth {inr(rep.value)} at cost.</> : null}
          {rep.errors > 0 && ' Fix the rows in error in Excel, save, and check again.'}
          {rep.ref && <> Reference <span className="mono">{rep.ref}</span>{rep.journal && <>, journal <span className="mono">{rep.journal}</span></>}.</>}
        </p>
        {rep.errors > 0 && <label className="check"><input type="checkbox" checked={only === 'error'} onChange={e => setOnly(e.target.checked ? 'error' : 'all')} />Show only rows with errors</label>}
        <DataTable rows={rows} keyOf={(r: any) => String(r.row)} cols={[
          { key: 'row', label: 'Row', align: 'r' },
          { key: 'item', label: 'Item', primary: true, render: (r: any) => <>{r.item} {r.item_id && <span className="muted mono">{r.item_id}</span>}</> },
          ...(kind === 'prices' ? [{ key: 'location', label: 'Location' }] : []),
          ...(kind === 'stock' ? [{ key: 'location', label: 'Location' }, { key: 'qty', label: 'Qty', align: 'r' as const },
            { key: 'value', label: 'Value', align: 'r' as const, render: (r: any) => (r.value != null ? inr(r.value) : '') }] : []),
          { key: 'status', label: 'Result', render: (r: any) => <Pill s={WORD[r.status] || r.status} tone={TONE[r.status]} /> },
          { key: 'message', label: 'Details' },
        ]} empty="No rows." />
      </>}
    </div>
  );
}
