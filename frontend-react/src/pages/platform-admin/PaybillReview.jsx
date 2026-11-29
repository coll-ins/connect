import { useEffect, useState } from 'react';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import Modal from '../../components/ui/Modal';
import useAsyncData from '../../hooks/useAsyncData';
import { formatMoney } from '../../utils/money';
import './PaybillReview.css';

const STATUSES = [
  ['', 'All'], ['new', 'New'], ['unmatched', 'Unmatched'], ['ambiguous', 'Ambiguous'],
  ['conflict', 'Conflict'], ['claimed', 'Claimed'],
];
const WHY = {
  new: 'Not booked yet',
  unmatched: 'No bus has this account number',
  ambiguous: 'More than one bus has this account number',
  conflict: 'This M-Pesa code is already booked for another payment',
  claimed: 'Booked to a bus, waiting for its manager to confirm',
};
const when = (v) => new Date(v).toLocaleString('en-KE', {
  timeZone: 'Africa/Nairobi', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
});

function AssignDialog({ receipt, onClose, onDone }) {
  const [q, setQ] = useState('');
  const [buses, setBuses] = useState(null);
  const [busId, setBusId] = useState('');
  const [note, setNote] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  const search = async (event) => {
    event.preventDefault();
    setError('');
    setBusId('');
    try {
      const body = await apiRequest(`/fleet/platform/c2b/buses/?q=${encodeURIComponent(q.trim())}`, { silent: true });
      setBuses(body.results);
    } catch (e) { setError(e.message || 'Could not search. Try again.'); }
  };
  const save = async (event) => {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      await apiRequest(`/fleet/platform/c2b/${receipt.id}/assign/`, {
        method: 'POST', silent: true, body: { bus_id: Number(busId), note: note.trim() },
      });
      onDone();
    } catch (e) { setError(e.message || 'Not saved. Try again.'); }
    setSaving(false);
  };

  return (
    <Modal labelledBy="pb-assign-title" onClose={onClose}>
      <h2 id="pb-assign-title">Assign {formatMoney(receipt.amount)} to a bus</h2>
      <p className="pb-note">M-Pesa {receipt.trans_id}, account {receipt.bill_ref || 'none'}. It is booked as cash
        the bus sent in, and that company&apos;s manager still confirms it.</p>
      <form className="pb-row" onSubmit={search}>
        <label className="pb-field"><span>Fleet number</span>
          <input className="input" value={q} onChange={(e) => setQ(e.target.value)} minLength={2} maxLength={20} required autoComplete="off" />
        </label>
        <button type="submit" className="btn">Find bus</button>
      </form>
      {buses && buses.length === 0 && <p className="pb-note" role="status">No active bus matches that. Check the fleet number.</p>}
      <form onSubmit={save}>
        {buses && buses.length > 0 && (
          <fieldset className="pb-buses"><legend>Choose the bus</legend>
            {buses.map((b) => (
              <label key={b.id} className="pb-bus">
                <input type="radio" name="bus" value={b.id} checked={String(b.id) === busId} onChange={() => setBusId(String(b.id))} />
                <span><strong>{b.bus_number}</strong> {b.company}</span>
              </label>))}
          </fieldset>
        )}
        <label className="pb-field"><span>Note (optional)</span>
          <input className="input" value={note} onChange={(e) => setNote(e.target.value)} maxLength={200} />
        </label>
        {error && <p className="pb-error" role="alert">{error}</p>}
        <div className="pb-actions">
          <button type="submit" className="btn btn-primary" disabled={!busId || saving}>{saving ? 'Saving…' : 'Assign payment'}</button>
        </div>
      </form>
    </Modal>
  );
}

function ResolveDialog({ receipt, onClose, onDone }) {
  const [note, setNote] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const save = async (event) => {
    event.preventDefault();
    setSaving(true);
    setError('');
    try {
      await apiRequest(`/fleet/platform/c2b/${receipt.id}/resolve/`, {
        method: 'POST', silent: true, body: { note: note.trim() },
      });
      onDone();
    } catch (e) { setError(e.message || 'Not saved. Try again.'); }
    setSaving(false);
  };
  return (
    <Modal labelledBy="pb-resolve-title" onClose={onClose}>
      <h2 id="pb-resolve-title">Mark {formatMoney(receipt.amount)} resolved</h2>
      <p className="pb-note">M-Pesa {receipt.trans_id}, account {receipt.bill_ref || 'none'}. Nothing is booked.
        Say what happened, for example that you refunded it or it was paid by mistake.</p>
      <form onSubmit={save}>
        <label className="pb-field"><span>What happened</span>
          <input className="input" value={note} onChange={(e) => setNote(e.target.value)} minLength={3} maxLength={200} required />
        </label>
        {error && <p className="pb-error" role="alert">{error}</p>}
        <div className="pb-actions">
          <button type="submit" className="btn btn-primary" disabled={note.trim().length < 3 || saving}>{saving ? 'Saving…' : 'Mark resolved'}</button>
        </div>
      </form>
    </Modal>
  );
}

/** Paybill payments nobody could book on their own, for the platform admin. */
export default function PaybillReview() {
  const [status, setStatus] = useState('');
  const [more, setMore] = useState({ rows: [], next: null, loading: false, error: '' });
  const [dialog, setDialog] = useState(null);
  const page = useAsyncData(
    () => apiRequest(`/fleet/platform/c2b/${status ? `?status=${status}` : ''}`, { silent: true }),
    [status],
  );
  useEffect(() => { setMore({ rows: [], next: null, loading: false, error: '' }); }, [status, page.data]);

  const first = page.data;
  const rows = first ? [...first.results, ...more.rows] : [];
  const next = more.rows.length ? more.next : first?.next_before;
  const counts = first?.counts || {};
  const total = Object.values(counts).reduce((a, b) => a + b, 0);

  const loadMore = async () => {
    setMore((m) => ({ ...m, loading: true, error: '' }));
    try {
      const query = `before=${next}${status ? `&status=${status}` : ''}`;
      const body = await apiRequest(`/fleet/platform/c2b/?${query}`, { silent: true });
      setMore((m) => ({ rows: [...m.rows, ...body.results], next: body.next_before, loading: false, error: '' }));
    } catch (e) { setMore((m) => ({ ...m, loading: false, error: e.message || 'Could not load more.' })); }
  };
  const done = () => { setDialog(null); page.reload(); };

  return (
    <section className="pb" aria-labelledby="pb-title">
      <header>
        <h2 id="pb-title">Paybill payments to review</h2>
        <p className="pb-note">Payments that came in on the Paybill and are not yet with a bus&apos;s manager. Assign one
          to the right bus, or close it with a note.</p>
      </header>
      <div className="pb-filters" role="group" aria-label="Filter by status">
        {STATUSES.map(([key, label]) => (
          <button key={key || 'all'} type="button" className="btn pb-filter" aria-pressed={status === key}
            onClick={() => setStatus(key)}>
            {label} <span className="pb-count">{key ? counts[key] || 0 : total}</span>
          </button>))}
      </div>
      <AsyncPanel status={page.error ? 'error' : page.loading || !first ? 'loading' : 'ready'} onRetry={page.reload} title="Paybill payments">
        {rows.length === 0 ? (
          <p className="pb-empty" role="status">Nothing to review{status ? ` with status ${status}` : ''}. New unmatched payments appear here.</p>
        ) : (
          <div className="pb-table-wrap">
            <table className="pb-table">
              <thead><tr><th>Amount</th><th>M-Pesa code</th><th>Account</th><th>Received</th><th>Status</th><th><span className="pb-sr">Actions</span></th></tr></thead>
              <tbody>{rows.map((r) => (
                <tr key={r.id}>
                  <td data-label="Amount"><strong>{formatMoney(r.amount)}</strong></td>
                  <td data-label="M-Pesa code">{r.trans_id}</td>
                  <td data-label="Account">{r.bill_ref || '--'}</td>
                  <td data-label="Received">{when(r.created_at)}</td>
                  <td data-label="Status" className="pb-status">
                    <span className={`pb-state pb-${r.status}`}>{r.status}</span>
                    <small>{WHY[r.status]}{r.bus ? `: ${r.bus.bus_number}, ${r.bus.company}` : ''}</small>
                  </td>
                  <td className="pb-act">
                    {r.status === 'claimed' ? null : (
                      <div className="pb-actions">
                        <button type="button" className="btn btn-primary" onClick={() => setDialog({ kind: 'assign', r })}>Assign to bus</button>
                        <button type="button" className="btn" onClick={() => setDialog({ kind: 'resolve', r })}>Mark resolved</button>
                      </div>)}
                  </td>
                </tr>))}</tbody>
            </table>
          </div>
        )}
        {more.error && <p className="pb-error" role="alert">{more.error}</p>}
        {next && <button type="button" className="btn pb-more" onClick={loadMore} disabled={more.loading}>{more.loading ? 'Loading…' : 'Show older'}</button>}
      </AsyncPanel>
      {dialog?.kind === 'assign' && <AssignDialog receipt={dialog.r} onClose={() => setDialog(null)} onDone={done} />}
      {dialog?.kind === 'resolve' && <ResolveDialog receipt={dialog.r} onClose={() => setDialog(null)} onDone={done} />}
    </section>
  );
}
