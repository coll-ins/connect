import { test, expect } from '@playwright/test';
import { collectPageErrors, openCompanyPage } from './fe-b-helpers.js';

const at = '2026-11-30T09:00:00Z';
const desk = {
  bus: { id: 4, fleet_number: 'KBE465S' }, date: '2026-11-30',
  trips: [{ trip_id: 9, route: 'CBD - Rongai', departure_at: at, status: 'completed', seats_counted: 10, seats_paid_app: 7,
    seats_refunded: 0, cash_recorded_seats: 2, seats_cash: 3, avg_fare: '100.00', expected_cash: '300.00', uncounted: false,
    paid_exceeds_count: false, spot_checks: [], seats_paid_ussd: 2,
    ussd_payments: [{ id: 3, seats: 2, from: 'Kencom', to: 'Rongai', fare: '140.00', fee: '60.00', amount: '200.00',
      receipt: 'NLJ7RT61SV', phone_end: '678', paid_at: at }] }],
  totals: { trips: 1, trips_uncounted: 0, seats_counted: 10, seats_paid_app: 7, seats_cash: 3, expected_cash: '300.00',
    declared: '250.00', remitted: '200.00', outstanding: '50.00', variance: '-50.00' },
  shifts: [{ id: 1, opened_at: at, closed_at: at, undeclared: false, declared: '250.00' }],
  remittances: [{ id: 5, amount: '200.00', mpesa_ref: 'QWE1234ABC', status: 'claimed', at }],
};
const handler = (posts) => (path) => {
  if (path === '/api/fleet/desk/') return { body: desk };
  if (path === '/api/fleet/remittances/') return { body: { remittances: [] } };
  if (path.startsWith('/api/fleet/remittance/')) { posts.push(path); return { body: { id: 5, status: 'confirmed' } }; }
  return undefined;
};

test('manager types a fleet number and reads the bus day, then confirms the remittance', async ({ page }) => {
  const errors = collectPageErrors(page);
  const posts = [];
  await openCompanyPage(page, 'company_manager', '/company-manager/fleet-desk', handler(posts));
  await page.getByLabel('Fleet number').fill('KBE 465S');
  await page.getByRole('button', { name: 'Show day' }).click();
  const totals = page.locator('.fd-totals');
  await expect(totals.locator('.fd-total').filter({ hasText: 'Expected cash' })).toContainText('KES 300.00');
  await expect(totals.locator('.fd-total').filter({ hasText: 'Variance' })).toContainText('KES -50.00');
  await expect(totals.locator('.fd-total').filter({ hasText: 'Outstanding' })).toContainText('KES 50.00');
  await expect(page.getByText('still the route price')).toBeVisible();
  const ussd = page.getByRole('region', { name: 'Paid by USSD' });
  await expect(ussd).toContainText('2 seats Kencom to Rongai');
  await expect(ussd).toContainText('KES 140.00 fare, KES 60.00 fee');
  await expect(ussd).toContainText('M-Pesa NLJ7RT61SV, phone ending 678');
  await expect(page.getByText('2 by USSD')).toBeVisible();
  await page.getByRole('button', { name: 'Confirm received' }).click();
  await expect.poll(() => posts).toEqual(['/api/fleet/remittance/5/confirm/']);
  expect(errors).toEqual([]);
});

test('auditor sees the same day with no way to confirm or mark money', async ({ page }) => {
  await openCompanyPage(page, 'company_auditor', '/company-auditor/fleet-desk', handler([]));
  await page.getByLabel('Fleet number').fill('KBE465S');
  await page.getByRole('button', { name: 'Show day' }).click();
  await expect(page.locator('.fd-total').filter({ hasText: 'Declared' })).toContainText('KES 250.00');
  await expect(page.getByRole('button', { name: 'Confirm received' })).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Mark received' })).toHaveCount(0);
});

test('conductor must give a real M-Pesa code before anything is sent', async ({ page }) => {
  const posts = [];
  await openCompanyPage(page, 'driver', '/driver/cash', (path, request) => {
    if (path === '/api/drivers/me/') return { body: { id: 17, name: 'Test Driver' } };
    if (path === '/api/fleet/shift/') {
      return { body: { fleet_number: 'KBE465S', outstanding: '500.00', pay_reference: 'KBE465S',
        gate: { on: true, limit: '100.00', blocked: true }, shift: null, trips: [], remittances: [] } };
    }
    if (path === '/api/fleet/remit/') { posts.push(request.postDataJSON()); return { status: 201, body: {} }; }
    return undefined;
  });
  await expect(page.getByText('you cannot join the stage queue')).toBeVisible();
  await page.getByLabel('Amount sent (KES)').fill('200');
  await page.getByLabel('M-Pesa code').fill('abc');
  await page.getByRole('button', { name: 'Send code' }).click();
  await expect(page.getByRole('alert').filter({ hasText: '10 capital letters' })).toBeVisible();
  expect(posts).toEqual([]);
  await page.getByLabel('M-Pesa code').fill('qwe1234abc');
  await page.getByRole('button', { name: 'Send code' }).click();
  await expect.poll(() => posts).toEqual([{ amount: '200', mpesa_ref: 'QWE1234ABC' }]);
});

test('an unknown fleet number says so instead of asking to retry', async ({ page }) => {
  await openCompanyPage(page, 'company_manager', '/company-manager/fleet-desk', (path) => {
    if (path === '/api/fleet/desk/') return { status: 404, body: { error: 'No bus with that fleet number.' } };
    if (path === '/api/fleet/remittances/') return { body: { remittances: [] } };
    return undefined;
  });
  await page.getByLabel('Fleet number').fill('ZZZ 999');
  await page.getByRole('button', { name: 'Show day' }).click();
  await expect(page.getByText('No bus with fleet number ZZZ 999')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Retry' })).toHaveCount(0);
});

test('conductor sees the Paybill number and the account to pay into when Paybill is set up', async ({ page }) => {
  await openCompanyPage(page, 'driver', '/driver/cash', (path) => {
    if (path === '/api/drivers/me/') return { body: { id: 17, name: 'Test Driver' } };
    if (path === '/api/fleet/shift/') {
      return { body: { fleet_number: 'KBE465S', outstanding: '500.00', pay_reference: 'KBE465S',
        paybill: { paybill: '600111', account: 'KBE465S' },
        gate: { on: false, limit: null, blocked: false }, shift: null, trips: [], remittances: [] } };
    }
    return undefined;
  });
  const box = page.locator('.cc-paybill');
  await expect(box.locator('div').filter({ hasText: 'Business number' })).toContainText('600111');
  await expect(box.locator('div').filter({ hasText: 'Account number' })).toContainText('KBE465S');
  await expect(page.getByLabel('M-Pesa code')).toBeVisible();
});

test('without Paybill the conductor still gets the old instruction and no Paybill box', async ({ page }) => {
  await openCompanyPage(page, 'driver', '/driver/cash', (path) => {
    if (path === '/api/drivers/me/') return { body: { id: 17, name: 'Test Driver' } };
    if (path === '/api/fleet/shift/') {
      return { body: { fleet_number: 'KBE465S', outstanding: '0.00', pay_reference: 'KBE465S', paybill: null,
        gate: { on: false, limit: null, blocked: false }, shift: null, trips: [], remittances: [] } };
    }
    return undefined;
  });
  await expect(page.getByText('as the reference')).toBeVisible();
  await expect(page.locator('.cc-paybill')).toHaveCount(0);
});
