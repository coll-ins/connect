import { useEffect, useState } from 'react';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import useAsyncData from '../../hooks/useAsyncData';
import { useAuth } from '../../context/AuthContext';
import { formatMoney } from '../../utils/money';
import './QueueSetup.css';

const key = (a, b) => `${a}-${b}`;

/** Cash fare between each pair of stops. It prices cash seats only; online prices do not change. */
export default function FareTable() {
  const { user } = useAuth();
  const companyId = user?.company_id;
  const routes = useAsyncData(
    () => (companyId ? apiRequest(`/companies/${companyId}/routes/`, { silent: true }) : Promise.resolve([])), [companyId]);
  const list = Array.isArray(routes.data) ? routes.data : [];
  const [routeId, setRouteId] = useState('');
  const current = routeId || (list[0] ? String(list[0].id) : '');
  const fares = useAsyncData(
    () => (current ? apiRequest(`/fleet/routes/${current}/fares/`, { silent: true }) : Promise.resolve(null)), [current]);
  const [values, setValues] = useState({});
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    if (fares.data) setValues(Object.fromEntries((fares.data.fares || []).map((f) => [key(f.from_stage, f.to_stage), f.fare])));
  }, [fares.data]);

  const stages = fares.data?.stages || [];
  const pairs = stages.flatMap((a, i) => stages.slice(i + 1).map((b) => [a, b]));

  const save = async (event) => {
    event.preventDefault();
    setBusy(true); setNote(''); setError('');
    const body = { fares: pairs.filter(([a, b]) => String(values[key(a.id, b.id)] ?? '').trim() !== '')
      .map(([a, b]) => ({ from_stage: a.id, to_stage: b.id, fare: String(values[key(a.id, b.id)]).trim() })) };
    try {
      await apiRequest(`/fleet/routes/${current}/fares/`, { method: 'PUT', body, silent: true });
      setNote('Saved.');
      fares.reload();
    } catch (e) {
      setError(e.message || 'Not saved. Each fare must be more than 0 with at most 2 decimals.');
    } finally { setBusy(false); }
  };

  return (
    <section className="qs" aria-labelledby="qs-fares-title">
      <h2 id="qs-fares-title">Stop-to-stop cash fares</h2>
      <p className="qs-lead">These price the cash seats a conductor counts. What passengers pay online stays the route price{fares.data ? ` (${formatMoney(fares.data.online_price)})` : ''}.</p>
      <AsyncPanel status={routes.error ? 'error' : routes.loading ? 'loading' : 'ready'} onRetry={routes.reload} title="routes">
        <label className="qs-field qs-route"><span>Route</span>
          <select className="input" value={current} onChange={(e) => setRouteId(e.target.value)}>
            {list.map((r) => <option key={r.id} value={r.id}>{r.name}</option>)}
          </select></label>
        {list.length === 0 && <p className="qs-lead">Add a route first.</p>}
      </AsyncPanel>
      {current && (
        <AsyncPanel status={fares.error ? 'error' : fares.loading || !fares.data ? 'loading' : 'ready'} onRetry={fares.reload} title="fares">
          <form className="qs-form" onSubmit={save}>
            {pairs.length === 0 ? <p className="qs-lead">This route needs at least two stops.</p> : (
              <div className="qs-grid">
                {pairs.map(([a, b]) => (
                  <label key={key(a.id, b.id)} className="qs-field">
                    <span>{a.name} to {b.name} (KES)</span>
                    <input className="input" inputMode="decimal" value={values[key(a.id, b.id)] ?? ''}
                      onChange={(e) => setValues({ ...values, [key(a.id, b.id)]: e.target.value })} />
                  </label>))}
              </div>)}
            {error && <p className="qs-error" role="alert">{error}</p>}
            <div className="qs-actions">
              <button type="submit" className="btn btn-primary" disabled={busy || pairs.length === 0}>{busy ? 'Saving…' : 'Save fares'}</button>
              {note && <span role="status">{note}</span>}
            </div>
          </form>
        </AsyncPanel>)}
    </section>
  );
}
