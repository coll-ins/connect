import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { DRIVER_LABEL, DRIVERS_LABEL } from '../src/utils/roleLabels.js';
import { humanLabel } from '../src/utils/labels.js';

test('the driver account is called Conductor, in one place', () => {
  assert.equal(DRIVER_LABEL, 'Conductor');
  assert.equal(DRIVERS_LABEL, 'Conductors');
  assert.equal(humanLabel('driver'), 'Conductor');
});

test('the API role stays driver: only the words changed', () => {
  const routes = readFileSync(new URL('../src/App.jsx', import.meta.url), 'utf8');
  assert.match(routes, /allowedRoles=\{\['driver'\]\}/);
});
