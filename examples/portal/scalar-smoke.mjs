import assert from 'node:assert/strict';
import { chromium, expect } from '@playwright/test';

const baseURL = (process.env.APIM_BASE_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');
const browser = await chromium.launch({ headless: true, channel: process.env.PLAYWRIGHT_CHANNEL || 'chrome' });
const context = await browser.newContext();
const externalRequests = [];
await context.route('**/*', async (route) => {
  if (new URL(route.request().url()).origin !== new URL(baseURL).origin) {
    externalRequests.push(route.request().url());
    await route.abort();
  } else await route.continue();
});
const page = await context.newPage();
const errors = [];
page.on('pageerror', (error) => errors.push(error.message));
try {
  await page.goto(baseURL + '/apim/portal');
  await expect(page.locator('#key-select option')).toHaveCount(2);
  await expect(page.locator('#user-label')).toHaveText('Viewing as');
  await expect(page.locator('#portal-token')).toBeHidden();
  await expect(page.locator('#portal-sign-out')).toBeHidden();
  for (const width of [390, 679, 1048]) {
    await page.setViewportSize({width, height:903});
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  }
  await page.emulateMedia({colorScheme:'dark'});
  await expect(page.locator('html')).toHaveAttribute('data-theme','dark');
  await page.locator('#theme-select').selectOption('light');
  await expect(page.locator('html')).toHaveAttribute('data-theme','light');
  await page.reload();
  await expect(page.locator('#theme-select')).toHaveValue('light');
  await page.locator('#theme-select').selectOption('system');
  await page.emulateMedia({colorScheme:'light'});
  await expect(page.locator('html')).toHaveAttribute('data-theme','light');
  await expect(page.locator('#key-select option')).toHaveCount(2);
  await page.locator('#version-select').selectOption('echo-v2');
  await page.locator('#key-select').selectOption('scalar-demo-key');
  const reference = page.frameLocator('#api-reference iframe');
  await reference.getByRole('heading', { name: 'Echo v2', exact: true }).waitFor();
  await expect(reference.locator('body')).toHaveClass(/\blight-mode\b/);
  await page.emulateMedia({colorScheme:'dark'});
  await expect(reference.locator('body')).toHaveClass(/\bdark-mode\b/);
  await page.locator('#theme-select').selectOption('light');
  await expect(reference.locator('body')).toHaveClass(/\blight-mode\b/);
  await page.locator('#theme-select').selectOption('dark');
  await page.emulateMedia({colorScheme:'light'});
  await expect(reference.locator('body')).toHaveClass(/\bdark-mode\b/);
  await page.locator('#theme-select').selectOption('light');
  await expect(reference.locator('body')).toHaveClass(/\blight-mode\b/);
  await page.setViewportSize({width:1440, height:903});
  await reference.getByRole('link', { name: /Echo JSON v2/ }).click();
  const operation = reference.getByRole('region', { name: 'Echo JSON v2' });
  await operation.getByRole('button', { name: 'Test Request (post /json)' }).click();
  const waitForCall = () => page.waitForResponse((response) => response.url() === baseURL + '/echo/v2/json'
    && response.request().method() === 'POST');
  const firstResponse = waitForCall();
  await reference.getByRole('button', { name: /Send post request/ }).first().click();
  const first = await firstResponse;
  assert.equal(first.status(), 200);
  assert.equal(first.request().headers()['x-echo-key'], 'scalar-demo-key');
  assert.equal(first.request().headers().authorization, undefined);
  assert.deepEqual(await first.json(), { message: 'hello v2' });
  const requestBody = reference.locator('.cm-content[contenteditable="true"]').first();
  await requestBody.fill('{"message":"edited locally"}');
  await page.locator('#theme-select').selectOption('dark');
  await expect(reference.locator('body')).toHaveClass(/\bdark-mode\b/);
  await expect(requestBody).toHaveText('{"message":"edited locally"}');
  const editedResponse = waitForCall();
  await reference.getByRole('button', { name: /Send post request/ }).first().click();
  assert.deepEqual(await (await editedResponse).json(), { message: 'edited locally' });
  assert.ok(!JSON.stringify(await context.storageState({ indexedDB: true })).includes('scalar-demo-key'));
  for (const frame of page.frames()) {
    assert.ok(!(await frame.evaluate(() => JSON.stringify(sessionStorage))).includes('scalar-demo-key'));
  }
  if (process.env.SCALAR_SCREENSHOT) await page.screenshot({ path: process.env.SCALAR_SCREENSHOT, fullPage: true });
  await page.locator('#user-select').selectOption('other-dev');
  await expect(page.locator('#key-select option')).toHaveCount(1);
  await reference.getByRole('heading', { name: 'Echo v1', exact: true }).waitFor();
  await expect(reference.locator('body')).toHaveClass(/\bdark-mode\b/);
  assert.ok(!(await reference.locator('body').innerText()).includes('scalar-demo-key'));
  assert.deepEqual(externalRequests, []);
  assert.deepEqual(errors, []);
  console.log('PASS: offline Scalar rendering, system and manual appearance, version selection, custom subscription header, POST examples, draft preserved across theme change, no persisted key and identity reset');
} finally {
  await browser.close();
}
