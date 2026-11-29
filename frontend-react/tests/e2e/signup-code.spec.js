import { test, expect } from '@playwright/test';

async function stubCsrf(page) {
  await page.route('**/api/users/csrf/', (route) => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({ csrfToken: 'playwright-test-csrf' }),
  }));
}

const USER = { id: 41, username: 'user_254755000333', name: 'Alice Wanjiru', phone_number: '+254755000333', role: 'passenger' };

async function fillForm(page) {
  await page.getByLabel('First name').fill('Alice');
  await page.getByLabel('Last name').fill('Wanjiru');
  await page.getByLabel('Phone number').fill('0755000333');
  await page.getByRole('textbox', { name: 'Password' }).fill('StrongPassword123!');
  await page.getByRole('checkbox', { name: /I agree to the Terms of Service/ }).check();
}

test('signup shows the code step when the server asks, sends the code and signs in with it', async ({ page }) => {
  const registered = [];
  let codeRequests = 0;
  await stubCsrf(page);
  await page.route('**/api/users/signup/code/', async (route) => {
    codeRequests += 1;
    expect(route.request().postDataJSON()).toEqual({ phone_number: '0755000333' });
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ message: 'ok' }) });
  });
  await page.route('**/api/users/register/', async (route) => {
    const body = route.request().postDataJSON();
    registered.push(body);
    if (body.code !== '482913') {
      await route.fulfill({
        status: 400, contentType: 'application/json',
        body: JSON.stringify({ error: 'Confirm this number first: tap "Send code", then enter the 6-digit code we text to it.', code_required: true }),
      });
      return;
    }
    await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ message: 'Account created', user: USER }) });
  });
  await page.route('**/api/users/profile/', (route) => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({ user: USER }),
  }));

  await page.goto('/signup');
  await expect(page.getByLabel('Confirmation code')).toHaveCount(0);
  await fillForm(page);
  await page.getByRole('button', { name: 'Create account' }).click();

  // The server asked: the code step appears, focused, with the reason.
  await expect(page.getByRole('alert')).toContainText('Send code');
  const code = page.getByLabel('Confirmation code');
  await expect(code).toBeVisible();
  await expect(code).toBeFocused();
  expect(registered[0].code).toBeUndefined();

  await page.getByRole('button', { name: 'Send code', exact: true }).click();
  await expect(page.getByText(/We texted a 6-digit code to 0755000333/)).toBeVisible();
  await expect(page.getByRole('button', { name: /Send again in \d+s/ })).toBeDisabled();
  expect(codeRequests).toBe(1);

  await code.fill('a1 b2');               // only digits are kept
  await expect(code).toHaveValue('12');
  await code.fill('482913');
  await page.getByRole('button', { name: 'Create account' }).click();
  await expect(page).toHaveURL(/\/passenger$/);
  expect(registered[1].code).toBe('482913');
});

test('a wrong code keeps the code step open and says so', async ({ page }) => {
  await stubCsrf(page);
  await page.route('**/api/users/register/', (route) => route.fulfill({
    status: 400, contentType: 'application/json',
    body: JSON.stringify({ error: 'That code is wrong or has expired. Request a new code and try again.', code_required: true }),
  }));
  await page.goto('/signup');
  await fillForm(page);
  await page.getByRole('button', { name: 'Create account' }).click();
  await page.getByLabel('Confirmation code').fill('000000');
  await page.getByRole('button', { name: 'Create account' }).click();
  await expect(page.getByRole('alert')).toContainText('wrong or has expired');
  await expect(page.getByLabel('Confirmation code')).toHaveAttribute('aria-invalid', 'true');
  await expect(page).toHaveURL(/\/signup$/);
});
