import { expect, test, type Locator } from "@playwright/test";
import { experimentsBreadcrumb, openRunManagement } from "./experiment-actions";
import { clickSettledClose } from './drawer-actions';

async function expectSquare(control: Locator, size: number) {
  await expect(control).toBeVisible();
  await expect.poll(() => control.evaluate(node => {
    const bounds = node.getBoundingClientRect();
    const icon = node.querySelector<HTMLElement>(node.parentElement!.hasAttribute("loading")
      ? "[data-acorn-button-loader]" : "[data-acorn-button-icon]");
    const graphic = icon?.getBoundingClientRect();
    return {
      width: bounds.width, height: bounds.height,
      centered: !!graphic && Math.abs(graphic.x + graphic.width / 2 - bounds.x - bounds.width / 2) < 0.5
        && Math.abs(graphic.y + graphic.height / 2 - bounds.y - bounds.height / 2) < 0.5,
    };
  })).toEqual({ width: size, height: size, centered: true });
}

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test("experiment response icon actions are square and the breadcrumb links to the list", async ({ page }) => {
  for (const [id, runs] of [["onboarding", 2], ["refund-consistency", 3]] as const) {
    await page.goto(`/lab/experiments/${id}`);
    const cards = page.getByRole("article", { name: "Saved turn 1", exact: true }).locator(".experiment-track");
    await expect(cards).toHaveCount(runs);
    for (const card of await cards.all()) {
      await card.hover();
      await expectSquare(card.getByRole("button", { name: /^Open run for / }), 28);
    }
    await expect(experimentsBreadcrumb(page)).toHaveAttribute("href", "/lab/experiments");
  }
});

test("built-in icons load the shared SVG asset alongside app-supplied SVGs", async ({ page }) => {
  await page.goto("/configuration/tools");
  const search = page.locator('acorn-search-input [data-acorn-search-icon] use').first();
  await expect(search).toHaveAttribute('href', /tabler-icons.*#search$/);
  const asset = await search.evaluate(async element => {
    const url = new URL(element.getAttribute('href')!, document.baseURI);
    const response = await fetch(url);
    const sprite = new DOMParser().parseFromString(await response.text(), 'image/svg+xml');
    return { status: response.status, hasSearch: !!sprite.getElementById('search')?.querySelector('path') };
  });
  expect(asset).toEqual({ status: 200, hasSearch: true });
  await page.setViewportSize({ width: 390, height: 844 });
  const open = page.getByRole("button", { name: "Open navigation", exact: true });
  await expect(open).toBeVisible();
  await expect(open.locator('[data-app-icon="navigation.menu"]')).toHaveAttribute('data-acorn-icon', 'menu-2');
});

test("mobile navigation icon actions are square on catalog and detail pages", { tag: '@responsive-only' }, async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  for (const path of ["/lab/experiments", "/configuration/tools", "/configuration/agents", "/configuration/agents/10000000-0000-4000-8000-000000000002/config"]) {
    await page.goto(path);
    const open = page.getByRole("button", { name: "Open navigation", exact: true });
    await expectSquare(open, 28); await open.click();
    const close = page.getByRole("button", { name: "Close navigation", exact: true });
    await expectSquare(close, 28); await clickSettledClose(close);
    await expect(open).toBeFocused();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
});

test("supplied SVG icons keep native Button sizes square through variants and states", async ({ page }) => {
  await page.goto("/lab/experiments");
  const create = page.getByRole("button", { name: "Create experiment", exact: true });
  await create.click();
  await create.click();
  const settings = await openRunManagement(page);
  const source = settings.getByRole("button", { name: "Add comparison run", exact: true });
  await expect(source).toBeVisible();
  const icon = source.locator('[data-app-icon="action.add"]');
  await expect(icon).toHaveJSProperty('tagName', 'svg');
  await expect(icon).toHaveAttribute('data-acorn-icon', 'plus');
  await expect(icon).toHaveAttribute('aria-hidden', 'true');
  await expect(icon.locator('path')).toHaveCount(1);
  await source.evaluate(node => {
    const fixture = document.createElement("div"); fixture.setAttribute("role", "group"); fixture.setAttribute("aria-label", "Button sizing");
    const wrapper = document.createElement("acorn-button"), button = document.createElement("button");
    button.type = "button"; button.setAttribute("aria-label", "Native icon action");
    button.append(node.firstElementChild!.cloneNode(true)); wrapper.append(button); fixture.append(wrapper);
    document.querySelector(".acorn-neutral-theme")!.append(fixture);
  });
  await clickSettledClose(settings.getByRole("button", { name: "Close Compare settings", exact: true }));
  const control = page.getByRole("button", { name: "Native icon action", exact: true });
  for (const [size, height] of [[null, 36], ["xs", 24], ["sm", 28], ["md", 36], ["lg", 36], ["icon-xs", 24], ["icon-sm", 28], ["icon", 36], ["icon-lg", 36]] as const) {
    await control.evaluate((node, size) => { if (size) node.parentElement!.setAttribute("size", size); else node.parentElement!.removeAttribute("size"); }, size);
    await expectSquare(control, height);
  }
  await control.evaluate(node => node.parentElement!.setAttribute("size", "sm"));
  for (const variant of ["primary", "secondary", "ghost", "destructive", "link"]) {
    await control.evaluate((node, variant) => node.parentElement!.setAttribute("variant", variant), variant);
    await expectSquare(control, 28);
  }
  await control.hover(); await expectSquare(control, 28);
  await control.focus(); await expect(control).toBeFocused(); await expectSquare(control, 28);
  await page.keyboard.down("Space"); await expectSquare(control, 28); await page.keyboard.up("Space");
  await control.evaluate(node => { (node as HTMLButtonElement).disabled = true; }); await expectSquare(control, 28);
  await control.evaluate(node => { (node as HTMLButtonElement).disabled = false; node.parentElement!.setAttribute("loading", ""); });
  await expectSquare(control, 28); await expect(control).toHaveAttribute("aria-label", "Native icon action");
  await control.evaluate(node => { node.parentElement!.removeAttribute("loading"); node.append("Add comparison run"); });
  const labeled = await control.boundingBox();
  expect(labeled!.height).toBe(28); expect(labeled!.width).toBeGreaterThan(labeled!.height);
  await control.evaluate(node => { node.firstElementChild!.remove(); });
  const textOnly = await control.boundingBox();
  expect(textOnly!.height).toBe(28); expect(textOnly!.width).toBeGreaterThan(textOnly!.height);
});
