import { test, expect } from '@playwright/test';
import { collectPageErrors, openCompanyPage, testUser } from './fe-b-helpers.js';

const now = new Date().toISOString();
const entry = (over) => ({
  id: 1, rank: 1, fleet_number: 'KBE 465S', state: 'present', distance_m: 20, eta_s: 0, grace_left_s: null,
  reserved_left_s: null, no_signal: false, promoted_at: now, acked_at: now, ack_overdue: false, joined_at: now,
  conductor: 'Wanjiru', ...over,
});
const board = (entries) => ({
  stage: { id: 12, name: 'Kencom', route: 'CBD - Rongai', route_id: 3, radius_m: 150 },
  queue_enabled: true,
  entries,
  advice: { band: { id: 1, start: '06:00', end: '09:30', target_gap_min: 5, min_load_pct: 80, max_wait_min: 15 },
    release_now: true, reasons: ['86% full, the target is 80%.'], load_pct: 86, gap_min: 7, wait_min: 4 },
  events: [{ id: 5, kind: 'promoted', fleet_number: 'KBE 465S', actor: null, reason: '', from_rank: null, to_rank: 1, at: now }],
  server_time: now,
});

test('operator sees the line, the red unconfirmed front bus, and a reason is required to change it', async ({ page }) => {
  const errors = collectPageErrors(page);
  const posts = [];
  await openCompanyPage(page, 'company_operator', '/company-operator/queue', (path, request) => {
    if (path === '/api/fleet/stages/') {
      return { body: { queue_enabled: true, can_override: true, stages: [{ id: 12, name: 'Kencom', route: 'CBD - Rongai', route_id: 3, in_line: 3 }] } };
    }
    if (path === '/api/fleet/stages/12/board/') {
      return { body: board([
        entry({ ack_overdue: true, acked_at: null }),
        entry({ id: 2, rank: 2, fleet_number: 'KCA 101B', state: 'queued', distance_m: 480, grace_left_s: 200 }),
        entry({ id: 3, rank: 3, fleet_number: 'KDD 7Z', state: 'reserved', distance_m: 4200, reserved_left_s: 900, promoted_at: null, acked_at: null }),
      ]) };
    }
    if (path === '/api/fleet/stages/12/override/') {
      posts.push(request.postDataJSON());
      return { body: board([entry({})]) };
    }
    return undefined;
  });
  const line = page.getByRole('list', { name: 'Queue at Kencom' });
  await expect(line.locator('.sb-plate')).toHaveText(['KBE 465S', 'KCA 101B', 'KDD 7Z']);
  await expect(line.locator('li').first()).toHaveClass(/sb-row-alarm/);
  await expect(line.getByText('Not confirmed')).toBeVisible();
  await expect(line.getByText('480 m away, 3:20 to reach the stage')).toBeVisible();
  await expect(page.getByText('Release the front bus now')).toBeVisible();

  await page.getByRole('button', { name: 'Change bus KDD 7Z' }).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Place in line').fill('1');
  await dialog.getByRole('button', { name: 'Move bus' }).click();
  await expect(dialog.getByRole('alert')).toContainText('Write the reason');
  expect(posts).toEqual([]);
  await dialog.getByLabel('Reason').fill('Booked school group');
  await dialog.getByRole('button', { name: 'Move bus' }).click();
  await expect(dialog).toBeHidden();
  expect(posts).toEqual([{ action: 'move', reason: 'Booked school group', entry_id: 3, position: 1 }]);
  expect(errors).toEqual([]);
});

test('the board is read only when the user cannot override', async ({ page }) => {
  await openCompanyPage(page, 'company_operator', '/company-operator/queue', (path) => {
    if (path === '/api/fleet/stages/') return { body: { queue_enabled: true, can_override: false, stages: [{ id: 12, name: 'Kencom', route: 'R', route_id: 3, in_line: 1 }] } };
    if (path === '/api/fleet/stages/12/board/') return { body: board([entry({})]) };
    return undefined;
  });
  await expect(page.locator('.sb-plate')).toHaveText(['KBE 465S']);
  await expect(page.getByRole('button', { name: /Change bus/ })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Admit a bus' })).toHaveCount(0);
});

test('a board with missing or garbage fields does not crash the page', async ({ page }) => {
  const errors = collectPageErrors(page);
  await openCompanyPage(page, 'company_operator', '/company-operator/queue', (path) => {
    if (path === '/api/fleet/stages/') return { body: { queue_enabled: true, can_override: true, stages: [{ id: 12, name: 'Kencom', route: 'R', route_id: 3, in_line: 1 }] } };
    if (path === '/api/fleet/stages/12/board/') {
      return { body: { queue_enabled: true, entries: 'nope', events: null, advice: { band: { start: '06:00' }, reasons: 'oops' }, stage: {} } };
    }
    return undefined;
  });
  await expect(page.getByRole('heading', { name: 'Stage queue' })).toBeVisible();
  await expect(page.getByText('0 buses in line')).toBeVisible();
  expect(errors).toEqual([]);
});

test('conductor promoted to the front gets a full-screen alarm until confirming', async ({ page }) => {
  const driverUser = { ...testUser('driver'), username: 'driver_e2e' };
  let acked = false;
  const status = () => ({
    enabled: true, fleet_number: 'KBE 465S', stages: [],
    entry: { ...entry({ acked_at: acked ? now : null }), stage: { id: 12, name: 'Kencom' }, needs_ack: !acked },
  });
  await openCompanyPage(page, 'driver', '/driver', (path, request) => {
    if (path === '/api/drivers/me/') return { body: { id: 17, name: 'Test Driver' } };
    if (path === '/api/drivers/me/timetable/') return { body: { trips: [] } };
    if (path === '/api/fleet/queue/') return { body: status() };
    if (path === '/api/fleet/queue/ack/' && request.method() === 'POST') {
      acked = true;
      return { body: status() };
    }
    return undefined;
  }, driverUser);
  const alarm = page.getByRole('alertdialog', { name: 'You are first in line' });
  await expect(alarm).toBeVisible();
  await expect(alarm).toContainText('Kencom: load passengers now.');
  await alarm.getByRole('button', { name: 'Confirm, I am loading' }).click();
  await expect(alarm).toBeHidden();
  await expect(page.getByText('First in line at Kencom')).toBeVisible();
});

test('manager queue setup saves the switch and a time band', async ({ page }) => {
  const puts = [];
  await openCompanyPage(page, 'company_manager', '/company-manager/queue-setup', (path, request) => {
    if (path === '/api/fleet/settings/') {
      const settings = { queue_enabled: false, cash_gate_enabled: false, cash_gate_limit: '0.00', reserve_km: 10,
        reserve_hold_minutes: 20, grace_min_minutes: 3, grace_max_minutes: 15 };
      if (request.method() === 'PUT') { puts.push(['settings', request.postDataJSON()]); return { body: { ...settings, ...request.postDataJSON() } }; }
      return { body: settings };
    }
    if (path === '/api/companies/17/routes/') return { body: [{ id: 3, name: 'CBD - Rongai' }] };
    if (path === '/api/fleet/routes/3/time-bands/') {
      if (request.method() === 'PUT') { puts.push(['bands', request.postDataJSON()]); return { body: { route_id: 3, bands: request.postDataJSON().bands.map((b, i) => ({ id: i + 1, ...b })) } }; }
      return { body: { route_id: 3, bands: [] } };
    }
    return undefined;
  });
  await page.getByLabel(/Run the stage queue from GPS/).check();
  await page.getByRole('button', { name: 'Save queue settings' }).click();
  await expect(page.getByRole('status').filter({ hasText: 'Saved.' }).first()).toBeVisible();
  await page.getByRole('button', { name: 'Add band' }).click();
  await page.getByRole('button', { name: 'Save time bands' }).click();
  await expect.poll(() => puts.length).toBe(2);
  expect(puts[0]).toEqual(['settings', { queue_enabled: true, cash_gate_enabled: false, cash_gate_limit: '0.00', reserve_km: 10, reserve_hold_minutes: 20, grace_min_minutes: 3, grace_max_minutes: 15 }]);
  expect(puts[1][1].bands).toEqual([{ days: 31, start: '06:00', end: '09:30', target_gap_min: 5, min_load_pct: 80, max_wait_min: 15 }]);
});
