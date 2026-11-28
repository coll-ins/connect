import { useCallback, useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { apiRequest } from '../../api';
import useFleetSocket from '../../hooks/useFleetSocket';
import { STATE_LABELS, distance, entryDetail } from '../../utils/queueFormat';
import './QueueAlert.css';

const POLL_MS = 15000;

function ring() {
  try {
    navigator.vibrate?.([400, 200, 400, 200, 400]);
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    const ctx = new Ctx();
    [0, 0.5, 1].forEach((at) => {
      const osc = ctx.createOscillator();
      osc.frequency.value = 880;
      osc.connect(ctx.destination);
      osc.start(ctx.currentTime + at);
      osc.stop(ctx.currentTime + at + 0.3);
    });
    window.setTimeout(() => ctx.close(), 2000);
  } catch {
    // Sound is a bonus; the screen itself is the alarm.
  }
}

/** The conductor's place at the stage, and the alarm when the bus is promoted to the front. */
export default function QueueAlert({ driverId }) {
  const [status, setStatus] = useState(null);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const rang = useRef(null);

  const load = useCallback(async () => {
    try {
      setStatus(await apiRequest('/fleet/queue/', { silent: true }));
    } catch {
      // Keep what is on screen; the next poll retries.
    }
  }, []);

  useEffect(() => {
    load();
    const t = window.setInterval(load, POLL_MS);
    return () => window.clearInterval(t);
  }, [load]);
  useFleetSocket(driverId ? `/ws/fleet/driver/${driverId}/` : '', useCallback(() => load(), [load]));

  const entry = status?.entry;
  const alarm = Boolean(entry?.needs_ack);
  useEffect(() => {
    if (alarm && rang.current !== entry.promoted_at) {
      rang.current = entry.promoted_at;
      ring();
    }
  }, [alarm, entry]);

  const act = async (action, body = {}) => {
    setBusy(action);
    setError('');
    try {
      setStatus(await apiRequest(`/fleet/queue/${action}/`, { method: 'POST', body, silent: true }));
    } catch (e) {
      setError(e.message || 'That did not go through. Try again.');
    } finally {
      setBusy('');
    }
  };

  if (!status?.enabled) return null;

  return (
    <>
      <section className="qa-card" aria-labelledby="qa-title">
        <h2 id="qa-title">Stage queue{status.fleet_number ? ` · ${status.fleet_number}` : ''}</h2>
        {entry ? (
          <>
            <p className="qa-place">
              <span className="qa-rank">{entry.rank}</span>
              <span>
                <strong>{entry.rank === 1 ? 'First in line' : `Place ${entry.rank}`} at {entry.stage.name}</strong>
                <span>{STATE_LABELS[entry.state]}: {entryDetail(entry)}</span>
              </span>
            </p>
            <button type="button" className="btn btn-secondary qa-btn" disabled={Boolean(busy)} onClick={() => act('leave')}>
              {busy === 'leave' ? 'Leaving…' : 'Leave the line'}
            </button>
          </>
        ) : status.stages.length > 0 ? (
          <>
            <p className="qa-hint">Drive into a main stage to join its line, or hold place 3 or lower from here.</p>
            <ul className="qa-stages">
              {status.stages.map((s) => (
                <li key={s.id}>
                  <span><strong>{s.name}</strong> · {distance(s.distance_m)}</span>
                  <button type="button" className="btn btn-primary qa-btn" disabled={Boolean(busy)}
                    onClick={() => act('reserve', { stage_id: s.id })}>
                    {busy === 'reserve' ? 'Reserving…' : 'Reserve a place'}
                  </button>
                </li>
              ))}
            </ul>
          </>
        ) : (
          <p className="qa-hint">Not in a line. Drive into a main stage and the bus joins by GPS.</p>
        )}
        {error && !alarm && <p className="qa-error" role="alert">{error}</p>}
      </section>

      {alarm && createPortal(
        <div className="qa-takeover" role="alertdialog" aria-modal="true" aria-labelledby="qa-alarm-title" aria-describedby="qa-alarm-body">
          <p className="qa-takeover-plate">{status.fleet_number}</p>
          <h2 id="qa-alarm-title">You are first in line</h2>
          <p id="qa-alarm-body">{entry.stage.name}: load passengers now.</p>
          <button type="button" className="qa-takeover-btn" autoFocus disabled={busy === 'ack'} onClick={() => act('ack')}>
            {busy === 'ack' ? 'Confirming…' : 'Confirm, I am loading'}
          </button>
          {error && <p className="qa-takeover-error" role="alert">{error}</p>}
        </div>,
        document.body,
      )}
    </>
  );
}
