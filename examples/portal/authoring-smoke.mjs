import assert from "node:assert/strict";
import { chromium, expect } from "@playwright/test";

const gateway = (process.env.APIM_BASE_URL || "http://localhost:8000").replace(/\/$/, "");
const consoleURL = `${gateway}/apim/console/`;
const clientId = process.env.APIM_CLIENT_ID || "local-dev-client";
const clientSecret = process.env.APIM_CLIENT_SECRET || "local-dev-client-secret";
const id = `smoke-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
const product = `${id}-product`;
const allApis = `${id}-all-apis`;
const version = `${id}-v2`;
const versionSet = `${id}-versions`;
let subscription = null;
const tokenResponse = await fetch(`${gateway}/apim/oauth2/v2.0/token`, {
  method: "POST",
  headers: { "Content-Type": "application/x-www-form-urlencoded" },
  body: new URLSearchParams({ grant_type: "client_credentials", client_id: clientId, client_secret: clientSecret }),
});
if (!tokenResponse.ok) throw new Error(`Token request failed: ${tokenResponse.status} ${await tokenResponse.text()}`);
const headers = {
  Authorization: `Bearer ${(await tokenResponse.json()).access_token}`,
  "Content-Type": "application/json",
};
const visitorHeaders = { "X-Apim-Portal-User": "demo-dev", "Content-Type": "application/json" };
const errors = [];
const browser = await chromium.launch({
  headless: true,
  channel: process.env.PLAYWRIGHT_CHANNEL || "chrome",
});
const page = await browser.newPage();
page.on("pageerror", (error) => errors.push(error.message));
async function api(path, options = {}) {
  const response = await fetch(gateway + path, options);
  if (!response.ok) throw new Error(`${options.method || "GET"} ${path}: ${response.status} ${await response.text()}`);
  return response.json();
}
async function catalog() {
  return api("/apim/portal/catalog", { headers: visitorHeaders });
}
async function mockCall(path, key) {
  const response = await fetch(gateway + path, { headers: key ? { "Ocp-Apim-Subscription-Key": key } : {} });
  return { status: response.status, body: await response.json() };
}
const tab = (name) => page.getByRole("navigation", { name: "API workflow" }).getByRole("button", { name, exact: true });
const form = (heading) => page.locator("form").filter({ has: page.getByRole("heading", { name: heading, exact: true }) });
const status = (text) => expect(page.locator("main p[role=status]").filter({ hasText: text })).toBeVisible();
const openApi = (path) =>
  page.getByRole("complementary", { name: "API explorer" }).getByRole("button").filter({ hasText: path }).click();
const openOperation = () =>
  page.getByRole("complementary", { name: "Operations" }).getByRole("button", { name: /Hello/ }).click();
try {
  await page.goto(`${consoleURL}#apis`);
  await page.getByRole("button", { name: "Sign out", exact: true }).click();
  await page.getByLabel("Client ID", { exact: true }).fill(clientId);
  await page.getByLabel("Client secret", { exact: true }).fill(clientSecret);
  await page.getByRole("button", { name: "Connect", exact: true }).click();
  await expect(page.getByRole("heading", { name: "API explorer" })).toBeVisible();
  await page.getByRole("button", { name: "Add API", exact: true }).click();
  await page.getByRole("button", { name: /HTTP Set an API suffix/ }).click();
  const settings = form("API settings");
  await settings.getByLabel("Name (resource ID)").fill(id);
  await settings.getByLabel("Display name").fill(id);
  await settings.getByLabel("API URL suffix").fill(id);
  await settings.getByLabel("Web service URL").fill("http://127.0.0.1:1");
  await settings.getByRole("button", { name: "Create API" }).click();
  await status(`Saved API ${id}.`);
  await page.getByRole("button", { name: "Add operation" }).click();
  const operation = form("Operation");
  await operation.getByLabel("Operation ID").fill("hello");
  await operation.getByLabel("Display name").fill("Hello");
  await operation.getByLabel("URL template").fill("/hello");
  await operation.getByRole("button", { name: "Create", exact: true }).click();
  await status("Saved operation hello.");
  const example = page.getByLabel("Example body");
  await expect(example).toBeEnabled();
  await page.getByLabel("Status code").fill("201");
  await example.fill("{bad");
  await page.getByRole("button", { name: "Save response example" }).click();
  await expect(page.getByText(/valid JSON/i)).toBeVisible();
  await example.fill('{"message":"hello smoke"}');
  await page.getByRole("button", { name: "Save response example" }).click();
  await status("Response example saved.");
  await expect(page.getByRole("button", { name: "Enable mocking" })).toBeEnabled();
  await page.getByRole("button", { name: "Enable mocking" }).click();
  await expect(page.getByText("Mocking is enabled on this operation.")).toBeVisible();
  await tab("Test").click();
  await api(`/apim/management/subscriptions/${allApis}`, {
    method: "PUT",
    headers,
    body: JSON.stringify({ name: allApis, scope: "all-apis", primary_key: allApis }),
  });
  await page.getByPlaceholder("Paste a subscription key").fill(allApis);
  await page.getByRole("button", { name: "Send request" }).click();
  const answer = page.getByRole("region", { name: "Response" });
  await expect(answer.locator(".status-pill").first()).toContainText("201");
  await expect(answer).toContainText("hello smoke");
  console.log("Mock example: 201 and expected body.");
  await page.getByRole("link", { name: "Products", exact: true }).click();
  await page.getByRole("button", { name: "Add product", exact: true }).click();
  const newProduct = form("New product");
  await newProduct.getByLabel("ID", { exact: true }).fill(product);
  await newProduct.getByLabel("Name", { exact: true }).fill(product);
  await newProduct.getByLabel("Require approval").check();
  await newProduct.getByRole("button", { name: "Save", exact: true }).click();
  await status(`Saved product ${product}.`);
  await page.getByRole("button", { name: `Edit ${product}`, exact: true }).click();
  await page.getByRole("button", { name: `Add ${id}`, exact: true }).click();
  await status(`Added API ${id} to product ${product}.`);
  assert.equal(
    (await catalog()).products.some((p) => p.id === product),
    false,
  );
  const editProduct = form(`Edit ${product}`);
  await editProduct.getByLabel("Publication").selectOption("published");
  await editProduct.getByRole("button", { name: "Save", exact: true }).click();
  await status(`Saved product ${product}.`);
  assert.equal(
    (await catalog()).products.some((p) => p.id === product),
    true,
  );
  console.log("Product: hidden before publication, visible after publication.");
  const sub = await api("/apim/portal/subscriptions", {
    method: "POST",
    headers: visitorHeaders,
    body: JSON.stringify({ product_id: product }),
  });
  subscription = sub.id;
  assert.equal(sub.state, "submitted");
  assert.equal((await mockCall(`/${id}/hello`, sub.keys.primary)).status, 401);
  await page.getByRole("link", { name: "Subscriptions", exact: true }).click();
  await page.getByRole("button", { name: `Approve ${subscription}`, exact: true }).click();
  await status(`Approved subscription ${subscription}.`);
  assert.deepEqual(await mockCall(`/${id}/hello`, sub.keys.primary), {
    status: 201,
    body: { message: "hello smoke" },
  });
  console.log("Subscription: pending key rejected, approved key accepted.");
  await page.getByRole("link", { name: "APIs", exact: true }).click();
  await openApi(`/${id}`);
  await tab("Versions").click();
  const newVersion = form("Create version");
  await newVersion.getByLabel("Version API ID").fill(version);
  await newVersion.getByLabel("Version label").fill("v2");
  await newVersion.getByLabel("Version set ID").fill(versionSet);
  await newVersion.getByRole("button", { name: "Create version", exact: true }).click();
  await status(`Version ${version} was created.`);
  const cloned = await api(`/apim/management/apis/${version}`, { headers });
  assert.ok(cloned.products.includes(product));
  for (const path of [`/${id}/hello`, `/${id}/v2/hello`]) {
    assert.deepEqual(await mockCall(path, sub.keys.primary), { status: 201, body: { message: "hello smoke" } });
  }
  console.log("Version: original and v2 returned the mock response.");

  const openExample = async () => {
    await openApi(`/${id} · Original`);
    await openOperation();
    await tab("Settings").click();
    await expect(example).toHaveValue(/hello smoke/);
  };
  await openExample();
  await example.fill('{"message":"unsaved draft"}');
  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Refresh", exact: true }).click();
  await openExample();
  console.log("Refresh: discarded unsaved mock draft and reloaded saved example.");
  assert.deepEqual(errors, []);
  console.log("Authoring smoke passed: mock, product approval, and version.");
} finally {
  for (const path of [
    ...(subscription ? [`/apim/management/subscriptions/${subscription}`] : []),
    `/apim/management/subscriptions/${allApis}`,
    `/apim/management/apis/${version}`,
    `/apim/management/apis/${id}`,
    `/apim/management/products/${product}`,
    `/apim/management/api-version-sets/${versionSet}`,
  ]) {
    const response = await fetch(gateway + path, { method: "DELETE", headers }).catch(() => null);
    if (!response || (!response.ok && response.status !== 404))
      console.error(`Cleanup failed: ${path} (${response?.status ?? "network error"})`);
  }
  await browser.close();
}
