// Takes the README and walkthrough screenshots in docs/images, once in light and once in dark.
//
// Start a stack with sample data first: STACK_SLOT=2 APIM_SAMPLE_DATA=true make up
// Then: APIM_BASE_URL=http://localhost:8200 node docs-screenshots.mjs   (or: make screenshots STACK_SLOT=2)
//
// The pictures should read http://localhost:8000, the address the README shows, whichever port the stack
// listens on. So the test browser answers every http://localhost:8000 request from APIM_BASE_URL and refuses
// every other address. With a stack slot, such as 8200, nothing here reaches a stack on port 8000.
import assert from "node:assert/strict";
import { mkdir } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, expect } from "@playwright/test";

const gateway = (process.env.APIM_BASE_URL || "http://localhost:8000").replace(/\/$/, "");
const shown = "http://localhost:8000";
const outDir = resolve(dirname(fileURLToPath(import.meta.url)), process.env.DOCS_IMAGES_DIR || "../../docs/images");
const only = process.env.ONLY?.split(",");
const clientId = process.env.APIM_CLIENT_ID || "local-dev-client";
const clientSecret = process.env.APIM_CLIENT_SECRET || "local-dev-client-secret";

const nav = (page) => page.getByRole("navigation", { name: "API workflow" });
const consoleReady = async (page, heading) => {
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { level: 1, name: heading, exact: true })).toBeVisible();
};
// APIs > Pets > the operation, on the tab named.
async function petsTab(page, operation, tab) {
  await page.goto(`${shown}/apim/console/#apis`);
  await consoleReady(page, "APIs");
  await page.getByRole("button", { name: /^Pets/ }).click();
  await page.getByRole("complementary", { name: "Operations" }).getByRole("button", { name: operation }).click();
  await nav(page).getByRole("button", { name: tab, exact: true }).click();
}
// Get a pet is not cached, so light and dark both reach the backend and show the same timeline.
async function sendWithKey(page, key) {
  await petsTab(page, /Get a pet/, "Test");
  if (key) {
    await page.getByLabel("Choose a saved key", { exact: true }).selectOption({ label: key });
    await expect(page.getByPlaceholder("Paste a subscription key")).not.toHaveValue("");
  }
  await page.getByRole("button", { name: "Send request" }).click();
}
async function portalAsAda(page) {
  await page.goto(`${shown}/apim/portal`);
  await page.locator("#user-select").selectOption("ada");
  await expect(page.locator("#subs-body")).toContainText("Mobile app");
  await expect(page.locator("#catalog")).toContainText("Starter");
}

// name: the file stem; path: the address to open; height: the picture's height (the width is 1280);
// prepare: waits until the page shows what the picture is for. Rows that send calls come after the rows
// that count them, so every row sees the same traffic in light and in dark.
const shots = [
  {
    name: "start-page",
    path: "/",
    height: 840,
    prepare: (page) => expect(page.getByRole("link").first()).toBeVisible(),
  },
  {
    name: "console-overview",
    path: "/apim/console/#overview",
    height: 800,
    prepare: (page) => consoleReady(page, "Overview"),
  },
  {
    name: "console-analytics",
    path: "/apim/console/#analytics",
    height: 800,
    prepare: async (page) => {
      await consoleReady(page, "Analytics");
      await expect(page.getByRole("figure", { name: "Requests" })).toBeVisible();
      await expect(page.getByRole("figure", { name: "Average response time" })).toBeVisible();
    },
  },
  {
    name: "console-policy",
    path: "/apim/console/#apis",
    height: 1060,
    prepare: async (page) => {
      await petsTab(page, /Find pets by status/, "Design");
      await expect(page.locator(".policy-form")).toContainText("<policies>");
    },
  },
  {
    name: "console-trace",
    path: "/apim/console/#traces",
    height: 1000,
    prepare: async (page) => {
      await consoleReady(page, "Request traces");
      await page.locator(".trace-chip").first().click();
      await expect(page.getByRole("region", { name: "Request timeline" })).toBeVisible();
    },
  },
  {
    name: "portal",
    path: "/apim/portal",
    height: 1110,
    prepare: portalAsAda,
  },
  {
    name: "portal-scalar",
    path: "/apim/portal",
    height: 800,
    prepare: async (page) => {
      await portalAsAda(page);
      await page.locator("#api-select").selectOption({ label: "Pets" });
      await page.locator("#key-select").selectOption("mobile-app-sample-key");
      const reference = page.frameLocator("#api-reference iframe");
      await expect(reference.getByRole("heading", { name: "Pets", exact: true })).toBeVisible();
      await page.locator("#explore-api").scrollIntoViewIfNeeded();
      await page.locator("#explore-api").evaluate((heading) => heading.scrollIntoView({ block: "start" }));
    },
    scrolled: true,
  },
  {
    name: "console-test",
    path: "/apim/console/#apis",
    height: 1370,
    prepare: async (page) => {
      await sendWithKey(page, "Mobile app · primary · active");
      await expect(page.locator(".status-pill").first()).toContainText("200 OK");
      await expect(page.getByText("Timeline", { exact: true })).toBeVisible();
    },
  },
  {
    name: "console-test-refused",
    path: "/apim/console/#apis",
    height: 1100,
    prepare: async (page) => {
      await sendWithKey(page, null);
      await expect(page.locator(".status-pill").first()).toContainText("401");
    },
  },
];

// The sample data sends 48 calls after start-up. Count them before taking any picture.
async function waitForSampleTraffic() {
  const token = await fetch(`${gateway}/apim/oauth2/v2.0/token`, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "client_credentials", client_id: clientId, client_secret: clientSecret }),
  });
  assert.ok(token.ok, `Token request failed: ${token.status}. Is a stack running at ${gateway}?`);
  const headers = { Authorization: `Bearer ${(await token.json()).access_token}` };
  await expect
    .poll(
      async () => {
        const response = await fetch(`${gateway}/apim/management/monitoring/requests?limit=100`, { headers });
        return response.ok ? (await response.json()).items.length : 0;
      },
      { message: "waiting for the sample data traffic (48 calls)", timeout: 60_000 },
    )
    .toBeGreaterThanOrEqual(48);
}

const upstream = [];
const refused = [];
function answerFromGateway(context) {
  return context.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== shown) {
      refused.push(url.href);
      return route.abort();
    }
    if (url.pathname === "/favicon.ico") return route.fulfill({ status: 204 });
    upstream.push(`${route.request().method()} ${url.pathname}`);
    // The stack is asked in its own address; its answers are used as they are.
    return route.fulfill({
      response: await route.fetch({
        url: gateway + url.pathname + url.search,
        headers: { ...route.request().headers(), host: "localhost:8000" },
      }),
    });
  });
}

await mkdir(outDir, { recursive: true });
await waitForSampleTraffic();
const browser = await chromium.launch({ headless: true, channel: process.env.PLAYWRIGHT_CHANNEL || "chrome" });
try {
  for (const shot of shots.filter((item) => !only || only.includes(item.name))) {
    for (const colorScheme of ["light", "dark"]) {
      const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme });
      await answerFromGateway(context);
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", (error) => errors.push(error.message));
      await page.goto(shown + shot.path);
      await shot.prepare(page);
      await expect(page.locator("[aria-busy=true], .spinner, [role=progressbar]")).toHaveCount(0);
      assert.deepEqual(errors, []);
      const file = resolve(outDir, `${shot.name}-${colorScheme}.png`);
      if (shot.scrolled) await page.screenshot({ path: file });
      else
        await page.screenshot({ path: file, fullPage: true, clip: { x: 0, y: 0, width: 1280, height: shot.height } });
      console.log(`wrote ${file}`);
      await context.close();
    }
  }
} finally {
  await browser.close();
}
assert.deepEqual(refused, [], "the browser asked for an address other than http://localhost:8000");
console.log(`${upstream.length} requests, all http://localhost:8000 answered by ${gateway}; none refused.`);
