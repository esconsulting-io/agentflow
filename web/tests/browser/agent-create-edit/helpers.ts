import { enterAgentEdit } from "../agent-edit-actions";
import { writeFile } from "node:fs/promises";
// Shared helpers for the agent create/edit scene specs. Foundation-owned: a scene keeps its own
// helpers in its spec file (or a `pNN-*.ts` file beside it) and does not edit this file.
//
// Auth0 and Core HTTP boundaries are synthetic; the application and installed SDK are real.
// A passing local test is not connected verification and advances no behaviors.json status.
import { expect } from "@playwright/test";
import type { Locator, Page, TestInfo } from "@playwright/test";
import { isWrite, matches, rootId, specialistId } from "../../fixtures/sdk-agents-api";
import type { SdkApiFixture, WireCall, WireMatch } from "../../fixtures/sdk-agents-api";

import { test as base } from "@playwright/test";
import type { BrowserContext } from "@playwright/test";
import { connect as connectWorkspace } from "../sdk-workspace-fixture";

const fixtures = new Map<string, SdkApiFixture[]>();
const failureCaptures = new Map<string, (() => Promise<unknown>)[]>();
const diagnosticURL = (value: string) => { const url = new URL(value);return url.origin + url.pathname; };
async function captureFailure(info: TestInfo) {
  const captures = failureCaptures.get(info.testId);
  if (!captures) return;
  failureCaptures.delete(info.testId);
  if (info.status === info.expectedStatus) return;
  const report = { testId: info.testId, title: info.title, status: info.status,
    captures: await Promise.all(captures.map(capture => capture().catch(error => ({ error: String(error) })))) };
  const text = JSON.stringify(report);
  await writeFile(info.outputPath("agent-failure.json"), text);
  console.log("CI_AGENT_FAILURE " + text);
}
/**
 * Use this `test` in scene specs. After each test it asserts that no fixture control was
 * misused: a hold that was never released or a reorder with no second request would otherwise
 * pass by timing out quietly.
 */
export const test = base.extend<{ fixtureProblems: void }>({
  context: async ({ context }, use, info) => {
    await use(context);
    await captureFailure(info);
  },
  fixtureProblems: [async ({}, use, info) => {
    await use();
    const problems = (fixtures.get(info.testId) ?? []).flatMap(api => api.problems);
    fixtures.delete(info.testId);
    expect(problems, "wire fixture misuse").toEqual([]);
    await captureFailure(info);
  }, { auto: true }],
});
export { expect };
/** `connect()` from the SDK workspace fixture, with its `api` checked for misuse when the test ends. */
export async function connect(context: BrowserContext, page: Page, ...rest: Parameters<typeof connectWorkspace> extends [unknown, unknown, ...infer Rest] ? Rest : never) {
  const started = Date.now(), requests = new Map<import("@playwright/test").Request, Record<string, unknown>>();
  context.on("request", request => {
    if (!request.url().includes("/api/agentflow/")) return;
    requests.set(request, { method: request.method(), url: diagnosticURL(request.url()), startedMs: Date.now() - started });
  });
  context.on("response", response => {
    const row = requests.get(response.request());
    if (row) Object.assign(row, { status: response.status(), responseMs: Date.now() - started });
  });
  context.on("requestfinished", request => {
    const row = requests.get(request);
    if (row) Object.assign(row, { finishedMs: Date.now() - started, timing: request.timing() });
  });
  context.on("requestfailed", request => {
    const row = requests.get(request);
    if (row) Object.assign(row, { failedMs: Date.now() - started, failure: request.failure() });
  });
  const connected = await connectWorkspace(context, page, ...rest);
  const id = base.info().testId;
  fixtures.set(id, [...(fixtures.get(id) ?? []), connected.api]);
  failureCaptures.set(id, [...(failureCaptures.get(id) ?? []), async () => ({
    elapsedMs: Date.now() - started, closed: page.isClosed(), url: diagnosticURL(page.url()), requests: [...requests.values()],
    calls: connected.api.calls.map(({ method, path }) => ({ method, path })),
    page: page.isClosed() ? null : await page.evaluate(() => ({
      title: document.title, heading: document.querySelector("#agents-page-heading")?.textContent,
      alerts: [...document.querySelectorAll('[role="alert"]')].map(node => node.textContent),
      disabledFieldsets: [...document.querySelectorAll("fieldset[disabled]")].map(node => node.id),
      startup: Boolean(document.querySelector(".startup-loading")),
      navigation: performance.getEntriesByType("navigation").map(entry => {
        const value = entry.toJSON(), url = new URL(entry.name);
        return { ...value, name: url.origin + url.pathname };
      }),
    })),
  })]);
  return connected;
}
export { isWrite, otherProductId, productId, rootId, specialistId } from "../../fixtures/sdk-agents-api";
export type { SdkApiFixture, WireCall, WireMatch } from "../../fixtures/sdk-agents-api";

export const agentsPath = "/configuration/agents";
export async function openAgentCreationPage(page: Page) {
  await page.goto(`${agentsPath}/new/config${new URL(page.url()).search}`);
}
export type DetailSection = "config" | "instructions" | "skills" | "artifacts" | "tools" | "knowledge-bases" | "guardrails";
export const detailPath = (section: DetailSection = "config", id = specialistId) => `${agentsPath}/${id}/${section}`;
/** Wire paths of the seeded agents, as the SDK addresses them. */
export const wirePaths = {
  agents: "/api/v1/agents",
  root: `/api/v1/agents/${rootId}`,
  specialist: `/api/v1/agents/${specialistId}`,
  specialists: `/api/v1/agents/${rootId}/sub-agents`,
} as const;

/** A promise the test settles by hand, to control when an asynchronous step completes. */
export function deferred<T = void>() {
  let resolve!: (value: T) => void, reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done;reject = fail; });
  return { promise, resolve, reject };
}

// Page landmarks every scene starts from.
export const agentRows = (page: Page) => page.getByRole("table", { name: "Agents", exact: true }).getByRole("rowheader").getByRole("link");
export async function agentsReady(page: Page) { await expect(page.getByRole("link", { name: "SDK Specialist", exact: true })).toBeVisible({timeout:15000}); }
/**
 * A header Save changes that fully succeeded ends Edit (P15, `config.agents.edit.save-done`): the
 * saved view is back, with Edit agent and no Save changes. A section Save and a Save that was
 * refused, partial or unconfirmed keep Edit open and do not use this.
 */
export async function expectSavedAndRead(page: Page) {
  if(new URL(page.url()).pathname.endsWith('/config'))await expect(page.getByRole('textbox',{name:'Name',exact:true})).toBeEditable();
  else await expect(page.getByRole("button", { name: "Edit agent", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Save changes", exact: true })).toHaveCount(0);
}
/** The same, then Edit again with nothing unsaved, for a test that goes on editing after its Save. */
export async function expectSavedAndEditAgain(page: Page) {
  await expectSavedAndRead(page);
  await enterAgentEdit(page);
  await expect(page.getByRole("main").getByText("No unsaved changes", { exact: true })).toBeVisible();
}
/**
 * Opens the seeded specialist from the list and waits until its saved detail has loaded. It
 * relies only on the page heading, the URL and the loading state, not on any section's content,
 * so it keeps working while scenes rebuild the sections.
 */
export async function openSpecialist(page: Page, section: DetailSection = "config") {
  await agentsReady(page);await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  await expect(page.getByText("Loading agent details…", { exact: true })).toHaveCount(0);
  if (section !== "config") await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href*="/${section}"]`).click();
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/${section}(\\?|$)`));
}
/**
 * Choose an option in an AcornCombobox (the searchable Model and Reviewer model pickers): open the
 * list from its input, wait for the option and for the list to finish opening, then click it.
 *
 * Why the wait: Acorn sets the list's height one frame after its options render and animates it
 * for 300ms (`[data-acorn-combobox-list] { transition: height 300ms }`). An option the growing
 * list still clips is "visible" to Playwright, which scrolls the list to it and presses. As the
 * list grows, the browser takes that scroll back, the rows slide under the pointer, the press
 * ends on another row, and the browser sends the click to the list instead of an option: nothing
 * is chosen and the list stays open. The slower the machine, the earlier in the animation the
 * press lands. This waits for that one settled state and tolerates nothing else: it does not
 * retry the pick, and the caller still asserts the value it expects.
 */
export async function chooseComboboxOption(input: Locator, option: Locator, click: Parameters<Locator["click"]>[0] = {}) {
  await input.click();
  await expect(option).toBeVisible();
  await comboboxListSettled(input);
  await option.click(click);
}
/** Resolves once the open option list of `input` has a height and has kept it, with no animation running, for two frames. */
export async function comboboxListSettled(input: Locator, timeoutMs = 5_000) {
  await input.evaluate(async (element, limit) => {
    const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
    const deadline = performance.now() + limit;
    for (let last = -1, steady = 0; ; await frame()) {
      const id = element.getAttribute("aria-controls"), popup = id ? (element.getRootNode() as Document | ShadowRoot).getElementById(id) : null;
      const list = popup?.matches('[role="listbox"]') ? popup : popup?.querySelector('[role="listbox"]');
      const height = list?.getBoundingClientRect().height ?? 0;
      const moving = !list || list.getAnimations().some(animation => animation.playState === "running" || animation.playState === "paused" && animation.pending);
      steady = height > 0 && !moving && height === last ? steady + 1 : 0;
      if (steady >= 2) return;
      if (performance.now() > deadline) throw new Error(`The option list did not finish opening within ${limit}ms (height ${height}, ${moving ? "still animating" : "not animating"}).`);
      last = height;
    }
  }, timeoutMs);
}
/** Collects Acorn diagnostics; assert `toEqual([])` at the end of a test that renders new UI. */
export function acornWarnings(page: Page) {
  const warnings: string[] = [];
  page.on("console", message => { if (message.type() === "warning" && message.text().includes("acorn-")) warnings.push(message.text()); });
  return warnings;
}

// Wire-call assertions over `api.calls`. `match` is "METHOD /api/v1/path", a RegExp over that
// string, or a predicate. `since` is an index from `mark(api)`.
export const mark = (api: SdkApiFixture) => api.calls.length;
export const callsTo = (api: SdkApiFixture, match: WireMatch, since = 0): WireCall[] => api.calls.slice(since).filter(call => matches(match, call));
export const writes = (api: SdkApiFixture, since = 0): WireCall[] => api.calls.slice(since).filter(isWrite);
/**
 * Waits for matching requests. Pass a number to require exactly that many: use it for writes,
 * where an extra request is a defect. Pass `{ atLeast }` for reads, whose number grows as scenes
 * add confirming and enrichment reads; an exact read count makes one scene's test fail on
 * another scene's legitimate change.
 */
export async function expectCalls(api: SdkApiFixture, match: WireMatch, count: number | { atLeast: number }, since = 0) {
  const sent = expect.poll(() => callsTo(api, match, since).length, { message: `requests matching ${String(match)}` });
  if (typeof count === "number") await sent.toBe(count);else await sent.toBeGreaterThanOrEqual(count.atLeast);
}
/** Waits for one matching request and returns its JSON body. */
export async function expectBody(api: SdkApiFixture, match: WireMatch, since = 0) {
  await expect.poll(() => callsTo(api, match, since).length, { message: `a request matching ${String(match)}` }).toBeGreaterThan(0);
  return callsTo(api, match, since).at(-1)!.body;
}
/** Asserts that nothing has been written. Use after a local-only action such as Apply or Cancel. */
export function expectNoWrites(api: SdkApiFixture, since = 0) {
  expect(writes(api, since).map(call => `${call.method} ${call.path}`)).toEqual([]);
}
/** The ordered `METHOD path` list of writes, for asserting a multi-step save sequence. */
export const writeSequence = (api: SdkApiFixture, since = 0) => writes(api, since).map(call => `${call.method} ${call.path}`);

/**
 * Reloads the page and reads a value back, proving it came from the wire and not from memory:
 * the reload must issue at least one read and no write. `read` waits for and returns what the
 * reloaded page shows.
 */
export async function reloadAndReadBack<T>(page: Page, api: SdkApiFixture, read: (page: Page) => Promise<T>): Promise<T> {
  const since = mark(api);
  await page.reload({ waitUntil: "domcontentloaded" });
  const value = await read(page);
  expect(callsTo(api, call => call.method === "GET", since).length, "the reloaded page read saved state").toBeGreaterThan(0);
  expectNoWrites(api, since);
  return value;
}

export function modelSelectionLabel(control: Locator) {
  return control.locator("[data-acorn-badge-label]:visible, [data-model-selection-label]:visible, [data-acorn-picker-label]:visible");
}

export const agentModelPicker = (page: Page) => page.getByRole("button", { name: /^Model:/ });

export async function openAgentModelMenu(page: Page, setting: "Model" | "Reasoning effort") {
  await agentModelPicker(page).click();
  const menuLabel = setting === "Reasoning effort" ? "Effort" : setting;
  await page.getByRole("menuitem", { name: new RegExp(`^${menuLabel}:`) }).click();
}

export async function chooseAgentModelSetting(page: Page, setting: "Model" | "Reasoning effort", label: string) {
  await openAgentModelMenu(page, setting);
  await page.getByRole("menuitemradio", { name: label, exact: true }).click();
  await expect(agentModelPicker(page)).toHaveAttribute("aria-expanded", "false");
}
