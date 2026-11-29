import { useState } from 'react';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import useAsyncData from '../../hooks/useAsyncData';
import { formatMoney } from '../../utils/money';
import './ConductorCash.css';

const time = (v) => new Date(v).toLocaleTimeString('en-KE', { timeZone: 'Africa/Nairobi', hour: '2-digit', minute: '2-digit' });
const REF = /^[A-Z0-9]{10}$/;

function CountRow({ trip, onDone, onError }) {
  const [seats, setSeats] = useState('');
  const [from, setFrom] = useState('');
  const [to, setTo] = useState('');
  const [busy, setBusy] = useState(false);
  const same = trip.counts.find((c) => String(c.from_stage_id ?? '') === from && String(c.to_stage_id ?? '') === to);

  const submit = async (event) => {
    event.preventDefault();
    const n = Number(seats);
    if (!Number.isInteger(n) || n < 1 || n > 60) { onError('Seats must be a whole number from 1 to 60.'); return; }
    if (Boolean(from) !== Boolean(to)) { onError('Pick both stops, or neither.'); return; }
    setBusy(true);
    onError('');
    try {
      await apiRequest('/fleet/shift/count/', { method: 'POST', silent: true, body: {
        trip_id: trip.id, seats: n, from_stage_id: from ? Number(from) : null, to_stage_id: to ? Number(to) : null,
        corrects_id: same ? same.id : null,
      } });
      setSeats('');
      onDone();
    } catch (e) { onError(e.message || 'Count not saved. Try again.'); } finally { setBusy(false); }
  };

  return (
    <li className="cc-trip">
      <div><strong>{trip.route}</strong><span>{time(trip.departure_at)}, {trip.status}</span></div>
      {trip.counts.length > 0 && <p className="cc-counted">Counted: {trip.counts.map((c) => c.seats).join(' + ')} seats</p>}
      {trip.countable ? (
        <form className="cc-form" onSubmit={submit}>
          <label className="cc-field"><span>{same ? 'Corrected seats' : 'Seats on the bus'}</span>
            <input className="input" inputMode="numeric" value={seats} onChange={(e) => setSeats(e.target.value)} required /></label>
          {trip.stops.length > 1 && (<>
            <label className="cc-field"><span>From stop</span>
              <select className="input" value={from} onChange={(e) => setFrom(e.target.value)}>
                <option value="">Whole route</option>{trip.stops.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select></label>
            <label className="cc-field"><span>To stop</span>
              <select className="input" value={to} onChange={(e) => setTo(e.target.value)}>
                <option value="">Whole route</option>{trip.stops.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}</select></label>
          </>)}
          <button type="submit" className="btn btn-primary" disabled={busy}>{busy ? 'Saving…' : same ? 'Correct count' : 'Save count'}</button>
        </form>
      ) : <p className="cc-counted">Count seats once the trip is boarding.</p>}
    </li>
  );
}

/** The conductor's cash day: count seats per trip, declare at shift close, remit by M-Pesa. */
export default function ConductorCash() {
  const { data, error, loading, reload } = useAsyncData(() => apiRequest('/fleet/shift/', { silent: true }), []);
  const [formError, setFormError] = useState('');
  const [amount, setAmount] = useState('');
  const [remit, setRemit] = useState({ amount: '', ref: '' });
  const [note, setNote] = useState('');

  const post = async (path, body, done) => {
    setFormError(''); setNote('');
    try { await apiRequest(path, { method: 'POST', body, silent: true }); setNote(done); reload(); return true; }
    catch (e) { setFormError(e.message || 'Not saved. Check the numbers and try again.'); return false; }
  };
  const declare = (event) => {
    event.preventDefault();
    const shift = data.shift;
    post('/fleet/shift/close/', { amount, correct: Boolean(shift && shift.declared !== null) }, 'Declared. Your shift is closed.')
      .then((ok) => ok && setAmount(''));
  };
  const sendRemit = (event) => {
    event.preventDefault();
    const ref = remit.ref.trim().toUpperCase();
    if (!REF.test(ref)) { setFormError('The M-Pesa code is 10 capital letters and digits, as in the SMS.'); return; }
    post('/fleet/remit/', { amount: remit.amount, mpesa_ref: ref }, 'Sent to your manager to confirm.')
      .then((ok) => ok && setRemit({ amount: '', ref: '' }));
  };

  const status = error ? 'error' : loading || !data ? 'loading' : 'ready';
  return (
    <div className="cc">
      <AsyncPanel status={status} onRetry={reload} title="your cash day">
        {data && !data.fleet_number && <p className="cc-lead">Your account is not linked to a bus yet. Ask your manager to set your fleet number.</p>}
        {data && data.fleet_number && (<>
          <section className="cc-owe" aria-label="Cash you owe">
            <span>Cash you owe, {data.fleet_number} (declared or counted, not yet confirmed)</span>
            <strong>{formatMoney(data.outstanding)}</strong>
            {data.gate.blocked && <p role="alert">Over the limit of {formatMoney(data.gate.limit)}: you cannot join the stage queue until your manager confirms a remittance.</p>}
          </section>
          <section aria-labelledby="cc-count"><h2 id="cc-count">Count seats</h2>
            <p className="cc-lead">Count the people on board at each trip. The system takes off the seats already paid in the app.</p>
            {data.trips.length === 0 ? <p className="cc-lead">No trips on your bus today.</p> : (
              <ul className="cc-list">{data.trips.map((t) => <CountRow key={t.id} trip={t} onDone={reload} onError={setFormError} />)}</ul>)}
          </section>
          <section aria-labelledby="cc-declare"><h2 id="cc-declare">Declare cash and close shift</h2>
            {data.shift && data.shift.declared !== null && <p className="cc-lead">Declared {formatMoney(data.shift.declared)}. Enter a new amount only to correct it.</p>}
            <form className="cc-form" onSubmit={declare}>
              <label className="cc-field"><span>Cash in hand (KES)</span>
                <input className="input" inputMode="decimal" value={amount} onChange={(e) => setAmount(e.target.value)} required /></label>
              <button type="submit" className="btn btn-primary">Declare cash</button>
            </form>
          </section>
          <section aria-labelledby="cc-remit"><h2 id="cc-remit">Remit by M-Pesa</h2>
            {data.paybill ? (<>
              <p className="cc-lead">Pay the cash in by M-Pesa Paybill. The account is your fleet number, so the payment finds your bus.</p>
              <dl className="cc-paybill">
                <div><dt>Business number</dt><dd>{data.paybill.paybill}</dd></div>
                <div><dt>Account number</dt><dd>{data.paybill.account}</dd></div>
              </dl>
              <p className="cc-lead">If it does not show under your payments in a few minutes, enter the M-Pesa code you received.</p>
            </>) : (
              <p className="cc-lead">Send the money to your company, write <strong>{data.pay_reference}</strong> as the reference, then enter the M-Pesa code you received.</p>
            )}
            <form className="cc-form" onSubmit={sendRemit}>
              <label className="cc-field"><span>Amount sent (KES)</span>
                <input className="input" inputMode="decimal" value={remit.amount} onChange={(e) => setRemit({ ...remit, amount: e.target.value })} required /></label>
              <label className="cc-field"><span>M-Pesa code</span>
                <input className="input" value={remit.ref} maxLength={10} autoCapitalize="characters" onChange={(e) => setRemit({ ...remit, ref: e.target.value })} required /></label>
              <button type="submit" className="btn btn-primary">Send code</button>
            </form>
            {data.remittances.length > 0 && (
              <ul className="cc-list">{data.remittances.map((r) => (
                <li key={r.id} className="cc-trip"><strong>{formatMoney(r.amount)}</strong><span>{r.mpesa_ref || 'Cash'}: {r.status === 'claimed' ? 'waiting for your manager' : r.status}</span></li>))}</ul>)}
          </section>
          {formError && <p className="cc-error" role="alert">{formError}</p>}
          {note && <p role="status" className="cc-lead">{note}</p>}
        </>)}
      </AsyncPanel>
    </div>
  );
}
