import { Printer } from 'lucide-react';
import AsyncPanel from '../../components/ui/AsyncPanel';
import useAsyncData from '../../hooks/useAsyncData';
import { apiRequest } from '../../api';
import './FleetQr.css';

const src = (svg) => `data:image/svg+xml;utf8,${encodeURIComponent(svg)}`;

// Print once, stick on the bus windscreen and at the stage. A bus code never
// changes unless its fleet number does.
export default function FleetQr() {
  const { data, error, loading, reload } = useAsyncData(() => apiRequest('/fleet/qr/sheet/', { silent: true }), []);
  const status = error ? 'error' : loading || !data ? 'loading' : 'ready';

  return (
    <div className="fleet-qr">
      <header className="fleet-qr-head">
        <div>
          <h1>Bus and stage codes</h1>
          <p>Passengers scan a bus code to see its next trips, and a stage code to see the next buses to leave.</p>
        </div>
        <button type="button" className="btn btn-primary fleet-qr-print" onClick={() => window.print()}
          disabled={status !== 'ready'}>
          <Printer size={18} aria-hidden="true" /> Print sheet
        </button>
      </header>

      <AsyncPanel status={status} onRetry={reload} title="the codes">
        {data && (
          <>
            <section aria-labelledby="fleet-qr-buses">
              <h2 id="fleet-qr-buses">Buses</h2>
              {data.buses.length === 0
                ? <p className="fleet-qr-empty">No bus has a usable fleet number yet. Add buses under Seats &amp; Capacity.</p>
                : (
                  <ul className="fleet-qr-grid">
                    {data.buses.map((b) => (
                      <li key={b.id} className="fleet-qr-card">
                        <strong className="fleet-qr-number">{b.fleet_number}</strong>
                        <img src={src(b.svg)} alt={`QR code for bus ${b.fleet_number}`} width="160" height="160" />
                        <span>Scan for this bus&apos;s next trips</span>
                      </li>
                    ))}
                  </ul>
                )}
            </section>

            <section aria-labelledby="fleet-qr-stages">
              <h2 id="fleet-qr-stages">Main stages</h2>
              {data.stages.length === 0
                ? <p className="fleet-qr-empty">No main stage is set. Mark one for each route in the route planner.</p>
                : (
                  <ul className="fleet-qr-grid">
                    {data.stages.map((s) => (
                      <li key={s.id} className="fleet-qr-card">
                        <strong className="fleet-qr-number">{s.name}</strong>
                        <img src={src(s.svg)} alt={`QR code for ${s.name}`} width="160" height="160" />
                        <span>{s.route}</span>
                      </li>
                    ))}
                  </ul>
                )}
            </section>
          </>
        )}
      </AsyncPanel>
    </div>
  );
}
