import { useCallback, useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import AsyncPanel from '../../components/ui/AsyncPanel';
import { apiRequest } from '../../api';
import { formatMoney } from '../../utils/money';
import './FleetPublic.css';

const time = (iso) => new Date(iso).toLocaleTimeString('en-KE', { hour: '2-digit', minute: '2-digit' });
const day = (iso) => new Date(iso).toLocaleDateString('en-KE', { weekday: 'short', day: 'numeric', month: 'short' });

// Opened from the QR code on a bus: who runs it and when it leaves.
export default function BusPage() {
  const { companyId, fleet } = useParams();
  const [state, setState] = useState({ status: 'loading', data: null, notFound: false });

  const load = useCallback(() => {
    setState({ status: 'loading', data: null, notFound: false });
    apiRequest(`/fleet/b/${encodeURIComponent(companyId)}/${encodeURIComponent(fleet)}/`, { silent: true })
      .then((data) => setState({ status: 'ready', data, notFound: false }))
      .catch((e) => setState({ status: 'error', data: null, notFound: e.status === 404 }));
  }, [companyId, fleet]);
  useEffect(load, [load]);

  const { data } = state;
  return (
    <main className="fleet-page">
      <div className="fleet-card">
        <div className="fleet-brand"><strong>CONNECT</strong><span>Matatu seats, booked ahead</span></div>
        {state.notFound ? (
          <section className="fleet-hero" role="alert">
            <h1>We could not find this bus</h1>
            <p>The code may be old. Ask the conductor for the fleet number.</p>
          </section>
        ) : (
          <AsyncPanel status={state.status} onRetry={load} title="this bus">
            {data && (
              <>
                <section className="fleet-hero">
                  <p>{data.company.name}</p>
                  <div className="fleet-plate" aria-label={`Fleet number ${data.bus.fleet_number}`}>{data.bus.fleet_number}</div>
                  <p>{data.bus.vehicle} · {data.bus.seats} seats</p>
                </section>
                <section className="fleet-section">
                  <h2>Next trips</h2>
                  {data.trips.length === 0 ? (
                    <p className="fleet-empty">No trips are scheduled for this bus right now.</p>
                  ) : (
                    <ul className="fleet-list">
                      {data.trips.map((t) => (
                        <li key={t.id}>
                          <div className="fleet-row-main">
                            <strong>{t.route}</strong>
                            <span>{t.from} to {t.to}</span>
                          </div>
                          <div className="fleet-row-end">
                            <strong className="fleet-time">{time(t.departure_at)}</strong>
                            <span>{day(t.departure_at)} · {formatMoney(t.price)}</span>
                          </div>
                        </li>
                      ))}
                    </ul>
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
