import { startupStatus } from "./startup-status";
import { viewportWidths } from './viewport-lanes';
import { enterAgentEdit } from "./agent-edit-actions";
import { removeAssignedResource } from "./agent-assignment-actions";
import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import type { Page, Route } from "@playwright/test";

const fixture = JSON.parse(await readFile(new URL("../../public/demo/agents.json", import.meta.url), "utf8"));
const list = "/configuration/agents";
const appointment = "10000000-0000-4000-8000-000000000002";
const operations = "10000000-0000-4000-8000-000000000006";
const detailPath = (id = appointment, section = "config") => `${list}/${id}/${section}`;
const part = (route: Route) => new URL(route.request().url()).searchParams.get("part");
function deferred() { let resolve!: () => void;const promise = new Promise<void>(r => resolve = r);return { promise, resolve }; }
async function ready(page: Page) { await page.goto(list);await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible(); }
async function open(page: Page) { await ready(page);await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible(); }

test.beforeEach(async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test("local/shell.navigation defaults collapsed and resets on reload", async ({ page }) => {
  const ownerWarnings: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && message.text().includes("Missing ref owner context")) ownerWarnings.push(message.text()); });
  await ready(page);
  const navigation = page.locator("acorn-navigation.agents-primary");
  await expect(navigation).toHaveAttribute("collapsed", "");
  await expect(navigation).toHaveCSS("width", "48px");
  await expect(page.locator(".agents-section-navigation")).toHaveCSS("width", "254px");
  await page.setViewportSize({ width: 1000, height: 960 });
  await expect(navigation).toHaveCSS("width", "48px");
  await expect(page.locator(".agents-section-navigation")).toHaveCSS("width", "254px");
  await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await expect(navigation).not.toHaveAttribute("collapsed");
  await expect(navigation).toHaveCSS("width", "254px");
  await page.getByRole("button", { name: "Collapse navigation", exact: true }).click();
  await expect(navigation).toHaveCSS("width", "48px");
  await page.getByRole("button", { name: "Expand navigation", exact: true }).click();
  await page.reload();
  await expect(navigation).toHaveAttribute("collapsed", "");
  await expect(navigation).toHaveCSS("width", "48px");
  await expect(page).toHaveURL(new RegExp(`${list}$`));
  expect(ownerWarnings).toEqual([]);
});

test("local/config.agents.list", async ({ page }) => {
  const diagnostics: string[] = [];page.on("console", message => { if (message.type() === "warning" && message.text().includes("acorn-")) diagnostics.push(message.text()); });
  await ready(page);await expect(page.getByRole("heading", { name: "Agents", exact: true , level: 1})).toBeVisible();
  await expect(page.locator("acorn-collection acorn-data-table > acorn-table")).toHaveAttribute("variant", "management");
  await expect(page.locator("acorn-collection acorn-data-table > acorn-table")).toHaveAttribute("row-dividers", "header-only");
  await expect(page.locator("thead th")).toHaveText(["Name", "Description", "Available", "Availability scope", "Created in"]);
  await expect(page.locator("tbody th[scope=row]")).toHaveCount(8);
  await expect(page.getByText("Always on", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "New agent", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "New agent", exact: true }).hover();
  await expect(page.getByRole("button", { name: "New agent", exact: true })).toHaveAccessibleDescription("Agents can’t be created in this workspace.");
  await expect(page.getByText("Agents can’t be created in this workspace.", { exact: true })).toBeHidden();
  await page.getByRole("button", { name: "New agent", exact: true }).hover();
  await expect(page.getByText("Agents can’t be created in this workspace.", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "New agent", exact: true })).toHaveAccessibleDescription("Agents can’t be created in this workspace.");
  await expect(page.getByText('Managed by AgentFlow', { exact: true })).toHaveCount(0);await expect(page.getByRole('switch', { name: 'Available: Report Writer', exact: true })).toHaveCount(0);
  await expect(page.getByText(/^1–8 of 8 agents/)).toHaveCount(0);
  await expect(page.getByText("Settings are edited where an agent was created.", { exact: false })).toHaveCount(0);
  expect(diagnostics).toEqual([]);
});

test("preview edits an owned agent's children and keeps inherited children selected", async ({ page }) => {
  const sample = structuredClone(fixture);
  const support = sample.agents.find((agent: { name: string }) => agent.name === "Customer Support");
  sample.details[operations].children = ["Appointment Scheduler", support.name];
  sample.details[appointment].parents.push("Operations Coordinator");
  sample.details[support.id].parents.push("Operations Coordinator");
  await page.route("**/demo/agents.json?*", route => route.fulfill({ json: sample }));
  await ready(page);
  await page.getByRole("link", { name: "Operations Coordinator", exact: true }).click();
  const search = page.getByRole("combobox", { name: "Child agents", exact: true });
  const chips = page.getByRole("list", { name: "Selected Child agents", exact: true }).getByRole("listitem");
  const list = page.getByRole("listbox", { name: "Child agents", exact: true });
  const inheritedOption = list.getByRole("option", { name: /^Customer Support\b/ });
  await expect(chips).toHaveText(["Appointment Scheduler", "Customer Support"]);
  await expect(chips.getByRole("button")).toHaveCount(0);
  await enterAgentEdit(page);
  await search.click();
  await expect(inheritedOption).toHaveAttribute("aria-selected", "true");
  await expect(inheritedOption).toHaveAttribute("aria-disabled", "true");
  await search.press("Escape");
  await chips.getByRole("button", { name: "Remove Appointment Scheduler", exact: true }).click();
  await expect(chips).toHaveText(["Customer Support"]);
  await search.fill("sales");
  await list.getByRole("option", { name: "Sales Assistant", exact: true }).click();
  await expect(chips).toHaveText(["Customer Support", "Sales Assistant"]);
  await search.press("Escape");
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(chips.getByRole("button")).toHaveCount(0);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(page.getByRole("list", { name: "Selected Parent agents", exact: true }).getByRole("listitem")).toHaveText(["Main agent"]);
});
test("work-area variants own collection and resource headers", async ({ page }) => {
  await ready(page);
  await expect(page.locator('.agents-inner-work')).toHaveAttribute('variant', 'shell-navigation');
  await expect(page.locator('.agents-main acorn-surface-header:visible')).toHaveCount(2);
  await page.getByRole('link', { name: 'Appointment Scheduler', exact: true }).click();
  await expect(page.locator('.agents-inner-work')).toHaveAttribute('variant', 'resource-detail-with-navigation');
  await expect(page.locator('.agents-main acorn-surface-header:visible')).toHaveCount(1);
  await expect(page.getByRole('heading', { name: 'Agent Settings', exact: true })).toBeVisible();
});
test("shared navigation hover retains the current page's filled selection", async ({ page }) => {
  await ready(page);
  await page.getByRole('button', { name: 'Expand navigation', exact: true }).click();
  const primary = page.getByRole('navigation', { name: 'Product areas', exact: true });
  const section = page.getByRole('navigation', { name: 'Area pages', exact: true });
  const palette = await primary.evaluate(node => {
    const color = (name: string) => {
      const sample = document.createElement('span');
      sample.style.backgroundColor = 'var(--acorn-' + name + ')';
      node.append(sample);
      const value = getComputedStyle(sample).backgroundColor;
      sample.remove();
      return value;
    };
    return { muted: color('fg-muted'), hover: color('state-hover'), text: color('fg'), selected: color('state-selected'), border: color('border') };
  });
  expect(palette.selected).not.toEqual(palette.hover);
  for (const nav of [primary, section]) {
    const current = nav.locator('li a[aria-current="page"]').first();
    const other = nav.locator('li a:not([aria-current="page"])').first();
    await page.mouse.move(1300, 800);
    await expect(other).toHaveCSS('color', palette.muted);
    await other.hover();
    await expect(other).toHaveCSS('background-color', palette.hover);
    await expect(other).toHaveCSS('color', palette.text);
    await current.hover();
    await expect(current).toHaveCSS('background-color', palette.selected);
    await expect(current).toHaveCSS('border-color', palette.border);
    await expect(current).toHaveCSS('color', palette.text);
    await expect(current).toHaveCSS('font-weight', '500');
    await current.press('Tab');await page.keyboard.press('Shift+Tab');
    await expect(current).toBeFocused();
    await expect(current).toHaveCSS('text-decoration-line', 'none');
    await expect(current).not.toHaveCSS('background-color', palette.selected);
    await expect(current).toHaveCSS('border-color', palette.border);
    await expect(current).toHaveCSS('font-weight', '500');
  }
});
test("local/config.agents.list.loading", async ({ page }) => {
  const gate = deferred();await page.route("**/demo/agents.json?*", async route => { if (part(route) === "list") await gate.promise;await route.continue(); });
  await page.goto(list);await expect(startupStatus(page)).toBeVisible();
  await expect(page.getByRole("searchbox", { name: "Search agents", exact: true })).toHaveCount(0);gate.resolve();
  await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible();
});
test("local/config.agents.list.error", async ({ page }) => {
  await page.route("**/demo/agents.json?*", route => route.fulfill({ status: 503, body: "unavailable" }));
  await page.goto(list);await expect(page.getByRole("heading", { name: "Couldn’t load agents" })).toBeVisible();await expect(page.getByRole("button", { name: "Retry", exact: true })).toBeEnabled();
});
test("local/config.agents.list.retry.success", async ({ page }) => {
  let failed = true;await page.route("**/demo/agents.json?*", async route => { if (failed) await route.fulfill({ status: 503 });else await route.continue(); });
  await page.goto(list);await expect(page.getByRole("button", { name: "Retry", exact: true })).toBeVisible();failed = false;
  await page.getByRole("button", { name: "Retry", exact: true }).click();await expect(page.locator("tbody th[scope=row]")).toHaveCount(8);
});
test("local/config.agents.list.retry.failure", async ({ page }) => {
  let attempts = 0;await page.route("**/demo/agents.json?*", async route => { attempts++;await route.fulfill({ status: 503 }); });
  await page.goto(list);await page.getByRole("button", { name: "Retry", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Couldn’t load agents" })).toBeVisible();await expect.poll(() => attempts).toBe(2);await expect(page.getByRole("button", { name: "Retry", exact: true })).toBeEnabled();
});
test("local/config.agents.empty", async ({ page }) => {
  await page.route("**/demo/agents.json?*", route => route.fulfill({ json: { ...fixture, agents: [] } }));await page.goto(list);
  await expect(page.getByRole("heading", { name: "No agents available", exact: true })).toBeVisible();await expect(page.getByRole("heading", { name: "No matching agents found" })).toHaveCount(0);
});
test("local/config.agents.search.match", async ({ page }) => {
  await ready(page);const search = page.getByRole("searchbox", { name: "Search agents", exact: true });await search.fill("  APPOINTMENT  ");await expect(page.locator("tbody th[scope=row]")).toHaveCount(1);
  await search.fill("common issues");await expect(page.getByRole("table", { name: "Agents", exact: true }).getByRole("rowheader").getByRole("link")).toHaveText(["Customer Support"]);
});
test("local/config.agents.search.no-match", async ({ page }) => {
  await ready(page);await page.getByRole("searchbox", { name: "Search agents", exact: true }).fill("no-agent-matches");await expect(page.getByRole("heading", { name: "No matching agents found" })).toBeVisible();await expect(page.getByText("Adjust your search to broaden the results.")).toBeVisible();
});
test("catalog no-results feedback stays inside the visible phone-width region", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await ready(page);
  await page.getByRole('searchbox', { name: 'Search agents', exact: true }).fill('no-agent-matches');
  const heading = page.getByRole('heading', { name: 'No matching agents found', exact: true });
  await expect(heading).toBeVisible();
  await expect.poll(() => heading.evaluate(element => {
    const rect = element.getBoundingClientRect();
    return rect.left >= 0 && rect.right <= innerWidth;
  })).toBe(true);
  await expect(page.getByText('Adjust your search to broaden the results.', { exact: true })).toBeInViewport();
  if (process.env.AGENT_CATALOG_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.AGENT_CATALOG_SCREENSHOT_DIR}/agent-catalog-no-results.jpg` });
  await page.getByRole('button', { name: 'Clear search', exact: true }).click();
  await expect(page.getByRole('link', { name: 'Appointment Scheduler', exact: true })).toBeVisible();
});
test("catalog reveals only the truncated field on hover or focus", async ({ page }) => {
  const catalog = structuredClone(fixture);
  const name = "International customer appointment scheduling and follow-up coordination";
  const description = "Finds available times and books customer appointments across multiple time zones. Checks the calendars of all participants and sends reminders before the scheduled appointment.";
  Object.assign(catalog.agents.find((agent: { id: string }) => agent.id === appointment), { name, description });
  await page.route("**/demo/agents.json?*", route => part(route) === "list" ? route.fulfill({ json: catalog }) : route.continue());
  await page.goto(list);
  const link = page.getByRole("link", { name, exact: true });
  const field = page.locator("acorn-text").filter({ hasText: description });
  const tooltip = page.getByRole("tooltip");
  await expect(field).toHaveAttribute("tabindex", "0");
  const start = Date.now();
  await page.clock.install({ time: start });
  await page.clock.pauseAt(start + 1000);
  await field.hover();
  await page.clock.runFor(300);
  await expect(tooltip).toBeHidden();
  await page.mouse.move(0, 0);
  await page.clock.runFor(300);
  await expect(tooltip).toBeHidden();
  await field.hover();
  await page.clock.runFor(499);
  await expect(tooltip).toBeHidden();
  await page.clock.runFor(1);
  await expect(tooltip).toBeVisible();
  await expect(tooltip).toHaveText(description);
  await page.clock.resume();
  await page.keyboard.press("Escape");
  await expect(tooltip).toBeHidden();
  await link.hover();
  await expect(tooltip).toHaveText(name);
  await field.hover();
  await expect(tooltip).toHaveText(description);
  await page.mouse.move(0, 0);
  await expect(tooltip).toBeHidden();
  await field.focus();
  await expect(tooltip).toHaveText(description);
  await page.keyboard.press("Escape");
  await expect(tooltip).toBeHidden();
  await page.setViewportSize({ width: 2400, height: 1000 });
  const wide = await page.addStyleTag({ content: ".agent-table-description-text { max-inline-size: none !important; }" });
  await expect(field).not.toHaveAttribute("tabindex", "0");
  await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000));
  await field.hover();
  await page.clock.runFor(600);
  await expect(tooltip).toBeHidden();
  await page.clock.resume();
  await wide.evaluate(node => { node.parentNode?.removeChild(node); });
  await expect(field).toHaveAttribute("tabindex", "0");
  await expect(page.locator("acorn-tooltip[data-acorn-tooltip-invalid]")).toHaveCount(0);
});

test("catalog keeps long names on one line and availability ahead of secondary columns", { tag: '@viewport-matrix' }, async ({ page }) => {
  const catalog = structuredClone(fixture);
  const name = 'International customer appointment scheduling and follow-up coordination';
  catalog.agents.find((agent: { id: string }) => agent.id === appointment).name = name;
  await page.route('**/demo/agents.json?*', route => part(route) === 'list' ? route.fulfill({ json: catalog }) : route.continue());
  await page.goto(list);
  const table = page.getByRole('table', { name: 'Agents', exact: true });
  const identity = table.getByRole('link', { name, exact: true });
  await expect(identity).toBeVisible();
  if (process.env.AGENT_CATALOG_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.AGENT_CATALOG_SCREENSHOT_DIR}/agent-catalog-desktop.jpg` });
  for (const width of viewportWidths([1600, 1024, 728, 390, 320])) {
    await page.setViewportSize({ width, height: 844 });
    expect((await identity.boundingBox())!.width).toBeLessThanOrEqual(300);
    await expect.poll(() => identity.locator('.table-record-name').evaluate(element => {
      const range = document.createRange();range.selectNodeContents(element);
      return new Set([...range.getClientRects()].map(rect => rect.top)).size;
    })).toBe(1);
    await expect.poll(() => identity.evaluate(element => {
      const label = element.lastElementChild as HTMLElement, cell = element.closest('th')!;
      if (label.scrollWidth <= label.clientWidth) return true;
      const availableEnd = cell.getBoundingClientRect().right - parseFloat(getComputedStyle(cell).paddingRight);
      const budgetEnd = Math.min(availableEnd, element.getBoundingClientRect().left + 300);
      return Math.abs(budgetEnd - label.getBoundingClientRect().right) <= 1;
    })).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(table.getByRole('columnheader', { name: 'Description', exact: true })).toBeHidden();
  await expect(table.getByRole('switch', { name: `Available: ${name}`, exact: true })).toBeInViewport();
  if (process.env.AGENT_CATALOG_SCREENSHOT_DIR) await page.screenshot({ path: `${process.env.AGENT_CATALOG_SCREENSHOT_DIR}/agent-catalog-mobile.jpg` });
  await identity.focus();await expect(page.getByRole('tooltip')).toContainText(name);
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 1600, height: 844 });
  await table.getByRole('button', { name: 'Description', exact: true }).click();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(table.getByRole('columnheader', { name: 'Description', exact: true })).toBeVisible();
});
test("local/config.agents.search.clear", async ({ page }) => {
  await ready(page);await page.getByRole("searchbox", { name: "Search agents", exact: true }).fill("Appointment");await expect(page.locator("tbody th[scope=row]")).toHaveCount(1);await page.getByRole("button", { name: "Clear search", exact: true }).click();await expect(page.locator("tbody th[scope=row]")).toHaveCount(8);
});
test("collection pagination retains the selected page when returning from an agent", async ({ page }) => {
  const extra = Array.from({ length: 10 }, (_, index) => ({ ...fixture.agents[1], id: `20000000-0000-4000-8000-${String(index).padStart(12, "0")}`, name: `Aardvark ${index}` }));
  await page.route("**/demo/agents.json?*", route => part(route) === "list" ? route.fulfill({ json: { ...fixture, agents: [...fixture.agents, ...extra] } }) : route.continue());
  await page.goto(list);
  await page.getByRole("button", { name: "Page 2", exact: true }).click();
  await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible();
  await expect(page.getByText("11–18 of 18 agents", { exact: false })).toBeVisible();
});
test("local/config.agents.sort", async ({ page }) => {
  await ready(page);
  for (const column of ["Name", "Description"] as const) {
    await page.getByRole("button", { name: column, exact: true }).click();
    const identities = page.getByRole("table", { name: "Agents", exact: true }).getByRole("rowheader").getByRole("link");
    const first = await identities.allTextContents();
    await page.getByRole("button", { name: column, exact: true }).click();
    await expect(identities).toHaveText(first.reverse());
    await expect(page.locator("th[aria-sort]:not([aria-sort=none])")).toHaveCount(1);
  }
});
test("local/config.agents.detail.open", async ({ page }) => {
  await ready(page);await page.getByRole("cell", { name: "Finds available times and books customer appointments.", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(detailPath() + "$"));await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();await expect(page.locator("#agents-page-heading")).toBeFocused();await expect(page.getByRole("table", { name: "Agents", exact: true })).toHaveCount(0);
});
test("agent rows show the shared clickable treatment without changing switch behavior", async ({ page }) => {
  await ready(page);
  const row = page.getByRole("row", { name: /Appointment Scheduler/ });
  const description = row.getByRole("cell", { name: "Finds available times and books customer appointments.", exact: true });
  const identity = row.getByRole("link", { name: "Appointment Scheduler", exact: true });
  await identity.hover();await expect(identity).toHaveCSS("text-decoration-line", "none");
  const header = page.getByRole("columnheader", { name: "Description", exact: true }),sort = header.getByRole("button");
  await expect(sort).toHaveCSS("padding", "0px");
  expect(await sort.evaluate(node => getComputedStyle(node).color)).toBe(await header.evaluate(node => getComputedStyle(node).color));
  const secondary = await header.evaluate(node => { const probe=document.createElement('span');probe.style.color='var(--acorn-fg-muted)';node.append(probe);const color=getComputedStyle(probe).color;probe.remove();return color; });
  await expect(header).toHaveCSS("color", secondary);
  expect(await identity.evaluate(node => getComputedStyle(node).color)).not.toBe(await header.evaluate(node => getComputedStyle(node).color));
  expect(await header.evaluate(node => getComputedStyle(node).backgroundColor)).toBe(await header.evaluate(node => {
    const sample = document.createElement("span");
    sample.style.backgroundColor = "var(--acorn-bg-subtle)";
    node.append(sample);
    const color = getComputedStyle(sample).backgroundColor;
    sample.remove();
    return color;
  }));
  await page.mouse.move(0, 0);
  const restingHeader = await sort.evaluate(node => getComputedStyle(node).color);
  await sort.hover({ position: { x: 2, y: 2 } });expect(await sort.evaluate(node => getComputedStyle(node).color)).not.toBe(restingHeader);
  await expect(sort).toHaveCSS("padding", "0px");await expect(identity).toHaveCSS("gap", "8px");
  const geometry = await description.evaluate(cell => {
    const table=cell.closest('table')!,head=table.tHead!;
    const descriptionHeader=head.rows[0]!.cells[1]!,descriptionAction=descriptionHeader.querySelector('button')!;
    return { gap:cell.parentElement!.getBoundingClientRect().top-head.getBoundingClientRect().bottom, alignment:descriptionAction.getBoundingClientRect().left-cell.getBoundingClientRect().left-parseFloat(getComputedStyle(cell).paddingLeft) };
  });
  expect(geometry.gap).toBeCloseTo(8, 1);expect(geometry.alignment).toBeCloseTo(0, 1);
  await expect(identity.locator('[data-acorn-table-icon]')).toHaveCSS("width", "16px");
  await expect(page.getByRole("table", { name: "Agents", exact: true }).locator("tbody tr").nth(1).locator("th")).toHaveCSS("border-block-start-width", "4px");
  await page.mouse.move(0, 0);const background = await description.evaluate(cell => getComputedStyle(cell).backgroundColor);
  await description.hover();await expect(row).toHaveCSS("cursor", "pointer");
  await expect.poll(() => description.evaluate(cell => getComputedStyle(cell).backgroundColor)).not.toBe(background);
  await expect(description).toHaveCSS("background-clip", "padding-box");
  // P14: the switch saves at once, with no dialog, and does not open the row.
  await row.getByRole("switch", { name: "Available: Appointment Scheduler" }).click();
  await expect(row.getByRole("switch", { name: "Available: Appointment Scheduler" })).not.toBeChecked();await expect(page.getByRole("dialog")).toHaveCount(0);await expect(page).toHaveURL(new RegExp(list + "$"));
});
test("local/config.agents.deep-link.open", async ({ page }) => {
  await page.goto(detailPath(appointment, "tools"));await expect(page.getByRole("heading", { name: "Tools", exact: true, level: 3 })).toBeVisible();await page.reload();await expect(page.getByRole("heading", { name: "Tools", exact: true, level: 3 })).toBeVisible();await expect(page.getByRole("link", { name: "Back to agents", exact: true })).toBeVisible();
});
test("local/config.agents.detail.header stays visible at narrow widths", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 });
  await page.goto(detailPath());
  const breadcrumb = page.getByRole("navigation", { name: "Breadcrumb", exact: true });
  await expect(page.locator("acorn-breadcrumb")).toHaveAttribute("variant", "path");
  await expect(breadcrumb.getByText("Agents", { exact: true })).toBeVisible();
  await expect(breadcrumb.getByRole("link", { name: "Back to agents", exact: true })).toBeVisible();
  await expect(page.locator("#agents-page-heading")).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Name", exact: true })).toBeEditable();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});
test("local/config.agents.breadcrumb and heading retain their Acorn type scales", async ({ page }) => {
  await page.setViewportSize({ width: 2534, height: 1278 });
  await page.goto(detailPath(appointment, "skills"));
  await expect(page.locator("#agents-page-heading")).toBeVisible();
  const breadcrumb = page.getByRole("navigation", { name: "Breadcrumb", exact: true });
  await expect(page.locator("acorn-breadcrumb")).toHaveAttribute("variant", "path");
  await expect(breadcrumb.getByText("Agents", { exact: true })).toBeVisible();
  await expect(breadcrumb.getByRole("link", { name: "Back to agents", exact: true })).toBeVisible();
  const metrics = await page.evaluate(() => {
    const linkText = document.querySelector("acorn-breadcrumb a acorn-text > span");
    const heading = document.querySelector("#agents-page-heading");
    if (!linkText || !heading) throw new Error("Breadcrumb text or agent heading is missing.");
    const values = (element: Element) => {
      const style = getComputedStyle(element);
      return { fontSize: style.fontSize, lineHeight: style.lineHeight };
    };
    return { link: values(linkText), heading: values(heading) };
  });
  expect(metrics.link).toEqual({ fontSize: "14px", lineHeight: "20px" });
  expect(metrics.heading).toEqual({ fontSize: "14px", lineHeight: "20px" });
  await page.setViewportSize({ width: 320, height: 568 });
  await expect(breadcrumb.getByText("Agents", { exact: true })).toBeVisible();
  await expect(page.locator("#agents-page-heading")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});
test("local/config.agents.detail.close", async ({ page }) => {
  await ready(page);await page.getByRole("searchbox", { name: "Search agents", exact: true }).fill("appointment");await page.getByRole("button", { name: "Name", exact: true }).click();await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).press("Enter");await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(page.getByRole("searchbox", { name: "Search agents", exact: true })).toHaveValue("appointment");await expect(page.locator("th[aria-sort=descending]")).toHaveCount(1);await expect(page.locator("#agents-page-heading")).toBeFocused();
});
for (const id of ["config.agents.browse.closed-reload", "config.agents.detail.closed-reload"]) test(`local/${id}`, async ({ page }) => {
  await open(page);await page.getByRole("link", { name: "Back to agents", exact: true }).click();await page.reload();await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();await expect(page.getByRole("link", { name: "Back to agents", exact: true })).toHaveCount(0);
});
test("local/config.agents.detail.loading", async ({ page }) => {
  const gate = deferred();await page.route("**/demo/agents.json?*", async route => { if (part(route) === "detail") await gate.promise;await route.continue(); });await page.goto(detailPath());
  await expect(startupStatus(page)).toBeVisible();await expect(page.getByRole("link", { name: "Back to agents", exact: true })).toHaveCount(0);await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toHaveCount(0);gate.resolve();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
});
test("local/config.agents.detail.switch", async ({ page }) => {
  const previousRouteStarted = deferred();
  const releasePreviousDetail = deferred();
  const previousRouteHandled = deferred();
  const isPreviousDetail = (url: URL) =>
    url.pathname === "/demo/agents.json" &&
    url.searchParams.get("part") === "detail" &&
    url.searchParams.get("agent") === appointment;
  await page.route(isPreviousDetail, async route => {
    previousRouteStarted.resolve();
    await releasePreviousDetail.promise;
    try {
      await route.fulfill({ json: fixture });
    } finally {
      previousRouteHandled.resolve();
    }
  });

  try {
    await ready(page);
    const [previousRequest] = await Promise.all([
      page.waitForRequest(request => isPreviousDetail(new URL(request.url()))),
      page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click(),
    ]);
    await previousRouteStarted.promise;
    await expect(page.getByRole("heading", { name: "Loading agent details…", exact: true })).toBeVisible();

    await page.goBack();
    await expect(page).toHaveURL(new RegExp(list + "$"));
    const agents = page.getByRole("table", { name: "Agents", exact: true });
    await agents.getByRole("link", { name: "Operations Coordinator", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(detailPath(operations) + "$"));
    await expect(page.locator("#agents-page-heading")).toHaveText("Operations Coordinator");
    await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();

    releasePreviousDetail.resolve();
    const previousResponse = await previousRequest.response();
    await previousResponse?.finished();
    await previousRouteHandled.promise;
    await expect(page.locator("#agents-page-heading")).toHaveText("Operations Coordinator");
    await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
    await expect(page).toHaveURL(new RegExp(detailPath(operations) + "$"));
  } finally {
    releasePreviousDetail.resolve();
  }
});
test("local/config.agents.detail.counts-loading", async ({ page }) => {
  const gate = deferred();await page.route("**/demo/agents.json?*", async route => { if (part(route) === "resources") await gate.promise;await route.continue(); });await page.goto(detailPath());await expect(startupStatus(page)).toBeVisible();gate.resolve();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();await expect(page.getByLabel("Loading assignment count", { exact: true })).toHaveCount(0);
});
for (const [id, slug, label] of [["configuration", "config", "Agent Settings"], ["context", "instructions", "Instructions"], ["skills", "skills", "Skills"], ["artifacts", "artifacts", "Artifacts"], ["tools", "tools", "Tools"], ["knowledge-bases", "knowledge-bases", "Knowledge Bases"], ["guardrails", "guardrails", "Guardrails"]]) test(`local/config.agents.detail.section.${id}`, async ({ page }) => {
  await open(page);const link = page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: new RegExp(`^${label}`) });await link.click();await expect(page).toHaveURL(new RegExp(detailPath(appointment, slug) + "$"));await expect(link).toHaveAttribute("aria-current", "page");await expect(page.getByRole("heading", { name: label, exact: true })).toBeVisible();await expect(page.locator("#agents-page-heading")).toContainText("Appointment Scheduler");
});
test("local/config.agents.navigation.back", async ({ page }) => {
  await open(page);await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Instructions/ }).click();await expect(page).toHaveURL(/\/instructions$/);await page.goBack();await expect(page).toHaveURL(/\/config$/);await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
});
test("local/config.agents.navigation.forward", async ({ page }) => {
  await open(page);await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Instructions/ }).click();await page.goBack();await page.goForward();await expect(page).toHaveURL(/\/instructions$/);await expect(page.getByRole("tab", { name: "Full Preview", exact: true })).toBeVisible();
});

test("preview Instructions opens the full prompt and saves edited prompt blocks", async ({ page }) => {
  await open(page);
  await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Instructions/ }).click();
  const full = page.getByRole("tab", { name: "Full Preview", exact: true });
  const published = page.getByRole("group", { name: "Published prompt", exact: true });
  await expect(full).toHaveAttribute("aria-selected", "true");
  await expect(published).toContainText("Respond directly to the person asking for help.");
  await page.getByRole("combobox", { name: "Preview as", exact: true }).click();
  await page.getByRole("listbox", { name: "Preview as", exact: true }).getByRole("option", { name: "Agent Delegated", exact: true }).click();
  await expect(published).toContainText("report the outcome to the delegating agent");

  await enterAgentEdit(page);
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  await page.getByRole("button", { name: "Create block", exact: true }).click();
  const form = page.getByRole("dialog", { name: "New prompt block", exact: true });
  await form.getByRole("textbox", { name: "Block ID", exact: true }).fill("booking_policy");
  await form.getByRole("textbox", { name: "Prompt text", exact: true }).fill("Confirm the appointment window.");
  await form.getByRole("button", { name: "Add to prompt", exact: true }).click();
  await expect(form).toBeHidden();
  const library = page.getByRole("region", { name: "Block library", exact: true });
  await expect(library.getByRole("checkbox", { name: "Booking Policy", exact: true })).toBeChecked();
  await library.getByRole("button", { name: "View Booking Policy details", exact: true }).click();
  const updated = "Confirm the appointment window and timezone.";
  await page.getByRole("textbox", { name: "Prompt text", exact: true }).fill(updated);
  await page.getByRole("button", { name: "Close block details", exact: true }).click();
  await page.getByRole("tab", { name: "Preview", exact: true }).click();
  await expect(page.getByRole("group", { name: "Draft preview", exact: true })).toContainText(updated);
  await page.getByRole("button", { name: "Generate preview", exact: true }).click();
  await expect(page.getByRole("group", { name: "Preview with sample data", exact: true })).toContainText(updated);
  await page.getByRole("button", { name: "Save changes", exact: true }).click();
  await full.click();
  await expect(published).toContainText(updated);
});

test("agent drafts survive section changes, save separately, and guard Back to agents", async ({ page }) => {
  await open(page);await enterAgentEdit(page);
  const name = page.getByRole("textbox", { name: "Name", exact: true });
  await name.fill("Scheduling");await name.pressSequentially(" draft");await expect(name).toBeFocused();
  const sections = page.getByRole("navigation", { name: "Agent sections" });
  await sections.getByRole("link", { name: /^Instructions/ }).click();
  await page.getByRole("textbox", { name: "Agent instructions", exact: true }).fill("Confirm the timezone.");
  await page.getByRole("button", { name: "Save instructions", exact: true }).click();
  await expect(page.getByRole("status").filter({ hasText: "Instructions saved." })).toContainText("Instructions saved.");
  await expect(page.getByRole("button", { name: "Save instructions", exact: true })).toBeDisabled();
  await sections.getByRole("link", { name: /^Agent Settings/ }).click();
  await expect(page).toHaveURL(/\/config$/);
  await expect(name).toHaveValue("Scheduling draft");
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "Unsaved changes", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(name).toHaveValue("Scheduling draft");
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible();
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await sections.getByRole("link", { name: /^Instructions/ }).click();
  await page.getByRole("tab", { name: "Block Preview", exact: true }).click();
  await expect(page.getByRole("region", { name: "Agent instructions", exact: true })).toContainText("Confirm the timezone.");
});
test("live and failed configuration never expose demo workspace data", async ({ page }) => {
  let demoReads = 0;page.on("request", request => { if (request.url().includes("/demo/")) demoReads++; });
  await page.unroute("**/api/runtime-config");await page.goto(detailPath());await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeEnabled();await expect(page.getByRole("navigation", { name: "Agent sections" })).toHaveCount(0);expect(demoReads).toBe(0);
  await page.route("**/api/runtime-config", route => route.fulfill({ status: 503 }));
  await page.reload();
  await expect(page.getByRole("alert")).toHaveText("We couldn’t load sign-in. Please try again.");
  await expect(page.getByRole("button", { name: "Try again", exact: true })).toBeEnabled();
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toHaveCount(0);
  await expect(page.getByRole("navigation", { name: "Agent sections" })).toHaveCount(0);
  expect(demoReads).toBe(0);
});
test("inherited and system details remain read only", async ({ page }) => {
  await page.route("**/demo/agents.json?*", async route => {
    const response = await route.fetch();
    const data = await response.json();
    for (const agent of data.agents) {
      if (agent.kind === "system") agent.editable = true;
    }
    await route.fulfill({ response, json: data });
  });
  for (const [id, status] of [
    ["10000000-0000-4000-8000-000000000003", "Read only"],
    ["10000000-0000-4000-8000-000000000008", "Read only · Managed by AgentFlow"],
  ]) {
    await page.goto(detailPath(id));
    await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
    await expect(page.getByText(status, { exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toHaveCount(0);
  }
});
test("local/config.agents.detail.unavailable", async ({ page }) => {
  const detailReads: string[] = [];page.on("request", request => { if (request.url().includes("part=detail")) detailReads.push(request.url()); });
  await page.goto(detailPath("10000000-0000-4000-8000-000000000099"));await expect(page.getByRole("heading", { name: "Agent unavailable", exact: true })).toBeVisible();await expect(page.getByRole("link", { name: "Back to agents", exact: true })).toBeVisible();
  expect(detailReads).toEqual([]);
});

test("browser Back with a dirty agent can be declined without losing history or the draft", async ({ page }) => {
  await open(page);await page.getByRole("textbox", { name: "Name", exact: true }).fill("Browser-back draft");
  await page.goBack();await expect(page.getByRole("dialog", { name: "Unsaved changes", exact: true })).toBeVisible();await page.getByRole("button", { name: "Close dialog", exact: true }).click();await expect(page).toHaveURL(new RegExp(detailPath() + "$"));await expect(page.getByRole("textbox", { name: "Name", exact: true })).toHaveValue("Browser-back draft");
  await page.goBack();await page.getByRole("button", { name: "Discard changes", exact: true }).click();await expect(page).toHaveURL(new RegExp(list + "$"));await expect(page.getByRole("table", { name: "Agents", exact: true })).toBeVisible();await page.goForward();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
});
test("resource assignments update the visible list and count without losing the agent", async ({ page }) => {
  const diagnostics: string[] = [];page.on("console", message => { if (message.type() === "warning" && message.text().includes("acorn-")) diagnostics.push(message.text()); });
  await open(page);await enterAgentEdit(page);await page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: /^Tools/ }).click();const tools = page.getByRole("table", { name: "Selected Tools", exact: true });await expect(tools.getByRole("rowheader", { name: /^Send email/ })).toBeVisible();
  // P12: assignment is immediate. Remove on the row saves; there is no Manage dialog.
  await removeAssignedResource(page, "Send email");await expect(tools.getByRole("rowheader", { name: /^Send email/ })).toHaveCount(0);await expect(page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: "Tools 3", exact: true })).toBeVisible();expect(diagnostics).toEqual([]);
});
test("assigned resource filters carry from view to edit without changing membership", async ({ page }) => {
  const writes: string[] = [];
  page.on('request', request => { if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(request.method())) writes.push(request.url()); });
  await open(page);
  const section = page.getByRole('navigation', { name: 'Agent sections' }).getByRole('link', { name: 'Tools 4', exact: true });
  await section.click();
  const table = page.getByRole('table', { name: 'Selected Tools', exact: true });
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  const filters = page.getByRole('group', { name: 'Filter assigned tools' });
  await expect(table.getByRole('rowheader')).toHaveCount(4);
  await filters.getByRole('button', { name: 'Availability', exact: true }).press('Enter');
  await filters.getByRole('option', { name: 'Unavailable', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'No matching tools', exact: true })).toBeVisible();
  await filters.getByRole('listbox').press('Escape');
  await enterAgentEdit(page);
  await page.getByRole('button', { name: /^Show filters/ }).click();
  await expect(filters.getByRole('button', { name: 'Availability: Unavailable', exact: true })).toBeVisible();
  await filters.getByRole('button', { name: 'Remove Availability filter', exact: true }).click();
  await expect(table.getByRole('rowheader')).toHaveCount(4);
  await expect(section).toBeVisible();
  expect(writes).toEqual([]);
});
test("an availability switch changes one row at once, with no confirmation dialog", async ({ page }) => {
  await ready(page);const control = page.getByRole("switch", { name: "Available: Customer Support", exact: true });await expect(control).toBeChecked();await control.click();await expect(control).not.toBeChecked();await expect(page.getByRole("dialog")).toHaveCount(0);await expect(page).toHaveURL(new RegExp(list + "$"));await expect(page.getByRole("row", { name: /Customer Support/ })).toContainText("Set here");await expect(page.getByRole("switch", { name: "Available: Appointment Scheduler", exact: true })).toBeChecked();
});
test("local/config.agents.detail.error", async ({ page }) => {
  await page.route("**/demo/agents.json?*", route => part(route) === "detail" ? route.fulfill({ status: 503 }) : route.continue());await page.goto(detailPath());await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toBeVisible();await expect(page.getByRole("navigation", { name: "Agent sections" })).toBeVisible();await expect(page.getByRole("button", { name: "Retry loading agent details", exact: true })).toBeEnabled();await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toBeDisabled();
});
test("local/config.agents.detail.retry.success", async ({ page }) => {
  let fail = true;await page.route("**/demo/agents.json?*", async route => { if (part(route) === "detail" && fail) await route.fulfill({ status: 503 });else await route.continue(); });await page.goto(detailPath());await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toBeVisible();await expect(page.getByRole("navigation", { name: "Agent sections" })).toBeVisible();fail = false;await page.getByRole("button", { name: "Retry loading agent details", exact: true }).click();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();
});
test("local/config.agents.detail.retry.failure", async ({ page }) => {
  let attempts = 0;await page.route("**/demo/agents.json?*", async route => { if (part(route) === "detail") { attempts++;await route.fulfill({ status: 503 }); } else await route.continue(); });await page.goto(detailPath());await page.getByRole("button", { name: "Retry loading agent details", exact: true }).click();await expect.poll(() => attempts).toBe(2);await expect(page.getByText("Couldn’t load agent details.", { exact: true })).toBeVisible();await expect(page.getByRole("button", { name: "Retry loading agent details", exact: true })).toBeEnabled();await expect(page).toHaveURL(new RegExp(detailPath() + "$"));
});
for (const [section, title, description] of [
  ["skills", "Skills", "Reusable capabilities assigned to this agent."],
  ["artifacts", "Artifacts", "The types of output this agent can create."],
  ["tools", "Tools", "Actions this agent can take through its assigned tools."],
  ["knowledge-bases", "Knowledge Bases", "Knowledge sources this agent can search."],
]) {
  test(`${title} detail failure offers retry without a page description`, async ({ page }) => {
    let fail = true;
    await page.route("**/demo/agents.json?*", route =>
      part(route) === "detail" && fail ? route.fulfill({ status: 503 }) : route.continue(),
    );
    await page.goto(detailPath(appointment, section));
    const error = page.getByText("Couldn’t load agent details.", { exact: true });
    const retry = page.getByRole("button", { name: "Retry loading agent details", exact: true });
    await expect(error).toBeVisible();
    await expect(page.getByRole("heading", { name: title, exact: true })).toBeVisible();
    await expect(retry).toBeEnabled();
    await expect(page.getByText(description, { exact: true })).toHaveCount(0);

    fail = false;
    await retry.click();
    await expect(error).toHaveCount(0);
    await expect(page.getByRole("heading", { name: title, exact: true })).toBeVisible();
    await expect(page.getByRole("searchbox", { name: /^Search assigned / })).toBeVisible();
  });
}
test("failed counts remain unknown and resource retry replaces only the failed resource body", async ({ page }) => {
  let fail = true;await page.route("**/demo/agents.json?*", async route => { if (part(route) === "resources" && fail) await route.fulfill({ status: 503 });else await route.continue(); });await page.goto(detailPath(appointment, "tools"));await expect(page.getByText("Couldn’t load tools.", { exact: true })).toBeVisible();await expect(page.getByLabel("Assignment count unavailable", { exact: true })).toHaveCount(5);fail = false;await page.getByRole("button", { name: "Retry loading tools", exact: true }).click();await expect(page.getByRole("heading", { name: "Tools", exact: true, level: 3 })).toBeVisible();await expect(page.getByLabel("Assignment count unavailable", { exact: true })).toHaveCount(0);
});
test("narrow workspace navigation closes after selection and the document does not overflow", { tag: '@responsive-only' }, async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });await page.goto(detailPath());await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();await page.getByRole("button", { name: "Open navigation", exact: true }).click();const nav = page.getByRole("navigation", { name: "Mobile workspace navigation", exact: true });await expect(nav).toBeVisible();await nav.getByRole("link", { name: "Instructions", exact: true }).click();await expect(nav).toBeHidden();await expect(page.getByRole("tab", { name: "Full Preview", exact: true })).toBeVisible();expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});
test("a view-only catalog allows inspection and blocks all mutation controls", async ({ page }) => {
  const viewer = structuredClone(fixture);viewer.permissions.availability = false;viewer.agents.forEach((agent: { editable: boolean }) => agent.editable = false);await page.route("**/demo/agents.json?*", route => route.fulfill({ json: viewer }));await ready(page);await expect(page.getByRole("switch", { name: "Available: Appointment Scheduler", exact: true })).toBeDisabled();await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();await expect(page.getByRole("heading", { name: "Identity", exact: true })).toBeVisible();await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toHaveCount(0);
});
