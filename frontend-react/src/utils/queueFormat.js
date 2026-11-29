// Plain-language helpers for the stage queue (operator board and conductor alert).

export const STATE_LABELS = {
  present: 'At the stage',
  queued: 'On the way',
  reserved: 'Reserved',
};

export function countdown(seconds) {
  if (seconds == null || Number.isNaN(Number(seconds))) return '';
  const s = Math.max(0, Math.round(Number(seconds)));
  const m = Math.floor(s / 60);
  return `${m}:${String(s % 60).padStart(2, '0')}`;
}

export function distance(metres) {
  if (metres == null) return '';
  return metres < 1000 ? `${Math.round(metres)} m` : `${(metres / 1000).toFixed(1)} km`;
}

/** The one line under a bus on the board: where it is and what clock runs. */
export function entryDetail(entry) {
  if (entry.no_signal && entry.state !== 'present') {
    return `No GPS signal${entry.grace_left_s != null ? `, timer paused at ${countdown(entry.grace_left_s)}` : ''}`;
  }
  if (entry.state === 'queued') {
    return `${distance(entry.distance_m)} away, ${countdown(entry.grace_left_s)} to reach the stage`;
  }
  if (entry.state === 'reserved') {
    return `${distance(entry.distance_m)} away, place held ${countdown(entry.reserved_left_s)}`;
  }
  return entry.no_signal ? 'At the stage, no GPS signal' : 'At the stage';
}

export const EVENT_LABELS = {
  joined: 'joined at the stage',
  reserved: 'reserved a place',
  arrived: 'reached the stage',
  grace_started: 'must reach the stage',
  extended: 'got more time: closing in',
  promoted: 'moved to the front',
  acked: 'confirmed loading',
  departed: 'left the stage',
  demoted: 'moved to the back: late',
  lapsed: 'dropped from the line',
  left: 'left the line',
  override_move: 'moved by operator',
  override_remove: 'removed by operator',
  override_admit: 'admitted by operator',
};

/** A board response with the fields the page loops over guaranteed, so a bad payload cannot crash it. */
export function cleanBoard(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const rows = (value) => (Array.isArray(value) ? value.filter((row) => row && typeof row === 'object') : []);
  const advice = raw.advice && typeof raw.advice === 'object'
    ? { ...raw.advice, reasons: Array.isArray(raw.advice.reasons) ? raw.advice.reasons.map(String) : [] }
    : null;
  return {
    ...raw,
    stage: { ...(raw.stage && typeof raw.stage === 'object' ? raw.stage : {}) },
    entries: rows(raw.entries).map((e) => ({ ...e, state: String(e.state ?? '') })),
    events: rows(raw.events).map((ev) => ({ ...ev, kind: String(ev.kind ?? '') })),
    advice,
  };
}

export const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

export const hasDay = (mask, index) => Boolean(mask & (1 << index));
export const toggleDay = (mask, index) => mask ^ (1 << index);
