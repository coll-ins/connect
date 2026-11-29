import { useEffect, useState } from 'react';
import { Plus, Trash2 } from 'lucide-react';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import useAsyncData from '../../hooks/useAsyncData';
import { useAuth } from '../../context/AuthContext';
import { DAYS, hasDay, toggleDay } from '../../utils/queueFormat';
import './QueueSetup.css';

const NEW_BAND = { days: 31, start: '06:00', end: '09:30', target_gap_min: 5, min_load_pct: 80, max_wait_min: 15 };
const hhmm = (value) => String(value || '').slice(0, 5);

/** Target service per part of the day. The stage board only advises; nothing is blocked. */
export default function TimeBands() {
  const { user } = useAuth();
  const companyId = user?.company_id;
  const routes = useAsyncData(
    () => (companyId ? apiRequest(`/companies/${companyId}/routes/`, { silent: true }) : Promise.resolve([])),
    [companyId],
  );
  const list = Array.isArray(routes.data) ? routes.data : [];
  const [routeId, setRouteId] = useState('');
  const current = routeId || (list[0] ? String(list[0].id) : '');
  const bands = useAsyncData(
    () => (current ? apiRequest(`/fleet/routes/${current}/time-bands/`, { silent: true }) : Promise.resolve(null)),
    [current],
  );
  const [rows, setRows] = useState([]);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    if (bands.data) setRows(bands.data.bands.map((b) => ({ ...b, start: hhmm(b.start), end: hhmm(b.end) })));
  }, [bands.data]);

  const change = (i, patch) => setRows(rows.map((r, k) => (k === i ? { ...r, ...patch } : r)));

  const save = async (event) => {
    event.preventDefault();
    setBusy(true);
    setNote('');
    setError('');
    try {
      const body = { bands: rows.map((r) => ({
        days: r.days, start: r.start, end: r.end, target_gap_min: Number(r.target_gap_min),
        min_load_pct: Number(r.min_load_pct), max_wait_min: Number(r.max_wait_min),
      })) };
      const saved = await apiRequest(`/fleet/routes/${current}/time-bands/`, { method: 'PUT', body, silent: true });
      setRows(saved.bands.map((b) => ({ ...b, start: hhmm(b.start), end: hhmm(b.end) })));
      setNote('Saved.');
    } catch (e) {
      setError(e.message || 'Not saved. Each band must end after it starts and have at least one day.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="qs" aria-labelledby="qs-bands-title">
      <h2 id="qs-bands-title">Time bands</h2>
      <p className="qs-lead">For each part of the day, how often a bus should leave and when the front bus is ready to go. The stage board turns green when it is time.</p>
      <AsyncPanel status={routes.status} onRetry={routes.reload} title="your routes">
        {list.length === 0 ? <p className="qs-lead">Create a route first.</p> : (
          <form className="qs-form" onSubmit={save}>
            <label className="qs-field qs-route">
              <span>Route</span>
              <select className="input" value={current} onChange={(e) => setRouteId(e.target.value)}>
                {list.map((r) => <option key={r.id} value={r.id}>{r.name}</option>)}
              </select>
            </label>
            <AsyncPanel status={bands.data ? bands.status : 'loading'} onRetry={bands.reload} title="the time bands">
              {rows.length === 0 && <p className="qs-lead">No bands yet. Add the morning and evening peaks first.</p>}
              <ul className="qs-bands">
                {rows.map((r, i) => (
                  <li key={r.id || `new-${i}`} className="qs-band">
                    <fieldset className="qs-days">
                      <legend>Days</legend>
                      {DAYS.map((d, k) => (
                        <label key={d} className={hasDay(r.days, k) ? 'on' : ''}>
                          <input type="checkbox" checked={hasDay(r.days, k)} onChange={() => change(i, { days: toggleDay(r.days, k) })} />
                          {d}
                        </label>
                      ))}
                    </fieldset>
                    <label className="qs-field"><span>From</span>
                      <input className="input" type="time" required value={r.start} onChange={(e) => change(i, { start: e.target.value })} /></label>
                    <label className="qs-field"><span>To</span>
                      <input className="input" type="time" required value={r.end} onChange={(e) => change(i, { end: e.target.value })} /></label>
                    <label className="qs-field"><span>A bus every (min)</span>
                      <input className="input" type="number" min="1" max="180" required value={r.target_gap_min} onChange={(e) => change(i, { target_gap_min: e.target.value })} /></label>
                    <label className="qs-field"><span>Go when full (%)</span>
                      <input className="input" type="number" min="0" max="100" required value={r.min_load_pct} onChange={(e) => change(i, { min_load_pct: e.target.value })} /></label>
                    <label className="qs-field"><span>Or after loading (min)</span>
                      <input className="input" type="number" min="1" max="240" required value={r.max_wait_min} onChange={(e) => change(i, { max_wait_min: e.target.value })} /></label>
                    <button type="button" className="btn btn-secondary qs-remove" onClick={() => setRows(rows.filter((_, k) => k !== i))}
                      aria-label={`Remove band ${r.start} to ${r.end}`}>
                      <Trash2 size={16} aria-hidden="true" />
                    </button>
                  </li>
                ))}
              </ul>
              {error && <p className="qs-error" role="alert">{error}</p>}
              <div className="qs-actions">
                <button type="button" className="btn btn-secondary" onClick={() => setRows([...rows, { ...NEW_BAND }])} disabled={rows.length >= 24}>
                  <Plus size={16} aria-hidden="true" /> Add band
                </button>
                <button type="submit" className="btn btn-primary" disabled={busy}>{busy ? 'Saving…' : 'Save time bands'}</button>
                {note && <span role="status">{note}</span>}
              </div>
            </AsyncPanel>
          </form>
        )}
      </AsyncPanel>
    </section>
  );
}
