import { test, expect } from '@playwright/test';
import { openCompanyPage } from './fe-b-helpers.js';

const json = (route, body, status = 200) => route.fulfill({
  status, contentType: 'application/json', body: JSON.stringify(body),
});
const soon = new Date(Date.now() + 3600e3).toISOString();

async function mockPublic(page, handler) {
  await page.route('**/api/**', async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === '/api/users/csrf/') return json(route, { csrfToken: 'e2e' });
    if (pathname === '/api/users/profile/') return json(route, { detail: 'no' }, 401);
    return handler(pathname, route);
  });
}

test('bus QR page shows the fleet number and next trips without signing in', async ({ page }) => {
  await mockPublic(page, (path, route) => {
    if (path === '/api/fleet/b/3/KBE465S/') {
      return json(route, {
        company: { id: 3, name: 'Alpha SACCO' },
        bus: { fleet_number: 'KBE 465S', vehicle: '14-seater matatu', seats: 14 },
        trips: [{ id: 9, route: 'CBD to Rongai', from: 'CBD', to: 'Rongai', departure_at: soon, price: '100.00', status: 'scheduled' }],
      });
    }
    return json(route, []);
  });
  await page.goto('/b/3/KBE465S');
  await expect(page.getByLabel('Fleet number KBE 465S')).toBeVisible();
  await expect(page.locator('.fleet-row-main strong')).toHaveText('CBD to Rongai');
  await expect(page.getByText('KES 100.00')).toBeVisible();
  await expect(page).toHaveURL(/\/b\/3\/KBE465S$/);
});

test('stage QR page lists the next buses by fleet number', async ({ page }) => {
  await mockPublic(page, (path, route) => {
    if (path === '/api/fleet/s/3/12/') {
      return json(route, {
        company: { id: 3, name: 'Alpha SACCO' },
        stage: { id: 12, name: 'Kencom', route: 'CBD to Rongai', from: 'CBD', to: 'Rongai' },
        next_buses: ['A1', 'B2', 'C3'].map((n, i) => ({ trip_id: i + 1, fleet_number: n, departure_at: soon, status: 'scheduled' })),
      });
    }
    return json(route, []);
  });
  await page.goto('/s/3/12');
  await expect(page.getByRole('heading', { name: 'Kencom' })).toBeVisible();
  await expect(page.locator('.fleet-badge')).toHaveText(['A1', 'B2', 'C3']);
});

test('an unknown code says so and leaks nothing', async ({ page }) => {
  await mockPublic(page, (path, route) => json(route, { detail: 'Not found.' }, 404));
  await page.goto('/b/3/NOPE');
  await expect(page.getByRole('alert')).toContainText('could not find this bus');
});

test('the manager sees printable codes under Bus & stage codes', async ({ page }) => {
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>';
  await openCompanyPage(page, 'company_manager', '/company-manager/fleet-qr', (path) => {
    if (path === '/api/fleet/qr/sheet/') {
      return { body: {
        buses: [{ id: 1, fleet_number: 'KBE 465S', url: 'x', svg }],
        stages: [{ id: 2, name: 'Kencom', route: 'CBD to Rongai', url: 'y', svg }],
      } };
    }
    return undefined;
  });
  await expect(page.getByRole('heading', { name: 'Bus and stage codes' })).toBeVisible();
  await expect(page.getByRole('img', { name: 'QR code for bus KBE 465S' })).toBeVisible();
  await expect(page.getByRole('img', { name: 'QR code for Kencom' })).toBeVisible();
  await expect(page.getByRole('button', { name: 'Print sheet' })).toBeEnabled();
});
