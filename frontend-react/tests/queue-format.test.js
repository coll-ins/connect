import test from 'node:test';
import assert from 'node:assert/strict';
import { cleanBoard, countdown, distance, entryDetail, hasDay, toggleDay } from '../src/utils/queueFormat.js';

test('countdown shows minutes and seconds and never goes negative', () => {
  assert.equal(countdown(315), '5:15');
  assert.equal(countdown(9), '0:09');
  assert.equal(countdown(-4), '0:00');
  assert.equal(countdown(null), '');
});

test('distance switches to km from 1000 m', () => {
  assert.equal(distance(480.4), '480 m');
  assert.equal(distance(2049), '2.0 km');
});

test('entry detail says which clock runs', () => {
  assert.equal(entryDetail({ state: 'queued', distance_m: 500, grace_left_s: 200 }), '500 m away, 3:20 to reach the stage');
  assert.equal(entryDetail({ state: 'reserved', distance_m: 4200, reserved_left_s: 600 }), '4.2 km away, place held 10:00');
  assert.equal(entryDetail({ state: 'queued', no_signal: true, grace_left_s: 61 }), 'No GPS signal, timer paused at 1:01');
  assert.equal(entryDetail({ state: 'present', no_signal: true }), 'At the stage, no GPS signal');
});

test('day mask: Monday is bit 0, Sunday bit 6', () => {
  assert.ok(hasDay(31, 4));
  assert.ok(!hasDay(31, 5));
  assert.equal(toggleDay(31, 6), 95);
  assert.equal(toggleDay(95, 6), 31);
});

test('cleanBoard gives the stage board arrays and reasons even from a garbage payload', () => {
  for (const raw of [null, undefined, 'x', 7, []]) assert.equal(cleanBoard(raw), null);
  const bad = cleanBoard({ entries: 'nope', events: { a: 1 }, advice: { band: { start: '05:00' }, reasons: 'text' }, stage: null });
  assert.deepEqual([bad.entries, bad.events, bad.advice.reasons], [[], [], []]);
  assert.equal(typeof bad.stage, 'object');
  assert.equal(cleanBoard({ entries: [], events: [] }).advice, null);
  const mixed = cleanBoard({ entries: [null, 3, { id: 1 }], events: [{ id: 2 }], advice: { reasons: ['a', 7] } });
  assert.equal(mixed.entries.length, 1);
  assert.equal(mixed.entries[0].state, '');
  assert.equal(mixed.events[0].kind, '');
  assert.deepEqual(mixed.advice.reasons, ['a', '7']);
});
