import { test, expect } from '@playwright/test';

const driver = {
  id: 17,
  username: 'driver_e2e',
  name: 'Test Driver',
  role: 'driver',
  company_id: 17,
  company_name: 'Test Company',
};

// The route bends at BEND; the bus and stage 1 both sit exactly on that vertex.
const BEND = { latitude: -1.3, longitude: 36.81 };
const routeGeometry = {
  type: 'LineString',
  coordinates: [
    [36.795, -1.31],
    [BEND.longitude, BEND.latitude],
    [36.825, -1.31],
  ],
};
const stage = (id, order, name, latitude, longitude) => ({
  id, order, name, latitude, longitude, source: 'manual', booking_count: 0, passenger_count: 0, passengers: [],
});

const json = (route, body, status = 200) => route.fulfill({
  status,
  contentType: 'application/json',
  body: JSON.stringify(body),
});

const bendTrip = {
  geometry: routeGeometry,
  stages: [
    stage(1, 1, 'Bend Stage', BEND.latitude, BEND.longitude),
    stage(2, 2, 'End Stage', -1.31, 36.825),
  ],
  position: () => BEND,
};

async function openLiveMap(page, trip = bendTrip) {
  await page.route('**/api/**', async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === '/api/users/csrf/') return json(route, { csrfToken: 'e2e' });
    if (pathname === '/api/users/profile/') return json(route, { user: driver });
    if (pathname === '/api/drivers/me/') return json(route, { id: 17, name: 'Test Driver' });
    if (pathname === '/api/bookings/driver/17/') {
      return json(route, {
        driver: { id: 17, ...trip.position(), heading: 90, location_updated_at: new Date().toISOString() },
        active_trip: {
          id: 5,
          trip_id: 5,
          status: 'departed',
          route_geometry: trip.geometry,
          stages: trip.stages,
          bookings: [],
        },
      });
    }
    return json(route, []);
  });
  await page.addInitScript((user) => {
    localStorage.setItem('user_session', JSON.stringify(user));
  }, driver);
  await page.goto('/driver/location');
}

// The 3D bus is a Leaflet marker, so it must stay on its road through every pan and the
// animated zoom. Stage 1 is a real Leaflet marker at the same spot; every frame the bus
// canvas centre is compared with that marker's anchor point.
test('the 3D bus stays on its road while the map pans and zooms', async ({ page }) => {
  test.setTimeout(60000);
  await openLiveMap(page);

  const canvas = page.locator('.leaflet-marker-pane canvas');
  await expect(canvas).toHaveCount(1, { timeout: 20000 });
  await expect(page.locator('.leaflet-marker-pane canvas')).toHaveCount(1);
  const pin = page.locator('.stage3d--first');
  await expect(pin).toBeVisible();

  await page.evaluate(() => {
    window.__busErrors = [];
    const frame = () => {
      const bus = document.querySelector('.leaflet-marker-pane canvas')?.getBoundingClientRect();
      const pinBox = document.querySelector('.stage3d--first')?.getBoundingClientRect();
      if (bus && pinBox) {
        // The stage pin is 44 px wide and its tip (the anchor) is 42 px down.
        const dx = bus.left + bus.width / 2 - (pinBox.left + 22);
        const dy = bus.top + bus.height / 2 - (pinBox.top + 42);
        window.__busErrors.push(Math.hypot(dx, dy));
      }
      requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  });

  // On first load the bus glides in from its first fix: start once it has settled on the stage.
  await expect(async () => {
    await page.evaluate(() => { window.__busErrors.length = 0; });
    await page.waitForTimeout(1500);
    const settled = await page.evaluate(() => window.__busErrors);
    expect(settled.length).toBeGreaterThan(10);
    expect(Math.max(...settled)).toBeLessThanOrEqual(2);
  }).toPass({ timeout: 20000 });
  await page.evaluate(() => { window.__busErrors.length = 0; });

  // Put the bus well off the map centre so zooming moves it across the screen.
  await page.mouse.move(500, 300);
  await page.mouse.down();
  for (let i = 1; i <= 10; i += 1) await page.mouse.move(500 - 25 * i, 300 + 8 * i);
  await page.mouse.up();
  await page.waitForTimeout(1200);

  const zoomIn = page.getByRole('button', { name: 'Zoom in' });
  const zoomOut = page.getByRole('button', { name: 'Zoom out' });
  for (const button of [zoomIn, zoomIn, zoomOut, zoomOut, zoomOut, zoomIn]) {
    await button.click();
    await page.waitForTimeout(120);
  }
  await page.mouse.move(640, 360);
  for (let i = 0; i < 3; i += 1) {
    await page.mouse.wheel(0, -60);
    await page.waitForTimeout(100);
  }
  await page.mouse.wheel(0, 120);
  await page.waitForTimeout(800);

  const errors = await page.evaluate(() => window.__busErrors);
  expect(errors.length).toBeGreaterThan(60);
  expect(Math.max(...errors)).toBeLessThanOrEqual(2);
});

// A driving bus: each poll reports it further along a straight road, and the map glides it
// between fixes, so it moves on every frame. Zooming then must not pull it off the road.
// The road runs between two stage pins (real Leaflet markers), so every frame the road on
// screen is the line through their anchors, and the bus centre must stay on that line.
test('a moving 3D bus stays on its road while the map zooms', async ({ page }) => {
  test.setTimeout(90000);
  const start = { latitude: -1.3, longitude: 36.8 };
  const end = { latitude: -1.33, longitude: 36.83 };
  let firstPoll = null;
  await openLiveMap(page, {
    geometry: {
      type: 'LineString',
      coordinates: [[start.longitude, start.latitude], [end.longitude, end.latitude]],
    },
    stages: [
      stage(1, 1, 'Start Stage', start.latitude, start.longitude),
      stage(2, 2, 'End Stage', end.latitude, end.longitude),
    ],
    // Fast (about 150 m/s) so that a bus trailing its road by even a few frames shows up.
    position: () => {
      firstPoll ??= Date.now();
      const f = Math.min(0.95, 0.05 + (Date.now() - firstPoll) / 1000 / 30);
      return {
        latitude: start.latitude + f * (end.latitude - start.latitude),
        longitude: start.longitude + f * (end.longitude - start.longitude),
      };
    },
  });

  await expect(page.locator('.leaflet-marker-pane canvas')).toHaveCount(1, { timeout: 20000 });
  await expect(page.locator('.stage3d--first')).toHaveCount(1);
  await page.evaluate(() => {
    window.__busErrors = [];
    const anchor = (el) => {
      const box = el.getBoundingClientRect();
      return { x: box.left + 22, y: box.top + 42 };
    };
    const frame = () => {
      const bus = document.querySelector('.leaflet-marker-pane canvas')?.getBoundingClientRect();
      const pins = document.querySelectorAll('.stage3d');
      if (bus && pins.length === 2) {
        const a = anchor(pins[0]);
        const b = anchor(pins[1]);
        const x = bus.left + bus.width / 2;
        const y = bus.top + bus.height / 2;
        const off = Math.abs((b.x - a.x) * (a.y - y) - (a.x - x) * (b.y - a.y)) / Math.hypot(b.x - a.x, b.y - a.y);
        window.__busErrors.push(off);
      }
      requestAnimationFrame(frame);
    };
    requestAnimationFrame(frame);
  });

  // Close in, where a driving bus covers many pixels a second, then let it start gliding.
  const zoomIn = page.getByRole('button', { name: 'Zoom in' });
  const zoomOut = page.getByRole('button', { name: 'Zoom out' });
  // dispatchEvent: the Dashboard button can sit over Leaflet's zoom control.
  for (let i = 0; i < 7; i += 1) {
    await zoomIn.dispatchEvent('click');
    await page.waitForTimeout(350);
  }
  await page.waitForTimeout(6000);
  // Pan across the road so the zoom centre is off it: a bus trailing the zoom then leaves the road.
  await page.mouse.move(600, 400);
  await page.mouse.down();
  for (let i = 1; i <= 10; i += 1) await page.mouse.move(600 + 25 * i, 400 - 25 * i);
  await page.mouse.up();
  await page.waitForTimeout(1200);
  await page.evaluate(() => { window.__busErrors.length = 0; });

  for (const button of [zoomOut, zoomIn, zoomOut, zoomIn, zoomIn, zoomOut]) {
    await button.dispatchEvent('click');
    await page.waitForTimeout(400);
  }
  await page.mouse.move(640, 360);
  for (const dy of [-60, -60, 60, 60, -60, 60]) {
    await page.mouse.wheel(0, dy);
    await page.waitForTimeout(150);
  }
  await page.waitForTimeout(600);

  const errors = await page.evaluate(() => window.__busErrors);
  expect(errors.length).toBeGreaterThan(30);
  // At 150 m/s a lone frame where the bus and the stage pins repaint out of step
  // can read a few px (up to ~9 on CI runners). The old drift reads 95-105 px at
  // its worst and stays off the road for whole zooms (p95 4.6-5.8), so both checks catch it.
  const sorted = [...errors].sort((a, b) => a - b);
  expect(sorted[Math.floor(sorted.length * 0.95)]).toBeLessThanOrEqual(3);
  expect(sorted[sorted.length - 1]).toBeLessThanOrEqual(15);
});
