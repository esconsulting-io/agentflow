import { responsiveCoverage } from './viewport-lanes';
import { expect, test } from "@playwright/test";
import { clickSettledClose } from './drawer-actions';

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch();
    const config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test('MCP columns drop in order and all columns can be restored', async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await page.goto('/configuration/tools?section=mcp-servers');
  const table = page.getByRole('table', { name: 'MCPs', exact: true });
  const headers = table.getByRole('columnheader');
  const all = ['Server', 'Description', 'Status', 'Credentials', 'Connection test', 'Tools'];
  await expect(headers).toHaveText(all);

  await page.setViewportSize({ width: 900, height: 900 });
  await expect(headers).toHaveText(['Server', 'Status', 'Credentials', 'Connection test', 'Tools']);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(headers).toHaveText(['Server', 'Status']);

  const reveal = page.getByRole('button', { name: 'Show all columns for MCPs', exact: true });
  await reveal.press('Enter');
  await expect(headers).toHaveText(all);
  await table.getByRole('button', { name: 'Tools', exact: true }).click();
  await reveal.press('Enter');
  await expect(table.getByRole('columnheader', { name: 'Tools', exact: true })).toHaveAttribute('aria-sort', /ascending|descending/);
  await expect(table.getByRole('columnheader', { name: 'Description', exact: true })).toBeHidden();
  await page.setViewportSize({ width: 1600, height: 900 });
  await expect(headers).toHaveText(all);
});

test("Tools renders grouped Acorn tabs beneath the page title and retains each table's search", async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto("/configuration/tools");
  const header = page.getByRole("tablist", { name: "Tools sections", exact: true });
  await expect(header).toHaveAttribute("data-acorn-tabs-list", "grouped");
  await expect(header).toHaveCSS("height", "40px");
  await expect(header).toHaveCSS("padding-block", "6px");
  await expect(header).toHaveCSS("padding-inline", "8px");
  await expect(header.getByRole("tab", { name: "Tools", exact: true })).toHaveCSS("height", "28px");
  await expect(header.getByRole("tab")).toHaveText(["Tools", "MCPs", "Integrations"]);
  await expect(header.getByRole("heading")).toHaveCount(0);
  await expect(header.getByRole("searchbox")).toHaveCount(0);
  const { tabStyles, selectedColor, idleColor, groupColor, mutedColor } = await header.getByRole("tab").evaluateAll(tabs => {
    const theme = getComputedStyle(tabs[0]!.closest("acorn-tabs")!);
    const group = getComputedStyle(tabs[0]!.parentElement!);
    const tokenColor = (token: string) => {
      const probe = document.createElement("span"); probe.hidden = true;
      probe.style.color = theme.getPropertyValue(token); document.body.append(probe);
      const color = getComputedStyle(probe).color; probe.remove(); return color;
    };
    return {
      tabStyles: tabs.map(tab => ({ color: getComputedStyle(tab).color, borderWidth: getComputedStyle(tab).borderBottomWidth })),
      selectedColor: tokenColor("--acorn-tabs-selected-foreground"),
      idleColor: tokenColor("--acorn-app-foreground"),
      groupColor: group.backgroundColor,
      mutedColor: tokenColor("--acorn-app-muted-background"),
    };
  });
  expect(groupColor).toBe(mutedColor);
  const selectedRadius = await header.evaluate(list => {
    const style = getComputedStyle(list);
    const inset = parseFloat(style.paddingTop) + parseFloat(style.borderTopWidth);
    return Math.max(0, parseFloat(style.borderTopLeftRadius) - inset) + "px";
  });
  await expect(header.getByRole("tab", { selected: true })).toHaveCSS("border-radius", selectedRadius);
  const indicator = header.locator("..").locator(":scope > [data-acorn-tabs-indicator]");
  await expect.poll(() => indicator.evaluate(element => getComputedStyle(element).clipPath.split(" round ").at(1))).toBe(`${selectedRadius})`);
  expect(tabStyles[0]!.color).toBe(selectedColor);
  expect(tabStyles[1]!.color).toBe(idleColor);
  expect(tabStyles[0]!.borderWidth).toBe("0px");
  await test.step("TP01/tool.catalog.tab.tools.open/01", async () => {
    await expect(page.getByRole("table", { name: "Tools", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Create", exact: true })).toBeEnabled();
  });
  await page.getByRole("searchbox", { name: "Search tools", exact: true }).fill("  WEB  ");
  await test.step("TP01/tool.catalog.search.match/01", async () => {
    await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(2);
  });
  await page.getByRole("tab", { name: "MCPs", exact: true }).click();
  await test.step("TP01/tool.catalog.tab.mcps.open/01", async () => {
    await expect(page.getByRole("table", { name: "MCPs", exact: true })).toBeVisible();
    await expect(page.getByRole("button", { name: "Add MCP", exact: true })).toBeEnabled();
  });
  await page.getByRole("searchbox", { name: "Search MCPs", exact: true }).fill("repository");
  await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(1);
  await expect(page.getByRole("table")).toContainText("GitHub");
  await page.getByRole("tab", { name: "Integrations", exact: true }).click();
  await test.step("TP01/tool.catalog.tab.integrations.open/01", async () => {
    await expect(page.getByRole("table", { name: "Integrations", exact: true })).toBeVisible();
    await expect(page.getByRole("table").getByRole("columnheader")).toHaveText(["Integration", "Description", "Installation", "Credentials", "Connection test"]);
    await expect(page.getByRole("button", { name: "Add integration", exact: true })).toBeEnabled();
    await expect(page.getByRole("row", { name: /Perplexity/ })).toContainText("Platform key");
    await expect(page.getByRole("row", { name: /OpenWeather/ })).toContainText("Platform key");
  });
  await page.getByRole("tab", { name: "Tools", exact: true }).click();
  await expect(page.getByRole("searchbox", { name: "Search tools", exact: true })).toHaveValue("  WEB  ");
  await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(2);
  await expect(page.getByRole("table")).toHaveCount(1);
  expect(await page.getByRole("table").evaluate(table => table.parentElement?.hasAttribute("data-acorn-table-ready"))).toBe(true);
  expect(errors).toEqual([]);
});

test("section URLs, keyboard tab focus, browser history, and reload agree", async ({ page }) => {
  await page.goto("/configuration/tools?section=unknown&keep=yes");
  const tools = page.getByRole("tab", { name: "Tools", exact: true });
  await test.step("TP01/tool.catalog.route.open/01", async () => {
    await expect(tools).toBeVisible({ timeout: 15_000 });
    await expect(tools).toHaveAttribute("aria-selected", "true");
  });
  await tools.focus();
  await page.keyboard.press("ArrowRight");
  const mcps = page.getByRole("tab", { name: "MCPs", exact: true });
  await expect(mcps).toBeFocused();
  await expect(mcps).toHaveAttribute("aria-selected", "true");
  await expect(page).toHaveURL(/keep=yes/);
  await expect(page).toHaveURL(/section=mcp-servers/);
  await page.keyboard.press("End");
  await expect(page.getByRole("tab", { name: "Integrations", exact: true })).toBeFocused();
  await test.step("TP01/tool.catalog.history.back/01", async () => {
    await page.goBack();
    await expect(mcps).toHaveAttribute("aria-selected", "true");
  });
  await test.step("TP01/tool.catalog.history.forward/01", async () => {
    await page.goForward();
    await expect(page.getByRole("tab", { name: "Integrations", exact: true })).toHaveAttribute("aria-selected", "true");
  });
  await page.reload();
  await expect(page.getByRole("table", { name: "Integrations", exact: true })).toBeVisible();
});

test("Tab reaches each active catalog search and Shift+Tab returns to its tab", async ({ page }) => {
  await page.goto("/configuration/tools");
  const tabs = page.getByRole("tablist", { name: "Tools sections", exact: true });
  await tabs.getByRole("tab", { name: "Tools", exact: true }).focus();

  for (const [label, searchLabel] of [
    ["Tools", "Search tools"],
    ["MCPs", "Search MCPs"],
    ["Integrations", "Search integrations"],
  ]) {
    const tab = tabs.getByRole("tab", { name: label, exact: true });
    const panel = page.getByRole("tabpanel", { name: label, exact: true });
    const search = panel.getByRole("searchbox", { name: searchLabel, exact: true });
    await expect(tab).toHaveAttribute("aria-selected", "true");
    await expect(tab).toBeFocused();
    await expect(search).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(panel).toBeFocused();
    await page.keyboard.press("Tab");
    if (label === "Tools") await page.screenshot({ path: test.info().outputPath("keyboard-catalog-focus.png") });
    await expect(search).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(panel).toBeFocused();
    await page.keyboard.press("Shift+Tab");
    await expect(tab).toBeFocused();
    if (label !== "Integrations") await page.keyboard.press("ArrowRight");
  }
});

test("catalog controls and table cells retain the shipped Acorn presentation", async ({ page }) => {
  await page.goto("/configuration/tools");
  await expect(page.getByRole("table", { name: "Tools", exact: true })).toBeVisible();
  const comparisons = await page.evaluate(async () => {
    const probe = document.createElement("div");
    probe.innerHTML = '<acorn-search-input><acorn-input size="sm"><input type="text" role="searchbox" aria-label="Native reference input"></acorn-input></acorn-search-input><acorn-table><table aria-label="Native reference identity"><tbody><tr><th><button type="button" data-acorn-table-identity><span data-acorn-table-icon></span><span>Native reference action</span></button></th></tr></tbody></table></acorn-table><acorn-table variant="management" row-dividers="header-only"><table aria-label="Native reference table"><thead><tr><th>Name</th></tr></thead><tbody><tr><th scope="row">Example</th><td>Metadata</td></tr></tbody></table></acorn-table>';
    document.body.append(probe);
    try {
      await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
      const pairs = [
        [document.querySelector('acorn-collection input[role=searchbox]')!, probe.querySelector('input')!, ['font', 'padding', 'borderRadius', 'backgroundColor']],
        [document.querySelector('acorn-data-table table [data-acorn-table-identity]')!, probe.querySelector('[data-acorn-table-identity]')!, ['font', 'padding', 'color', 'backgroundColor', 'borderRadius']],
        [document.querySelector('acorn-data-table table')!, probe.querySelector('table[aria-label="Native reference table"]')!, ['font', 'borderCollapse', 'backgroundColor']],
        [document.querySelector('acorn-data-table table th')!, probe.querySelector('table[aria-label="Native reference table"] th')!, ['font', 'padding', 'verticalAlign', 'backgroundColor', 'borderBottom']],
        [document.querySelector('acorn-data-table table tbody td:not(:has([data-acorn-table-description]))')!, probe.querySelector('table[aria-label="Native reference table"] td')!, ['font', 'padding', 'verticalAlign', 'borderBottom']],
      ] as const;
      return pairs.map(([actual, reference, properties]) => {
        const read = (node: Element) => {
          const style = getComputedStyle(node);
          return Object.fromEntries(properties.map(property => [property, style[property as keyof CSSStyleDeclaration]]));
        };
        return { actual: read(actual), reference: read(reference) };
      });
    } finally { probe.remove(); }
  });
  for (const comparison of comparisons) expect(comparison.actual).toEqual(comparison.reference);
});

test("no search matches can be cleared and MCP tool counts sort numerically in both directions", async ({ page }) => {
  await page.goto("/configuration/tools?section=mcp-servers");
  const search = page.getByRole("searchbox", { name: "Search MCPs", exact: true });
  await expect(search).toBeEnabled();
  await search.fill("no-such-server");
  await test.step("TP01/tool.catalog.search.no-match/01", async () => {
    await expect(page.getByRole("heading", { name: "No matching MCPs" })).toBeVisible();
  });
  await test.step("TP01/tool.catalog.search.clear/01", async () => {
    await page.getByRole("button", { name: "Clear search", exact: true }).click();
    await expect(search).toHaveValue("");
    await expect(search).toBeFocused();
  });
  await expect(page.getByRole("button", { name: "Clear mcps search", exact: true })).toHaveCount(0);
  await page.getByRole("columnheader", { name: "Tools", exact: true }).getByRole("button").click();
  const counts = page.getByRole("table").locator("tbody tr td:last-child");
  await test.step("TP01/tool.catalog.sort/01", async () => {
    await expect(counts).toHaveText(["0", "3", "4", "6", "8", "12"]);
  });
  await page.getByRole("columnheader", { name: "Tools", exact: true }).getByRole("button").click();
  await test.step("TP01/tool.catalog.sort/02", async () => {
    await expect(counts).toHaveText(["12", "8", "6", "4", "3", "0"]);
  });
});

test("failed and malformed catalog reads stay errors until a successful retry, while an empty response stays empty", async ({ page }) => {
  let response: "error" | "malformed" | "empty" | "ready" = "error";
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/demo/tools/tools.json", async route => {
    if (response === "ready") {
      await pending;
      await route.continue();
    } else if (response === "error") await route.fulfill({ status: 503, body: "unavailable" });
    else await route.fulfill({ json: response === "empty" ? [] : [{ id: "incomplete" }] });
  });
  await page.goto("/configuration/tools");
  await test.step("TP01/tool.catalog.list.error/01", async () => {
    await expect(page.getByRole("heading", { name: "Couldn’t load tools", exact: true })).toBeVisible();
  });
  await test.step("TP01/tool.catalog.list.retry-error/01", async () => {
    await page.getByRole("button", { name: "Reload tool list", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Couldn’t load tools", exact: true })).toBeVisible();
  });
  response = "malformed";
  await page.getByRole("button", { name: "Reload tool list", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Couldn’t load tools", exact: true })).toBeVisible();
  response = "empty";
  await page.getByRole("button", { name: "Reload tool list", exact: true }).click();
  await test.step("TP01/tool.catalog.list.empty/01", async () => {
    await expect(page.getByRole("heading", { name: "No tools yet", exact: true })).toBeVisible();
    await expect(page.getByRole("group", { name: "Filter tools", exact: true })).toHaveCount(0);
    await expect(page.getByRole("alert")).toHaveCount(0);
  });
  response = "error";
  await page.reload();
  await expect(page.getByRole("heading", { name: "Couldn’t load tools", exact: true })).toBeVisible();
  response = "ready";
  await test.step("TP01/tool.catalog.list.retry-success/01", async () => {
    await page.getByRole("button", { name: "Reload tool list", exact: true }).click();
    const title = page.getByRole("heading", { name: "Tools", exact: true, level: 1 });
    const table = page.getByRole("table", { name: "Tools", exact: true });
    await expect(table).toHaveAttribute("aria-busy", "true");
    await expect(table.getByRole("status").getByText("Loading tools…", { exact: true })).toBeVisible();
    await expect(title).toBeVisible();
    release();
    await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(8);
  });
});

test("a pending Tools read leaves tabs usable and cannot replace another section", async ({ page }) => {
  let release!: () => void;
  const waiting = new Promise<void>(resolve => release = resolve);
  await page.route("**/demo/tools/tools.json", async route => { await waiting; await route.continue(); });
  await page.goto("/configuration/tools?section=integrations");
  await page.getByRole("tab", { name: "Tools", exact: true }).click();
  await test.step("TP01/tool.catalog.list.loading/01", async () => {
    await expect(page.getByRole("searchbox", { name: "Search tools", exact: true })).toBeEnabled();
    await expect(page.getByRole("table")).toHaveAttribute("aria-busy", "true");
  });
  await page.getByRole("tab", { name: "Integrations", exact: true }).click();
  await expect(page.getByRole("table", { name: "Integrations", exact: true })).toBeVisible();
  release();
  await expect(page.getByRole("tab", { name: "Integrations", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("table", { name: "Tools", exact: true })).toHaveCount(0);
  await page.getByRole("tab", { name: "Tools", exact: true }).click();
  await expect(page.getByRole("table", { name: "Tools", exact: true })).toBeVisible();
});

test("narrow Tools pages keep navigation reachable in the shell header", { tag: '@responsive-only' }, async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/configuration/tools");
  await expect(page.getByRole("table", { name: "Tools", exact: true })).toBeVisible();
  await expect(page.getByRole("tablist", { name: "Tools sections", exact: true }).getByRole("button", { name: "Open navigation", exact: true })).toHaveCount(0);
  const navigation = page.locator('#agent-configuration-shell > [slot="surface-header"]').getByRole("button", { name: "Open navigation", exact: true });
  await navigation.click();
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(navigation).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("a live runtime never opens the demo Tools workspace", async ({ page }) => {
  await page.unroute("**/api/runtime-config");
  const fixtureReads: string[] = [];
  page.on("request", request => { if (request.url().includes("/demo/")) fixtureReads.push(request.url()); });
  await page.goto("/configuration/tools");
  await expect(page.getByRole("button", { name: "Sign in", exact: true })).toBeVisible();
  await expect(page.getByRole("tab")).toHaveCount(0);
  expect(fixtureReads).toEqual([]);
});

test("tool details open over the full-width catalog and dismiss without losing the search", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 960 });
  await page.goto("/configuration/tools");
  const search = page.getByRole("searchbox", { name: "Search tools", exact: true });
  await expect(search).toBeEnabled();
  await search.fill("web");
  const catalog = page.locator(".agents-main");
  const bounds = (await catalog.boundingBox())!;
  await page.getByRole("row", { name: /Search web/ }).locator('[data-acorn-table-description]').click();
  const panel = page.locator("#tool-details-panel");
  await test.step("TP01/tool.catalog.detail.open/01", async () => {
    await expect(panel).toBeVisible();
    await expect(panel.getByRole("heading", { name: "Search web", exact: true })).toBeFocused();
  });
  await expect.poll(async () => {
    const detail = await panel.boundingBox();
    return detail && Math.abs(detail.x + detail.width - bounds.x - bounds.width);
  }).toBeLessThan(1);
  const detail = (await panel.boundingBox())!;
  expect(detail.y).toBeCloseTo(bounds.y);
  expect(detail.x).toBeGreaterThan(bounds.x);
  await expect.poll(async()=>{const current=await catalog.boundingBox();return current&&Math.abs(current.width-bounds.width);}).toBeLessThan(1);
  await expect(page.locator(".agents-workspace-split").getByRole("separator")).toHaveCount(0);
  await expect(panel).toContainText("t-02");
  await expect(page.getByRole('table', { name: 'Tools', exact: true })).toBeHidden();
  await expect(page.locator('#agent-configuration-shell [aria-label="Tools sections"] [data-acorn-tabs-tab]')).toHaveCount(3);
  await page.mouse.click(24, 104);
  await expect(panel).toHaveCount(0);
  await expect(page.getByRole("button", { name: "View Search web", exact: true })).toBeFocused();
  await page.getByRole("button", { name: "View Read web page", exact: true }).click();
  await test.step("Open another tool", async () => {
    await expect(panel.getByRole("heading", { name: "Read web page", exact: true })).toBeVisible();
    await expect(panel).toContainText("t-03");
    await expect(page.getByRole("region", { name: "Tool details content", exact: true })).toHaveCount(1);
  });
  await test.step("TP01/tool.catalog.detail.close/01", async () => {
    await clickSettledClose(page.getByRole("button", { name: "Close tool details", exact: true }));
    await expect(panel).toHaveCount(0);
    await expect(page.getByRole("button", { name: "View Read web page", exact: true })).toBeFocused();
  });
  await expect(search).toHaveValue("web");
  await expect(page.getByRole("table").locator("tbody tr")).toHaveCount(2);
});

test("keyboard tool selection supports disabled tools, Escape, and closing on a tab change", async ({ page }) => {
  await page.goto("/configuration/tools");
  const tool = page.getByRole("button", { name: "View Create support ticket", exact: true });
  await tool.focus();
  await tool.press("Enter");
  const panel = page.locator("#tool-details-panel");
  await expect(panel).toContainText("Disabled");
  await expect(panel.getByRole("heading", { name: "Create support ticket", exact: true })).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(panel).toHaveCount(0);
  await expect(tool).toBeFocused();
  await tool.press("Space");
  await expect(panel).toBeVisible();
  await clickSettledClose(page.getByRole("button", { name: "Close tool details", exact: true }));
  await expect(panel).toHaveCount(0);
  await page.getByRole("tab", { name: "Tools", exact: true }).press("ArrowRight");
  await expect(page.getByRole("table", { name: "MCPs", exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Tools", exact: true }).click();
  await expect(panel).toHaveCount(0);
});

test("closing a tool restores focus to its launcher and keeps the filter", async ({ page }) => {
  await page.goto("/configuration/tools");
  const search = page.getByRole("searchbox", { name: "Search tools", exact: true });
  await search.fill("web");
  await page.getByRole("button", { name: "View Search web", exact: true }).click();
  await expect(page.getByRole("region", { name: "Tool details content", exact: true })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(search).toBeHidden();
  await test.step("TP01/tool.catalog.detail.close/02", async () => {
    await clickSettledClose(page.getByRole("button", { name: "Close tool details", exact: true }));
    await expect(page.getByRole("button", { name: "View Search web", exact: true })).toBeFocused();
  await expect(search).toHaveValue("web");
  });
});

test("tool details use the full work area at narrow widths", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 568 });
  await page.goto("/configuration/tools");
  await page.getByRole("button", { name: "View Search web", exact: true }).click();
  const panel = page.locator("#tool-details-panel");
  await expect(panel).toBeVisible();
  await expect(panel.getByRole("heading", { name: "Search web", exact: true })).toBeInViewport();
  await expect(page.getByRole("table", { name: "Tools", exact: true })).toBeHidden();
  await clickSettledClose(page.getByRole("button", { name: "Close tool details", exact: true }));
  await expect(page.getByRole("button", { name: "View Search web", exact: true })).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("surface headers align and show fades only over their scrolled pane beside borderless navigation", { tag: '@viewport-matrix' }, async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 960 });
  await page.goto("/configuration/tools");
  await page.getByRole("button", { name: "View Search web", exact: true }).click();
  await expect(page.locator("#tool-details-panel")).toBeVisible();
  const shell = page.locator("#agent-configuration-shell");
  const areaHeader = shell.locator(':scope > [slot="navigation-header"] acorn-surface-header');
  const viewHeader = shell.locator(':scope > [slot="surface-header"] acorn-surface-header');
  const panelHeader = page.locator("#tool-details-panel acorn-surface-header");
  const headers = areaHeader.or(viewHeader).or(panelHeader);
  await expect(headers).toHaveCount(3);
  const tabs = shell.locator('[aria-label="Tools sections"]');
  await expect(tabs).toBeVisible();
  const surfaces = await headers.evaluateAll(nodes => nodes.map(node => {
    const surface = node.shadowRoot!.querySelector(".surface")!;
    return { bottom: surface.getBoundingClientRect().bottom, border: getComputedStyle(surface).borderBottomWidth };
  }));
  const bottoms = surfaces.map(surface => surface.bottom);
  expect(Math.max(...bottoms) - Math.min(...bottoms)).toBeLessThanOrEqual(1);
  expect((await tabs.boundingBox())!.y).toBeGreaterThanOrEqual(Math.max(...bottoms) - 1);
  expect(surfaces.map(surface => surface.border)).toEqual(["1px", "1px", "1px"]);
  await expect(headers.locator("[data-acorn-header-fade]")).toHaveCount(0);
  await page.setViewportSize({ width: 1440, height: 240 });
  const panel = page.locator("#tool-details-panel");
  const body = panel.locator("[data-acorn-drawer-body]").first();
  await expect.poll(() => body.evaluate(node => { node.scrollTop = 80; return node.scrollTop; })).toBeGreaterThan(0);
  const fade = panel.locator("[data-acorn-header-fade]");
  await expect(fade).toHaveCount(1);
  await expect(fade).toHaveCSS("background-image", /linear-gradient/);
  await expect(fade).toHaveCSS("pointer-events", "none");
  const fadeElement = await fade.elementHandle();
  const bodyElement = await body.elementHandle();
  await expect.poll(() => page.evaluate(([fadeNode, bodyNode]) => {
    if (!fadeNode.isConnected || !bodyNode.isConnected) return false;
    const fadeBounds = fadeNode.getBoundingClientRect();
    const bodyBounds = bodyNode.getBoundingClientRect();
    return Math.abs(fadeBounds.x - bodyBounds.x) < 0.05
      && Math.abs(fadeBounds.y - bodyBounds.y) < 0.05
      && Math.round(fadeBounds.width) === bodyNode.clientWidth;
  }, [fadeElement, bodyElement])).toBe(true);
  for (const header of [areaHeader, viewHeader]) {
    await expect(header.locator("[data-acorn-header-fade]")).toHaveCount(0);
    await expect(header.locator(".fade-layer")).toBeHidden();
  }
  await body.evaluate(node => node.scrollTop = 0);
  await expect(fade).toHaveCount(0);
  const applicationNavigation = page.locator('acorn-app-layout [data-application-navigation]');
  const sectionNavigation = page.locator('.agents-inner-work [data-section-navigation]');
  await expect(applicationNavigation).toHaveCount(1);
  await expect(sectionNavigation).toHaveCount(1);
  const applicationSeparator = () => applicationNavigation.evaluate(node => {
    const style = getComputedStyle(node, '::after');
    return { width: style.width, color: style.backgroundColor };
  });
  const sectionBoundary = () => sectionNavigation.evaluate(node => ({
    content: getComputedStyle(node, '::after').content,
    border: getComputedStyle(node).borderInlineEndWidth,
  }));
  const { color } = await applicationSeparator();
  expect(color).not.toBe("rgba(0, 0, 0, 0)");
  await expect.poll(applicationSeparator).toEqual({ width: '1px', color });
  await expect.poll(sectionBoundary).toEqual({ content: 'none', border: '0px' });
  if (responsiveCoverage()) {
    await page.setViewportSize({ width: 390, height: 844 });
    await expect.poll(applicationSeparator).toEqual({ width: '0px', color });
    await expect.poll(sectionBoundary).toEqual({ content: 'none', border: '0px' });
  }
});
