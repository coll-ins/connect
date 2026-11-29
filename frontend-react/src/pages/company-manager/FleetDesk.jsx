import { useMemo, useState } from 'react';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import useAsyncData from '../../hooks/useAsyncData';
import { createIntentKeys, withIdempotencyKey } from '../../utils/idempotency';
import { formatMoney } from '../../utils/money';
import './FleetDesk.css';

const today = () => new Intl.DateTimeFormat('en-CA', { timeZone: 'Africa/Nairobi' }).format(new Date());
const time = (v) => new Date(v).toLocaleTimeString('en-KE', { timeZone: 'Africa/Nairobi', hour: '2-digit', minute: '2-digit' });
const REF = /^[A-Z0-9]{10}$/;

function Totals({ t }) {
  const items = [
    ['Seats counted', t.seats_counted],
    ['Paid in app', t.seats_paid_app],
    ['Cash seats', t.seats_cash],
    ['Expected cash', formatMoney(t.expected_cash)],
    ['Declared', formatMoney(t.declared)],
    ['Remitted today', formatMoney(t.remitted)],
    ['Outstanding, all days (counted cash included)', formatMoney(t.outstanding)],
    ['Variance', t.variance === null ? '--' : formatMoney(t.variance)],
  ];
  const off = t.variance !== null && Number(t.variance) !== 0;
  return (
    <dl className="fd-totals">
      {items.map(([label, value]) => (
        <div key={label} className={label === 'Variance' && off ? 'fd-total fd-off' : 'fd-total'}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}

function Remittance({ r, canDecide, onDecide }) {
  return (
    <li className="fd-remit">
      <span><strong>{formatMoney(r.amount)}</strong> {r.mpesa_ref ? `M-Pesa ${r.mpesa_ref}` : 'Cash handed over'}</span>
      <span className={`fd-state fd-${r.status}`}>{r.status === 'claimed' ? 'Waiting for you' : 'Confirmed'}</span>
      {canDecide && r.status === 'claimed' && (
        <span className="fd-actions">
          <button type="button" className="btn btn-primary" onClick={() => onDecide(r.id, 'confirm')}>Confirm received</button>
          <button type="button" className="btn" onClick={() => onDecide(r.id, 'reject')}>Reject</button>
        </span>
      )}
    </li>
  );
}

/** One bus's day. The manager also confirms money; the auditor (readOnly) only looks. */
export default function FleetDesk({ readOnly = false }) {
  const [fleet, setFleet] = useState('');
  const [day, setDay] = useState(today());
  const [query, setQuery] = useState(null);
  const [error, setError] = useState('');
  const desk = useAsyncData(
    () => (query
      ? apiRequest(`/fleet/desk/?fleet=${encodeURIComponent(query.fleet)}&date=${query.day}`, { silent: true })
        .catch((e) => { if (e.status === 404) return { notFound: true }; throw e; })
      : Promise.resolve(null)),
    [query],
  );
  const waiting = useAsyncData(() => apiRequest('/fleet/remittances/', { silent: true }), []);
  const [mark, setMark] = useState({ amount: '', ref: '' });
  const [saving, setSaving] = useState(false);
  const keys = useMemo(() => createIntentKeys(), []);

  const open = (event) => {
    event.preventDefault();
    if (!/^[A-Za-z0-9 -]{1,20}$/.test(fleet.trim())) {
      setError('Type the fleet number as painted on the bus, for example KBE 465S.');
      return;
    }
    setError('');
    setQuery({ fleet: fleet.trim(), day });
  };

  const refresh = () => { desk.reload(); waiting.reload(); };
  const decide = async (id, what) => {
    setError('');
    try {
      await apiRequest(`/fleet/remittance/${id}/${what}/`, { method: 'POST', body: {}, silent: true });
      refresh();
    } catch (e) { setError(e.message || 'Could not save that decision. Try again.'); }
  };
  const markReceived = async (event) => {
    event.preventDefault();
    const ref = mark.ref.trim().toUpperCase();
    if (ref && !REF.test(ref)) { setError('An M-Pesa code is 10 capital letters and digits, or leave it empty for cash.'); return; }
    setError('');
    setSaving(true);
    try {
      const key = keys.keyFor(`${query.fleet}|${mark.amount.trim()}|${ref}`);
      await apiRequest('/fleet/remittance/mark-received/', {
        method: 'POST', silent: true,
        body: withIdempotencyKey({ fleet_number: query.fleet, amount: mark.amount, mpesa_ref: ref }, key),
      });
      keys.clear();
      setMark({ amount: '', ref: '' });
      refresh();
    } catch (e) { setError(e.message || 'Not saved. Check the amount.'); }
    setSaving(false);
  };

  const d = desk.data;
  const claims = waiting.data?.remittances || [];
  return (
    <div className="fd">
      <header className="fd-head">
        <h1>Fleet desk</h1>
        <p>Type a fleet number to see that bus&apos;s day. Cash comes from the conductor&apos;s seat count, never from a guess.</p>
      </header>
      <form className="fd-form" onSubmit={open}>
        <label className="fd-field"><span>Fleet number</span>
          <input className="input" value={fleet} onChange={(e) => setFleet(e.target.value)} autoComplete="off" required maxLength={20} />
        </label>
        <label className="fd-field"><span>Day</span>
          <input className="input" type="date" value={day} onChange={(e) => setDay(e.target.value)} required />
        </label>
        <button type="submit" className="btn btn-primary">Show day</button>
      </form>
      {error && <p className="fd-error" role="alert">{error}</p>}

      {!readOnly && claims.length > 0 && (
        <section aria-labelledby="fd-waiting"><h2 id="fd-waiting">Waiting for you</h2>
          <ul className="fd-list">{claims.map((r) => (
            <li key={r.id} className="fd-remit"><span><strong>{r.fleet_number}</strong> {formatMoney(r.amount)} M-Pesa {r.mpesa_ref}</span>
              <span className="fd-actions">
                <button type="button" className="btn btn-primary" onClick={() => decide(r.id, 'confirm')}>Confirm received</button>
                <button type="button" className="btn" onClick={() => decide(r.id, 'reject')}>Reject</button>
              </span></li>))}</ul>
        </section>
      )}

      {query && (
        <AsyncPanel status={desk.error ? 'error' : desk.loading || !d ? 'loading' : 'ready'} onRetry={desk.reload} title="the fleet desk">
          {d?.notFound && (
            <p className="fd-note" role="status">No bus with fleet number {query.fleet} in your company. Check the number painted on the bus.</p>
          )}
          {d && !d.notFound && (
            <>
              <h2>{d.bus.fleet_number}, {d.date}</h2>
              <Totals t={d.totals} />
              {d.totals.trips_uncounted > 0 && <p className="fd-note">{d.totals.trips_uncounted} trip(s) not counted yet: no cash is expected for them.</p>}
              <div className="fd-table-wrap">
                <table className="fd-table">
                  <thead><tr><th>Trip</th><th>Counted</th><th>Paid in app</th><th>Refunded</th><th>Cash seats</th><th>Average fare</th><th>Expected cash</th></tr></thead>
                  <tbody>
                    {d.trips.length === 0 && <tr className="fd-empty"><td colSpan="7">No trips for this bus on this day.</td></tr>}
                    {d.trips.map((t) => (
                      <tr key={t.trip_id}>
                        <td className="fd-trip"><span className="fd-route" title={t.route}>{t.route}</span>
                          <small>{time(t.departure_at)}, {t.cancelled ? 'cancelled after counting' : t.status}</small></td>
                        <td data-label="Counted">{t.uncounted ? 'Not counted' : t.seats_counted}</td>
                        <td data-label="Paid in app">{t.seats_paid_app}{t.seats_paid_ussd > 0 && <small>{t.seats_paid_ussd} by USSD</small>}</td>
                        <td data-label="Refunded">{t.seats_refunded}</td>
                        <td data-label="Cash seats">{t.seats_cash ?? '--'}{t.paid_exceeds_count && <small>More paid than counted: recount</small>}
                          {!t.uncounted && t.seats_cash !== t.cash_recorded_seats && <small>{t.cash_recorded_seats} cash recorded in system</small>}</td>
                        <td data-label="Average fare">{formatMoney(t.avg_fare)}</td>
                        <td data-label="Expected cash">{formatMoney(t.expected_cash)}</td>
                      </tr>))}
                  </tbody>
                </table>
              </div>
              <p className="fd-note">Stop fares set cash expected only. What passengers pay online is still the route price.</p>
              {d.trips.some((t) => t.ussd_payments?.length > 0) && (
                <section aria-labelledby="fd-ussd"><h2 id="fd-ussd">Paid by USSD</h2>
                  <p className="fd-note">Confirmed by M-Pesa. These seats are already paid, so the conductor is not expected to hold their cash.</p>
                  <div className="fd-spots">{d.trips.filter((t) => t.ussd_payments?.length > 0).map((t) => (
                    <div key={t.trip_id} className="fd-spot">
                      <h3 title={t.route}>{t.route}, {time(t.departure_at)}</h3>
                      <ul className="fd-list">{t.ussd_payments.map((u) => (
                        <li key={u.id} className="fd-remit">
                          <span><strong>{u.seats} {u.seats === 1 ? 'seat' : 'seats'}</strong> {u.from} to {u.to}</span>
                          <span>{formatMoney(u.fare)} fare, {formatMoney(u.fee)} fee</span>
                          <small>M-Pesa {u.receipt || 'code not recorded'}, phone ending {u.phone_end}</small>
                        </li>))}</ul>
                    </div>))}</div></section>)}
              {d.trips.some((t) => t.spot_checks.length > 0) && (
                <section aria-labelledby="fd-spot"><h2 id="fd-spot">Spot-checks</h2>
<div className="fd-spots">{d.trips.filter((t) => t.spot_checks.length > 0).map((t) => (
                    <div key={t.trip_id} className="fd-spot">
                      <h3 title={t.route}>{t.route}, {time(t.departure_at)}</h3>
                      <ul className="fd-list">{t.spot_checks.map((s) => (
                        <li key={s.at} className="fd-remit"><span>Operator counted {s.counted}, conductor {s.conductor_count ?? 'none'}</span>
                          {s.note && <small>{s.note}</small>}</li>))}</ul>
                    </div>))}</div></section>)}
              <section aria-labelledby="fd-shifts"><h2 id="fd-shifts">Declared</h2>
                {d.shifts.length === 0 ? <p className="fd-note">No shift opened this day.</p> : (
                  <ul className="fd-list">{d.shifts.map((s) => (
                    <li key={s.id} className="fd-remit"><span>{time(s.opened_at)} to {s.closed_at ? time(s.closed_at) : 'still open'}</span>
                      <strong>{s.declared === null ? 'Not declared' : formatMoney(s.declared)}</strong></li>))}</ul>)}
              </section>
              <section aria-labelledby="fd-remits"><h2 id="fd-remits">Remitted</h2>
                {d.remittances.length === 0 ? <p className="fd-note">Nothing remitted today.</p> : (
                  <ul className="fd-list">{d.remittances.map((r) => <Remittance key={r.id} r={r} canDecide={!readOnly} onDecide={decide} />)}</ul>)}
                {!readOnly && (
                  <form className="fd-form" onSubmit={markReceived}>
                    <label className="fd-field"><span>Amount received (KES)</span>
                      <input className="input" inputMode="decimal" value={mark.amount} required onChange={(e) => setMark({ ...mark, amount: e.target.value })} /></label>
                    <label className="fd-field"><span>M-Pesa code, if any</span>
                      <input className="input" value={mark.ref} maxLength={10} onChange={(e) => setMark({ ...mark, ref: e.target.value })} /></label>
                    <button type="submit" className="btn" disabled={saving}>{saving ? 'Saving...' : 'Mark received'}</button>
                  </form>)}
              </section>
            </>
          )}
        </AsyncPanel>
      )}
    </div>
  );
}
