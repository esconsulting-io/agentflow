import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { installModelAccess, openModels, providers } from "./model-access-fixture";
import { clickSettledClose } from './drawer-actions';

const path = "/configuration/agents/10000000-0000-4000-8000-000000000002/tools";
const split = ".agents-workspace-split";
const companion = ".agents-workspace-companion";
const panel = ".agents-workspace-companion > acorn-panel";
const source = (page: Page) => page.getByRole("button", { name: "Open probe details", exact: true });
const close = (page: Page) => page.getByRole("button", { name: "Close probe details", exact: true });

async function ready(page: Page) {
  await page.addInitScript(() => { (globalThis as { __agentSceneProbe?: string }).__agentSceneProbe = "transition"; });
  await page.goto(path);
  await expect(source(page)).toBeVisible();
  await page.addStyleTag({ content: '.agents-workspace-companion[data-split-panel-motion] { transition-duration: 10s !important; }' });
}
async function finish(page: Page) {
  await page.locator(split).evaluate((host, selector) => {
    const pane = host.querySelector(selector);
    const arrangement = host.shadowRoot?.querySelector('.arrangement');
    for (const animation of [...(pane?.getAnimations() ?? []), ...(arrangement?.getAnimations() ?? [])]) animation.finish();
  }, companion);
  await expect(page.locator(`${split}[data-split-panel-transition]`)).toHaveCount(0);
}
async function pauseAt(page: Page, progress: number) {
  return page.locator(companion).evaluate((node, progress) => {
    for (const animation of node.getAnimations()) {
      animation.pause();
      animation.currentTime = Number(animation.effect!.getTiming().duration) * progress;
    }
    const style = getComputedStyle(node);
    return { x: new DOMMatrix(style.transform).m41, opacity: Number(style.opacity) };
  }, progress);
}

test.beforeEach(async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test("panel slides in and retains its real content, isolation and native split until its exit completes", async ({ page }) => {
  await ready(page);
  const primaryWidth = (await page.locator(".agents-main").boundingBox())!.width;
  await source(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "enter");
  await expect(page.locator(split)).toHaveAttribute("view", "split");
  expect(await page.locator(companion).evaluate(node => new DOMMatrix(getComputedStyle(node).transform).m41)).toBeGreaterThan(0);
  await expect(page.locator(panel).getByRole("heading", { name: "Probe heading", exact: true })).toBeFocused();
  await expect.poll(async () => (await page.locator(".agents-main").boundingBox())!.width).toBeLessThan(primaryWidth);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await finish(page);
  await expect(page.locator(companion)).toHaveCSS("transform", "none");

  const retained = await page.locator(panel).elementHandle();
  const outgoing = await page.locator(companion).elementHandle();
  await outgoing!.evaluate(node => {
    const parent = node.parentNode!;
    const removeChild = parent.removeChild.bind(parent);
    parent.removeChild = child => {
      if ((child as Node) === node) {
        const style = getComputedStyle(node);
        node.dataset.removalOpacity = style.opacity;
        node.dataset.removalOffset = String(new DOMMatrix(style.transform).m41);
      }
      return removeChild(child) as typeof child;
    };
  });
  const text = await page.locator(panel).innerText();
  await close(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "leave");
  await expect(page.locator(split)).toHaveAttribute("view", "split");
  expect(await retained!.evaluate(node => node.isConnected)).toBe(true);
  expect(await page.locator(panel).innerText()).toBe(text);
  expect(await page.locator(companion).evaluate(node => (node as HTMLElement).inert)).toBe(true);
  await expect(page.getByRole("heading", { name: "Probe heading", exact: true })).toHaveCount(0);
  await finish(page);
  await expect(page.locator(split)).toHaveAttribute("view", "primary");
  await expect(page.locator(companion)).toHaveCount(0);
  expect(await retained!.evaluate(node => node.isConnected)).toBe(false);
  const removal = await outgoing!.evaluate(node => ({ opacity: Number(node.dataset.removalOpacity), offset: Number(node.dataset.removalOffset) }));
  expect(removal.opacity).toBe(0);
  expect(removal.offset).toBe(0);
  expect((await page.locator(".agents-main").boundingBox())!.width).toBeCloseTo(primaryWidth);
  await expect(source(page)).toBeFocused();
});

test("closing and reopening during motion removes old transitions and keeps only the selected panel", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await ready(page);
  await source(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "enter");
  const entering = await pauseAt(page, 0.2);
  await close(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "leave");
  const reversing = await page.locator(companion).evaluate(node => {
    for (const animation of node.getAnimations()) { animation.pause(); animation.currentTime = 0; }
    const style = getComputedStyle(node);
    return { x: new DOMMatrix(style.transform).m41, opacity: Number(style.opacity) };
  });
  expect(reversing.x).toBeCloseTo(entering.x, 0);
  expect(reversing.opacity).toBeCloseTo(entering.opacity, 1);
  const leaving = await pauseAt(page, 0.1);
  await source(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "enter");
  const reopening = await page.locator(companion).evaluate(node => {
    for (const animation of node.getAnimations()) { animation.pause(); animation.currentTime = 0; }
    const style = getComputedStyle(node);
    return { x: new DOMMatrix(style.transform).m41, opacity: Number(style.opacity) };
  });
  expect(reopening.x).toBeCloseTo(leaving.x, 0);
  expect(reopening.opacity).toBeCloseTo(leaving.opacity, 1);
  await finish(page);
  await expect(page.locator(companion)).toHaveCount(1);
  await expect(page.locator(panel)).toHaveCount(1);
  expect(await page.locator(companion).evaluate(node => (node as HTMLElement).inert)).toBe(false);
  await expect(page.locator(panel).getByRole("heading", { name: "Probe heading", exact: true })).toBeFocused();
  expect(errors).toEqual([]);
});

test("the detail description and metadata stay anchored while a scrolled panel fades out", async ({ page }) => {
  await ready(page);
  await source(page).click();
  await finish(page);
  await expect(page.locator(panel).locator("dl")).toBeVisible();
  const body = await page.locator(panel).getByRole("region", { name: / content$/ }).elementHandle();
  const scroll = await body!.evaluate(node => {
    node.scrollTop = Math.min(240, node.scrollHeight - node.clientHeight);
    return node.scrollTop;
  });
  expect(scroll).toBeGreaterThan(0);
  const content = await page.locator(panel).elementHandle();
  const position = () => content!.evaluate(node => {
    const description = node.querySelector("p")!.getBoundingClientRect();
    const metadata = node.querySelector("dl")!.getBoundingClientRect();
    return { x: description.x, y: description.y, metadataX: metadata.x, metadataY: metadata.y, width: metadata.width };
  });
  const before = await position();
  await close(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "leave");
  for (const progress of [0.25, 0.75]) {
    await pauseAt(page, progress);
    const during = await position();
    for (const key of ["x", "y", "metadataX", "metadataY", "width"] as const) expect(during[key]).toBeCloseTo(before[key], 1);
    expect(await body!.evaluate(node => node.scrollTop)).toBe(scroll);
  }
  await finish(page);
  await expect(page.locator(panel)).toHaveCount(0);
});

test("keyboard opening keeps focus available during motion and Escape immediately returns it", async ({ page }) => {
  await ready(page);
  await source(page).press("Enter");
  await expect(page.locator(panel).getByRole("heading", { name: "Probe heading", exact: true })).toBeFocused();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "enter");
  await page.keyboard.press("Escape");
  await expect(page.locator(companion)).toHaveCount(0);
  await expect(source(page)).toBeFocused();
});

test("reduced motion opens immediately and preference changes finish a pending close", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await ready(page);
  await source(page).click();
  await expect(page.locator(panel).getByRole("heading", { name: "Probe heading", exact: true })).toBeFocused();
  await expect(page.locator(`${split}[data-split-panel-transition]`)).toHaveCount(0);
  expect(await page.locator(split).evaluate(node => node.getAnimations({ subtree: true }).length)).toBe(0);
  await close(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "leave");
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await expect(page.locator(companion)).toHaveCount(0);
  await expect(page.locator(split)).toHaveAttribute("view", "primary");
  await expect(source(page)).toBeFocused();
});

test("narrow provider drawer restores focus to its table", { tag: '@responsive-only' }, async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await installModelAccess(page);
  api.config.mode = "byo";
  await openModels(page);
  const provider = providers(page).getByRole("button", { name: "Open OpenAI", exact: true });
  await provider.click();
  const drawer = page.getByRole("dialog", { name: "OpenAI Provider", exact: true });
  await expect(drawer).toBeVisible();
  await clickSettledClose(drawer.getByRole("button", { name: "Close provider details", exact: true }));
  await expect(drawer).toBeHidden();
  await expect(provider).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test("the provider drawer slides in and commits its split width without reflowing during entry", async ({ page }) => {
  const api = await installModelAccess(page);
  api.config.mode = "byo";
  await openModels(page);
  await page.evaluate(() => {
    document.addEventListener("transitionrun", event => {
      const drawer = event.target;
      if (!(drawer instanceof HTMLElement) || !drawer.matches('[data-collection-detail="Model provider details"][data-state="open"]')) return;
      const animation = drawer.getAnimations().find(item => item instanceof CSSTransition && item.transitionProperty === event.propertyName);
      const effect = animation?.effect as KeyframeEffect | undefined;
      if (!effect) return;
      drawer.dataset[event.propertyName === "transform" ? "entrance" : "expansion"] = JSON.stringify({
        duration: effect.getTiming().duration,
        easing: effect.getTiming().easing,
        frames: effect.getKeyframes().map(frame => frame.transform ?? frame.inlineSize ?? frame.width),
      });
    });
  });
  await providers(page).getByRole("button", { name: "Open OpenAI", exact: true }).press("Enter");
  const drawer = page.getByRole("dialog", { name: "OpenAI Provider", exact: true });
  await expect(drawer).toHaveAttribute("data-entrance", JSON.stringify({ duration: 300, easing: "cubic-bezier(0, 0, 0.2, 1)", frames: ["translateX(100%)", "none"] }));

  const initialWidth = (await drawer.boundingBox())!.width;
  await drawer.getByLabel("API key", { exact: true }).fill("fixture-only-probe-key");
  await drawer.getByRole("button", { name: "Test Key", exact: true }).click();
  await expect(drawer.locator("acorn-split-layout")).toHaveAttribute("view", "split");
  await expect.poll(async () => (await drawer.boundingBox())!.width).toBeGreaterThan(initialWidth);
  await expect(drawer).toHaveCSS("transition-property", "transform");
  await expect(drawer).not.toHaveAttribute("data-expansion", /.+/);
});

test("resizing settles motion and switching details keeps the existing panel in place", async ({ page }) => {
  await ready(page);
  await source(page).click();
  await expect(page.locator(split)).toHaveAttribute("data-split-panel-transition", "enter");
  await page.setViewportSize({ width: 1300, height: 900 });
  await expect(page.locator(`${split}[data-split-panel-transition]`)).toHaveCount(0);
  await page.getByRole("button", { name: "Open alternate probe details", exact: true }).click();
  await expect(page.locator(panel).getByRole("heading", { name: "Alternate probe heading", exact: true })).toBeFocused();
  await expect(page.locator(`${split}[data-split-panel-transition]`)).toHaveCount(0);
  await expect(page.locator(companion)).toHaveCount(1);
  await close(page).click();
  await finish(page);
  await expect(page.getByRole("button", { name: "Open alternate probe details", exact: true })).toBeFocused();
});
