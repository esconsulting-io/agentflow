import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";

const list = "/configuration/agents";
const detail = `${list}/10000000-0000-4000-8000-000000000002/config`;
const transition = ".agents-main[data-agent-navigation-transition]";

async function ready(page: Page) {
  await page.goto(list);
  await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible();
}

async function pauseChrome(page: Page) {
  await page.evaluate(() => {
    const animate = Element.prototype.animate;
    Element.prototype.animate = function (frames, options) {
      const animation = animate.call(this, frames, options);
      if (this.closest(".agents-main")) animation.pause();
      return animation;
    };
  });
}
async function seek(page: Page, time: number) {
  await page.evaluate(time => document.getAnimations().forEach(animation => { animation.currentTime = time; }), time);
}
async function finish(page: Page) {
  await page.evaluate(() => document.getAnimations().forEach(animation => animation.finish()));
  await expect(page.locator(transition)).toHaveCount(0);
  await expect(page.locator(".agents-chrome-copy")).toHaveCount(0);
}

test.beforeEach(async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test("catalog drill-in settles the header alongside navigation, without waiting for detail data", async ({ page }) => {
  await ready(page);
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await page.route("**/demo/agents.json?*", async route => {
    if (new URL(route.request().url()).searchParams.get("part") === "detail") await pending;
    await route.continue();
  });
  await pauseChrome(page);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(page).toHaveURL(detail);
  await expect(page.locator(transition)).toHaveAttribute("data-agent-navigation-transition", "forward");
  await expect(page.getByRole("navigation", { name: "Agent sections", exact: true })).toHaveCount(1);
  await expect(page.getByRole("navigation", { name: "Area pages", exact: true })).toHaveCount(0);
  await expect(page.locator("#agents-page-heading")).toBeFocused();
  await expect(page.locator("#agents-page-heading")).toHaveCount(1);
  expect(await page.locator(".agents-chrome-copy").evaluateAll(nodes => nodes.every(node => (node as HTMLElement).inert && node.getAttribute("aria-hidden") === "true"))).toBe(true);

  const menu = page.locator(".agents-inner-work .agents-section-navigation-content");
  expect(await menu.evaluate(node => new DOMMatrix(getComputedStyle(node).transform).m41)).toBeGreaterThan(0);
  const header = page.locator(".agents-inner-work .agents-page-header");
  const initialClip = await header.evaluate(node => getComputedStyle(node).clipPath);
  await seek(page, 60);
  expect(await header.evaluate(node => getComputedStyle(node).clipPath)).toBe(initialClip);
  await seek(page, 100);
  await expect(page.locator(".agents-chrome-copy .agents-section-navigation-content")).toHaveCSS("opacity", "0");
  expect(await header.evaluate(node => getComputedStyle(node).clipPath)).not.toBe(initialClip);
  await seek(page, 180);
  await expect(header).toHaveCSS("clip-path", "inset(0px)");
  expect(await header.locator(".agents-header-identity").evaluate(node => new DOMMatrix(getComputedStyle(node).transform).m41)).toBe(0);
  await finish(page);
  await expect(header).toHaveCSS("clip-path", "none");
  await expect(menu).toHaveCSS("transform", "none");
  const headerBounds = (await header.boundingBox())!, navigationBounds = (await page.locator(".agents-inner-work .agents-section-navigation").boundingBox())!;
  expect(headerBounds.x).toBeCloseTo(navigationBounds.x);
  expect(headerBounds.y + headerBounds.height).toBeCloseTo(navigationBounds.y);
  release();
  await expect(page.getByRole("group", { name: "Agent configuration", exact: true })).toBeVisible();
  await expect(page.locator(transition)).toHaveCount(0);
});

test("returning to the catalog reverses navigation and restores both native headers", async ({ page }) => {
  await page.goto(detail);
  await expect(page.getByRole("group", { name: "Agent configuration", exact: true })).toBeVisible();
  await pauseChrome(page);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(page.locator(transition)).toHaveAttribute("data-agent-navigation-transition", "backward");
  await expect(page.getByRole("navigation", { name: "Area pages", exact: true })).toHaveCount(1);
  await expect(page.getByRole("navigation", { name: "Agent sections", exact: true })).toHaveCount(0);
  await expect(page.locator("#agents-page-heading")).toBeFocused();
  expect(await page.locator(".agents-inner-work .agents-section-navigation-content").evaluate(node => new DOMMatrix(getComputedStyle(node).transform).m41)).toBeLessThan(0);
  await seek(page, 120);
  const outgoingHeader = page.locator(".agents-chrome-copy").filter({ has: page.locator(".agents-detail-header") });
  await expect(outgoingHeader).not.toHaveCSS("clip-path", "inset(0px)");
  await expect(outgoingHeader.locator(".agents-header-identity")).toHaveCSS("opacity", "0");
  await seek(page, 180);
  await expect(outgoingHeader).toHaveCSS("opacity", "0");
  await expect(page.locator(".agents-inner-work .agents-section-header")).toHaveCSS("opacity", "1");
  await finish(page);
  await expect(page.locator(".agents-main acorn-surface-header:visible")).toHaveCount(2);
  const header = (await page.locator(".agents-page-header").boundingBox())!, navigation = (await page.locator(".agents-section-navigation").boundingBox())!;
  expect(header.x).toBeCloseTo(navigation.x + navigation.width);
});

test("rapid history navigation cancels old layers and section navigation does not replay the transition", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await ready(page);
  await pauseChrome(page);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(page.locator(transition)).toHaveAttribute("data-agent-navigation-transition", "forward");
  await page.goBack();
  await expect(page.locator(transition)).toHaveAttribute("data-agent-navigation-transition", "backward");
  await page.goForward();
  await expect(page.locator(transition)).toHaveAttribute("data-agent-navigation-transition", "forward");
  await finish(page);
  await expect(page.locator("#agents-page-heading")).toBeFocused();
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).getByRole("link", { name: /^Instructions/ }).click();
  await expect(page).toHaveURL(detail.replace(/\/config$/, "/instructions"));
  await expect(page.locator(transition)).toHaveCount(0);
  await expect(page.locator(".agents-chrome-copy")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("reduced motion fades without moving the header or navigation, and preference changes clean up", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await ready(page);
  await pauseChrome(page);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(page.locator(transition)).toHaveCount(1);
  await expect(page.locator(".agents-chrome-copy")).toHaveCount(0);
  const frames = await page.evaluate(() => document.getAnimations().flatMap(animation => (animation.effect as KeyframeEffect).getKeyframes()));
  expect(frames.length).toBeGreaterThan(0);
  expect(frames.every(frame => !("transform" in frame) && !("clipPath" in frame))).toBe(true);
  await finish(page);
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(page.locator(transition)).toHaveCount(1);
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(page.locator(transition)).toHaveCount(0);
  await expect(page.locator(".agents-chrome-copy")).toHaveCount(0);
  await expect(page.locator(".agents-page-header")).toHaveCSS("clip-path", "none");
});

test("keyboard, direct entry and narrow layouts skip spatial motion; resizing cancels an active transition", async ({ page }) => {
  await ready(page);
  await pauseChrome(page);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).press("Enter");
  await expect(page).toHaveURL(detail);
  await expect(page.locator(transition)).toHaveCount(0);
  await expect(page.locator("#agents-page-heading")).toBeFocused();
  await page.reload();
  await expect(page.getByRole("group", { name: "Agent configuration", exact: true })).toBeVisible();
  await expect(page.locator(transition)).toHaveCount(0);
  await pauseChrome(page);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await expect(page.locator(transition)).toHaveCount(1);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(transition)).toHaveCount(0);
  await expect(page.locator(".agents-chrome-copy")).toHaveCount(0);
  await page.getByRole("link", { name: "Appointment Scheduler", exact: true }).click();
  await expect(page).toHaveURL(detail);
  await expect(page.locator(transition)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Open navigation", exact: true })).toBeVisible();
});
