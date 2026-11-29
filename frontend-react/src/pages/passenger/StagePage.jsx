import { useCallback, useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import AsyncPanel from '../../components/ui/AsyncPanel';
import { apiRequest } from '../../api';
import './FleetPublic.css';

const time = (iso) => new Date(iso).toLocaleTimeString('en-KE', { hour: '2-digit', minute: '2-digit' });

// Opened from the QR code at a stage: the next buses to leave, by fleet number.
export default function StagePage() {
  const { companyId, stage } = useParams();
  const [state, setState] = useState({ status: 'loading', data: null, notFound: false });

  const load = useCallback(() => {
    setState({ status: 'loading', data: null, notFound: false });
    apiRequest(`/fleet/s/${encodeURIComponent(companyId)}/${encodeURIComponent(stage)}/`, { silent: true })
      .then((data) => setState({ status: 'ready', data, notFound: false }))
      .catch((e) => setState({ status: 'error', data: null, notFound: e.status === 404 }));
  }, [companyId, stage]);
  useEffect(load, [load]);

  const { data } = state;
  return (
    <main className="fleet-page">
      <div className="fleet-card">
        <div className="fleet-brand"><strong>CONNECT</strong><span>Matatu seats, booked ahead</span></div>
        {state.notFound ? (
          <section className="fleet-hero" role="alert">
            <h1>We could not find this stage</h1>
            <p>The code may be old. Look for a newer one at the stage.</p>
          </section>
        ) : (
          <AsyncPanel status={state.status} onRetry={load} title="this stage">
            {data && (
              <>
                <section className="fleet-hero">
                  <p>{data.company.name}</p>
                  <h1>{data.stage.name}</h1>
                  <p>{data.stage.route}: {data.stage.from} to {data.stage.to}</p>
                </section>
                <section className="fleet-section">
                  <h2>Next buses to leave</h2>
                  {data.next_buses.length === 0 ? (
                    <p className="fleet-empty">No buses are scheduled from this stage right now.</p>
                  ) : (
                    <ol className="fleet-list">
                      {data.next_buses.map((b) => (
                        <li key={b.trip_id}>
                          <span className="fleet-badge">{b.fleet_number}</span>
                          <strong className="fleet-time">{time(b.departure_at)}</strong>
                        </li>
                      ))}
                    </ol>
                  )}
                  <Link className="btn btn-primary fleet-cta" to="/passenger/schedules">Book a seat</Link>
                </section>
              </>
            )}
          </AsyncPanel>
        )}
      </div>
    </main>
  );
}
