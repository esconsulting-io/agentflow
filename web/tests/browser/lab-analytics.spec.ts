import { expectFocusFill } from './focus-fill';
import { expect, test, type BrowserContext, type Locator, type Page } from "@playwright/test";
import type { ChartElement } from "@es-agentflow/acorn-ui-vue";
import { grantAccessToken } from "./auth0-fixture";
import { connect } from "./sdk-workspace-fixture";
import { hierarchy } from "../fixtures/sdk-scope-directory";
import { expectRowHighlight, keyboardFocus } from "./table-row-highlight";

const analytics = "/lab/analytics";
const trendTitle = "Weekly trends for the top 5 topics";
const trendOptionsLabel = `${trendTitle} chart options`;
const path = "/api/v1/conversation-topics/analytics";
const tenantContext = "provider=standalone&scopeType=tenant";
const nestedContext = "provider=standalone&scopeType=division&scopeId=division-support";
const day = 86_400_000;
const iso = (time: number) => new Date(time).toISOString().slice(0, 10);
const today = new Date();
const end = Date.UTC(today.getUTCFullYear(), today.getUTCMonth(), today.getUTCDate() + 1);
const range = (days: number) => ({ start: iso(end - days * day), end: iso(end) });

function payload(bounds = range(84), options: { empty?: boolean; name?: string; noFeedback?: boolean } = {}) {
  const start = new Date(bounds.start), weekOffset = (start.getUTCDay() + 6) % 7;
  const weeks: string[] = [];
  for (let week = start.valueOf() - weekOffset * day; iso(week) < bounds.end; week += 7 * day) weeks.push(iso(week));
  const values = (first: number) => weeks.map((_, index) => index ? 0 : first);
  const topics = [
    ["billing", options.name ?? "Billing", true, 4, 2, 1],
    ["access", "Account access", false, 3, 1, 0],
    ["setup", "Workspace setup", true, 2, 0, 0],
    ["support", "Support", true, 2, 0, 0],
    ["invites", "Team invitations", true, 1, 0, 0],
    ["reports", "Reports", true, 1, 0, 0],
  ] as const;
  return {
    weeks, conversations: values(10), classified: values(options.empty ? 0 : 5),
    ...(!options.noFeedback ? { unclassified_feedback: { positive: 4, negative: 2 } } : {}),
    topics: options.empty ? [] : topics.map(([id, name, active, count, positive, negative]) => ({
      id, name, active, color: "#4285F4", counts: values(count),
      feedback: options.noFeedback ? { positive: 0, negative: 0 } : { positive, negative },
    })),
  };
}

type Read = { url: URL; headers: Headers; method: string; bounds: ReturnType<typeof range> };
async function live(context: BrowserContext, page: Page, options: {
  query?: string; grant?: string; tokenTenant?: string; response?: (read: Read) => Response | Promise<Response>;
  tenant?: { name: string; role: "admin" | "member"; switching?: boolean };
  navigateFromExperiments?: boolean;
} = {}) {
  grantAccessToken(context, {
    scope: options.grant ?? "agentflow:admin",
    ...(options.tokenTenant ? { "https://tokens.example.invalid/tenant": options.tokenTenant } : {}),
  });
  if (options.tenant) {
    await context.route("**/api/runtime-config", async route => {
      const config = await (await route.fetch()).json();
      await route.fulfill({ json: { ...config, agentflow: { ...config.agentflow, tenantMode: "standalone", tenantSwitching: options.tenant?.switching === true } } });
    });
  }
  const reads: Read[] = [];
  await connect(context, page, options.query ?? tenantContext, api => {
    hierarchy(api);
    const fallback = api.fetcher;
    api.fetcher = async (input, init) => {
      const url = new URL(String(input));
      if (url.pathname.endsWith("/standalone/access/tenants") && options.tenant) {
        return Response.json([{ tenant: options.tenant.name, role: options.tenant.role }]);
      }
      if (!url.pathname.endsWith(path)) return fallback(input, init);
      const read = {
        url, headers: new Headers(init?.headers), method: init?.method ?? "GET",
        bounds: { start: url.searchParams.get("start")!, end: url.searchParams.get("end")! },
      };
      reads.push(read);
      return options.response ? await options.response(read) : Response.json(payload(read.bounds));
    };
  }, options.navigateFromExperiments ? "/lab/experiments" : analytics);
  if (options.navigateFromExperiments) {
    await page.getByRole("link", { name: "Analytics", exact: true }).click();
  }
  await expect(page).toHaveURL(url => url.pathname === analytics, { timeout: 15_000 });
  return reads;
}

function section(page: Page, name: string) {
  return page.getByRole("region", { name, exact: true });
}
async function showTable(card: Locator) {
  await card.getByRole("tab", { name: "Table", exact: true }).click();
  await expect(card.getByRole("tabpanel", { name: "Table", exact: true })).toBeVisible();
}
function weekLabel(week: string, weeks = payload().weeks) {
  return new Intl.DateTimeFormat("en-US", {
    month: "short", day: "numeric", timeZone: "UTC",
    year: weeks[0].slice(0, 4) === weeks.at(-1)!.slice(0, 4) ? undefined : "numeric",
  }).format(new Date(week));
}
function classificationMetric(page: Page) {
  return page.getByRole("group", { name: "Classified conversations", exact: true });
}
async function report(page: Page) {
  await expect(page.getByRole("heading", { name: "Analytics", level: 1, exact: true })).toBeVisible({ timeout: 10_000 });
  await expect(classificationMetric(page).getByText("5 of 10", { exact: true })).toBeVisible();
}
function noTopicRow(table: Locator) {
  return table.getByRole("row").filter({ has: table.page().getByRole("rowheader", { name: "No topic", exact: true }) });
}
async function choose(page: Page, label: string, option: string) {
  await page.getByRole("combobox", { name: label, exact: true }).click();
  await page.getByRole("option", { name: option, exact: true }).click();
  await expect(page.getByRole("listbox")).toHaveCount(0);
}
async function assertExplorer(page: Page, values: Record<string, string>) {
  await expect(page).toHaveURL(/\/lab\/explorer\?/);
  const url = new URL(page.url());
  for (const [key, value] of Object.entries(values)) expect(url.searchParams.get(key)).toBe(value);
  if (!("feedback" in values)) expect(url.searchParams.has("feedback")).toBe(false);
}

test("local/lab.analytics.report.bar-inspection · the tooltip follows the selected topic bar", async ({ page, context }, info) => {
  await page.setViewportSize({ width: 1100, height: 850 });
  await live(context, page, { response: read => {
    const data = payload(read.bounds, { name: "Billing and invoices", noFeedback: true });
    return Response.json({ ...data, topics: data.topics.slice(0, 4).map(topic => ({
      ...topic, counts: topic.counts.map((_, index) => index === 0 ? 1 : 0),
    })) });
  } });
  const chart = section(page, "Conversations by topic").locator("acorn-chart");
  const plot = chart.getByRole("figure");
  const billing = chart.locator('[data-chart-mark="bar"][data-chart-row="0"]');
  const tooltip = chart.locator(".tooltip");
  const bubble = chart.locator("[data-chart-inspection-tooltip]");
  const arrow = chart.locator("[data-chart-inspection-side]");

  for (const width of [1100, 390]) {
    await page.setViewportSize({ width, height: 850 });
    await billing.hover();
    await expect(chart.locator("[data-chart-value-label]")).toHaveCount(0);
    await expect(tooltip.locator("strong")).toHaveText("Billing and invoices");
    await expect(tooltip.locator("b")).toHaveText("1");
    await expect(tooltip.locator("b + strong")).toHaveText("Billing and invoices");
    await chart.screenshot({ path: info.outputPath(`topic-bar-inspection-${width}.png`) });
    await expect.poll(async () => {
      const [bar, pointer, popup] = await Promise.all([billing.boundingBox(), arrow.boundingBox(), bubble.boundingBox()]);
      if (!bar || !pointer || !popup || bar.height <= 0) return Infinity;
      const right = await arrow.getAttribute("data-chart-inspection-side") === "right";
      const arrowTip = right ? pointer.x : pointer.x + pointer.width;
      const bubbleGap = right ? popup.x - pointer.x - pointer.width : pointer.x - popup.x - popup.width;
      return Math.max(Math.max(0, bar.height - 40), Math.abs(arrowTip - bar.x - bar.width),
        Math.abs(pointer.y + pointer.height / 2 - bar.y - bar.height / 2), Math.abs(bubbleGap));
    }).toBeLessThan(1);
    await plot.press("Escape");
    await expect(tooltip).toBeHidden();
    await expect(arrow).toBeHidden();
  }
});

test("local/lab.analytics.report.trend-inspection · hover snaps to the nearest week across the plot", async ({ page, context }, info) => {
  await page.setViewportSize({ width: 1100, height: 850 });
  await live(context, page, { response: read => {
    const data = payload(read.bounds);
    data.conversations[1] = 3;
    data.classified[1] = 3;
    data.topics[0]!.counts[1] = 3;
    return Response.json(data);
  } });
  const chart = section(page, trendTitle).locator("acorn-chart");
  const plot = chart.getByRole("figure");
  const markers = chart.locator('[data-chart-marker][data-chart-series="topic-0"]');
  const first = markers.first();
  const second = markers.nth(1);
  const tooltip = chart.locator(".tooltip");
  async function hoverNearSecondWeek() {
    await plot.scrollIntoViewIfNeeded();
    const [start, end, frame] = await Promise.all([
      first.boundingBox(), second.boundingBox(), plot.boundingBox(),
    ]);
    expect(start && end && frame).toBeTruthy();
    const betweenWeeks = end!.x - (end!.x - start!.x) / 3 + end!.width / 2;
    await page.mouse.move(betweenWeeks, frame!.y + frame!.height / 2);
  }
  await plot.scrollIntoViewIfNeeded();
  await first.hover();
  await expect(tooltip).toBeVisible();
  await expect(tooltip.getByText("4", { exact: true })).toBeVisible();
  const bubble = chart.locator("[data-chart-inspection-tooltip]");
  await expect.poll(() => bubble.evaluate(node => {
    const reference = document.createElement("span");
    reference.style.color = "var(--acorn-chart-tooltip-background)";
    node.append(reference);
    const expected = getComputedStyle(reference).color;
    reference.remove();
    return getComputedStyle(node).backgroundColor === expected;
  })).toBe(true);
  const pointer = chart.locator(".chart-inspection-arrow");
  await expect(pointer).toBeVisible();
  await hoverNearSecondWeek();
  await expect(tooltip.locator(".tooltip-row").filter({ hasText: "Billing" }).locator("b")).toHaveText("3");
  await expect(tooltip.locator(".tooltip-row").filter({ hasText: "Account access" }).locator("b")).toHaveText("0");
  const lineColors = await chart.locator("path[data-chart-line]").evaluateAll(lines =>
    lines.map(line => getComputedStyle(line).stroke));
  expect(new Set(lineColors).size).toBe(5);
  await expect.poll(() => tooltip.locator(".swatch").evaluateAll(swatches =>
    swatches.map(swatch => getComputedStyle(swatch).backgroundColor))).toEqual(lineColors);
  await expect(pointer).toBeVisible();
  await chart.screenshot({ path: info.outputPath("topic-trend-between-points.png") });
  await section(page, trendTitle).getByRole("heading", { name: trendTitle, exact: true }).hover();
  await expect(tooltip).toBeHidden();
  await expect(pointer).toBeHidden();

  await section(page, trendTitle).getByRole("button", { name: trendOptionsLabel }).click();
  await page.getByRole("menuitemradio", { name: "Share (%)", exact: true }).click();
  await expect(chart).toHaveAttribute("data-acorn-chart-ready", "");
  await hoverNearSecondWeek();
  await expect(tooltip.locator(".tooltip-row").filter({ hasText: "Billing" }).locator("b")).toHaveText("100%");
  await expect(tooltip.locator(".tooltip-row").filter({ hasText: "Account access" }).locator("b")).toHaveText("0%");
});

test("local/lab.analytics.report.range", async ({ context, page }) => {
  await page.setViewportSize({ width: 1360, height: 850 });
  const pending = Promise.withResolvers<void>();
  const reads = await live(context, page, { response: async read => {
    if (read.bounds.start === range(28).start) await pending.promise;
    return Response.json(payload(read.bounds));
  } });
  await report(page);
  const metric = classificationMetric(page);
  await expect(metric.locator("acorn-metric-tile")).toBeVisible();
  await expect(metric.getByRole("img", { name: /^Classified conversations per week/ })).toBeVisible();
  const delta = metric.getByLabel("Change from the previous period: 0", { exact: true });
  await expect(delta).toBeVisible();
  await expect(delta).toHaveText("0");
  await expect(metric.getByText("vs. prior week", { exact: true })).toBeVisible();
  const shell = page.locator("#agent-lab-shell");
  await expect(shell.getByRole("navigation", { name: "Agent Lab pages" })).toBeVisible();
  await expect(shell.locator('> [slot="surface-header"]').getByRole("heading", { name: "Analytics" })).toBeVisible();
  await expect(page.locator('acorn-stack[data-composition-type="report"]')).toBeVisible();
  await expect(page.getByRole("tabpanel", { name: "Topics", exact: true }).locator("acorn-report-card acorn-chart[data-acorn-chart-ready]")).toHaveCount(2);
  await expect(page.locator('acorn-report-card > [slot="description"]')).toHaveCount(0);
  const dateRange = page.getByRole("combobox", { name: "Analytics date range", exact: true });
  const tabs = page.getByRole("tablist", { name: "Analytics sections" });
  const feedbackTab = tabs.getByRole("tab", { name: "Feedback", exact: true });
  const topicsTab = tabs.getByRole("tab", { name: "Topics", exact: true });
  await expect(dateRange).toHaveAccessibleDescription("Tenant-wide");
  await expect(page.getByText("Tenant-wide", { exact: true })).toBeHidden();
  for (const width of [1360, 390]) {
    await page.setViewportSize({ width, height: 850 });
    await expect(dateRange).toBeInViewport();
    await feedbackTab.click();
    await expect(feedbackTab).toHaveAttribute("aria-selected", "true");
    await expect(dateRange).toBeInViewport();
    await expect(dateRange).toContainText("Last 12 weeks");
    await topicsTab.click();
    await expect(topicsTab).toHaveAttribute("aria-selected", "true");
  }
  await page.setViewportSize({ width: 1360, height: 850 });
  for (const title of ["Conversations by topic", trendTitle, "Feedback by topic"]) {
    if (title === "Feedback by topic") await feedbackTab.click();
    const card = section(page, title);
    await expect(card).toHaveJSProperty("localName", "acorn-report-card");
    await expect(card).toHaveAttribute("variant", "chart");
    await expect(card.locator("acorn-chart[data-acorn-chart-ready]")).toHaveCount(1);
    await expect(card.getByRole("tab", { name: "Chart", exact: true })).toHaveAttribute("aria-selected", "true");
    await expect(card.getByRole("tabpanel", { name: "Table", exact: true })).toHaveCount(0);
    if (title !== "Conversations by topic") {
      const actions = card.locator('[slot="actions"]');
      await expect(actions.getByRole("button", { name: `${title} chart options`, exact: true })).toBeVisible();
      await expect(actions.getByText("Count", { exact: true })).toBeHidden();
      await expect(actions.getByText("Share (%)", { exact: true })).toBeHidden();
    }
  }
  await topicsTab.click();
  const totals = section(page, "Conversations by topic");
  await totals.getByRole("tab", { name: "Chart", exact: true }).press("ArrowRight");
  await expect(totals.getByRole("tab", { name: "Table", exact: true })).toBeFocused();
  await expect(totals.getByRole("link", { name: "Reports", exact: true })).toBeVisible();
  try {
    await choose(page, "Analytics date range", "Last 4 weeks");
    await expect.poll(() => reads.at(-1)?.bounds).toEqual(range(28));
    await expect(page.getByText("Updating analytics. Showing previous results.", { exact: true })).toBeVisible();
    await expect(section(page, "Conversations by topic")).toBeVisible();
    await expect(page.getByText("Showing results for Last 12 weeks while Last 4 weeks loads.", { exact: true })).toBeVisible();
  } finally { pending.resolve(); }
  await expect(page.getByText("Updating analytics. Showing previous results.", { exact: true })).toBeHidden();
  await report(page);
  await choose(page, "Analytics date range", "Last year");
  await expect.poll(() => reads.map(read => read.bounds)).toEqual([range(84), range(28), range(364)]);
  await report(page);
  expect(reads.every(read => read.method === "GET" && [...read.url.searchParams.keys()].join() === "start,end"
    && read.headers.has("Authorization") && ![...read.headers.keys()].some(key => key.startsWith("x-agentflow-scope-")))).toBe(true);
});

test("local/lab.analytics.trends.measure", async ({ context, page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const reads = await live(context, page);
  await report(page);
  const trends = section(page, trendTitle);
  const chart = trends.locator("acorn-chart");
  const weeks = payload().weeks;
  const firstWeek = weeks[0];
  await expect(trends.getByRole("combobox", { name: "Conversation creation week" })).toHaveCount(0);
  await expect.poll(() => chart.evaluate((element, week) =>
    (element as ChartElement).value?.data.find(point => point.id === week)?.label, firstWeek,
  )).toBe(weekLabel(firstWeek));
  await expect.poll(() => chart.locator("svg text").evaluateAll(labels =>
    labels.filter(label => label.getBoundingClientRect().width > 0).map(label => label.querySelector("title")?.textContent),
  )).toEqual(expect.arrayContaining(["0", "4", weekLabel(firstWeek, weeks)]));
  await expect(chart.locator("svg text").filter({ hasText: /Conversation creation week|Conversations/ })).toHaveCount(0);
  await showTable(trends);
  const week = trends.getByRole("combobox", { name: "Conversation creation week" });
  await expect(week).toBeVisible();
  await choose(page, "Conversation creation week", weekLabel(firstWeek));
  await expect(trends.getByRole("link", { name: "Billing", exact: true }).locator("xpath=ancestor::tr")).toContainText("4");
  await expect(trends.getByRole("link", { name: "Account access (archived)", exact: true })).toBeVisible();
  await expect(trends.getByRole("link", { name: "Reports", exact: true })).toHaveCount(0);
  const trigger = trends.getByRole("button", { name: trendOptionsLabel, exact: true });
  const menu = trends.getByRole("menu", { name: trendOptionsLabel, exact: true });
  await trigger.press("ArrowDown");
  await expect(menu).toBeFocused();
  await expect(menu.getByRole("menuitemradio", { name: "Count", exact: true })).toHaveAttribute("aria-checked", "true");
  await menu.press("End");
  await menu.press("Enter");
  await expect(menu).toBeHidden();
  await expect(trigger).toBeFocused();
  await expect(trends.getByRole("link", { name: "Billing", exact: true }).locator("xpath=ancestor::tr")).toContainText("80%");
  await expect(trends.getByRole("link", { name: "Account access (archived)", exact: true }).locator("xpath=ancestor::tr")).toContainText("60%");
  await expect(trends.getByRole("table", { name: "Share of classified conversations in the selected week", exact: true })).toBeVisible();
  await trends.getByRole("tab", { name: "Chart", exact: true }).click();
  await expect.poll(() => chart.locator("svg text > title").allTextContents())
    .toEqual(expect.arrayContaining(["0%", "100%"]));
  await expect(chart.locator("svg text").filter({ hasText: /Share of classified conversations|Conversation creation week/ })).toHaveCount(0);
  await expect(trends.getByRole("combobox", { name: "Conversation creation week" })).toHaveCount(0);
  await trigger.click();
  await expect(menu.getByRole("menuitemradio", { name: "Share (%)", exact: true })).toHaveAttribute("aria-checked", "true");
  await menu.press("Escape");
  await expect(trigger).toBeFocused();
  await showTable(trends);
  await expect(week).toHaveText(weekLabel(firstWeek));
  expect(reads).toHaveLength(1);
});

test("local/lab.analytics.feedback.measure", async ({ context, page }) => {
  const reads = await live(context, page);
  await report(page);
  await page.getByRole("tab", { name: "Feedback", exact: true }).click();
  const feedback = section(page, "Feedback by topic");
  const chartData = feedback.getByRole("table", { name: "Rated responses by topic", exact: true });
  await expect(noTopicRow(chartData).getByRole("cell")).toHaveText(["4", "2"]);
  await expect(section(page, "Feedback without a topic")).toHaveCount(0);
  await showTable(feedback);
  const counts = feedback.getByRole("table", { name: "Feedback totals", exact: true });
  await expect(noTopicRow(counts).getByRole("cell")).toHaveText(["4", "2"]);
  await expect(noTopicRow(counts).getByRole("link")).toHaveCount(0);
  const positive = feedback.getByRole("link", { name: "Billing: Thumbs up", exact: false });
  await expect(positive).toHaveText("2");
  await feedback.getByRole("button", { name: "Feedback by topic chart options", exact: true }).click();
  await feedback.getByRole("menuitemradio", { name: "Share (%)", exact: true }).click();
  const shares = feedback.getByRole("table", { name: "Share of rated responses by topic", exact: true });
  await expect(noTopicRow(shares).getByRole("cell")).toHaveText(["66.7%", "33.3%"]);
  await expect(positive).toHaveText("66.7%");
  await expect(feedback.getByRole("link", { name: "Billing: Thumbs down", exact: false })).toHaveText("33.3%");
  await expect(feedback.getByRole("link", { name: "Account access (archived): Thumbs down", exact: false })).toHaveCount(0);
  await feedback.getByRole("tab", { name: "Chart", exact: true }).click();
  await expect(noTopicRow(chartData).getByRole("cell")).toHaveText([4 / 6, 2 / 6].map(value => new Intl.NumberFormat("en-US", { style: "percent", maximumFractionDigits: 20 }).format(value)));
  await page.getByRole("tab", { name: "Topics", exact: true }).click();
  const trends = section(page, trendTitle);
  await trends.getByRole("button", { name: trendOptionsLabel, exact: true }).click();
  await expect(trends.getByRole("menuitemradio", { name: "Count", exact: true })).toHaveAttribute("aria-checked", "true");
  expect(reads).toHaveLength(1);
});

test("local/lab.analytics.drilldown.topic", async ({ context, page }) => {
  await live(context, page, { tokenTenant: "sdk-tenant" });
  await report(page);
  const totals = section(page, "Conversations by topic");
  await showTable(totals);
  await totals.getByRole("link", { name: "Billing", exact: true }).press("Enter");
  await expect(page.getByRole("heading", { name: "Explorer", level: 1, exact: true })).toBeVisible();
  await assertExplorer(page, { topicId: "billing", createdFrom: range(84).start, createdBefore: range(84).end, scopeType: "tenant", provider: "standalone" });
});

test("Topic Analytics applies full-row focus only when the row has one drilldown link", async ({ context, page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await live(context, page);
  await report(page);
  const totals = section(page, "Conversations by topic");
  await showTable(totals);
  await expectRowHighlight(page, totals.getByRole("link", { name: "Billing", exact: true }));

  const trends = section(page, trendTitle);
  await showTable(trends);
  await choose(page, "Conversation creation week", weekLabel(payload().weeks[0]));
  await expectRowHighlight(page, trends.getByRole("link", { name: "Billing", exact: true }));

  await page.getByRole("tab", { name: "Feedback", exact: true }).click();
  const feedback = section(page, "Feedback by topic");
  await showTable(feedback);
  await expectRowHighlight(page, feedback.getByRole("link", { name: /^Account access \(archived\): Thumbs up/ }));
  for (const link of await feedback.getByRole("link", { name: /^Billing:/ }).all()) {
    await keyboardFocus(page, link);
    await expectFocusFill(link);
  }
  await expect(feedback.getByRole("link", { name: /^Billing:/ })).toHaveCount(2);
});

test("local/lab.analytics.drilldown.week", async ({ context, page }) => {
  await live(context, page);
  await report(page);
  const firstWeek = payload().weeks[0];
  const trends = section(page, trendTitle);
  await showTable(trends);
  await choose(page, "Conversation creation week", weekLabel(firstWeek));
  await trends.getByRole("link", { name: "Account access (archived)", exact: true }).click();
  await assertExplorer(page, { topicId: "access", createdFrom: range(84).start, createdBefore: iso(Date.parse(firstWeek) + 7 * day) });
});

test("local/lab.analytics.drilldown.feedback", async ({ context, page }) => {
  await live(context, page);
  await report(page);
  await page.getByRole("tab", { name: "Feedback", exact: true }).click();
  const feedback = section(page, "Feedback by topic");
  await showTable(feedback);
  await feedback.getByRole("link", { name: "Billing: Thumbs down", exact: false }).click();
  await assertExplorer(page, { topicId: "billing", createdFrom: range(84).start, createdBefore: range(84).end, feedback: "negative" });
  await page.goBack();
  await expect(feedback).toBeVisible();
  await showTable(feedback);
  await feedback.getByRole("link", { name: "Billing: Thumbs up", exact: false }).click();
  await assertExplorer(page, { topicId: "billing", feedback: "positive" });
});

test("local/lab.analytics.report.empty", async ({ context, page }) => {
  await live(context, page, { response: read => Response.json(payload(read.bounds, { empty: true })) });
  await expect(page.getByRole("heading", { name: "Analytics", level: 1, exact: true })).toBeVisible({ timeout: 15_000 });
  const coverage = page.getByRole("group", { name: "Conversations", exact: true });
  await expect(coverage.getByText("Conversations", { exact: true })).toBeVisible();
  await expect(coverage.getByText("10", { exact: true })).toBeVisible();
  await expect(classificationMetric(page)).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Waiting for topics" })).toBeVisible();
  const guidance = "Topics are assigned after 24 hours of inactivity.";
  await expect(page.getByText(`${guidance} You can also choose a wider date range.`, { exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Feedback", exact: true }).click();
  const feedback = section(page, "Feedback by topic");
  await expect(feedback.getByRole("figure", { name: "Rated responses by topic" })).toBeVisible();
  await expect(page.locator("acorn-chart")).toHaveCount(1);
  await showTable(feedback);
  const counts = feedback.getByRole("table", { name: "Feedback totals", exact: true });
  await expect(counts.getByRole("rowheader")).toHaveText(["No topic"]);
  await expect(noTopicRow(counts).getByRole("cell")).toHaveText(["4", "2"]);
  await choose(page, "Analytics date range", "Last year");
  await page.getByRole("tab", { name: "Topics", exact: true }).click();
  await expect(page.getByText(guidance, { exact: true })).toBeVisible();
});

test("an empty analytics period keeps the selected range available", async ({ context, page }) => {
  await live(context, page, { response: ({ bounds }) => {
    const result = payload(bounds, { empty: true, noFeedback: true });
    result.conversations.fill(0);
    return Response.json(result);
  } });
  await expect(page.getByRole("heading", { name: "No conversation activity", exact: true })).toBeVisible();
  await expect(page.getByRole("tabpanel", { name: "Topics", exact: true }).locator('[data-app-icon="concept.analytics"]')).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Analytics date range", exact: true })).toHaveText("Last 12 weeks");
  await expect(classificationMetric(page)).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Analytics", level: 1, exact: true })).toBeVisible();
});

test("local/lab.analytics.report.loading", async ({ context, page }) => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  await live(context, page, { navigateFromExperiments: true, response: async read => {
    await pending;
    return Response.json(payload(read.bounds));
  } });
  try {
    await expect(page.getByRole("heading", { name: "Loading analytics…", exact: true })).toBeVisible();
    const result = page.getByRole("tabpanel", { name: "Topics", exact: true }).locator("acorn-view-result");
    await expect(result.locator("acorn-loading-indicator")).toBeVisible();
    await expect(result.locator('[data-acorn-icon="archive"]')).toBeHidden();
    await expect(page.locator("acorn-chart")).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Billing", exact: true })).toHaveCount(0);
  } finally { release(); }
  await report(page);
});

test("local/lab.analytics.report.error", async ({ context, page }) => {
  await live(context, page, { response: read => Response.json({ ...payload(read.bounds), classified: [99] }) });
  await expect(page.getByRole("alert").filter({ hasText: "Topic analytics could not load" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Reload topic analytics", exact: true })).toBeEnabled();
  await expect(page.locator("acorn-chart")).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Waiting for topics" })).toHaveCount(0);
});

test("local/lab.analytics.report.retry", async ({ context, page }) => {
  let attempt = 0;
  const reads = await live(context, page, { response: read => {
    if (++attempt === 1) return Response.json({}, { status: 503 });
    return Response.json({
      ...payload(read.bounds, { noFeedback: true }),
      ...(read.bounds.start === range(364).start ? { feedback_quality: { responses: 0, positive: 0, negative: 0 } } : {}),
    });
  } });
  await expect(page.getByRole("alert").filter({ hasText: "Topic analytics could not load" })).toBeVisible();
  await page.getByRole("button", { name: "Reload topic analytics", exact: true }).press("Enter");
  await report(page);
  await expect(page.getByRole("combobox", { name: "Analytics date range", exact: true })).toBeFocused();
  await page.getByRole("tab", { name: "Feedback", exact: true }).click();
  const feedback = page.getByRole("tabpanel", { name: "Feedback", exact: true });
  await expect(feedback.getByText("Feedback data is unavailable", { exact: true })).toBeVisible();
  await expect(feedback.locator("acorn-card").filter({ hasText: "Feedback data is unavailable" })).toHaveCount(1);
  await expect(feedback.getByRole("heading", { name: "No feedback in this period", exact: true })).toHaveCount(0);
  await expect(section(page, "Feedback quality")).toHaveCount(0);
  await expect(section(page, "Feedback by topic")).toHaveCount(0);
  await choose(page, "Analytics date range", "Last year");
  await expect(feedback.getByRole("heading", { name: "No feedback in this period", exact: true })).toBeVisible();
  await expect(feedback.getByText("Feedback appears here after someone rates an assistant response.", { exact: true })).toBeVisible();
  await expect(feedback.getByText("Choose a wider date range to look for feedback.", { exact: true })).toHaveCount(0);
  expect(reads.map(read => read.bounds)).toEqual([range(84), range(84), range(364)]);
});

test("feedback quality and topic ratings use one accepted Analytics range", async ({ context, page }) => {
  const outsideDefault = iso(Date.parse(range(84).start) - 3 * day);
  const pending = Promise.withResolvers<void>();
  const reads = await live(context, page, { response: async ({ bounds }) => {
    const includesRating = bounds.start <= outsideDefault && outsideDefault < bounds.end;
    if (includesRating) await pending.promise;
    return Response.json({
      ...payload(bounds, { noFeedback: !includesRating }),
      ...(includesRating ? { unclassified_feedback: { positive: 1, negative: 0 } } : {}),
      feedback_quality: includesRating
        ? { responses: 20, positive: 4, negative: 1 }
        : { responses: 10, positive: 0, negative: 0 },
    });
  } });
  await page.getByRole("tab", { name: "Feedback", exact: true }).click();
  const quality = section(page, "Feedback quality");
  const feedback = section(page, "Feedback by topic");
  const panel = page.getByRole("tabpanel", { name: "Feedback", exact: true });
  const empty = panel.getByRole("heading", { name: "No feedback in this period", exact: true });
  await expect(empty).toBeVisible();
  const emptyCard = panel.locator('acorn-empty-state[variant="panel"]');
  await expect(emptyCard.getByRole("heading", { name: "No feedback in this period", exact: true })).toBeVisible();
  await expect(emptyCard.locator('[data-app-icon="concept.feedback"][aria-hidden="true"]')).toBeVisible();
  await expect(emptyCard.locator('[data-acorn-icon="archive"]')).toBeHidden();
  await expect(empty).toHaveCount(1);
  await expect(quality).toHaveCount(0);
  await expect(feedback).toHaveCount(0);
  await expect(panel.getByText("Choose a wider date range to look for feedback.", { exact: true })).toBeVisible();
  await expect(page.getByRole("tab", { name: "Topics", exact: true })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Analytics date range", exact: true })).toBeEnabled();

  try {
    await choose(page, "Analytics date range", "Last year");
    await expect(panel.getByText("Showing results for Last 12 weeks while Last year loads.", { exact: true })).toBeVisible();
    await expect(empty).toBeVisible();
  } finally { pending.resolve(); }
  await expect(quality.getByRole("group", { name: "Positive rate" })).toContainText("80.0%");
  await expect(quality.getByRole("group", { name: "Feedback coverage" })).toContainText("25.0%");
  await quality.getByRole("button", { name: "Show definition for Positive rate" }).hover();
  await expect(page.getByText("Share of rated assistant responses that received a thumbs-up.", { exact: true })).toBeVisible();
  await quality.getByRole("button", { name: "Show definition for Feedback coverage" }).hover();
  await expect(page.getByText("Share of all assistant responses in the selected period that received a rating.", { exact: true })).toBeVisible();
  await expect(quality.getByRole("group", { name: "Thumbs up" })).toContainText("4");
  await expect(quality.getByRole("group", { name: "Thumbs down" })).toContainText("1");
  await expect(feedback.getByRole("figure", { name: "Rated responses by topic" })).toBeVisible();

  await choose(page, "Analytics date range", "Last 12 weeks");
  await expect(empty).toBeVisible();
  await expect(quality).toHaveCount(0);
  await expect(feedback).toHaveCount(0);
  expect(reads.map(read => read.bounds)).toEqual([range(84), range(364)]);
});

test("Feedback cards handle partial data independently", async ({ context, page }) => {
  await live(context, page, { query: `${tenantContext}&tab=feedback`, response: ({ bounds }) => {
    const hasQuality = bounds.start === range(84).start;
    return Response.json({
      ...payload(bounds, { noFeedback: hasQuality }),
      ...(hasQuality ? { feedback_quality: { responses: 10, positive: 0, negative: 2 } } : {}),
    });
  } });
  const quality = section(page, "Feedback quality");
  const byTopic = section(page, "Feedback by topic");
  await expect(quality.getByRole("group", { name: "Positive rate" })).toContainText("0.0%");
  await expect(byTopic.getByRole("heading", { name: "No ratings available by topic" })).toBeVisible();
  await expect(byTopic.locator('acorn-empty-state[variant="plain"] [data-app-icon="concept.feedback"]')).toBeVisible();
  await expect(byTopic.getByRole("tab")).toHaveCount(0);
  await expect(byTopic.getByRole("button", { name: "Feedback by topic chart options" })).toHaveCount(0);

  await choose(page, "Analytics date range", "Last year");
  await expect(quality.getByText("Feedback quality data is unavailable.", { exact: true })).toBeVisible();
  await expect(byTopic.getByRole("figure", { name: "Rated responses by topic" })).toBeVisible();
});

test("local/lab.analytics.report.unavailable", async ({ context, page }) => {
  await live(context, page, { response: () => Response.json({}, { status: 404 }) });
  await expect(page.getByText("Topic analytics is unavailable in this workspace.", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Reload topic analytics", exact: true })).toHaveCount(0);
  await expect(page.locator("acorn-chart")).toHaveCount(0);
});

test("local/lab.analytics.access.denied", async ({ context, page }) => {
  const reads = await live(context, page, { grant: "agentflow:conversations:*" });
  await expect(page.getByRole("heading", { name: "Analytics", level: 1, exact: true })).toBeVisible();
  await expect(page.getByText("Only tenant administrators can view topic analytics.", { exact: true })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Analytics date range" })).toHaveCount(0);
  expect(reads).toHaveLength(0);
});

test("local/lab.analytics.access.denied · Core can refuse an admin candidate", async ({ context, page }) => {
  const reads = await live(context, page, { response: () => Response.json({}, { status: 403 }) });
  await expect(page.getByText("Only tenant administrators can view topic analytics.", { exact: true })).toBeVisible();
  await expect(page.locator("acorn-chart")).toHaveCount(0);
  expect(reads).toHaveLength(1);
});

test("local/lab.analytics.access.denied · selected member cannot open an admin report", async ({ context, page }) => {
  const reads = await live(context, page, {
    query: "tenant=tenant-a&" + tenantContext,
    tenant: { name: "tenant-a", role: "member", switching: true },
  });
  await expect(page.getByRole("heading", { name: "Analytics", level: 1, exact: true })).toBeVisible();
  await expect(page.getByText("Only tenant administrators can view topic analytics.", { exact: true })).toBeVisible();
  expect(reads).toHaveLength(0);
});

for (const switching of [false, true]) {
  test(`local/lab.analytics.access.hierarchy · ${switching ? "tenant picker" : "standalone mode"}`, async ({ context, page }) => {
    const tenant = { name: "tenant-a", role: "admin", switching } as const;
    const reads = await live(context, page, { query: "tenant=tenant-a&" + nestedContext, tenant });
    await report(page);
    await expect(page.getByRole("combobox", { name: "Analytics date range", exact: true })).toHaveAccessibleDescription("Tenant-wide");
    expect(reads[0].headers.get("x-agentflow-tenant")).toBe(tenant.name);
    expect(reads[0].headers.has("snc-tenant")).toBe(false);
    expect([...reads[0].headers.keys()].some(key => key.startsWith("x-agentflow-scope-"))).toBe(false);
    await switchDivision(page);
    await report(page);
    expect(reads).toHaveLength(2);
    expect(reads.every(read => read.headers.get("x-agentflow-tenant") === tenant.name && !read.headers.has("snc-tenant") &&
      ![...read.headers.keys()].some(key => key.startsWith("x-agentflow-scope-")))).toBe(true);
    const totals = section(page, "Conversations by topic");
    await showTable(totals);
    const link = totals.getByRole("link", { name: "Billing", exact: true });
    await expect(link).toHaveAttribute("href", /tenant=tenant-a.*scopeId=division-operations/);
  });
}

async function switchDivision(page: Page) {
  await page.getByRole("button", { name: /^Switch scope\. Current:/ }).click();
  const picker = page.locator("[data-acorn-popover-content]:visible");
  await picker.getByRole("combobox", { name: "Division", exact: true }).click();
  await page.getByRole("option", { name: "Operations", exact: true }).click();
  await picker.getByRole("button", { name: "Apply context", exact: true }).click();
  await expect(page).toHaveURL(/scopeId=division-operations/);
}

test("local/lab.analytics.access.hierarchy · invalid workspaces stay closed", async ({ context, page }) => {
  const reads = await live(context, page, { query: nestedContext.replace("division-support", "division-inaccessible") });
  await expect(page.getByText("This workspace could not be authorized or loaded.", { exact: false })).toBeVisible();
  expect(reads).toHaveLength(0);
});

test("local/lab.analytics.report.preview", async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const config = await (await route.fetch()).json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
  const requests: string[] = [];
  page.on("request", request => { if (request.url().includes("/api/agentflow/")) requests.push(request.url()); });
  await page.goto("/lab/experiments");
  await page.getByRole("link", { name: "Analytics", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Analytics", level: 1, exact: true })).toBeVisible();
  await expect(section(page, "Conversations by topic")).toBeVisible();
  expect(requests).toEqual([]);
});

test("local/lab.analytics.report.superseded", async ({ context, page }) => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const reads = await live(context, page, { navigateFromExperiments: true, response: async read => {
    if (read.bounds.start === range(84).start) {
      await pending;
      return Response.json(payload(read.bounds, { name: "Outdated report" }));
    }
    return Response.json(payload(read.bounds, { name: "Current report" }));
  } });
  try {
    await expect(page.getByRole("heading", { name: "Loading analytics…", exact: true })).toBeVisible();
    await choose(page, "Analytics date range", "Last 4 weeks");
    await report(page);
    const totals = section(page, "Conversations by topic");
    await showTable(totals);
    await expect(totals.getByRole("link", { name: "Current report" })).toBeVisible();
  } finally { release(); }
  await expect(page.getByText("Outdated report", { exact: true })).toHaveCount(0);
  expect(reads.map(read => read.bounds)).toEqual([range(84), range(28)]);
});

test("local/lab.analytics.report.superseded · a workspace switch retires the previous read", async ({ context, page }) => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  let attempt = 0;
  const reads = await live(context, page, { query: nestedContext, navigateFromExperiments: true, response: async read => {
    if (++attempt === 1) {
      await pending;
      return Response.json(payload(read.bounds, { name: "Report from the earlier visit" }));
    }
    return Response.json(payload(read.bounds, { name: "Current tenant report" }));
  } });
  try {
    await expect(page.getByRole("heading", { name: "Loading analytics…", exact: true })).toBeVisible();
    await expect.poll(() => reads.length).toBe(1);
    await switchDivision(page);
    await report(page);
  } finally { release(); }
  const totals = section(page, "Conversations by topic");
  await showTable(totals);
  await expect(totals.getByRole("link", { name: "Current tenant report", exact: true })).toBeVisible();
  await expect(totals.getByRole("link", { name: "Report from the earlier visit", exact: true })).toHaveCount(0);
  expect(reads.map(read => read.bounds)).toEqual([range(84), range(84)]);
});
