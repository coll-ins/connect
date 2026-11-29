import { useEffect, useState } from 'react';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import useAsyncData from '../../hooks/useAsyncData';
import './QueueSetup.css';

const NUMBERS = [
  ['reserve_km', 'Reserve from up to (km)', 1, 10, 'Buses this close may hold place 3 or lower.'],
  ['reserve_hold_minutes', 'Reserved place held for (min)', 5, 60, 'Unless the bus keeps coming closer.'],
  ['grace_min_minutes', 'Shortest time to reach the stage (min)', 1, 15, 'For a top-2 bus that is not at the stage.'],
  ['grace_max_minutes', 'Longest time to reach the stage (min)', 1, 30, 'Traffic and distance set the time between the two.'],
];

/** Turn the GPS stage queue on for the company and set its timers. */
export default function FleetSettings() {
  const { data, status, reload } = useAsyncData(() => apiRequest('/fleet/settings/', { silent: true }), []);
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [error, setError] = useState('');

  useEffect(() => { if (data) setForm(data); }, [data]);

  const save = async (event) => {
    event.preventDefault();
    setBusy(true);
    setNote('');
    setError('');
    try {
      const body = { queue_enabled: form.queue_enabled, cash_gate_enabled: form.cash_gate_enabled,
        cash_gate_limit: String(form.cash_gate_limit) };
      NUMBERS.forEach(([key]) => { body[key] = Number(form[key]); });
      setForm(await apiRequest('/fleet/settings/', { method: 'PUT', body, silent: true }));
      setNote('Saved.');
    } catch (e) {
      setError(e.message || 'Not saved. Check the numbers and try again.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="qs" aria-labelledby="qs-settings-title">
      <h2 id="qs-settings-title">Stage queue</h2>
      <AsyncPanel status={form ? status : 'loading'} onRetry={reload} title="queue settings">
        {form && (
          <form className="qs-form" onSubmit={save}>
            <label className="qs-switch">
              <input type="checkbox" checked={form.queue_enabled}
                onChange={(e) => setForm({ ...form, queue_enabled: e.target.checked })} />
              <span>
                <strong>Run the stage queue from GPS</strong>
                <small>Buses join the line when they reach a main stage, the front bus is alerted when it is its turn, and operators see the line live.</small>
              </span>
            </label>
            <label className="qs-switch">
              <input type="checkbox" checked={form.cash_gate_enabled}
                onChange={(e) => setForm({ ...form, cash_gate_enabled: e.target.checked })} />
              <span>
                <strong>Hold buses with unremitted cash out of the queue</strong>
                <small>A bus that owes more than the limit cannot join the line until you confirm its remittance. An operator can still admit it, and the override is logged.</small>
              </span>
            </label>
            <label className="qs-field qs-route">
              <span>Cash limit per bus (KES)</span>
              <input className="input" inputMode="decimal" required value={form.cash_gate_limit}
                onChange={(e) => setForm({ ...form, cash_gate_limit: e.target.value })} aria-describedby="cash-limit-help" />
              <small id="cash-limit-help">Declared cash minus confirmed remittances above this blocks the queue. Only applies when the box above is ticked.</small>
            </label>
            <div className="qs-grid">
              {NUMBERS.map(([key, label, min, max, help]) => (
                <label key={key} className="qs-field">
                  <span>{label}</span>
                  <input className="input" type="number" inputMode="numeric" min={min} max={max} required
                    value={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.value })}
                    aria-describedby={`${key}-help`} />
                  <small id={`${key}-help`}>{help}</small>
                </label>
              ))}
            </div>
            {error && <p className="qs-error" role="alert">{error}</p>}
            <div className="qs-actions">
              <button type="submit" className="btn btn-primary" disabled={busy}>{busy ? 'Saving…' : 'Save queue settings'}</button>
              {note && <span role="status">{note}</span>}
            </div>
          </form>
        )}
      </AsyncPanel>
    </section>
  );
}
