import { useCallback, useEffect, useMemo, useState } from 'react';
import { AlertTriangle, ArrowUpDown, BellRing, SignalZero } from 'lucide-react';
import { apiRequest } from '../../api';
import AsyncPanel from '../../components/ui/AsyncPanel';
import Modal from '../../components/ui/Modal';
import useAsyncData from '../../hooks/useAsyncData';
import { useAuth } from '../../context/AuthContext';
import useFleetSocket from '../../hooks/useFleetSocket';
import { EVENT_LABELS, STATE_LABELS, cleanBoard, entryDetail } from '../../utils/queueFormat';
import './StageBoard.css';

const POLL_MS = 10000;

const timeOf = (value) => new Date(value).toLocaleTimeString('en-KE', { hour: '2-digit', minute: '2-digit' });

function OverrideDialog({ board, target, companyId, onClose, onDone }) {
  const [action, setAction] = useState(target ? 'move' : 'admit');
  const [position, setPosition] = useState(target ? String(target.rank) : '');
  const [busId, setBusId] = useState('');
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [buses, setBuses] = useState([]);

  useEffect(() => {
    if (target || !companyId) return;
    apiRequest(`/buses/?company_id=${companyId}`, { silent: true })
      .then((list) => setBuses(Array.isArray(list) ? list : []))
      .catch(() => setBuses([]));
  }, [target, companyId]);

  const inLine = new Set(board.entries.map((e) => e.fleet_number));
  const max = action === 'admit' ? board.entries.length + 1 : board.entries.length;
  const reasonOk = reason.trim().length >= 3;

  const submit = async (event) => {
    event.preventDefault();
    if (!reasonOk) {
      setError('Write the reason, at least 3 characters. It goes in the audit log.');
      return;
    }
    const body = { action, reason: reason.trim() };
    if (action === 'admit') body.bus_id = Number(busId);
    else body.entry_id = target.id;
    if (action !== 'remove' && position) body.position = Number(position);
    setBusy(true);
    setError('');
    try {
      onDone(await apiRequest(`/fleet/stages/${board.stage.id}/override/`, { method: 'POST', body, silent: true }));
    } catch (e) {
      setError(e.message || 'The change was not saved.');
      setBusy(false);
    }
  };

  return (
    <Modal labelledBy="queue-override-title" onClose={() => { if (!busy) onClose(); }}>
      <form className="sb-form" onSubmit={submit}>
        <h3 id="queue-override-title">{target ? `Change bus ${target.fleet_number}` : 'Admit a bus'}</h3>
        {target && (
          <fieldset className="sb-choice">
            <legend>Action</legend>
            <label><input type="radio" name="action" value="move" checked={action === 'move'} onChange={() => setAction('move')} /> Move to another place</label>
            <label><input type="radio" name="action" value="remove" checked={action === 'remove'} onChange={() => setAction('remove')} /> Remove from the line</label>
          </fieldset>
        )}
        {action === 'admit' && (
          <label className="sb-field">
            <span>Bus</span>
            <select className="input" value={busId} onChange={(e) => setBusId(e.target.value)} required>
              <option value="">Choose a bus</option>
              {buses.filter((b) => b.is_active !== false && !inLine.has(b.bus_number)).map((b) => (
                <option key={b.id} value={b.id}>{b.bus_number}</option>
              ))}
            </select>
          </label>
        )}
        {action !== 'remove' && (
          <label className="sb-field">
            <span>Place in line</span>
            <input className="input" type="number" inputMode="numeric" min="1" max={max} value={position}
              placeholder={action === 'admit' ? String(max) : ''}
              onChange={(e) => setPosition(e.target.value)} required={action === 'move'} />
          </label>
        )}
        <label className="sb-field">
          <span>Reason</span>
          <textarea className="input" rows={2} maxLength={200} value={reason}
            onChange={(e) => setReason(e.target.value)} aria-invalid={error && !reasonOk ? 'true' : undefined}
            aria-describedby="queue-override-help" />
          <small id="queue-override-help">Saved with your name in the stage log.</small>
        </label>
        {error && <p className="sb-error" role="alert">{error}</p>}
        <div className="sb-actions">
          <button type="button" className="btn btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="submit" className="btn btn-primary" disabled={busy || (action === 'admit' && !busId)}>
            {busy ? 'Saving…' : action === 'remove' ? 'Remove bus' : action === 'admit' ? 'Admit bus' : 'Move bus'}
          </button>
        </div>
      </form>
    </Modal>
  );
}

function Advice({ advice }) {
  if (!advice?.band) {
    return <p className="sb-advice sb-advice-quiet">No time band covers this hour. Set bands under Queue setup.</p>;
  }
  return (
    <div className={`sb-advice ${advice.release_now ? 'sb-advice-go' : ''}`} role="status">
      <strong>{advice.release_now ? 'Release the front bus now' : 'Keep loading'}</strong>
      <span>{advice.reasons.join(' ')}</span>
      <small>Band {advice.band.start}–{advice.band.end}: every {advice.band.target_gap_min} min, {advice.band.min_load_pct}% full or {advice.band.max_wait_min} min loading. Advice only.</small>
    </div>
  );
}

export default function StageBoard() {
  const { user } = useAuth();
  const companyId = user?.company_id;
  const stages = useAsyncData(() => apiRequest('/fleet/stages/', { silent: true }), []);
  const [stageId, setStageId] = useState('');
  const [dialog, setDialog] = useState(null);
  const list = Array.isArray(stages.data?.stages) ? stages.data.stages : [];
  const current = stageId || (list[0] ? String(list[0].id) : '');

  const board = useAsyncData(
    () => (current ? apiRequest(`/fleet/stages/${current}/board/`, { silent: true }) : Promise.resolve(null)),
    [current],
  );
  const { reload } = board;

  useEffect(() => {
    const t = window.setInterval(reload, POLL_MS);
    return () => window.clearInterval(t);
  }, [reload]);
  useFleetSocket(current ? `/ws/fleet/stages/${current}/` : '', useCallback(() => reload(), [reload]));

  const data = useMemo(() => cleanBoard(board.data), [board.data]);
  const canChange = Boolean(stages.data?.can_override && data?.queue_enabled);

  return (
    <section className="sb" aria-labelledby="stage-board-title">
      <header className="sb-head">
        <div>
          <h2 id="stage-board-title">Stage queue</h2>
          <p>Buses join by GPS when they reach the stage. The first two places are for buses at the stage.</p>
        </div>
        {list.length > 1 && (
          <label className="sb-field sb-stage-pick">
            <span>Stage</span>
            <select className="input" value={current} onChange={(e) => setStageId(e.target.value)}>
              {list.map((s) => <option key={s.id} value={s.id}>{s.name} · {s.route}</option>)}
            </select>
          </label>
        )}
      </header>

      <AsyncPanel status={stages.status} onRetry={stages.reload} title="your stages">
        {list.length === 0 ? (
          <p className="sb-empty">No main stage on your routes yet. A manager marks one per route in the route planner.</p>
        ) : (
          <AsyncPanel status={board.status === 'ready' && !data ? 'loading' : board.status} onRetry={reload} title="the stage queue">
            {data && (
              <>
                {!data.queue_enabled && (
                  <p className="sb-off" role="status">The stage queue is off for this company. The manager turns it on under Queue setup.</p>
                )}
                <Advice advice={data.advice} />
                <div className="sb-toolbar">
                  <strong>{data.stage.name}</strong>
                  <span>{data.entries.length} {data.entries.length === 1 ? 'bus' : 'buses'} in line</span>
                  {canChange && (
                    <button type="button" className="btn btn-secondary" onClick={() => setDialog({ target: null })}>Admit a bus</button>
                  )}
                </div>
                {data.entries.length === 0 ? (
                  <p className="sb-empty">No bus is in line. The next bus to reach {data.stage.name} goes first.</p>
                ) : (
                  <ol className="sb-line" aria-label={`Queue at ${data.stage.name}`}>
                    {data.entries.map((e) => (
                      <li key={e.id} className={`sb-row sb-row-${e.state} ${e.rank === 1 ? 'sb-row-front' : ''} ${e.ack_overdue ? 'sb-row-alarm' : ''}`}>
                        <span className="sb-rank" aria-label={`Place ${e.rank}`}>{e.rank}</span>
                        <span className="sb-plate">{e.fleet_number}</span>
                        <span className="sb-main">
                          <strong>{STATE_LABELS[e.state] || e.state}</strong>
                          <span>{entryDetail(e)}{e.conductor ? ` · ${e.conductor}` : ''}</span>
                        </span>
                        <span className="sb-flags">
                          {e.no_signal && <SignalZero size={18} aria-label="No GPS signal" />}
                          {e.ack_overdue && (
                            <span className="sb-alarm"><BellRing size={16} aria-hidden="true" /> Not confirmed</span>
                          )}
                          {e.rank === 1 && !e.ack_overdue && e.promoted_at && !e.acked_at && (
                            <span className="sb-waiting">Waiting for confirm</span>
                          )}
                        </span>
                        {canChange && (
                          <button type="button" className="btn btn-secondary sb-change" onClick={() => setDialog({ target: e })}
                            aria-label={`Change bus ${e.fleet_number}`}>
                            <ArrowUpDown size={16} aria-hidden="true" /> Change
                          </button>
                        )}
                      </li>
                    ))}
                  </ol>
                )}
                <details className="sb-log">
                  <summary>Stage log</summary>
                  {data.events.length === 0 ? <p className="sb-empty">Nothing has happened at this stage yet.</p> : (
                    <ul>
                      {data.events.map((ev) => (
                        <li key={ev.id}>
                          <time dateTime={ev.at}>{timeOf(ev.at)}</time>
                          <span>
                            <b>{ev.fleet_number || 'Bus'}</b> {EVENT_LABELS[ev.kind] || ev.kind}
                            {ev.actor ? ` (${ev.actor})` : ''}{ev.reason ? `: ${ev.reason}` : ''}
                          </span>
                          {ev.kind.startsWith('override') && <AlertTriangle size={14} aria-label="Operator change" />}
                        </li>
                      ))}
                    </ul>
                  )}
                </details>
              </>
            )}
          </AsyncPanel>
        )}
      </AsyncPanel>

      {dialog && data && (
        <OverrideDialog board={data} target={dialog.target} companyId={companyId}
          onClose={() => setDialog(null)}
          onDone={() => { setDialog(null); reload(); }} />
      )}
    </section>
  );
}
