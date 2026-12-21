import { writeFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import type { ComboboxElement } from "@esconsulting-io/acorn-ui-elements";
import { addExperimentAgent, experimentConfiguration, experimentsBreadcrumb, openRunManagement } from "./experiment-actions";
import {
  createUiReviewCapture, createUiReviewProbes,
} from "../../.agents/skills/review-ui-before-push/probes/bugspray-probes.mjs";
import { clickSettledClose } from "./drawer-actions";

const path = "/lab/experiments";

test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch(), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test("Experiments rendered review uses synthetic data at desktop and phone widths", async ({ page }, testInfo) => {
  const artifact = (name: string) => testInfo.outputPath(name);
  await page.setViewportSize({ width: 1440, height: 900 });
  const warnings: string[] = [];
  page.on("pageerror", error => warnings.push(error.message));
  page.on("console", event => {
    if (event.type() === "warning" && /acorn-|Vue warn/.test(event.text())) warnings.push(event.text());
  });
  await page.goto(path);
  const table = page.getByRole("table", { name: "Experiments", exact: true });
  await expect(table).toBeVisible({ timeout: 15_000 });
  const capture = createUiReviewCapture(page, path, "Experiments list, setup, comparison and run settings with synthetic data");
  const probes = createUiReviewProbes(capture, 250);
  const row = table.getByRole("row").filter({ hasText: "A clearer onboarding answer" });
  const comparison = page.getByRole("heading", { name: "A clearer onboarding answer", exact: true });
  await page.screenshot({ path: artifact("experiments-list.png"), animations: "disabled" });
  await probes.run("row-opens-record", {
    cell: row.getByRole("cell").first(), keyboardTarget: row, destination: comparison,
    reset: async () => { await experimentsBreadcrumb(page).click(); await expect(table).toBeVisible(); },
  });
  await expect(comparison).toBeVisible();
  await experimentsBreadcrumb(page).click();
  await expect(row).toBeFocused();
  const launch = page.getByRole("button", { name: "Create experiment", exact: true, includeHidden: true });
  const setup = page.getByRole("heading", { name: "New experiment", exact: true });
  await probes.run("dismiss-returns-focus", { launcher: launch, dialog: setup, dismiss: "Escape" });
  await expect(launch).toBeFocused();
  await launch.click();
  await expect(page.getByRole("radio", { name: "Compare agents", exact: true })).toBeVisible();
  await capture.readText("surface-title", setup);
  await capture.readText("action-label", page.getByRole("button", { name: "Create experiment", exact: true }));
  await page.screenshot({ path: artifact("experiments-setup.png"), animations: "disabled" });
  await page.getByText("Test consistency", { exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  const shared = page.getByRole("textbox", { name: "Shared prompt", exact: true });
  await expect(shared).toBeEnabled();
  const drawer = await openRunManagement(page);
  const configure = drawer.getByRole("button", { name: "Configure Run 2", exact: true });
  await expect(configure).toBeVisible({ timeout: 15_000 });
  await configure.click();
  await expect(page.getByRole("dialog", { name: "Run settings for Support Guide", exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(configure).toBeFocused();
  await clickSettledClose(drawer.getByRole("button", { name: "Close Compare settings", exact: true }));
  await expect(experimentConfiguration(page)).toBeFocused();
  await shared.fill("Outline the support handoff.");
  await page.getByRole("button", { name: "Send", exact: true }).click();
  await expect(page.getByText("Simulated response from Support Guide.", { exact: true })).toHaveCount(3);
  await probes.run("no-horizontal-overflow", { workspace: page.locator("html"), width: 320 });
  await page.setViewportSize({ width: 320, height: 568 });
  await expect(shared).toBeVisible();
  await expect(experimentsBreadcrumb(page)).toBeVisible();
  await page.getByText("Simulated response from Support Guide.", { exact: true }).last().scrollIntoViewIfNeeded();
  await expect(page.getByText("Simulated response from Support Guide.", { exact: true }).last()).toBeInViewport();
  await page.screenshot({ path: artifact("experiments-mobile.png"), animations: "disabled" });
  await page.setViewportSize({ width: 1440, height: 900 });
  await experimentsBreadcrumb(page).click();
  const failed = page.getByRole("heading", { name: "Couldn’t load experiments", exact: true });
  const reload = page.getByRole("button", { name: "Reload experiments", exact: true });
  await probes.run("failed-load-shows-error", {
    failRequest: "**/demo/lab/experiments.json",
    load: async () => { await page.reload(); await expect(reload).toBeVisible(); },
    errorState: failed, emptyState: page.getByRole("heading", { name: "No experiments yet", exact: true }),
  });
  await capture.readText("error-message", failed);
  await capture.readText("recovery-action", reload);
  const evidence = await capture.evidence();
  await writeFile(artifact("experiments-probes.json"), JSON.stringify(evidence, null, 2));
  expect(evidence.observations).toHaveLength(6);
  expect(evidence.observations.every(item => item.after !== null)).toBe(true);
  expect(evidence.observations.filter(item => !item.id.includes("horizontal") && !item.id.includes("empty-state") &&
    item.id !== "dialog-restores-focus.dialog").every(item => item.after)).toBe(true);
  expect(warnings).toEqual([]);
});

test("Experiment setup closes agent dropdowns after pointer selection", async ({ page }) => {
  await page.goto(path);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();

  const baseline = page.getByRole("button", { name: "Baseline agent", exact: true });
  await page.getByText("Baseline agent", { exact: true }).click();
  const onboarding = page.getByRole("option", { name: "Onboarding Specialist", exact: true });
  await expect(onboarding.locator("[data-acorn-choice-visual] svg")).toBeVisible();
  await onboarding.click();
  await expect(baseline).toHaveText("Onboarding Specialist");
  await expect(baseline.locator('[data-app-icon="page.agents"]')).toBeVisible();
  await expect(baseline).toHaveAttribute("aria-expanded", "false");
  await expect(baseline).toBeFocused();

  const add = page.getByRole("button", { name: "Add comparison agent", exact: true });
  const comparison = page.getByRole("button", { name: "Comparison agent", exact: true });
  for (const name of ["Support Guide", "Project Assistant"]) {
    await add.click();
    await comparison.click();
    await page.getByRole("option", { name, exact: true }).click();
    await expect(comparison).toHaveText(name);
    await expect(comparison).toHaveAttribute("aria-expanded", "false");
    await page.getByRole("button", { name: "Apply agent", exact: true }).click();
  }

  const rows = page.getByRole("list", { name: "Comparison agents" });
  await rows.getByRole("button", { name: "Remove Run 2 · Support Guide" }).click();
  await rows.getByRole("button", { name: "Remove Run 2 · Project Assistant" }).click();
  await baseline.click();
  await page.getByRole("option", { name: "Support Guide", exact: true }).click();
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  const drawer = await openRunManagement(page);
  await expect(drawer.getByRole("button", { name: "Configure Support Guide", exact: true })).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Configure Run 2", exact: true })).toHaveCount(0);
});

test("Experiment agent dropdown expands to fit the full option row", async ({ page }) => {
  await page.goto(path);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();

  const baseline = page.getByRole("button", { name: "Baseline agent", exact: true });
  await baseline.click();
  const popup = page.getByRole("dialog", { name: "Baseline agent", exact: true });
  const option = popup.getByRole("option", { name: "Onboarding Specialist", exact: true });
  await expect(option).toBeVisible();

  await expect.poll(async () => {
    const [menu, trigger] = await Promise.all([popup.boundingBox(), baseline.boundingBox()]);
    return (menu?.width ?? 0) - (trigger?.width ?? 0);
  }).toBeGreaterThan(0);
  const text = option.getByText("Onboarding Specialist", { exact: true });
  await expect(text).toHaveCSS("white-space", "nowrap");
  await expect.poll(() => text.evaluate(label => label.scrollWidth > label.clientWidth)).toBe(false);
});

test("Experiment Select and Combobox ellipsize long option labels", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 700 });
  await page.goto(path);
  await page.getByRole("button", { name: "Create experiment", exact: true }).click();
  await page.getByText("Test consistency", { exact: true }).click();

  const agentLabel = "Onboarding Specialist for Enterprise Accounts and Regional Support Teams";
  const baseline = page.getByRole("button", { name: "Agent", exact: true });
  await expect(baseline).toBeEnabled();
  await baseline.evaluate((button, label) => {
    const combobox = button.closest<ComboboxElement>("acorn-combobox")!;
    combobox.options = combobox.options.map(option => option.value === "onboarding" ? { ...option, label } : option);
  }, agentLabel);

  const runsLabel = "2 runs using the same instructions and independently generated responses";
  const runs = page.getByRole("combobox", { name: "Runs", exact: true });
  await runs.evaluate((trigger, label) => {
    trigger.closest("acorn-select")!.querySelector('option[value="2"]')!.textContent = label;
  }, runsLabel);

  for (const [trigger, label] of [[baseline, agentLabel], [runs, runsLabel]] as const) {
    await trigger.click();
    const option = page.getByRole("option", { name: label, exact: true });
    await expect(option).toBeVisible();
    const text = option.getByText(label, { exact: true });
    await expect(text).toHaveCSS("white-space", "nowrap");
    await expect(text).toHaveCSS("text-overflow", "ellipsis");
    await expect.poll(() => text.evaluate(element => element.scrollWidth > element.clientWidth)).toBe(true);
    await expect.poll(() => option.evaluate(element => {
      const { left, right } = element.closest("[popover]")!.getBoundingClientRect();
      return left >= 0 && right <= window.innerWidth;
    })).toBe(true);
    await page.keyboard.press("Escape");
    await expect(trigger).toBeFocused();
  }
});

test("Experiment setup closes Runs when a choice is confirmed and uses the selected count", async ({ page }) => {
  await page.goto(path);
  const create = page.getByRole("button", { name: "Create experiment", exact: true });
  await create.click();
  await page.getByText("Test consistency", { exact: true }).click();

  const runs = page.getByRole("combobox", { name: "Runs", exact: true });
  await runs.press("Enter");
  await expect(runs).toHaveAttribute("aria-expanded", "true");
  await runs.press("Home");
  await runs.press("Enter");
  await expect(runs).toHaveText("2 runs");
  await expect(runs).toHaveAttribute("aria-expanded", "false");
  await expect(runs).toBeFocused();

  await runs.click();
  await page.getByRole("option", { name: "2 runs", exact: true }).click();
  await expect(runs).toHaveAttribute("aria-expanded", "false");
  await create.click();
  const drawer = await openRunManagement(page);
  await expect(drawer.getByRole("button", { name: "Configure Run 2", exact: true })).toBeVisible();
  await expect(drawer.getByRole("button", { name: "Configure Run 3", exact: true })).toHaveCount(0);
  const overview = drawer.getByRole("table", { name: "Run settings overview" });
  await expect(overview.getByRole("columnheader")).toHaveText(["Settings", "Support Guide · Run 1", "Support Guide · Run 2"]);
  await expect(overview.locator("thead acorn-badge")).toHaveCount(0);
});

test("three agents share each prompt and settings differences drill into the selected pair", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(path);
  const create = page.getByRole("button", { name: "Create experiment", exact: true });
  await create.click();
  await addExperimentAgent(page, "Onboarding Specialist");
  await addExperimentAgent(page, "Project Assistant");
  await create.click();

  const shared = page.getByRole("textbox", { name: "Shared prompt", exact: true });
  await expect(page.locator("acorn-composer").getByRole("textbox", { name: "Shared prompt" })).toBeEditable();
  for (const text of ["How do I invite a teammate?", "Can you put that into a checklist?"]) {
    await shared.fill(text);
    await shared.press("Enter");
    await expect(shared).toHaveText("");
    await expect(page.getByText(text, { exact: true })).toHaveCount(1);
  }
  for (const name of ["Support Guide", "Onboarding Specialist", "Project Assistant"]) {
    await expect(page.getByText(`Simulated response from ${name}.`, { exact: true })).toHaveCount(2);
  }
  const breadcrumb = page.getByRole("navigation", { name: "Breadcrumb" });
  await expect(experimentsBreadcrumb(page)).toHaveAttribute("href", path);
  await expect(breadcrumb.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(page.getByRole("group", { name: "Shared experiment prompt" })).toHaveCount(1);
  const turns = page.getByRole("region", { name: "Saved comparison turns" });
  await expect(turns.getByRole("article", { name: /^Saved turn \d+$/ })).toHaveCount(2);
  const firstTurn = turns.getByRole("article", { name: "Saved turn 1", exact: true });
  await expect(firstTurn.getByRole("heading", { level: 3 })).toHaveText(["Support Guide", "Onboarding Specialist", "Project Assistant"]);
  await expect(firstTurn.getByRole("region", { name: /Project Assistant$/ }).locator("acorn-assistant-response-item"))
    .toContainText("Simulated response from Project Assistant.");
  await expect(firstTurn.getByText(/^(Pinned|Run [23])$/)).toHaveCount(0);
  await page.screenshot({ path: testInfo.outputPath("shared-timeline.png"), animations: "disabled" });

  const openRun = firstTurn.getByRole("button", { name: "Open run for Project Assistant", exact: true });
  const openRunIcon = firstTurn.locator(".experiment-run-open").last();
  await page.mouse.move(0, 0);
  await expect(openRunIcon).toHaveCSS("opacity", "1");
  await firstTurn.getByRole("region", { name: /Project Assistant$/ }).hover();
  await expect(openRunIcon).toHaveCSS("opacity", "1");
  await openRun.click();
  const transcript = page.getByRole("dialog", { name: "Project Assistant · Run 3", exact: true });
  await expect(transcript.getByText("Simulated response from Project Assistant.", { exact: true })).toHaveCount(2);
  await clickSettledClose(transcript.getByRole("button", { name: "Close run", exact: true }));
  await expect(openRun).toBeFocused();

  const launcher = page.getByRole("button", { name: "Configuration", exact: true, includeHidden: true });
  const settings = page.getByRole("dialog", { name: "Compare settings", exact: true });
  const capture = createUiReviewCapture(page, path + "/:recordId", "experiment-comparison");
  const probes = createUiReviewProbes(capture, 250);
  await probes.run("dialog-restores-focus", { launcher, dialog: settings, dismiss: "Escape" });
  await probes.run("dismiss-returns-focus", { launcher, dialog: settings, dismiss: "Escape" });
  const closeSettings = settings.getByRole("button", { name: "Close Compare settings" });
  await probes.run("dismiss-returns-focus", { launcher, dialog: settings, dismiss: closeSettings });
  await probes.run("redundant-dismissal-controls", {
    surface: settings, close: closeSettings, actions: [],
    effects: [page.locator("#experiment-detail-title")],
    reset: async () => { await launcher.click(); await expect(settings).toBeVisible(); },
  });
  await expect(launcher).toBeFocused();
  await capture.readCopy("compare-settings", "Experiment toolbar", { "action-label": launcher });
  await launcher.click();
  const agentNames = ["Support Guide", "Onboarding Specialist", "Project Assistant"];
  const overview = settings.getByRole("table", { name: "Run settings overview" });
  await expect(overview.getByRole("columnheader")).toHaveText(["Settings", ...agentNames]);
  const advanced = settings.getByRole("table", { name: "Advanced run settings" });
  await expect(advanced).toBeHidden();
  await settings.getByText("Advanced", { exact: true }).click();
  await expect(advanced.getByRole("columnheader")).toHaveText(["Settings", ...agentNames]);
  await expect(advanced.getByRole("rowheader", { name: "Temperature" })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("settings-overview.png"), animations: "disabled" });

  await overview.getByRole("button", { name: "2 differences in Skills for Run 3" }).click();
  await expect(settings.getByRole("tab", { name: "Skills", exact: true })).toHaveAttribute("aria-selected", "true");
  const matrix = settings.getByRole("table", { name: "Skills assignments" });
  await expect(matrix.getByRole("columnheader")).toHaveText(["Skills", agentNames[0], agentNames[2]]);
  await expect(matrix.getByRole("rowheader")).toHaveText(["Customer support triage", "Research and summarize"]);
  await expect(matrix.getByText("Assigned", { exact: true })).toHaveCount(2);
  await expect(matrix.getByText("Not assigned", { exact: true })).toHaveCount(2);
  await page.screenshot({ path: testInfo.outputPath("settings-matrix.png"), animations: "disabled" });
  const search = settings.getByRole("searchbox", { name: "Search skills" });
  await search.fill("research");
  const skill = matrix.getByRole("button", { name: "Research and summarize" });
  const details = page.getByRole("dialog", { name: "Research and summarize", exact: true });
  await skill.click();
  await expect(details.getByText("Find relevant sources and turn them into a concise, cited summary.", { exact: true }).first()).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("stacked-skill.png"), animations: "disabled" });
  await page.keyboard.press("Escape");
  await expect(details).toHaveCount(0);
  await expect(skill).toBeFocused();
  await expect(search).toHaveValue("research");
  await settings.getByRole("tab", { name: "Instructions", exact: true }).click();
  const section = settings.getByRole("combobox", { name: "Instruction section" });
  await expect(section).toHaveText("Role");
  await section.click();
  await page.getByRole("option", { name: "Full text", exact: true }).click();
  const instructions = settings.getByRole("table", { name: "Run instructions" });
  await expect(instructions.getByRole("columnheader")).toHaveText(agentNames);
  await expect(instructions).toContainText("## Sources");
  await settings.getByRole("tab", { name: "Skills", exact: true }).click();
  await expect(search).toHaveValue("research");
  await probes.run("no-horizontal-overflow", { workspace: page.locator("html"), width: 390 });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(settings.getByRole("button", { name: "Close Compare settings" })).toBeInViewport();
  expect(await settings.getByRole("region", { name: "Skills comparison" }).evaluate(element => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("settings-mobile.png"), animations: "disabled" });
  await clickSettledClose(settings.getByRole("button", { name: "Close Compare settings" }));
  await expect(launcher).toBeFocused();
  await page.screenshot({ path: testInfo.outputPath("shared-timeline-mobile.png"), animations: "disabled" });
  await writeFile(testInfo.outputPath("comparison-evidence.json"), JSON.stringify(await capture.evidence()));
});

test("saved refund comparisons expose native reasoning, tool details and an artifact", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(path + "/refund-consistency");
  await page.getByRole("heading", { name: "Refund policy consistency", exact: true }).waitFor();
  await page.reload();
  const turn = page.getByRole("article", { name: "Saved turn 1", exact: true });
  const runs = turn.getByRole("region", { name: /^Turn 1, Run / });
  await expect(runs).toHaveCount(3);
  await expect(runs.getByRole("heading", { name: "Response", exact: true })).toHaveCount(3);
  await expect(runs.getByRole("heading", { name: "Activity", exact: true })).toHaveCount(3);
  await expect(runs.getByRole("heading", { name: "Artifacts", exact: true })).toHaveCount(3);
  await expect(page.locator("acorn-composer")).toHaveCount(0);
  await expect(turn.getByText("Can I receive a refund after the trial ends?", { exact: true })).toHaveCount(1);
  const reasoning = runs.nth(0).locator("acorn-reasoning-item");
  await reasoning.locator("summary").click();
  await expect(reasoning.getByText("Refund eligibility depends on the plan and when the charge was made.")).toBeVisible();
  const tool = runs.nth(1).locator("acorn-tool-call-reader");
  await runs.nth(1).getByRole("group", { name: "Ran 1 step", exact: true }).locator("summary").first().click();
  await tool.locator("summary").first().click();
  await tool.locator("summary").filter({ hasText: /^Output$/ }).click();
  await expect(tool.getByText("Found the contact details for the billing team.")).toBeVisible();
  const openArtifact = runs.nth(2).getByRole("button", { name: "Open Refund review checklist", exact: true });
  await expect(openArtifact).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("refund-conversation-components.png"), animations: "disabled" });
  await openArtifact.press("Enter");
  const artifact = page.getByRole("dialog", { name: "Refund review checklist", exact: true });
  await expect(artifact.getByText("Check the terms for the plan.", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(openArtifact).toBeFocused();
  const openRun = runs.nth(2).getByRole("button", { name: /^Open run for / });
  await openRun.press("Enter");
  const drawer = page.getByRole("dialog").filter({ has: page.getByRole("button", { name: "Close run", exact: true }) });
  const messages = drawer.getByRole("region", { name: "Conversation messages" });
  await expect(messages.locator("acorn-user-message-item")).toContainText("Can I receive a refund after the trial ends?");
  await expect(drawer.locator("acorn-composer")).toHaveCount(0);
  await messages.getByRole("button", { name: "Open Refund review checklist", exact: true }).press("Enter");
  await expect(drawer.getByText("Check the terms for the plan.", { exact: true })).toBeVisible();
  await drawer.getByRole("button", { name: "Close artifact", exact: true }).click();
  await expect(messages.getByRole("button", { name: "Open Refund review checklist", exact: true })).toBeFocused();
  await clickSettledClose(drawer.getByRole("button", { name: "Close run", exact: true }));
  await expect(openRun).toBeFocused();
  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(() => page.locator("html").evaluate(root => root.scrollWidth <= root.clientWidth + 1)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("refund-conversation-phone.png"), animations: "disabled" });
});
