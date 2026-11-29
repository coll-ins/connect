import { test, expect } from '@playwright/test';

const admin = { id: 1, username: 'platform_admin_e2e', name: 'Platform Admin', role: 'platform_admin', is_staff: true, is_superuser: true };
const json = (route, body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) });
const at = '2026-11-30T09:00:00Z';
const rows = [
  { id: 12, trans_id: 'QWE1234ABC', amount: '250.00', bill_ref: 'KBX 99', status: 'unmatched', created_at: at, bus: null },
  { id: 11, trans_id: 'RTY5678DEF', amount: '300.00', bill_ref: 'KBE465S', status: 'claimed', created_at: at,
    bus: { id: 4, bus_number: 'KBE465S', company: 'Alpha SACCO' } },
];

async function open(page, calls) {
  await page.route('**/api/**', async (route) => {
    const url = new URL(route.request().url());
    const { pathname } = url;
    if (pathname === '/api/users/csrf/') return json(route, { csrfToken: 'e2e' });
    if (pathname === '/api/users/profile/') return json(route, { user: admin });
    if (pathname === '/api/fleet/platform/c2b/') return json(route, { results: rows, next_before: null, counts: { unmatched: 1, claimed: 1 } });
    if (pathname === '/api/fleet/platform/c2b/buses/') return json(route, { results: [{ id: 4, bus_number: 'KBE465S', company: 'Alpha SACCO' }] });
    if (pathname === '/api/fleet/platform/ussd-refunds/') {
      return json(route, { results: [{ id: 7, amount: '200.00', seats: 2, status: 'refund_due', receipt: 'NLJ7RT61SV', phone_end: '678',
        bus_number: 'KBE465S', company: 'Alpha SACCO', route: 'CBD - Rongai', departure_at: at, created_at: at, reason: 'trip cancelled' }] });
    }
    if (pathname.startsWith('/api/fleet/platform/')) { calls.push([pathname, route.request().postDataJSON()]); return json(route, rows[0]); }
    return json(route, []);
  });
  await page.addInitScript((user) => { localStorage.setItem('user_session', JSON.stringify(user)); }, admin);
  await page.goto('/platform-admin/paybill');
}

test('platform admin assigns an unmatched Paybill payment to a bus', async ({ page }) => {
  const calls = [];
  await open(page, calls);
  await expect(page.getByRole('heading', { name: 'Paybill payments to review' })).toBeVisible();
  const row = page.getByRole('row').filter({ hasText: 'QWE1234ABC' });
  await expect(row).toContainText('KES 250.00');
  await expect(row).toContainText('KBX 99');
  await expect(page.getByRole('row').filter({ hasText: 'RTY5678DEF' }).getByRole('button')).toHaveCount(0);
  await row.getByRole('button', { name: 'Assign to bus' }).click();
  const dialog = page.getByRole('dialog', { name: /Assign KES 250.00 to a bus/ });
  await dialog.getByLabel('Fleet number').fill('KBE');
  await dialog.getByRole('button', { name: 'Find bus' }).click();
  await expect(dialog.getByRole('button', { name: 'Assign payment' })).toBeDisabled();
  await dialog.getByLabel(/KBE465S/).check();
  await dialog.getByLabel('Note (optional)').fill('Typed KBX for KBE');
  await dialog.getByRole('button', { name: 'Assign payment' }).click();
  await expect.poll(() => calls).toEqual([['/api/fleet/platform/c2b/12/assign/', { bus_id: 4, note: 'Typed KBX for KBE' }]]);
});

test('resolving needs a note', async ({ page }) => {
  const calls = [];
  await open(page, calls);
  await page.getByRole('row').filter({ hasText: 'QWE1234ABC' }).getByRole('button', { name: 'Mark resolved' }).click();
  const dialog = page.getByRole('dialog', { name: /Mark KES 250.00 resolved/ });
  await expect(dialog.getByRole('button', { name: 'Mark resolved' })).toBeDisabled();
  await dialog.getByLabel('What happened').fill('Refunded by hand');
  await dialog.getByRole('button', { name: 'Mark resolved' }).click();
  await expect.poll(() => calls).toEqual([['/api/fleet/platform/c2b/12/resolve/', { note: 'Refunded by hand' }]]);
});

test('USSD fares owed back are listed and recorded with a note', async ({ page }) => {
  const calls = [];
  await open(page, calls);
  const row = page.getByRole('row').filter({ hasText: 'NLJ7RT61SV' });
  await expect(row).toContainText('KES 200.00');
  await expect(row).toContainText('The company cancelled the trip');
  await row.getByRole('button', { name: 'Record refund' }).click();
  const dialog = page.getByRole('dialog', { name: /Record refund of KES 200.00/ });
  await expect(dialog.getByRole('button', { name: 'Record refund' })).toBeDisabled();
  await dialog.getByLabel('How it was sent back').fill('Sent by M-Pesa');
  await dialog.getByRole('button', { name: 'Record refund' }).click();
  await expect.poll(() => calls).toEqual([['/api/fleet/platform/ussd-refunds/7/refunded/', { note: 'Sent by M-Pesa' }]]);
});
