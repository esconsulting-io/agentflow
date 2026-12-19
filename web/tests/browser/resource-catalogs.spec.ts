import { expect, test } from "@playwright/test";

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

// Skills catalog, permissions and read recovery now have dedicated Skills workflow coverage.

test("collection navigation works across areas, browser history, and narrow screens", async ({ page }) => {
  await page.goto("/configuration/agents");
  await page.getByRole("navigation", { name: "Area pages", exact: true }).getByRole("link", { name: "Skills", exact: true }).click();
  await expect(page.getByRole("table", { name: "Skills", exact: true })).toBeVisible();
  await page.getByRole("navigation", { name: "Product areas", exact: true }).getByRole("link", { name: "Agent Context", exact: true }).click();
  await page.getByRole("navigation", { name: "Area pages", exact: true }).getByRole("link", { name: "Knowledge Bases", exact: true }).click();
  await expect(page.getByRole("table", { name: "Knowledge Bases", exact: true })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole("heading", { name: "Files", exact: true, level: 1})).toBeVisible();
  await page.goForward();
  await expect(page.getByRole("table", { name: "Knowledge Bases", exact: true })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole("button", { name: "Open navigation", exact: true }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Open navigation", exact: true })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("live entry never fetches demo resource catalogs", async ({ page }) => {
  await page.unroute("**/api/runtime-config");
  const demoReads: string[] = [];
  page.on("request", request => { if (request.url().includes("/demo/")) demoReads.push(request.url()); });
  await page.goto("/configuration/skills");
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeVisible();
  await expect(page.getByRole("table")).toHaveCount(0);
  expect(demoReads).toEqual([]);
});
