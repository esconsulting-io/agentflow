import { startupStatus } from "./startup-status";
import { enterAgentEdit } from "./agent-edit-actions";
import { experimentsBreadcrumb } from "./experiment-actions";
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import type { Experiment } from "../../src/lib/agent-lab";

const list = "/lab/experiments", explorer = "/lab/explorer";
const record = `${list}/onboarding`, conversation = `${explorer}/workspace-invite`;
const experimentFile = "**/demo/lab/experiments.json", conversationFile = "**/demo/lab/conversations.json";
function gate() { let resolve!: () => void; const promise = new Promise<void>(r => resolve = r); return { promise, resolve }; }
function filterButton(page: Page, field: string) {
  return page.getByRole("group", { name: "Filter conversations" }).getByRole("button", { name: new RegExp("^" + field + "(?:: |$)") });
}
async function choose(page: Page, field: string, option: string) {
  if (option.startsWith("All ")) {
    const remove = page.getByRole("button", { name: "Remove " + field + " filter", exact: true });
    if (await remove.isVisible()) await remove.click();
    return;
  }
  await filterButton(page, field).click();
  await page.getByRole("option", { name: option, exact: true }).click();
  await page.keyboard.press("Escape");
}
async function experiments(page: Page) { await page.goto(list); await expect(page.getByRole("link", { name: "A clearer onboarding answer", exact: true })).toBeVisible(); }
async function conversations(page: Page) { await page.goto(explorer); await expect(page.getByRole("link", { name: "Inviting a teammate", exact: true })).toBeVisible(); }

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

for (const [prefix, path, file, table, empty] of [
  ["lab.experiments", list, experimentFile, "Experiments", "No experiments yet"],
  ["lab.explorer", explorer, conversationFile, "Conversations", "No conversations yet"],
] as const) {
  const isExplorer = table === "Conversations";
  const retryLabel = isExplorer ? "Reload conversation list" : "Reload experiments";
  const loadingLabel = `Loading ${table.toLowerCase()}…`;
  const sortColumn = isExplorer ? "Conversation" : "Name";
  const listError = (page: Page) => isExplorer
    ? page.locator("acorn-collection#explorer-title").getByRole("status").filter({ hasText: "Couldn’t load conversations." })
    : page.locator("acorn-collection#lab-page-title").getByRole("status").filter({ hasText: "Couldn’t load experiments" });
  test(`local/${prefix}.list`, async ({ page }) => {
    await page.goto(path);
    // The first route also waits for Vite's cold module compilation in CI.
    await expect(page.getByRole("table", { name: table, exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole("table", { name: table, exact: true }).locator("tbody tr")).toHaveCount(prefix === "lab.experiments" ? 4 : 3);
    await expect(page.getByRole("heading", { level: 1 })).toHaveText(table === "Conversations" ? "Explorer" : table);
  });
  test(`local/${prefix}.list.loading`, async ({ page }) => {
    const pending = gate(); await page.route(file, async route => { await pending.promise; await route.continue(); });
    await page.goto(path);
    await expect(startupStatus(page)).toBeVisible();
    await expect(page.getByRole("table")).toHaveCount(0);
    pending.resolve(); await expect(page.getByRole("table", { name: table, exact: true })).toBeVisible();
    if (isExplorer) {
      const refresh = gate();
      await page.route(file, async route => { await refresh.promise; await route.continue(); });
      const collection = page.locator("acorn-collection#explorer-title");
      await collection.getByRole("searchbox", { name: "Search conversations" }).fill("Inviting");
      const results = collection.getByRole("table", { name: table, exact: true });
      await expect(results.getByRole("status").filter({ hasText: loadingLabel }).locator("acorn-loading-indicator")).toBeVisible();
      await expect(results).toHaveAttribute("aria-busy", "true");
      await expect(results.getByRole("columnheader", { name: sortColumn, exact: true })).toBeVisible();
      await expect(results.getByRole("link", { name: "Inviting a teammate" })).toHaveCount(0);
      await expect(collection.getByRole("heading", { name: "Explorer", level: 1 })).toBeVisible();
      refresh.resolve();
      await expect(collection.getByRole("link", { name: "Inviting a teammate" })).toBeVisible();
    }
  });
  test(`local/${prefix}.list.empty`, async ({ page }) => {
    await page.route(file, route => route.fulfill({ json: [] })); await page.goto(path);
    await expect(page.getByRole("heading", { name: empty, exact: true })).toBeVisible();
    if (isExplorer) await expect(page.getByRole("heading", { name: "Explorer", level: 1 })).toBeVisible();
    await expect(page.getByRole("alert")).toHaveCount(0);
  });
  test(`local/${prefix}.list.error`, async ({ page }) => {
    await page.route(file, route => route.fulfill({ json: [{ id: "malformed" }] })); await page.goto(path);
    await expect(listError(page)).toContainText(`Couldn’t load ${table.toLowerCase()}`);
    await expect(page.getByRole("button", { name: retryLabel, exact: true })).toBeEnabled();
  });
  test(`local/${prefix}.list.retry-success`, async ({ page }) => {
    const pending = gate();
    let failed = true;
    await page.route(file, async route => {
      if (failed) await route.fulfill({ status: 503, body: "unavailable" });
      else { await pending.promise; await route.continue(); }
    });
    await page.goto(path); await expect(listError(page)).toBeVisible(); failed = false;
    await page.getByRole("button", { name: retryLabel, exact: true }).click();
    const results = page.getByRole("table", { name: table, exact: true });
    const loading = results.getByRole("status").filter({ hasText: loadingLabel });
    await expect(loading.locator("acorn-loading-indicator")).toBeVisible();
    await expect(results).toHaveAttribute("aria-busy", "true");
    await expect(results.getByRole("button", { name: sortColumn, exact: true })).toBeDisabled();
    await expect(page.getByRole("searchbox", { name: `Search ${table.toLowerCase()}`, exact: true })).toBeEnabled();
    await expect(page.getByRole("heading", { level: 1, name: isExplorer ? "Explorer" : table })).toBeVisible();
    pending.resolve();
    await expect(loading).toHaveCount(0);
    await expect(results).toHaveAttribute("aria-busy", "false");
    await expect(results.getByRole("button", { name: sortColumn, exact: true })).toBeEnabled();
    await expect(listError(page)).toHaveCount(0);
  });
  test(`local/${prefix}.list.retry-error`, async ({ page }) => {
    await page.route(file, route => route.fulfill({ status: 503, body: "unavailable" })); await page.goto(path);
    await page.getByRole("button", { name: retryLabel, exact: true }).press("Enter");
    await expect(listError(page)).toContainText(`Couldn’t load ${table.toLowerCase()}`);
    await expect(page.getByRole("button", { name: retryLabel, exact: true })).toBeEnabled();
  });
}

test("Agent Lab and Experiments have separate surface headers", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await experiments(page);
  const workspace = page.locator('acorn-main-work-area[data-composition-type="shell-navigation"]');
  const areaHeader = workspace.locator('> [slot="navigation-header"] acorn-surface-header');
  const areaNavigation = page.getByRole("navigation", { name: "Agent Lab pages", exact: true });
  const header = workspace.locator('> [slot="surface-header"] acorn-surface-header');
  const catalog = workspace.locator('> [slot="main-content"] acorn-main-content[data-composition-type="collection"]');
  const context = header.getByRole("heading", { name: "Experiment", exact: true });
  const title = page.getByRole("heading", { name: "Experiments", level: 1 });
  await expect(areaHeader.getByRole("heading", { name: "Agent Lab", exact: true })).toBeVisible();
  await expect(areaNavigation).toBeVisible();
  expect((await areaHeader.boundingBox())!.y).toBeLessThan((await areaNavigation.boundingBox())!.y);
  await expect(context).toBeVisible();
  await expect(context.locator("[data-acorn-heading-icon]")).toBeVisible();
  await expect(catalog.getByRole("table", { name: "Experiments", exact: true })).toBeVisible();
  await expect(page.getByText("Saved by you", { exact: true })).toHaveCount(0);
  await expect(title).toHaveCount(1);
  expect((await header.boundingBox())!.y).toBeLessThan((await title.boundingBox())!.y);
  const navigation = header.getByRole("button", { name: "Open navigation", exact: true });
  for (const width of [954, 390]) {
    await page.setViewportSize({ width, height: 844 });
    await expect(areaNavigation).toBeHidden();
    await expect(navigation).toBeVisible();
    expect((await navigation.boundingBox())!.x).toBeLessThan((await context.boundingBox())!.x);
    await navigation.press("Enter");
    await expect(page.getByRole("navigation", { name: "Mobile workspace navigation" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(navigation).toBeFocused();
  }
});

test("the Experiments table uses compact padding with standard typography and a header divider only", async ({ page }) => {
  await experiments(page);
  const table = page.getByRole("table", { name: "Experiments", exact: true });
  const header = table.getByRole("columnheader", { name: "Name" });
  const cell = table.getByRole("row").filter({ hasText: "A clearer onboarding answer" }).getByRole("cell").first();
  await expect(cell).toHaveCSS("font-size", "14px");
  await expect(cell).toHaveCSS("line-height", "20px");
  await expect(cell).toHaveCSS("padding-block-start", "4px");
  await expect(cell).toHaveCSS("padding-inline-start", "8px");
  await expect(cell).toHaveCSS("border-block-end-width", "0px");
  expect(await header.evaluate(node => parseFloat(getComputedStyle(node).borderBlockEndWidth))).toBeGreaterThan(0);
});

test("Experiments shows two candidate chips and discloses the ordered list without activating the row", async ({ page }) => {
  await experiments(page);
  const table = page.getByRole("table", { name: "Experiments", exact: true });
  const onboarding = table.getByRole("row").filter({ hasText: "A clearer onboarding answer" });
  await expect(onboarding.getByRole("listitem")).toHaveText(["Support guide", "Product specialist"]);
  await expect(onboarding.getByRole("button", { name: /more candidates/ })).toHaveCount(0);

  const name = "Refund policy consistency";
  const refund = table.getByRole("row").filter({ hasText: name });
  await expect(refund.locator('acorn-badge[data-acorn-badge-variant="choice"]')).toHaveText(["Support guide · Run 1", "Support guide · Run 2"]);
  const more = refund.getByRole("button", { name: `+1 more candidates for ${name}`, exact: true });
  await more.press("Enter");
  const dialog = page.getByRole("dialog", { name: `Candidates for ${name}`, exact: true });
  await expect(dialog.getByRole("heading")).toBeFocused();
  await expect(dialog.getByRole("listitem")).toHaveText(["Support guide · Run 1", "Support guide · Run 2", "Support guide · Run 3"]);
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(more).toBeFocused();
  await expect(page).toHaveURL(/\/lab\/experiments(?:\?|$)/);
  await refund.getByRole("rowheader").getByRole("link", { name }).press("Enter");
  await expect(page.getByRole("heading", { name, exact: true })).toBeVisible();
});

test.describe("Experiments candidate disclosure on touch", () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test("opens the complete list from the narrow table and returns focus on close", async ({ page }) => {
    const name = "Refund policy consistency";
    const longLabel = "International customer onboarding specialist · Guided setup baseline";
    const candidates = [longLabel, "Support guide · Run 2", "Support guide · Run 3"];
    await page.route(experimentFile, async route => {
      const records: Experiment[] = await (await route.fetch()).json();
      await route.fulfill({ json: records.map(item => item.title === name ? { ...item, candidates, turns: [] } : item) });
    });
    await experiments(page);
    const table = page.getByRole("table", { name: "Experiments", exact: true });
    await expect(table.getByRole("columnheader", { name: "Candidates", exact: true })).toBeVisible();
    const refund = table.getByRole("row").filter({ hasText: name });
    const chips = refund.locator('acorn-badge[data-acorn-badge-variant="choice"]');
    await expect(chips).toHaveText(candidates.slice(0, 2));
    await chips.first().scrollIntoViewIfNeeded();
    await expect(chips.first()).toBeInViewport({ ratio: 0.95 });
    const more = refund.getByRole("button", { name: `+1 more candidates for ${name}`, exact: true });
    await more.tap();
    const dialog = page.getByRole("dialog", { name: `Candidates for ${name}`, exact: true });
    await expect(dialog.getByRole("listitem")).toHaveText(candidates);
    const close = dialog.getByRole("button", { name: "Close dialog", exact: true });
    await expect(close).toBeInViewport({ ratio: 1 });
    await close.tap();
    await expect(dialog).toBeHidden();
    await expect(more).toBeFocused();
    await expect(page).toHaveURL(/\/lab\/experiments(?:\?|$)/);
  });
});

test("local/lab.experiments.search.match", async ({ page }) => {
  await experiments(page); await page.getByRole("searchbox", { name: "Search experiments", exact: true }).fill("  SUPPORT GUIDE  ");
  await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(3);
  await expect(page.getByRole("link", { name: "Shorter project summaries", exact: true })).toHaveCount(0);
});
test("local/lab.experiments.search.no-match", async ({ page }) => {
  await experiments(page); await page.getByRole("searchbox", { name: "Search experiments", exact: true }).fill("not-a-record");
  await expect(page.getByRole("heading", { name: "No matching experiments", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Reset search", exact: true })).toBeVisible();
});
test("local/lab.experiments.search.clear", async ({ page }) => {
  await experiments(page); const search = page.getByRole("searchbox", { name: "Search experiments", exact: true });
  await search.fill("not-a-record"); await page.getByRole("button", { name: "Reset search", exact: true }).click();
  await expect(search).toBeFocused(); await expect(search).toHaveValue(""); await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(4);
});
test("local/lab.experiments.sort", async ({ page }) => {
  await experiments(page); const names = page.getByRole("table").locator("tbody tr th:first-child [data-acorn-table-identity]");
  await page.getByRole("button", { name: "Name", exact: true }).click();
  await expect(names).toHaveText(["A better specialist handoff", "A clearer onboarding answer", "Refund policy consistency", "Shorter project summaries"]);
  await page.getByRole("button", { name: "Name", exact: true }).click(); await expect(names.first()).toHaveText("Shorter project summaries");
  await page.getByRole("button", { name: "Updated", exact: true }).click(); await expect(names.first()).toHaveText("A better specialist handoff");
  await page.getByRole("button", { name: "Updated", exact: true }).click(); await expect(names.first()).toHaveText("A clearer onboarding answer");
});
test("local/lab.experiments.detail.open", async ({ page }) => {
  const warnings: string[] = []; page.on("console", message => { if (message.type() === "warning" && message.text().includes("acorn-")) warnings.push(message.text()); });
  await experiments(page); await page.getByRole("link", { name: "A clearer onboarding answer", exact: true }).press("Enter");
  const panel = page.locator("#experiment-workspace-panel");
  await expect(page.getByRole("heading", { name: "A clearer onboarding answer", exact: true })).toBeFocused();
  await expect(page.getByRole("table", { name: "Experiments", exact: true })).not.toBeVisible();
  await expect(page.locator(".experiment-turn").first().locator(".experiment-track")).toHaveCount(2); await expect(page.locator(".experiment-turn")).toHaveCount(2);
  await expect(page.getByText("A new teammate has joined our workspace. What should they do first?", { exact: true })).toHaveCount(1);
  await expect(panel.locator("acorn-composer")).toHaveCount(0);
  const root = await page.locator("acorn-app-layout > acorn-main-work-area").boundingBox(), detail = await panel.boundingBox();
  expect(Math.abs(root!.width - detail!.width)).toBeLessThan(1); expect(Math.abs(root!.y - detail!.y)).toBeLessThan(1);
  expect(warnings).toEqual([]);
});
test("local/lab.experiments.detail.close", async ({ page }) => {
  await experiments(page); const search = page.getByRole("searchbox", { name: "Search experiments", exact: true }); await search.fill("guide");
  await page.getByRole("button", { name: "Name", exact: true }).click();
  const link = page.getByRole("link", { name: "A clearer onboarding answer", exact: true }); await link.click(); await experimentsBreadcrumb(page).click();
  await expect(link).toBeFocused(); await expect(search).toHaveValue("guide"); await expect(page.locator("th[aria-sort=ascending]")).toContainText("Name");
});
test("local/lab.experiments.detail.switch", async ({ page }) => {
  await page.goto(record); await expect(page.getByRole("heading", { name: "A clearer onboarding answer", exact: true })).toBeVisible();
  await page.goto(`${list}/refund-consistency`); await expect(page.getByRole("heading", { name: "Refund policy consistency", exact: true })).toBeVisible();
  await expect(page.locator(".experiment-turn").first().locator(".experiment-track")).toHaveCount(3); await expect(page.getByText("Can you make that a short checklist?", { exact: true })).toHaveCount(0);
});
test("an empty saved comparison explains that there are no turns", async ({ page }) => {
  await page.route(experimentFile, async route => {
    const response = await route.fetch(), records = await response.json();
    await route.fulfill({ json: [{ ...records.find((item: { id: string }) => item.id === "onboarding"), turns: [] }] });
  });
  await page.goto(record);
  await expect(page.getByRole("heading", { name: "No saved turns", exact: true })).toBeVisible();
  await expect(page.locator("#experiment-workspace-panel acorn-composer")).toHaveCount(0);
});
test("a long candidate name leaves the saved responses and prompt reachable", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 760 });
  await page.addInitScript(() => {
    window.addEventListener("DOMContentLoaded", () => { document.documentElement.style.fontSize = "200%"; });
  });
  await page.route(experimentFile, async route => {
    const response = await route.fetch(), records: Experiment[] = await response.json();
    const experiment = records.find(item => item.id === "refund-consistency")!;
    const name = "RegionalSupportEscalationSpecialist".repeat(12);
    const turns = experiment.turns.map(turn => ({
      ...turn,
      lanes: turn.lanes.map(lane => lane.name === experiment.candidates[0] ? { ...lane, name } : lane),
    }));
    await route.fulfill({ json: [{ ...experiment, candidates: [name, ...experiment.candidates.slice(1)], turns }] });
  });
  await page.goto(`${list}/refund-consistency`);
  await expect(page.getByRole("heading", { name: /^RegionalSupportEscalationSpecialist/ })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const response = page.getByText("Refund eligibility depends on the terms of your plan.", { exact: false }).first();
  await response.scrollIntoViewIfNeeded();
  await expect(response).toBeInViewport();
  const prompt = page.getByText("Can I receive a refund after the trial ends?", { exact: true });
  await prompt.scrollIntoViewIfNeeded();
  await expect(prompt).toBeInViewport();
});
test("local/lab.experiments.detail.deeplink", async ({ page }) => {
  await page.goto(`${record}?q=guide&keep=yes`); await expect(page.locator("#experiment-workspace-panel")).toBeVisible(); await page.reload();
  await expect(page.getByRole("heading", { name: "A clearer onboarding answer", exact: true })).toBeVisible();
  await page.goto(`${list}/missing-record?q=guide&keep=yes`); await expect(page.getByRole("heading", { name: "Experiment unavailable", exact: true })).toBeVisible();
  await experimentsBreadcrumb(page).click();
  await expect(page.getByRole("searchbox", { name: "Search experiments", exact: true })).toBeFocused(); await expect(page).toHaveURL(/keep=yes/);
});
test("local/lab.experiments.history", async ({ page }) => {
  await experiments(page); await page.getByRole("link", { name: "A clearer onboarding answer", exact: true }).click();
  await page.goBack(); await expect(page.getByRole("table", { name: "Experiments", exact: true })).toBeVisible();
  await page.goForward(); await expect(page.getByRole("heading", { name: "A clearer onboarding answer", exact: true })).toBeVisible();
});

test("local/lab.explorer.filter", async ({ page }) => {
  await conversations(page);
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  const table = page.getByRole("table", { name: "Conversations", exact: true });
  const ownerColumn = await table.getByRole("columnheader", { name: "Owner", exact: true, includeHidden: true })
    .evaluate(cell => (cell as HTMLTableCellElement).cellIndex + 1);
  const feedbackColumn = await table.getByRole("columnheader", { name: "Feedback", exact: true, includeHidden: true })
    .evaluate(cell => (cell as HTMLTableCellElement).cellIndex + 1);
  for (const owner of ["All owners", "Maya Chen", "Jordan Lee", "Sam Rivera"]) {
    await choose(page, "Owner", "All owners");
    await choose(page, "Owner", owner);
    for (const feedback of ["All feedback", "Positive", "Negative", "No feedback"]) {
      await choose(page, "Feedback", feedback);
      const missing = owner === "Maya Chen" && feedback === "Negative" || owner === "Jordan Lee" && feedback === "No feedback" || owner === "Sam Rivera" && feedback === "Positive";
      const count = missing ? 0 : owner === "All owners" && feedback === "All feedback" ? 3 : owner === "All owners" || feedback === "All feedback" ? 2 : 1;
      if (!count) await expect(page.getByRole("heading", { name: "No matching conversations", exact: true })).toBeVisible();
      else {
        const rows = table.locator("tbody tr"); await expect(rows).toHaveCount(count);
        if (owner !== "All owners") await expect(rows.locator(`td:nth-child(${ownerColumn})`)).toHaveText(Array(count).fill(owner));
        if (feedback !== "All feedback") await expect(rows.locator(`td:nth-child(${feedbackColumn})`)).toHaveText(Array(count).fill(feedback));
      }
    }
  }
});
test("local/lab.explorer.filter.clear", async ({ page }) => {
  await page.goto(`${explorer}?owner=Maya+Chen&feedback=positive&keep=yes`); await page.getByRole("button", { name: "Clear filters", exact: true }).click();
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await expect(filterButton(page, "Owner")).toHaveAccessibleName("Owner");
  await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(3); await expect(page).toHaveURL(/keep=yes/);
});
test("local/lab.explorer.filter.no-match", async ({ page }) => {
  await page.goto(`${explorer}?owner=Maya+Chen&feedback=negative`); await expect(page.getByRole("heading", { name: "No matching conversations", exact: true })).toBeVisible();
});
test("local/lab.explorer.load-more — Collection pages and search across demo results", async ({ page }) => {
  await page.route(conversationFile, async route => {
    const response = await route.fetch(), records = await response.json();
    const more = [
      { ...records[0], id: "contractor-access", title: "Checking access with a contractor" },
      { ...records[0], id: "guest-invitation", title: "Reviewing a guest invitation" },
    ];
    await route.fulfill({ json: [...records, ...more] });
  });
  await conversations(page);
  const collection = page.locator("acorn-collection#explorer-title");
  const pager = collection.getByRole("navigation", { name: "Explorer pages" });
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await expect(collection.getByRole("group", { name: "Filter conversations" })).toBeVisible();
  await expect(page.getByRole("main", { name: "Explorer" }).locator('acorn-surface-header[slot="surface-header"]')).toHaveCount(0);
  await pager.getByRole("button", { name: "Next", exact: true }).press("Enter");
  await expect(page.getByRole("link", { name: "Understanding the billing cycle", exact: true })).toBeFocused();
  await expect(collection.getByRole("table").locator("tbody tr")).toHaveCount(3);
  await pager.getByRole("button", { name: "Page 3", exact: true }).press("Enter");
  await expect(page.getByRole("link", { name: "Checking access with a contractor", exact: true })).toBeFocused();
  await expect(collection.getByRole("table").locator("tbody tr")).toHaveCount(2);
  await expect(pager.getByRole("button", { name: "Next", exact: true })).toBeDisabled();
  await page.reload();
  await expect(collection.getByRole("table").locator("tbody tr")).toHaveCount(2);

  const search = collection.getByRole("searchbox", { name: "Search conversations", exact: true });
  await pager.getByRole("button", { name: "First", exact: true }).click();
  await expect(page.getByRole("link", { name: "Inviting a teammate", exact: true })).toBeVisible();
  await search.fill("guest invitation");
  await expect(collection.getByRole("table").locator("tbody tr")).toHaveCount(1);
  await expect(collection.getByRole("link", { name: "Reviewing a guest invitation", exact: true })).toBeVisible();
  await expect(pager).toBeHidden();
  await search.fill("Payment dispute");
  await expect(collection.getByRole("heading", { name: "No matching conversations", exact: true })).toBeVisible();
  await collection.getByRole("button", { name: "Clear filters", exact: true }).click();
  await expect(search).toHaveValue("");
  await expect(collection.getByRole("table").locator("tbody tr")).toHaveCount(3);
});
test("local/lab.explorer.open", async ({ page }) => {
  await conversations(page);
  const row = page.getByRole("row").filter({ has: page.getByRole("link", { name: "Inviting a teammate", exact: true }) });
  await row.locator("time").click();
  await expect(page.getByRole("heading", { name: "Inviting a teammate", exact: true })).toBeFocused(); await expect(page.getByRole("table", { name: "Conversations", exact: true })).toBeVisible();
  const panel = page.locator("#lab-detail-panel");
  await expect(panel.getByRole("region", { name: "Conversation messages" })).toContainText("How do I invite someone to our workspace?");
  await expect(panel.locator("acorn-composer, input:visible, textarea:visible, [contenteditable=true]:visible")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(row).toBeFocused();
});
test("Closing an Explorer review restores a scrolled, filtered list", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 240 });
  await conversations(page);
  const search = page.getByRole("searchbox", { name: "Search conversations" });
  await search.fill("Inviting");
  await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(1);
  const catalog = page.getByRole("main", { name: "Explorer" }).locator("acorn-main-content");
  const launcher = page.getByRole("link", { name: "Inviting a teammate", exact: true });
  await launcher.scrollIntoViewIfNeeded();
  const offset = await catalog.evaluate(list => list.scrollTop);
  expect(offset).toBeGreaterThan(0);
  await launcher.click();
  await expect(page.getByRole("complementary", { name: "Conversation details" })).toBeVisible();
  await page.getByRole("button", { name: "Close conversation" }).click();
  await expect(launcher).toBeFocused();
  await expect(search).toHaveValue("Inviting");
  await expect.poll(() => catalog.evaluate(list => list.scrollTop)).toBe(offset);
});
test("local/lab.explorer.detail.switch", async ({ page }) => {
  await page.goto(conversation);
  const rail = page.getByRole("complementary", { name: "Conversation details" });
  await expect(rail.getByText("Maya Chen")).toBeVisible();
  await page.getByRole("button", { name: "Hide conversation details" }).click();
  await page.getByRole("link", { name: "Exporting project results", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Exporting project results", exact: true })).toBeVisible(); await expect(page.locator("#lab-detail-panel")).not.toContainText("How do I invite someone");
  await expect(rail).toBeHidden();
  await page.getByRole("button", { name: "Show conversation details" }).click();
  await expect(rail.getByText("Jordan Lee")).toBeVisible();
  await expect(rail.getByText("Maya Chen")).toHaveCount(0);
});
test("Explorer keeps the transcript position when switching to details on a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 390 });
  await page.goto(conversation);
  const show = page.getByRole("button", { name: "Show conversation details" });
  const chat = page.getByRole("region", { name: "Conversation messages" });
  const rail = page.getByRole("complementary", { name: "Conversation details" });
  const last = chat.getByRole("button", { name: "Copy response" }).last();
  await last.scrollIntoViewIfNeeded();
  await expect(last).toBeInViewport();
  await expect(rail).toBeHidden();
  await show.press("Enter");
  await expect(rail.getByText("Maya Chen")).toBeVisible();
  await expect(chat).toBeHidden();
  await rail.locator("summary").press("Enter");
  await expect(rail.getByText("$0.00560")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(show).toBeFocused();
  await expect(last).toBeInViewport();
  await show.click();
  await page.getByRole("button", { name: "Back to conversation", exact: true }).click();
  await expect(last).toBeInViewport();
  await expect(page.getByRole("button", { name: "Close conversation" })).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
test("local/lab.explorer.detail.close", async ({ page }) => {
  await page.goto(`${conversation}?owner=Maya+Chen&feedback=positive`); await expect(page.locator("#lab-detail-panel")).toBeVisible();
  await page.getByRole("button", { name: "Close conversation", exact: true }).click(); await expect(page.getByRole("searchbox", { name: "Search conversations", exact: true })).toBeFocused();
  await expect(page).toHaveURL(/feedback=positive/); await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(1);
});
test("local/lab.explorer.deeplink", async ({ page }) => {
  await page.goto(`${conversation}?owner=Maya+Chen`); await expect(page.locator("#lab-detail-panel")).toBeVisible(); await page.reload();
  await expect(page.getByRole("heading", { name: "Inviting a teammate", exact: true })).toBeVisible();
  await page.goto(`${explorer}/missing-record`); await expect(page.getByRole("heading", { name: "Conversation unavailable", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Return to Explorer", exact: true }).click();
  await expect(page.getByRole("searchbox", { name: "Search conversations", exact: true })).toBeFocused();
});
test("local/lab.explorer.history", async ({ page }) => {
  await conversations(page);await page.getByRole('button', { name: /^Show filters\b/ }).click(); await choose(page, "Owner", "Maya Chen"); await page.getByRole("link", { name: "Inviting a teammate", exact: true }).click();
  await page.goBack(); await expect(page.locator("#lab-detail-panel")).toHaveCount(0); await expect(filterButton(page, "Owner")).toHaveAccessibleName("Owner: Maya Chen");
  await page.goForward(); await expect(page.getByRole("heading", { name: "Inviting a teammate", exact: true })).toBeVisible();
});

test("an unavailable conversation reveals recovery in a short phone viewport", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 200 });
  await page.goto(`${explorer}/missing-record?owner=Maya+Chen`);
  await expect(page.getByRole("heading", { name: "Conversation unavailable", exact: true })).toBeFocused();
  const returnButton = page.getByRole("button", { name: "Return to Explorer", exact: true });
  await expect(returnButton).toBeInViewport();
  await returnButton.click();
  await expect(page.getByRole("searchbox", { name: "Search conversations", exact: true })).toBeFocused();
});

for (const { url, file, id, dismiss } of [
  { url: record, file: experimentFile, id: "onboarding", dismiss: "Experiments breadcrumb" },
  { url: conversation, file: conversationFile, id: "workspace-invite", dismiss: "Close conversation" },
]) {
  test(`${dismiss} stays reachable with an enlarged, long record title`, async ({ page }) => {
    const title = "支援" + "InternationalSupportEscalation".repeat(12);
    await page.setViewportSize({ width: 320, height: 470 });
    await page.addInitScript(() => {
      window.addEventListener("DOMContentLoaded", () => {
        document.documentElement.style.fontSize = "200%";
        document.documentElement.dir = "rtl";
      });
    });
    await page.route(file, async route => {
      const response = await route.fetch(), records = await response.json();
      await route.fulfill({ json: [{ ...records.find((item: { id: string }) => item.id === id), title }] });
    });
    await page.goto(url);
    await expect(page.getByRole("heading", { name: title, exact: true })).toBeFocused();
    await expect(url === record ? experimentsBreadcrumb(page) : page.getByRole("button", { name: dismiss, exact: true })).toBeInViewport();
    const fullTitle = page.getByRole("paragraph").filter({ hasText: title });
    await fullTitle.scrollIntoViewIfNeeded();
    await expect(fullTitle).toBeInViewport();
    await page.setViewportSize({ width: 1280, height: 900 });
    const heading = page.getByRole("heading", { name: title, exact: true });
    await expect(heading).toHaveAttribute("tabindex", "0");
    await heading.hover();
    await expect(page.getByRole("tooltip")).toHaveText(title);
    await page.keyboard.press("Escape");
  });
}

test("Agent Lab cancels a pending catalog and ignores its late response after a page switch", async ({ page }) => {
  const pending = gate(); await page.route(experimentFile, async route => { await pending.promise; await route.continue(); });
  await page.goto(explorer);
  await page.getByRole("link", { name: "Explorer", exact: true }).click(); await expect(page.getByRole("table", { name: "Conversations", exact: true })).toBeVisible();
  pending.resolve(); await expect(page.getByRole("table", { name: "Experiments", exact: true })).toHaveCount(0);
  await page.getByRole("link", { name: "Experiments", exact: true }).click(); await expect(page.getByRole("table", { name: "Experiments", exact: true })).toBeVisible();
});
test("shared history replaces search edits without introducing extra Back stops", async ({ page }) => {
  await page.goto("/configuration/agents"); await page.getByRole("link", { name: "Agent Lab", exact: true }).click();
  const search = page.getByRole("searchbox", { name: "Search experiments", exact: true }); await expect(search).toBeEnabled(); await search.fill("guide"); await search.fill("Support guide");
  await page.goBack(); await expect(page.getByRole("heading", { name: "Agents", exact: true , level: 1})).toBeVisible();
  await page.goForward(); await expect(page.getByRole("searchbox", { name: "Search experiments", exact: true })).toHaveValue("Support guide");
});
test("opening Agent Lab honors the agent editor's keep/discard decision", async ({ page }) => {
  await page.goto("/configuration/agents/10000000-0000-4000-8000-000000000002/config");
  await enterAgentEdit(page);
  const name = page.getByRole("textbox", { name: "Name", exact: true });
  await name.fill("Unsaved agent name");
  await page.getByRole("link", { name: "Agent Lab", exact: true }).click();
  await page.getByRole("button", { name: "Close dialog", exact: true }).click();
  await expect(name).toHaveValue("Unsaved agent name");
  await page.getByRole("link", { name: "Agent Lab", exact: true }).click();
  await page.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(page.getByRole("table", { name: "Experiments", exact: true })).toBeVisible();
});
test("mobile navigation reaches Agent Lab and short experiment workspaces keep the final response reachable", { tag: '@responsive-only' }, async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 568 }); await page.goto("/configuration/agents");
  await page.getByRole("button", { name: "Open navigation", exact: true }).click(); await page.getByRole("navigation", { name: "Mobile product areas", exact: true }).getByRole("link", { name: "Agent Lab", exact: true }).click();
  await page.getByRole("link", { name: "Refund policy consistency", exact: true }).click(); const panel = page.locator("#experiment-workspace-panel");
  await expect(panel).toHaveAttribute("body-scroll", "content"); await expect(experimentsBreadcrumb(page)).toBeInViewport();
  await expect(panel.locator("acorn-composer")).toHaveCount(0);
  const prompt = panel.getByText("Can I receive a refund after the trial ends?", { exact: true });
  await prompt.scrollIntoViewIfNeeded();
  await expect(prompt).toBeInViewport();
  await panel.locator(".experiment-track").last().getByText("No feedback", { exact: true }).scrollIntoViewIfNeeded();
  await expect(page.locator(".experiment-track").last().getByText("No feedback", { exact: true })).toBeInViewport();
  await experimentsBreadcrumb(page).click(); await expect(page.getByRole("link", { name: "Refund policy consistency", exact: true })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});
test("live and malformed runtime config cannot expose Agent Lab demo data", async ({ page }) => {
  await page.unroute("**/api/runtime-config"); const demoReads: string[] = [];
  page.on("request", request => { if (request.url().includes("/demo/")) demoReads.push(request.url()); });
  await page.goto(record); await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeVisible(); await expect(page.locator("#experiment-workspace-panel")).toHaveCount(0);
  await page.route("**/api/runtime-config", route => route.fulfill({ json: {} })); await page.goto(conversation);
  await expect(page.getByText("We couldn’t load sign-in. Please try again.", { exact: true })).toBeVisible(); await expect(page.getByRole("table")).toHaveCount(0);
  expect(demoReads).toEqual([]);
});
