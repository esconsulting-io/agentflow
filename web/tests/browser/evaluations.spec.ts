import { expectFocusFill } from './focus-fill';
import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import type { Locator } from "@playwright/test";
import { addFirstManualQuestion, chooseSetAction, setActionTrigger } from "./evaluation-set-actions";
import { clickSettledClose } from './drawer-actions';

const entry = "/lab/evals";
const headroomRail = (page: import("@playwright/test").Page) => page.getByRole("complementary", { name: "Monthly budget remaining", exact: true });
const headroomValue = (page: import("@playwright/test").Page, label: string) =>
  headroomRail(page).locator("dl > div")
    .filter({ has: page.getByRole("term").and(page.getByText(label, { exact: true })) }).getByRole("definition");
const wizardQuestionSets = (page: import("@playwright/test").Page) =>
  page.getByRole("combobox", { name: "Question sets", exact: true });
async function selectQuestionSet(page: import("@playwright/test").Page, name: string, query = name) {
  const picker = wizardQuestionSets(page);
  await picker.fill(query);
  await page.getByRole("option", { name, exact: true }).click();
  await picker.press("Escape");
}
async function chooseSupportAgent(page: import("@playwright/test").Page, wizard: Locator) {
  await wizard.getByRole("combobox", { name: "Agent under test", exact: true }).click();
  await page.getByRole("option", { name: "Support agent", exact: true }).click();
}
async function chooseCandidateSettings(page: import("@playwright/test").Page, wizard: Locator, model: string, effort: string) {
  const label = "Edit Model not selected";
  await wizard.getByRole("button", { name: label, exact: true }).press("Enter");
  const editor = wizard.getByRole("region", { name: label, exact: true });
  const picker = editor.getByRole("button", { name: /^Model/ });
  await picker.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name: model, exact: true }).click();
  await picker.click();
  await page.getByRole("menuitem", { name: "Effort: Choose", exact: true }).click();
  await page.getByRole("menuitemradio", { name: effort, exact: true }).click();
  await editor.getByRole("button", { name: "Apply candidate", exact: true }).click();
}
async function expectMatchingStyle(field: Locator, reference: Locator, properties: readonly string[]) {
  const styles = await reference.evaluate((element, keys) => {
    const css = getComputedStyle(element);
    return keys.map(key => css.getPropertyValue(key));
  }, properties);
  for (const [index, property] of properties.entries()) {
    await expect(field).toHaveCSS(property, styles[index]);
  }
}
async function expectVerticalGap(previous: Locator, next: Locator, pixels: number) {
  const [previousBox, nextBox] = await Promise.all([previous.boundingBox(), next.boundingBox()]);
  if (!previousBox || !nextBox) throw new Error("Both elements must be visible to measure form spacing.");
  expect(nextBox.y - previousBox.y - previousBox.height).toBeCloseTo(pixels, 0);
}
async function expectModelValuesInsideTrigger(trigger: Locator) {
  await expect.poll(() => trigger.evaluate(button => {
    const chip = button.querySelector("acorn-model-chip");
    const model = chip?.querySelector("[data-acorn-badge-label]");
    const reasoning = button.querySelector("[data-acorn-model-menu-summary]");
    const chevron = button.querySelector("[data-acorn-dropdown-caret]");
    if (!chip || !model || !reasoning || !chevron) return false;
    return model.clientWidth > 0 && reasoning.clientWidth > 0
      && model.scrollWidth <= model.clientWidth + 1
      && reasoning.scrollWidth <= reasoning.clientWidth + 1
      && chip.getBoundingClientRect().right < reasoning.getBoundingClientRect().left
      && reasoning.getBoundingClientRect().right < chevron.getBoundingClientRect().left
      && chevron.getBoundingClientRect().right < button.getBoundingClientRect().right;
  })).toBe(true);
}
const setHeader = (page: import("@playwright/test").Page) =>
  page.locator('acorn-main-work-area > [slot="surface-header"]').filter({ has: page.getByRole("navigation", { name: "Breadcrumb", exact: true }) });
const answerPanel = (page: import("@playwright/test").Page, question: string) =>
  page.locator("acorn-panel").filter({ has: page.getByRole("heading", { name: question, exact: true }) });
async function expectWorkspaceCompanion(panel: import("@playwright/test").Locator) {
  const placement = await panel.evaluate(element => {
    const split = element.parentElement;
    const workspace = split?.closest("acorn-main-work-area");
    return {
      companion: split?.localName === "acorn-split-layout" && element.getAttribute("slot") === "companion",
      rootWorkspace: workspace?.classList.contains("agents-outer-work"),
      topOffset: element.getBoundingClientRect().top - (workspace?.getBoundingClientRect().top ?? 0),
    };
  });
  expect(placement).toMatchObject({ companion: true, rootWorkspace: true });
  expect(Math.abs(placement.topOffset)).toBeLessThan(1);
}
test.beforeEach(async ({ page }) => {
  await page.route("**/api/runtime-config", async route => {
    const response = await route.fetch({ maxRetries: 1 }), config = await response.json();
    await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } });
  });
});

test("local/lab.evals.runs.browse", async ({ page }) => {
  await page.goto(entry);
  await expect(page.getByRole("heading", { name: "Evaluations", level: 1, exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Support onboarding", exact: true })).toBeVisible();
  const table = page.getByRole("table", { name: "Evaluation runs" });
  await expect(table.getByRole("columnheader", { name: "Questions", exact: true })).toHaveCount(0);
  await expect(table.getByRole("columnheader", { name: "Attempts completed", exact: true })).toBeVisible();
  await expect(table.getByRole("row", { name: /Support onboarding/ }).getByRole("cell", { name: "2 / 2", exact: true })).toBeVisible();
  const search = page.getByRole("searchbox", { name: "Search runs" });
  await search.fill("missing");
  await expect(page.getByRole("heading", { name: "No matching runs" })).toBeVisible();
  await search.fill("onboarding");
  await expect(page).toHaveURL(/runSearch=onboarding/);
  await page.reload();
  await expect(search).toHaveValue("onboarding");
  const row = page.getByRole("row", { name: /Support onboarding/ });
  const value = row.locator("acorn-text > span").first();
  await expect(value).toHaveCSS("font-size", "14px");
  await expect(value).toHaveCSS("line-height", "20px");
  const status = row.getByRole("cell", { name: "Completed" });
  const badge = status.locator("acorn-badge");
  await expect(badge).toHaveCSS("font-size", "13px");
  await expect(badge).toHaveCSS("line-height", "18px");
  await status.click();
  const heading = page.getByRole("heading", { name: "Support onboarding", level: 1, exact: true });
  const breadcrumb = setHeader(page).getByRole("navigation", { name: "Breadcrumb" });
  const runs = breadcrumb.getByRole("link", { name: "Runs", exact: true });
  const currentRun = breadcrumb.locator('[aria-current="page"]');
  await expect(heading).toBeFocused();
  await expect(runs).toHaveAttribute("href", /\/lab\/evals\?runSearch=onboarding$/);
  await expect(currentRun).toHaveText("Support onboarding");
  await page.goBack();
  await expect(row).toBeFocused();
  await row.press("Enter");
  await expect(heading).toBeFocused();
  await runs.click();
  await expect(search).toHaveValue("onboarding");
  await expect(row).toBeFocused();

  const link = row.getByRole("link", { name: "Support onboarding", exact: true });
  await link.click();
  await expect(heading).toBeFocused();
  await page.setViewportSize({ width: 320, height: 844 });
  await expect(runs).toBeInViewport({ ratio: 1 });
  await expect(currentRun).toBeInViewport({ ratio: 1 });
  await runs.press("Enter");
  await expect(search).toHaveValue("onboarding");
  await expect(link).toBeFocused();
});

test("the Lab layout keeps the Evaluations SurfaceHeader across tabs and widths", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry);
  const layout = page.locator('acorn-main-work-area:has(> [slot="navigation-header"])');
  const header = layout.locator('> [slot="surface-header"] acorn-surface-header');
  const identity = header.getByRole("heading", { name: "Evaluations", exact: true });
  const area = layout.locator('> [slot="navigation-header"]').getByRole("heading", { name: "Agent Lab" });
  const navigation = page.getByRole("navigation", { name: "Agent Lab pages" });
  const tabs = page.getByRole("tablist", { name: "Evaluation sections" });
  await expect(area).toBeVisible();
  await expect(tabs).toHaveCSS("height", "36px");
  await expect(tabs.getByRole("tab", { name: "Runs", exact: true })).toHaveCSS("height", "32px");
  expect((await area.boundingBox())!.y).toBeLessThan((await navigation.boundingBox())!.y);
  await expect(identity.locator("[data-acorn-heading-icon]")).toBeVisible();
  await expect(layout).toHaveAttribute("data-composition-type", "shell-navigation");
  expect((await header.boundingBox())!.y).toBeLessThan((await tabs.boundingBox())!.y);
  await expect(tabs.getByRole("tab")).toHaveCount(2);
  for (const name of ["Question sets", "Runs"]) {
    const tab = tabs.getByRole("tab", { name, exact: true });
    await tab.click();
    await expect(tab).toHaveAttribute("aria-selected", "true");
    await expect(identity).toBeVisible();
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(navigation).toBeHidden();
  await expect(identity).toBeVisible();
  const toggle = header.getByRole("button", { name: "Open navigation" });
  await expect(toggle).toBeVisible();
  expect((await toggle.boundingBox())!.x).toBeLessThan((await identity.boundingBox())!.x);
  await toggle.press("Enter");
  await expect(page.getByRole("navigation", { name: "Mobile workspace navigation" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(toggle).toBeFocused();
});

test("Evaluations puts collection actions beside the page title and omits panel titles", async ({ page }) => {
  await page.goto(entry);
  const pageTitle = page.getByRole("heading", { name: "Evaluations", level: 1, exact: true });
  const tabs = page.getByRole("tablist", { name: "Evaluation sections" });
  const titleActions = page.locator('acorn-page-content > [slot="title-actions"]');
  await expect(pageTitle).toBeVisible();
  await expect(page.getByText("Runs and question sets are shared across this tenant.", { exact: true })).toHaveCount(0);
  for (const width of [1260, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    for (const [tab, title, action, search] of [
      ["Runs", "Evaluation runs", "New evaluation", "Search runs"],
      ["Question sets", "Saved question sets", "New question set", "Search question sets"],
    ]) {
      await tabs.getByRole("tab", { name: tab, exact: true }).click();
      const panel = page.getByRole("tabpanel", { name: tab, exact: true });
      const button = titleActions.getByRole("button", { name: action, exact: true });
      await expect(pageTitle).toBeVisible();
      await expect(button).toBeVisible();
      await expect(button.locator("..")).toHaveAttribute("data-acorn-button-size", "md");
      expect((await button.boundingBox())!.y).toBeLessThan((await tabs.boundingBox())!.y);
      if (width === 1260) expect((await button.boundingBox())!.x).toBeGreaterThan((await pageTitle.boundingBox())!.x);
      await expect(panel.getByRole("heading", { name: title, exact: true })).toHaveCount(0);
      const searchInput = panel.getByRole("searchbox", { name: search, exact: true });
      await expect(searchInput).toBeVisible();
      const tabsBox = (await tabs.boundingBox())!;
      expect((await searchInput.boundingBox())!.y - (tabsBox.y + tabsBox.height)).toBeCloseTo(16, 0);
    }
  }
});

test("Evaluation catalog searches clear from the search field", async ({ page }) => {
  await page.goto(entry);
  for (const [tab, label, match, record, emptyHeading] of [
    ["Runs", "Search runs", "onboarding", "Support onboarding", "No matching runs"],
    ["Question sets", "Search question sets", "policies", "Shared policies", "No matching question sets"],
  ]) {
    await page.getByRole("tab", { name: tab, exact: true }).click();
    const panel = page.getByRole("tabpanel", { name: tab, exact: true });
    const search = panel.getByRole("searchbox", { name: label, exact: true });
    const recordLink = panel.getByRole("link", { name: record, exact: true });
    await expect(recordLink).toBeVisible();
    await search.fill(match);
    await expect(recordLink).toBeVisible();
    await expect(panel.getByRole("button", { name: "Clear filters", exact: true })).toBeHidden();
    await search.fill("xyz");
    await expect(panel.getByRole("heading", { name: emptyHeading, exact: true })).toBeVisible();
    await expect(panel.getByRole("button", { name: "Clear filters", exact: true })).toBeHidden();
    await panel.getByRole("button", { name: "Clear search", exact: true }).click();
    await expect(search).toBeEmpty();
    await expect(search).toBeFocused();
    await expect(recordLink).toBeVisible();
  }
});

test.describe("question set creation", () => {
  test.use({ acceptDownloads: true });

  test("defaults to manual entry and imports questions from the downloaded template", async ({ page }) => {
    await page.goto(entry + "?tab=sets");
    const collectionTitle = page.getByRole("heading", { name: "Evaluations", level: 1, exact: true });
    const typography = await collectionTitle.evaluate(element => {
      const { fontSize, fontWeight, lineHeight } = getComputedStyle(element);
      return { fontSize, fontWeight, lineHeight };
    });
    await page.getByRole("button", { name: "New question set", exact: true }).click();
    const creation = page.getByRole("main", { name: "New question set", exact: true });
    await expect(creation.getByRole("heading", { level: 1 })).toHaveCount(1);
    const surfaceHeader = creation.locator('acorn-panel > [slot="header"]');
    await expect(surfaceHeader).toBeVisible();
    await expect(surfaceHeader).toHaveText("New question set");
    const surfaceTitleSize = await surfaceHeader.locator("h2").evaluate(element => getComputedStyle(element).fontSize);
    expect(parseFloat(surfaceTitleSize)).toBeLessThan(parseFloat(typography.fontSize));
    const title = creation.locator("acorn-main-content").getByRole("heading", { name: "New question set", level: 1, exact: true });
    await expect(title).toBeFocused();
    await expect(title).toHaveCSS("font-size", typography.fontSize);
    await expect(title).toHaveCSS("font-weight", typography.fontWeight);
    await expect(title).toHaveCSS("line-height", typography.lineHeight);
    await expect(creation.getByRole("radio", { name: "Add manually", exact: true })).toBeChecked();
    await creation.getByText("Upload", { exact: true }).first().click();
    const fileTitle = creation.getByRole("heading", { name: "Question file", exact: true });
    const fileTitleSize = await fileTitle.evaluate(element => getComputedStyle(element).fontSize);
    expect(parseFloat(fileTitleSize)).toBeLessThan(parseFloat(typography.fontSize));
    const sources = creation.getByRole("radio");
    await expect(sources).toHaveCount(2);
    await expect(sources.nth(0)).toHaveAccessibleName("Upload");
    await expect(sources.nth(1)).toHaveAccessibleName("Add manually");
    await expect(creation.getByRole("region", { name: "Questions", exact: true })).toBeHidden();
    const options = creation.getByRole("group", { name: "Question entry method", exact: true }).locator("[data-acorn-radio-options]");
    const nameField = creation.locator("acorn-input").filter({ has: page.getByRole("textbox", { name: "Name", exact: true }) });
    const environment = creation.getByRole("group", { name: "Evaluation environment settings", exact: true });
    const questionFile = creation.locator("acorn-content-section").filter({ has: page.getByRole("heading", { name: "Question file", exact: true }) });
    await expectVerticalGap(title, options, 16);
    await expectVerticalGap(options, nameField, 16);
    await expectVerticalGap(nameField, environment, 16);
    await expectVerticalGap(environment, questionFile, 32);
    await creation.getByRole("textbox", { name: "Name", exact: true }).fill("Onboarding review");
    const downloaded = page.waitForEvent("download");
    await creation.getByRole("link", { name: "Download CSV template", exact: true }).click();
    const template = await downloaded;
    expect(template.suggestedFilename()).toBe("question-set-template.csv");
    const file = creation.getByLabel("Question file", { exact: true });
    await file.setInputFiles({ name: "policies.csv", mimeType: "text/csv", buffer: Buffer.from("question,expected_answer\nWhere are the policies?,") });
    await expect(creation.getByText("Row 2 needs a question and an expected answer.", { exact: true })).toBeVisible();
    await expect(creation.getByRole("button", { name: "Save question set", exact: true })).toBeDisabled();
    await file.setInputFiles({ name: template.suggestedFilename(), mimeType: "text/csv", buffer: await readFile(await template.path()) });
    const questions = creation.getByRole("region", { name: "Questions", exact: true });
    await expect(questions.getByRole("table", { name: "Question turns", exact: true })).toBeVisible();
    await expectVerticalGap(questionFile, questions, 32);
    await expect(questions.getByRole("heading", { name: "Questions", exact: true })).toHaveCSS("font-size", fileTitleSize);
    await questions.getByRole("button", { name: "Edit question 1", exact: true }).click();
    const dialog = page.getByRole("dialog", { name: "Edit question 1", exact: true });
    await expect(dialog.getByRole("textbox", { name: "Question", exact: true })).toHaveValue("Where can new hires find the employee handbook?");
    await dialog.getByRole("textbox", { name: "Expected answer", exact: true }).fill("In the company wiki.");
    await dialog.getByRole("button", { name: "Update question", exact: true }).click();
    await expect(questions.getByText("In the company wiki.", { exact: true })).toBeVisible();
    await file.setInputFiles({ name: "policies.csv", mimeType: "text/csv", buffer: Buffer.from("question,expected_answer\nWhere are the policies?,") });
    await expect(creation.getByText("Row 2 needs a question and an expected answer.", { exact: true })).toBeVisible();
    await expect(questions.getByText("In the company wiki.", { exact: true })).toBeVisible();
    await creation.getByText("Add manually", { exact: true }).click();
    await expect(questions.getByText("In the company wiki.", { exact: true })).toBeVisible();
    await creation.getByRole("button", { name: "Save question set", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Onboarding review", exact: true })).toBeVisible();
  });

  test("manual entry opens the add dialog from the empty collection", async ({ page }) => {
    await page.goto(entry + "?tab=sets");
    await page.getByRole("button", { name: "New question set", exact: true }).click();
    const creation = page.getByRole("main", { name: "New question set", exact: true });
    await creation.getByRole("textbox", { name: "Name", exact: true }).fill("Support review");
    await expect(creation.getByRole("radio", { name: "Add manually", exact: true })).toBeChecked();
    await expect(creation.getByRole("combobox", { name: "Question set environment", exact: true })).toBeVisible();
    await expect(creation.getByRole("link", { name: "Download CSV template", exact: true })).toBeHidden();
    await expect(creation.getByRole("heading", { name: "No questions yet", exact: true })).toBeVisible();
    const environment = creation.getByRole("group", { name: "Evaluation environment settings", exact: true });
    const questions = creation.getByRole("region", { name: "Questions", exact: true });
    await expectVerticalGap(environment, questions, 32);
    await addFirstManualQuestion(page, "Who is on call for support?", "Check the support schedule.");
    await expect(creation.getByRole("button", { name: "Who is on call for support?", exact: true })).toBeVisible();
    await expect(creation.getByRole("heading", { name: "Questions", exact: true })).toBeFocused();
    await creation.getByRole("button", { name: "Save question set", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Support review", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Run evaluation", exact: true }).click();
    await expect(page.getByRole("button", { name: "Remove Support review", exact: true })).toBeVisible();
  });
});

test("local/lab.evals.question-sets.manage", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry);
  await page.getByRole("tab", { name: "Question sets", exact: true }).click();
  const launcher = page.getByRole("button", { name: "New question set", exact: true });
  await launcher.press("Enter");
  const creation = page.getByRole("main", { name: "New question set", exact: true });
  await expect(creation.getByRole("heading", { name: "New question set", exact: true })).toBeFocused();
  await expect(page.getByRole("tablist", { name: "Evaluation sections" })).toBeHidden();
  await expect(page.getByRole("table", { name: "Question sets", exact: true })).toBeHidden();
  await expect(page.getByRole("navigation", { name: "Agent Lab pages" })).toBeHidden();
  await expect(creation.getByRole("button", { name: "Save question set", exact: true })).toBeInViewport();
  const workspace = await page.locator(".agents-outer-work").boundingBox();
  expect(await creation.boundingBox()).toEqual(workspace);
  await expect(page.getByRole("dialog", { name: "New question set" })).toHaveCount(0);
  await creation.getByRole("button", { name: "Close question set creation" }).click();
  await expect(launcher).toBeFocused();
  await launcher.click();
  await page.getByRole("textbox", { name: "Name", exact: true }).fill("Review readiness");
  await addFirstManualQuestion(page, "Where is the checklist?", "In the handbook.");
  await page.getByRole("button", { name: "Save question set" }).click();
  const set = page.getByRole("link", { name: "Review readiness", exact: true });
  const main = page.getByRole("main", { name: "Review readiness", exact: true });
  const breadcrumb = page.getByRole("navigation", { name: "Breadcrumb", exact: true });
  await expect(page.getByRole("heading", { name: "Review readiness", level: 1 })).toBeVisible();
  await expect(page.getByRole("tablist", { name: "Evaluation sections" })).toBeHidden();
  const questions = main.getByRole("table", { name: "Question turns" });
  const setEnvironment = main.getByRole("combobox", { name: "Question set environment", exact: true });
  const addQuestions = main.getByRole("button", { name: "Add questions", exact: true });
  const search = main.getByRole("searchbox", { name: "Search questions", exact: true });
  const section = main.getByRole("region", { name: "Questions", exact: true });
  await expect(setEnvironment).toBeVisible();
  await expect(section.getByRole("heading", { name: "Questions", exact: true })).toBeVisible();
  await expect(section.getByRole("button", { name: "Add questions", exact: true })).toBeVisible();
  expect((await addQuestions.boundingBox())!.y).toBeLessThan((await setEnvironment.boundingBox())!.y);
  expect((await setEnvironment.boundingBox())!.y).toBeLessThan((await search.boundingBox())!.y);
  await expect(main.getByRole("textbox", { name: "Name", exact: true })).toHaveCount(0);
  await search.fill("billing");
  await expect(main.getByRole("heading", { name: "No matching questions", exact: true })).toBeVisible();
  await expect(main.getByRole("button", { name: "Clear filters", exact: true })).toBeHidden();
  await main.getByRole("button", { name: "Clear search", exact: true }).click();
  await expect(questions.getByRole("button", { name: "Where is the checklist?", exact: true })).toBeVisible();
  await search.fill("checklist");
  const more = setActionTrigger(setHeader(page));
  await more.hover();
  const menuBox = await more.boundingBox();
  const runBox = await setHeader(page).getByRole("button", { name: "Run evaluation" }).boundingBox();
  expect(runBox!.x - menuBox!.x - menuBox!.width).toBeGreaterThanOrEqual(8);
  await chooseSetAction(setHeader(page), "See info");
  const info = page.getByRole("dialog", { name: "Question set info", exact: true });
  await expect(info.getByRole("definition")).toHaveText("You");
  await expect(info).toHaveCSS("width", "576px");
  await page.keyboard.press("Escape");
  await expect(info).toBeHidden();
  await expect(setActionTrigger(setHeader(page))).toBeFocused();
  await expect(search).toHaveValue("checklist");
  await expect(questions.getByRole("columnheader")).toHaveText([
    "Turn", "Question", "Expected answer", "Environment", "Required tools", "Forbidden tools",
  ]);
  const first = questions.getByRole("button", { name: "Where is the checklist?", exact: true });
  await expect(first).toBeVisible();
  await questions.getByRole("cell", { name: "In the handbook.", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "Question 1", exact: true });
  const content = settings.getByRole("region", { name: "Question and answer" });
  await expect(content.getByRole("heading", { name: "Question and answer" })).toBeVisible();
  await expect(content.getByRole("textbox", { name: "Question", exact: true })).toHaveValue("Where is the checklist?");
  const environment = settings.getByRole("region", { name: "Evaluation environment" });
  await expect(environment.getByRole("combobox", { name: "Environment", exact: true })).toBeVisible();
  await expect(settings.getByRole("button", { name: /Add question|Add follow-up/ })).toHaveCount(0);
  await settings.getByRole("textbox", { name: "Expected answer", exact: true }).fill("In the support handbook.");
  await clickSettledClose(settings.getByRole("button", { name: "Close question settings" }));
  await expect(questions.getByRole("cell", { name: "In the support handbook.", exact: true })).toBeVisible();
  await first.click();
  const tools = settings.getByRole("region", { name: "Tool expectations" });
  await expect(tools.getByRole("heading", { name: "Tool expectations", exact: true })).toBeVisible();
  await expect(tools.locator("acorn-disclosure")).toHaveCount(0);
  await tools.getByRole("textbox", { name: "Expected tools for turn 1" }).fill("handbook_search");
  await tools.getByRole("textbox", { name: "Forbidden tools for turn 1" }).fill("send_email\ncreate_ticket");
  await page.keyboard.press("Escape");
  await expect(settings).toBeHidden();
  const firstRow = questions.getByRole("row").filter({ has: page.getByRole("button", { name: "Where is the checklist?", exact: true }) });
  await expect(firstRow.getByRole("cell")).toHaveText([
    "1", "In the support handbook.", "—", "1", "2",
  ]);

  await addQuestions.click();
  await page.getByRole("menuitem", { name: "Add follow-up", exact: true }).click();
  await page.getByRole("menuitem", { name: "Where is the checklist?", exact: true }).click();
  const followUp = page.getByRole("dialog", { name: "Follow-up 1 for question 1", exact: true });
  await expect(followUp.getByText("Applies to every turn in this question.", { exact: true })).toBeVisible();
  await followUp.getByRole("textbox", { name: "Question", exact: true }).fill("Who keeps it up to date?");
  await followUp.getByRole("textbox", { name: "Expected answer", exact: true }).fill("The support lead.");
  await page.keyboard.press("Escape");
  await expect(followUp).toBeHidden();
  await expect(addQuestions).toBeFocused();
  await addQuestions.click();
  await page.getByRole("menuitem", { name: "Add question", exact: true }).click();
  const second = page.getByRole("dialog", { name: "Question 2", exact: true });
  for (const [label, example] of [
    ["Question", "e.g. Where is the onboarding checklist?"],
    ["Expected answer", "e.g. It’s in the employee handbook."],
    ["Expected tools for turn 1", "e.g. load_wiki"],
    ["Forbidden tools for turn 1", "e.g. send_email"],
  ]) {
    const field = second.getByRole("textbox", { name: label, exact: true });
    await expect(field).toBeEmpty();
    await expect(field).toHaveAttribute("placeholder", example);
  }
  await second.getByRole("textbox", { name: "Question", exact: true }).fill("When should I review it?");
  await second.getByRole("textbox", { name: "Expected answer", exact: true }).fill("Before taking the first support shift.");
  await page.keyboard.press("Escape");
  await setEnvironment.click();
  await page.getByRole("option", { name: "Support handbook", exact: true }).click();
  await expect(firstRow.getByRole("cell", { name: "Support handbook", exact: true })).toBeVisible();
  await main.getByRole("button", { name: "Save question set", exact: true }).click();
  await expect(main.getByRole("status").filter({ hasText: "Question set saved." })).toBeVisible();
  await breadcrumb.getByRole("link", { name: "Question sets", exact: true }).click();
  await set.click();
  await expect(questions.getByRole("cell", { name: "The support lead.", exact: true })).toBeVisible();
  await expect(questions.getByRole("cell", { name: "Before taking the first support shift.", exact: true })).toBeVisible();
  await breadcrumb.getByRole("link", { name: "Question sets", exact: true }).click();
  await page.getByRole("link", { name: "Shared policies", exact: true }).click();
  await chooseSetAction(setHeader(page), "See info");
  await expect(page.getByText("Read-only question set")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Save question set" })).toHaveCount(0);
});

test("local/lab.evals.run.setup", async ({ page }) => {
  await page.goto(entry);
  const search = page.getByRole("searchbox", { name: "Search runs" });
  await search.fill("onboarding");
  const launcher = page.getByRole("button", { name: "New evaluation", exact: true });
  await launcher.press("Enter");
  const wizard = page.getByRole("form", { name: "New evaluation", exact: true });
  await expect(page.getByRole("heading", { name: "New evaluation", level: 1, exact: true })).toBeFocused();
  await expect(wizard.locator("[data-acorn-settings-card]")).toHaveCount(4);
  const summary = headroomRail(page);
  await expect(headroomValue(page, "Shared remaining")).toHaveText("$72.50");
  await expect(headroomValue(page, "Personal remaining")).toHaveText("$18.00");
  await expect(summary.getByRole("term")).toHaveText(["Shared remaining", "Personal remaining"]);
  await expect(page.getByRole("tablist", { name: "Evaluation sections" })).toBeHidden();
  await expect(search).toBeHidden();
  const run = wizard.getByRole("button", { name: "Run evaluation", exact: true });
  const cancel = wizard.getByRole("button", { name: "Cancel", exact: true });
  await expect(run).toBeDisabled();
  const agent = wizard.getByRole("combobox", { name: "Agent under test", exact: true });
  const candidateSettings = wizard.getByRole("group", { name: "Candidates", exact: true });
  const candidate = candidateSettings.getByRole("list", { name: "Candidates", exact: true });
  const label = candidate.getByText("Model not selected", { exact: true });
  const judge = wizard.getByRole("region", { name: "Judge settings", exact: true });
  const limits = wizard.getByRole("region", { name: "Run limits", exact: true });
  const judgePicker = judge.getByRole("button", { name: /^Model and reasoning/ });
  const agentLabel = wizard.locator("acorn-form-field label").filter({ hasText: "Agent under test" });
  const cap = limits.getByRole("switch", { name: "Limit run cost", exact: true });
  const cost = limits.getByRole("textbox", { name: "Maximum cost (USD)", exact: true });
  await expect(cap).not.toBeChecked();
  await expect(cost).toBeHidden();
  await cap.press("Space");
  await expect(cap).toBeFocused();
  await expect(cost).toHaveAttribute("placeholder", "e.g. 2.00");
  await expect(cost).toHaveValue("");
  await expect(cost).toHaveAttribute("required", "");
  await expectMatchingStyle(limits.getByText("Limit run cost", { exact: true }), agentLabel, ["font-size", "font-weight", "line-height"]);
  const questionField = wizard.getByRole("region", { name: "Questions", exact: true }).locator("acorn-combobox");
  const fieldRows = [
    [wizard.getByText("Agent under test", { exact: true }), agent],
    [wizard.getByText("Question sets", { exact: true }), questionField],
    [judge.locator("label"), judgePicker],
    [limits.getByText("Maximum cost (USD)", { exact: true }), cost],
  ] as const;
  for (const width of [1280, 360]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(agent).toHaveText("Choose an agent");
    await expect(candidateSettings).toBeVisible();
    await expect(label).toBeVisible();
    await expect(label).toHaveCSS("font-weight", "400");
    await expect(judgePicker).toHaveAccessibleName(/^Model and reasoning.*Default judge/);
    await expectMatchingStyle(judge.locator("label"), agentLabel, ["font-size", "font-weight", "line-height"]);
    await expectMatchingStyle(judgePicker, agent, ["font-size", "height", "border-radius", "box-shadow"]);
    await expect.poll(async () => {
      const title = await page.getByRole("heading", { name: "New evaluation", level: 1 }).boundingBox();
      const sections = await wizard.locator("acorn-content-section[body-surface=framed]").evaluateAll(cards =>
        cards.map(card => {
          const heading = card.querySelector("h2")?.getBoundingClientRect();
          const frame = card.shadowRoot?.querySelector(".body")?.getBoundingClientRect();
          return heading && frame && { top: heading.top, bottom: frame.bottom, headingGap: frame.top - heading.bottom };
        }),
      );
      return !!title && sections.length === 4 && sections.every((section, index) => {
        const previousBottom = index === 0 ? title.y + title.height : sections[index - 1]?.bottom;
        return !!section && previousBottom !== undefined && section.headingGap > 0
          && section.top - previousBottom >= 2 * section.headingGap;
      });
    }).toBe(true);
    for (const [fieldLabel, control] of fieldRows) {
      await expect.poll(async () => {
        const [labelBox, controlBox] = await Promise.all([fieldLabel.boundingBox(), control.boundingBox()]);
        if (!labelBox || !controlBox) return false;
        return width === 1280
          ? controlBox.x >= labelBox.x + labelBox.width && controlBox.y < labelBox.y + labelBox.height
          : controlBox.y >= labelBox.y + labelBox.height;
      }).toBe(true);
    }
    if (width === 1280) {
      await expect.poll(async () => {
        const controls = await Promise.all(fieldRows.map(([, control]) => control.boundingBox()));
        const edges = controls.flatMap(box => box ? box.x + box.width : []);
        return edges.length === controls.length && Math.max(...edges) - Math.min(...edges) <= 1;
      }).toBe(true);
    }
    expect((await label.boundingBox())!.height).toBeLessThanOrEqual(40);
    await expect.poll(() => wizard.evaluate(form => form.scrollWidth <= form.clientWidth + 1)).toBe(true);
    if (width === 1280) {
      await candidateSettings.scrollIntoViewIfNeeded();
      const summaryBefore = await summary.boundingBox();
      await expect(summary).toBeInViewport();
      await cost.scrollIntoViewIfNeeded();
      await expect(cost).toBeInViewport();
      expect(await summary.boundingBox()).toEqual(summaryBefore);
    } else {
      await expect(wizard.getByRole("complementary", { name: "Monthly budget remaining", exact: true })).toHaveCount(1);
      await cancel.scrollIntoViewIfNeeded();
      await expect(run).toBeInViewport();
      const limitsBox = (await limits.boundingBox())!;
      const summaryBox = (await summary.boundingBox())!;
      expect(summaryBox.y).toBeGreaterThanOrEqual(limitsBox.y + limitsBox.height);
      expect((await cancel.boundingBox())!.y).toBeGreaterThanOrEqual(summaryBox.y + summaryBox.height);
      expect((await run.boundingBox())!.y).toBeGreaterThanOrEqual(summaryBox.y + summaryBox.height);
    }
    const stacked = await summary.locator("dl > div").evaluateAll(rows => rows.every(row => {
      const label = row.querySelector("dt")!.getBoundingClientRect();
      const value = row.querySelector("dd")!.getBoundingClientRect();
      return label.x === value.x && value.top >= label.bottom;
    }));
    expect(stacked).toBe(true);
  }
  await expect(judge.locator("acorn-disclosure")).toHaveCount(0);
  await cap.uncheck();
  await cancel.click();
  await expect(launcher).toBeFocused();
  await expect(search).toHaveValue("onboarding");
  await page.setViewportSize({ width: 1280, height: 900 });
  await launcher.click();
  const set = wizard.getByRole("button", { name: "Remove Onboarding essentials", exact: true });
  await expect(run).toBeDisabled();
  await chooseSupportAgent(page, wizard);
  await expect(run).toBeDisabled();
  await chooseCandidateSettings(page, wizard, "GPT-5.4", "Low");
  await expect(run).toBeDisabled();
  await selectQuestionSet(page, "Onboarding essentials");
  await expect(wizard.getByText(/attempts? and \d+ judgments?/)).toHaveCount(0);
  await expect(run).toBeEnabled();
  await cap.check();
  await expect(run).toBeDisabled();
  await cost.fill("0");
  await expect(cost).toHaveAccessibleDescription(/Enter an amount above/);
  await expect(run).toBeDisabled();
  await cost.fill("2.00");
  await expect(run).toBeEnabled();
  await cap.uncheck();
  await expect(cost).toBeHidden();
  await expect(run).toBeEnabled();
  await cap.check();
  await expect(cost).toHaveValue("2.00");
  await cap.uncheck();
  await expect(judgePicker).toHaveAccessibleName(/^Model and reasoning.*GPT-5\.4 Mini.*default/);
  await judgePicker.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name: "GPT-5.4 Mini", exact: true }).click();
  await expect(judgePicker).toHaveAccessibleName(/GPT-5\.4 Mini/);
  await expect(run).toBeDisabled();
  await judgePicker.click();
  await page.getByRole("menuitem", { name: "Effort: Choose", exact: true }).click();
  await expect(page.getByRole("menuitemradio", { name: /^Model default$/i })).toHaveCount(0);
  await page.getByRole("menuitemradio", { name: "Medium", exact: true }).click();
  await expect(judgePicker).toContainText("Medium");
  await expectModelValuesInsideTrigger(judgePicker);
  await page.setViewportSize({ width: 320, height: 900 });
  await expectModelValuesInsideTrigger(judgePicker);
  await page.setViewportSize({ width: 1280, height: 900 });
  await cancel.click();
  const confirmation = page.getByRole("dialog", { name: "Discard this evaluation setup?" });
  await confirmation.getByRole("button", { name: "Keep editing" }).click();
  await expect(cancel).toBeFocused();
  await expect(set).toBeVisible();
  await run.click();
  await expect(page).toHaveURL(/run=demo-/);
  await expect(page.getByRole("heading", { name: "Onboarding essentials", level: 1, exact: true })).toBeVisible();
  await page.getByRole("tab", { name: "Run details", exact: true }).click();
  const runDetails = page.getByRole("tabpanel", { name: "Run details", exact: true });
  await expect(runDetails.getByRole("definition").filter({ hasText: "Onboarding essentials" })).toBeVisible();
  const runJudge = runDetails.getByRole("definition").filter({ has: page.locator('acorn-model-chip[model="openai/gpt-5.4-mini"]') });
  await expect(runJudge.locator('acorn-model-chip[model="openai/gpt-5.4-mini"]')).toHaveText("GPT-5.4 Mini");
  await expect(runJudge.getByText("Medium", { exact: true })).toBeVisible();
});

test("evaluation candidates use the same managed rows for one or many and edit through one model picker", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(entry);
  await page.getByRole("button", { name: "New evaluation", exact: true }).click();
  const wizard = page.getByRole("form", { name: "New evaluation", exact: true });
  const add = wizard.getByRole("button", { name: "Add candidate", exact: true });
  const run = wizard.getByRole("button", { name: "Run evaluation", exact: true });
  const list = wizard.getByRole("list", { name: "Candidates", exact: true });
  await selectQuestionSet(page, "Onboarding essentials");
  await chooseSupportAgent(page, wizard);
  await expect(run).toBeDisabled();
  await expect(list.getByRole("listitem")).toHaveCount(1);
  await expect(list.getByText("Model not selected", { exact: true })).toBeVisible();
  expect((await add.boundingBox())!.y).toBeGreaterThan((await list.boundingBox())!.y);
  const editFirst = list.getByRole("button", { name: "Edit Model not selected", exact: true });
  const removeFirst = list.getByRole("button", { name: "Remove Model not selected", exact: true });
  await expect(add).toHaveText("Add candidate");
  for (const button of [editFirst, removeFirst]) {
    await expect(button).toHaveText("");
    await expect(button.locator('svg[data-acorn-button-icon="start"][aria-hidden="true"]')).toBeVisible();
  }
  await editFirst.press("Enter");
  const firstEditor = list.getByRole("region", { name: "Edit Model not selected", exact: true });
  const firstModel = firstEditor.getByRole("button", { name: /^Model/ });
  await expect(firstModel).toBeFocused();
  await expect(firstModel).toHaveAccessibleName(/^Model.*Choose model/);
  const settingsAgent = wizard.getByRole("combobox", { name: "Agent under test", exact: true });
  const settingsAgentLabel = wizard.locator("acorn-form-field label").filter({ hasText: "Agent under test" });
  await expectMatchingStyle(firstEditor.locator("label"), settingsAgentLabel, ["font-size", "font-weight", "line-height"]);
  await expectMatchingStyle(firstModel, settingsAgent, ["font-size", "height", "border-radius", "box-shadow"]);
  await firstModel.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name: "GPT-5.4", exact: true }).click();
  await firstModel.click();
  await page.getByRole("menuitem", { name: /^Effort:/ }).click();
  await page.getByRole("menuitemradio", { name: "Medium", exact: true }).click();
  await expect(firstModel).toContainText("Medium");
  await expectModelValuesInsideTrigger(firstModel);
  await firstEditor.getByRole("button", { name: "Apply candidate", exact: true }).click();
  await expect(list.getByRole("button", { name: "Edit GPT-5.4 · Medium", exact: true })).toBeFocused();
  await expect(list.getByText("GPT-5.4 · Medium", { exact: true })).toBeVisible();
  await add.press("Enter");
  const newEditor = list.getByRole("region", { name: "Edit Model not selected", exact: true });
  const newModel = newEditor.getByRole("button", { name: /^Model/ });
  const applyNew = newEditor.getByRole("button", { name: "Apply candidate", exact: true });
  await expect(newModel).toBeFocused();
  await expect(run).toBeDisabled();
  await expect(applyNew).toBeDisabled();
  await newEditor.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(add).toBeFocused();
  await expect(list.getByRole("listitem")).toHaveCount(1);
  await expect(run).toBeEnabled();

  await add.click();
  await newModel.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name: "Claude Haiku 4.5", exact: true }).click();
  await expect(applyNew).toBeEnabled();
  await applyNew.click();
  const edit = list.getByRole("button", { name: "Edit Claude Haiku 4.5 · Off", exact: true });
  await expect(edit).toBeFocused();
  await expect(list.getByText("Claude Haiku 4.5 · Off", { exact: true })).toBeVisible();
  await expect(list.getByText(/^Candidate \d+$/)).toHaveCount(0);
  await expect(run).toBeEnabled();
  expect(await wizard.evaluate(form => form.scrollWidth <= form.clientWidth + 1)).toBe(true);

  await edit.click();
  const editor = list.getByRole("region", { name: "Edit Claude Haiku 4.5 · Off", exact: true });
  const model = editor.getByRole("button", { name: /^Model/ });
  await model.click();
  await page.getByRole("menuitem", { name: /^Model:/ }).click();
  await page.getByRole("menuitemradio", { name: "GPT-5.4 Mini", exact: true }).click();
  await expect(editor.getByRole("button", { name: "Apply candidate", exact: true })).toBeDisabled();
  await model.press("Escape");
  await expect(edit).toBeFocused();
  await expect(list.getByText("Claude Haiku 4.5 · Off", { exact: true })).toBeVisible();
  await list.getByRole("button", { name: "Remove GPT-5.4 · Medium", exact: true }).click();
  await expect(list.getByRole("listitem")).toHaveCount(1);
  await expect(list.getByText("Claude Haiku 4.5 · Off", { exact: true })).toBeVisible();
  await expect(run).toBeEnabled();
  await list.getByRole("button", { name: "Remove Claude Haiku 4.5 · Off", exact: true }).click();
  await expect(add).toBeFocused();
  await expect(list).toBeHidden();
  await expect(wizard.getByText("Add at least one candidate to run the evaluation.", { exact: true })).toBeVisible();
  await expect(run).toBeDisabled();
  await expect(run).toHaveAccessibleDescription("Add at least one candidate to run the evaluation.");
  await add.click();
  await expect(newModel).toBeFocused();
});

test("Run selected returns to the same question sets and discards wizard edits", async ({ page }) => {
  await page.goto(entry);
  await page.getByRole("tab", { name: "Question sets", exact: true }).click();
  const selected = page.getByRole("checkbox", { name: "Select Onboarding essentials", exact: true });
  await selected.check();
  const launcher = page.getByRole("button", { name: "Run selected (1)", exact: true });
  await launcher.click();
  const wizard = page.getByRole("form", { name: "New evaluation" });
  await expect(wizard.getByRole("button", { name: "Remove Onboarding essentials", exact: true })).toBeVisible();
  await expect(wizard.getByRole("combobox", { name: "Agent under test" })).toHaveText("Choose an agent");
  await expect(wizard.getByText("Model not selected", { exact: true })).toBeVisible();
  await expect(wizard.getByRole("button", { name: /^Model and reasoning.*Default judge/ })).toBeVisible();
  await selectQuestionSet(page, "Shared policies");
  await page.getByRole("link", { name: "Experiments", exact: true }).click();
  const discard = page.getByRole("dialog", { name: "Discard this evaluation setup?" });
  await discard.getByRole("button", { name: "Keep editing", exact: true }).click();
  await wizard.getByRole("button", { name: "+1 more selected option", exact: true }).click();
  await expect(page.getByRole("option", { name: "Shared policies", exact: true })).toHaveAttribute("aria-selected", "true");
  await wizardQuestionSets(page).press("Escape");
  await wizard.getByRole("button", { name: "Cancel", exact: true }).click();
  await discard.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(launcher).toBeFocused();
  await expect(selected).toBeChecked();
  await expect(page.getByRole("checkbox", { name: "Select Shared policies", exact: true })).not.toBeChecked();
  await launcher.click();
  await selectQuestionSet(page, "Shared policies");
  await page.getByRole("link", { name: "Evaluations", exact: true }).click();
  await discard.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(wizard).toBeHidden();
  await expect(page.getByRole("button", { name: "New evaluation", exact: true })).toBeVisible();
});

test("local/lab.evals.run.lifecycle", async ({ page }) => {
  await page.goto(entry + "?run=demo-queued");
  await page.getByRole("tab", { name: "Run details", exact: true }).click();
  const runDetails = page.getByRole("tabpanel", { name: "Run details", exact: true });
  await expect(runDetails.getByText("$2.00 budget", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Cancel run" }).click();
  await page.getByRole("button", { name: "Keep running" }).click();
  await expect(page.getByRole("button", { name: "Cancel run", exact: true })).toBeEnabled();
  await page.getByRole("button", { name: "Cancel run", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Cancel run" }).click();
  await expect(page.getByRole("button", { name: "Cancel run", exact: true })).toHaveCount(0);
  await page.goto(entry + "?run=demo-onboarding");
  const runActions = page.getByRole("button", { name: "Run actions", exact: true });
  await runActions.click();
  await page.getByRole("menuitem", { name: "Set up a repeat run", exact: true }).click();
  const wizard = page.getByRole("form", { name: "Set up a repeat run", exact: true });
  await expect(page.getByRole("heading", { name: "Set up a repeat run", level: 1, exact: true })).toBeFocused();
  await expect(wizard.getByText(/^Saved questions from this run/)).toBeVisible();
  await expect(headroomRail(page).getByRole("term")).toHaveText(["Shared remaining", "Personal remaining"]);
  await expect(wizard.getByRole("switch", { name: "Limit run cost", exact: true })).toBeChecked();
  await expect(wizard.getByRole("textbox", { name: "Maximum cost (USD)", exact: true })).toHaveValue("2.00");
  await expect(page.getByRole("tablist", { name: "Evaluation run sections" })).toBeHidden();
  await expect(wizard.getByRole("combobox", { name: "Agent under test" })).toHaveText("Support agent");
  await expect(wizard.getByRole("button", { name: /^Model and reasoning.*GPT-5.4 Mini/ })).toBeVisible();
  await expect(wizard.getByText("GPT-5.4 · Low", { exact: true })).toBeVisible();
  await expect(wizard.getByText("Claude Haiku 4.5 · Choose reasoning", { exact: true })).toBeVisible();
  await expect(wizard.getByRole("button", { name: "Run evaluation", exact: true })).toBeDisabled();
  await wizard.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page).toHaveURL(/run=demo-onboarding/);
  await expect(runActions).toBeFocused();
});

test("local/lab.evals.results.compare opens the chart explanation from the Model performance heading", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding");
  const chart = page.getByRole("region", { name: "Model performance", exact: true });
  const header = chart.locator('[slot="heading"]');
  const info = header.getByRole("button", { name: "Show chart explanation", exact: true });
  const dialog = chart.getByRole("dialog", { name: "About model performance", exact: true });
  const explanation = chart.getByText("Judged accuracy is the share of scored attempts that passed.", { exact: false });
  await expect(info).toBeVisible();
  await expect(page.getByText(/click a row to inspect|select a point or use the arrow keys|use the arrow keys to move/i)).toHaveCount(0);
  await expect(explanation).toHaveCount(1);
  await expect(explanation).toBeHidden();
  await info.press("Enter");
  await expect(dialog).toContainText("Colored points are on the frontier or have the highest judged accuracy or cost.");
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(info).toBeFocused();

  await chart.getByRole("tab", { name: "Latency", exact: true }).click();
  await info.click();
  await expect(dialog).toContainText("Colored points are on the frontier or have the highest judged accuracy or latency p50.");
  await expect(dialog).toBeVisible();
});

test("Model performance keeps the measures inline and opens chart settings on demand", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding");
  const chart = page.getByRole("region", { name: "Model performance", exact: true });
  const legend = chart.getByRole("group", { name: "Chart legend", exact: true });
  const anthropic = legend.getByRole("list", { name: "Anthropic", exact: true });
  const openai = legend.getByRole("list", { name: "OpenAI", exact: true });
  await expect(anthropic.getByRole("listitem")).toHaveText("Claude Haiku 4.5");
  await expect(openai.getByRole("listitem")).toHaveText("GPT-5.4 · Low");
  expect((await openai.boundingBox())!.x).toBeGreaterThan((await anthropic.boundingBox())!.x);
  const model = openai.getByText("GPT-5.4 · Low", { exact: true });
  const reasoning = legend.getByRole("group", { name: "Reasoning", exact: true });
  const description = reasoning.getByText("Low reasoning", { exact: true });
  await expect(description).not.toHaveCSS("color", await model.evaluate(el => getComputedStyle(el).color));
  await expectMatchingStyle(reasoning.locator('[data-app-icon="chart.marker.square"]'), description, ["color"]);
  await expect(chart.locator('[data-chart-mark="line"]')).toHaveCSS("stroke-dasharray", "none");
  await expect(chart.locator("[data-chart-annotations] line")).toHaveCSS("stroke-dasharray", "4px, 3px");
  await expect(legend.getByText("Frontier", { exact: true })).toBeVisible();
  const measures = chart.getByRole("tablist", { name: "Judged accuracy against", exact: true });
  await expect(measures.getByRole("tab")).toHaveText(["Cost", "Latency", "Tokens"]);
  const labelBounds = (await chart.getByText("Judged accuracy against", { exact: true }).boundingBox())!;
  const tabsBounds = (await measures.boundingBox())!;
  const targetButton = chart.getByRole("button", { name: "Edit accuracy target 100%", exact: true });
  const cost = measures.getByRole("tab", { name: "Cost", exact: true });
  const tokens = measures.getByRole("tab", { name: "Tokens", exact: true });
  await cost.hover();
  expect((await cost.boundingBox())!.x - (labelBounds.x + labelBounds.width)).toBeGreaterThanOrEqual(4);
  await tokens.hover();
  const last = (await tokens.boundingBox())!;
  expect((await targetButton.boundingBox())!.x - (last.x + last.width)).toBeGreaterThanOrEqual(4);
  expect(tabsBounds.y + tabsBounds.height / 2).toBeCloseTo(labelBounds.y + labelBounds.height / 2, 0);
  const latency = measures.getByRole("tab", { name: "Latency", exact: true });
  await cost.press("ArrowRight");
  await expect(latency).toBeFocused();
  await latency.press("Enter");
  await expect(latency).toHaveAttribute("aria-selected", "true");
  await expect(chart.getByRole("tabpanel", { name: "Latency", exact: true })).toBeVisible();
  await cost.click();

  const optionsButton = chart.locator('[slot="actions"]').getByRole("button", { name: "Chart options", exact: true });
  const options = chart.getByRole("dialog", { name: "Chart options", exact: true });
  const logScale = options.getByRole("checkbox", { name: "Log scale", exact: true });
  const showLabels = options.getByRole("checkbox", { name: "Show labels", exact: true });
  const chartHost = chart.locator("acorn-chart");
  const pointLabel = chartHost.locator("svg text").filter({ hasText: "GPT-5.4 · Low" });
  await expect(chart.getByRole("checkbox", { name: /Log scale|Show labels/ })).toHaveCount(0);
  await optionsButton.press("Enter");
  await expect(logScale).toBeChecked();
  await expect(showLabels).not.toBeChecked();
  await logScale.uncheck();
  await showLabels.check();
  await expect.poll(() => chartHost.evaluate(element => (element as HTMLElement & {
    config: { logarithmic: { coordinate: boolean } };
  }).config.logarithmic.coordinate)).toBe(false);
  await expect(pointLabel).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(options).toBeHidden();
  await expect(optionsButton).toBeFocused();

  await page.setViewportSize({ width: 390, height: 844 });
  const wrappedTabs = (await measures.boundingBox())!;
  const wrappedLabel = (await chart.getByText("Judged accuracy against", { exact: true }).boundingBox())!;
  expect(wrappedTabs.y - (wrappedLabel.y + wrappedLabel.height)).toBeGreaterThanOrEqual(4);
  expect((await targetButton.boundingBox())!.y - (wrappedTabs.y + wrappedTabs.height)).toBeGreaterThanOrEqual(4);
  const targetEditor = chart.getByRole("dialog", { name: "Accuracy target", exact: true });
  const slider = targetEditor.getByRole("slider", { name: /^Accuracy target/ });
  await expect(chart.getByRole("slider")).toHaveCount(0);
  await targetButton.click();
  await expect(slider).toHaveValue("100");
  await slider.press("Home");
  await expect(slider).toHaveValue("0");
  await slider.press("Escape");
  await expect(targetEditor).toBeHidden();
  await expect(targetButton).toBeFocused();
  await targetButton.press("Enter");
  await expect(slider).toHaveValue("100");
  const editorBounds = (await targetEditor.boundingBox())!;
  expect(editorBounds.x).toBeGreaterThanOrEqual(0);
  expect(editorBounds.x + editorBounds.width).toBeLessThanOrEqual(390);
});

test("local/lab.evals.results.compare", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding&answer=answer-2&questionView=checks&keep=yes");
  const groupedAnswer = answerPanel(page, "What should I do on my first day?");
  await expect(groupedAnswer.getByText("Consult the onboarding guide.")).toBeVisible();
  await expect(page.getByRole("table", { name: "Question results" })).toBeVisible();
  await expect.poll(() => groupedAnswer.evaluate(panel => {
    const split = panel.closest("acorn-split-layout")!;
    return Math.round(100 * panel.clientWidth / split.clientWidth);
  })).toBe(40);
  await page.keyboard.press("Escape");
  await expect(groupedAnswer).toBeHidden();
  await expect(page.getByRole("heading", { name: "Support onboarding", level: 1, exact: true })).toBeVisible();
  const tabs = page.getByRole("tablist", { name: "Evaluation run sections" });
  const overview = tabs.getByRole("tab", { name: "Overview" });
  const questions = tabs.getByRole("tab", { name: "Questions" });
  await expect(questions).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("table", { name: "Candidate comparison" })).toBeHidden();
  await questions.press("ArrowLeft");
  await expect(overview).toBeFocused();
  await overview.press("Enter");
  await expect(overview).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("region", { name: "Question results" })).toBeHidden();
  await expect(page.locator('[data-composition-type="report"]').getByRole("table", { name: "Candidate comparison" })).toBeVisible();
  const chartCard = page.getByRole("region", { name: "Model performance", exact: true }).and(page.locator("acorn-report-card"));
  await expect(chartCard).toHaveCount(1);
  await chartCard.getByRole("button", { name: "Edit accuracy target 100%", exact: true }).click();
  const targetEditor = chartCard.getByRole("dialog", { name: "Accuracy target", exact: true });
  const targetSlider = targetEditor.getByRole("slider", { name: /^Accuracy target/ });
  await expect(targetSlider).toHaveValue("100");
  await targetSlider.press("PageDown");
  await targetSlider.press("PageDown");
  await expect(targetSlider).toHaveValue("80");
  await expect(chartCard.getByRole("button", { name: "Edit accuracy target 100%", exact: true })).toBeVisible();
  await targetEditor.getByRole("button", { name: "Save", exact: true }).click();
  await expect(targetEditor).toBeHidden();
  await expect(chartCard.getByRole("button", { name: "Edit accuracy target 80%", exact: true })).toBeFocused();
  const trophy = chartCard.getByRole("button", { name: /^Best at target: GPT-5\.4/ });
  const award = page.getByRole("dialog", { name: "Best at target", exact: true });
  await trophy.hover();
  await expect(award.getByText("GPT-5.4 · Low", { exact: true })).toBeVisible();
  await trophy.click();
  await page.keyboard.press("Escape");
  await expect(award).toBeHidden();
  await expect(trophy).toBeFocused();
  const legend = page.getByRole("group", { name: "Chart legend", exact: true });
  await expect(legend.getByText("GPT-5.4 · Low", { exact: true })).toBeVisible();
  const markerLegend = legend.getByRole("group", { name: "Reasoning", exact: true });
  await expect(markerLegend.getByText("Low reasoning", { exact: true })).toBeVisible();
  await expect(markerLegend.getByText("No explicit effort", { exact: true })).toBeVisible();
  const plot = chartCard.getByRole("figure");
  const candidatePanel = page.getByRole("region", { name: "GPT-5.4 · Low", exact: true });
  const candidateTrophy = candidatePanel.locator("acorn-badge").filter({ hasText: "Best at target" });
  for (const [axis, heading, value] of [
    ["Cost", "Judged accuracy against cost per attempt", "$0.02"],
    ["Latency", "Judged accuracy against latency p50", "3.2 s"],
    ["Tokens", "Judged accuracy against tokens per attempt", "189"],
  ]) {
    await chartCard.getByRole("tab", { name: axis, exact: true }).click();
    await expect(chartCard.getByRole("heading", { name: heading, exact: true })).toHaveCount(0);
    await expect(chartCard.getByRole("figure", { name: heading + " by candidate", exact: true })).toBeVisible();
    await expect(trophy).toBeVisible();
    await expect(candidateTrophy.locator('[data-app-icon="chart.best-at-target"]')).toBeVisible();
    await expect(chartCard.locator('[data-chart-mark="scatter"][data-chart-marker-shape="circle"]')).toHaveCount(1);
    await expect(chartCard.locator('[data-chart-mark="scatter"][data-chart-marker-shape="square"]')).toHaveCount(1);
    const axisTitle = axis === "Latency" ? "Latency p50" : `${axis} per attempt`;
    await expect(plot.locator("svg text").filter({ hasText: axisTitle })).toBeVisible();
    await plot.press("Home");
    const tooltip = chartCard.locator(".tooltip");
    await expect(tooltip.locator(":scope > strong")).toHaveText("GPT-5.4 · Low");
    await expect(tooltip.locator(".tooltip-name")).toHaveText(["Judged accuracy", axis === "Latency" ? "Latency p50" : axis]);
    await expect(tooltip.locator(".tooltip-row b")).toHaveText(["100%", value]);
    await plot.press("Escape");
    await expect(tooltip).toBeHidden();
  }
  await chartCard.getByRole("tab", { name: "Cost", exact: true }).click();
  await expect(candidatePanel.locator(".evaluation-candidate-panel-line acorn-badge")).toHaveText(["Best at target", "On frontier"]);
  const frontierBadge = candidatePanel.getByRole("button", { name: "On frontier", exact: true });
  const frontierTooltip = candidatePanel.getByRole("tooltip");
  await expect(candidatePanel.getByRole("button", { name: "Explain frontier status" })).toHaveCount(0);
  await frontierBadge.hover();
  await expect(frontierTooltip).toHaveText("No candidate is both cheaper and at least as accurate.");
  await page.mouse.move(0, 0, { steps: 2 });
  await expect(frontierTooltip).toBeHidden();
  await candidatePanel.getByRole("button", { name: "View full details", exact: true }).press("Shift+Tab");
  await expect(frontierBadge).toBeFocused();
  await expectFocusFill(frontierBadge);
  await expect(frontierTooltip).toBeVisible();
  await frontierBadge.press("Escape");
  await expect(frontierTooltip).toBeHidden();
  await expect(frontierBadge).toBeFocused();
  const leaderboard = page.getByRole("table", { name: "Candidate comparison" });
  await expect(leaderboard.getByRole("button", { name: "Candidate", exact: true })).toHaveCSS("padding", "0px");
  const candidateRow = leaderboard.getByRole("row", { name: /GPT-5\.4 · Low/ });
  await expect(candidateRow.getByRole("rowheader")).toContainText("Best value at target");
  await expect(leaderboard.getByRole("row", { name: /^Claude Haiku 4\.5,/ }).getByRole("rowheader")).toContainText("Frontier");
  await expect(leaderboard.getByRole("columnheader", { name: "Status", exact: true })).toHaveCount(0);
  await expect(leaderboard.locator('th[scope="row"] [data-app-icon="chart.marker.circle"]')).toHaveCount(0);
  const tableChips = leaderboard.locator('th[scope="row"] acorn-model-chip[presentation="inline"]');
  await expect(tableChips).toHaveText(["Claude Haiku 4.5", "GPT-5.4 · Low"]);
  const supportCandidate = page.getByRole("region", { name: "GPT-5.4 · Low", exact: true });
  const supportChip = supportCandidate.locator("acorn-model-chip");
  await expect(supportChip).toHaveAttribute("model", "openai/gpt-5.4");
  await expect(supportChip).toHaveAttribute("reasoning-effort", "Low");
  await expect(supportChip).toHaveText("GPT-5.4 · Low");
  await expect(supportCandidate.getByText("Reasoning Low", { exact: true })).toHaveCount(0);
  const supportPoint = chartCard.locator('[data-chart-mark="scatter"][data-chart-row="0"]');
  const fastPoint = chartCard.locator('[data-chart-mark="scatter"][data-chart-row="1"]');
  await expect(supportPoint).toHaveAttribute("fill-opacity", "0.9");
  await expect(fastPoint).toHaveAttribute("fill-opacity", "0.5");
  await expect(fastPoint).toHaveAttribute("r", "4");
  await fastPoint.click();
  await expect(fastPoint).toHaveAttribute("r", "4");
  await expect(fastPoint).toHaveAttribute("fill-opacity", "0.9");
  await expect(supportPoint).toHaveAttribute("stroke-opacity", "0.5");
  const fastPanel = page.getByRole("region", { name: "Claude Haiku 4.5", exact: true });
  const fastChip = fastPanel.locator("acorn-model-chip");
  await expect(fastChip).toHaveAttribute("model", "anthropic/claude-haiku-4-5");
  await expect(fastChip).toHaveText("Claude Haiku 4.5");
  await expect(fastChip).not.toHaveAttribute("reasoning-effort");
  const fastTrophy = fastPanel.locator("acorn-badge").filter({ hasText: "Best at target" });
  await expect(fastTrophy).toHaveCount(0);
  await chartCard.getByRole("button", { name: "Edit accuracy target 80%", exact: true }).click();
  await targetSlider.press("Home");
  await targetEditor.getByRole("button", { name: "Save", exact: true }).click();
  await expect(chartCard.getByRole("button", { name: /^Best at target: Claude Haiku 4\.5/ })).toBeVisible();
  await expect(fastTrophy).toBeVisible();
  const settings = tabs.getByRole("tab", { name: "Run details", exact: true });
  await overview.press("End");
  await expect(settings).toBeFocused();
  await expect(overview).toHaveAttribute("aria-selected", "true");
  await settings.press("Enter");
  await expect(settings).toHaveAttribute("aria-selected", "true");
  await expect(page).toHaveURL(/runTab=settings/);
  const runDetails = page.getByRole("tabpanel", { name: "Run details", exact: true });
  await expect(runDetails.getByText("Launched by", { exact: true })).toBeVisible();
  await expect(runDetails.getByRole("link", { name: "View source experiment", exact: true })).toHaveAttribute("href", "/lab/experiments/onboarding");
  await page.reload();
  await expect(runDetails).toBeVisible();
  await questions.click();
  await expect(runDetails).toBeHidden();
  await page.getByRole("button", { name: "What should I do on my first day?", exact: true }).click();
  await page.getByRole("button", { name: /Claude Haiku 4\.5.*Attempt 1/ }).click();
  await expect(groupedAnswer.getByText("Consult the onboarding guide.")).toBeVisible();
  await expect(groupedAnswer.getByRole("button", { name: "Previous answer" })).toHaveCount(0);
  await page.getByRole("table", { name: "Question results" }).getByRole("button", { name: /GPT-5\.4.*Attempt 1/ }).click();
  await expect(page).toHaveURL(/answer=answer-1/);
  await expect(page).toHaveURL(/keep=yes/);
  await page.goto(entry + "?run=demo-onboarding&answer=another-run");
  await expect(page.getByText("Answer unavailable", { exact: true })).toBeVisible();
});

test("creating questions during setup keeps the draft and selects the saved set", async ({ page }) => {
  await page.goto(entry);
  await page.getByRole("button", { name: "New evaluation", exact: true }).click();
  const wizard = page.getByRole("form", { name: "New evaluation" });
  const name = wizard.getByRole("textbox", { name: "Evaluation name" });
  await name.fill("Returns desk");
  await chooseSupportAgent(page, wizard);
  await chooseCandidateSettings(page, wizard, "GPT-5.4", "Low");
  await wizard.getByRole("button", { name: "New question set" }).click();
  const editor = page.getByRole("main", { name: "New question set", exact: true });
  await editor.getByRole("textbox", { name: "Name", exact: true }).fill("Returns policy");
  await addFirstManualQuestion(page, "How long do I have to return an order?", "14 days.");
  await editor.getByRole("button", { name: "Save question set" }).click();
  await expect(name).toHaveValue("Returns desk");
  await expect(wizard.getByRole("button", { name: "Remove Returns policy" })).toBeVisible();
  await wizard.getByRole("button", { name: "Run evaluation", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Returns desk", level: 1, exact: true })).toBeVisible();
});

test("a named evaluation keeps the same name in the Runs table and run details", async ({ page }) => {
  const name = "Support escalation quality across onboarding, billing, and account recovery questions with the updated escalation guide";
  await page.goto(entry);
  await page.getByRole("button", { name: "New evaluation", exact: true }).click();
  const wizard = page.getByRole("form", { name: "New evaluation" });
  const nameField = wizard.getByRole("textbox", { name: "Evaluation name" });
  await expect(nameField).toBeEmpty();
  await nameField.fill("QA Returns desk comparison");
  const label = wizard.getByText("Evaluation name", { exact: true });
  const left = (field: Locator) => field.evaluate((element) => element.getBoundingClientRect().left);
  expect(await left(nameField)).toBeCloseTo(await left(label), 0);
  expect(await nameField.evaluate((input) => input.scrollWidth <= input.clientWidth)).toBe(true);
  await chooseSupportAgent(page, wizard);
  await chooseCandidateSettings(page, wizard, "GPT-5.4", "Low");
  await selectQuestionSet(page, "Onboarding essentials", "onboarding");
  const launch = wizard.getByRole("button", { name: "Run evaluation", exact: true });
  await nameField.fill("a".repeat(161));
  await expect(wizard.getByText("Use 160 characters or fewer.", { exact: true })).toBeVisible();
  await expect(launch).toBeDisabled();
  await nameField.fill(` ${name} `);
  await launch.click();
  const breadcrumb = page.getByRole("navigation", { name: "Breadcrumb" });
  const heading = page.getByRole("heading", { name, level: 1, exact: true });
  await expect(heading).toBeVisible();
  await expect(breadcrumb.getByText(name, { exact: true })).toBeVisible();
  await breadcrumb.getByRole("link", { name: "Runs" }).click();
  await page.getByRole("searchbox", { name: "Search runs" }).fill(name);
  await page.getByRole("link", { name, exact: true }).click();
  await expect(heading).toBeVisible();
  const surfaceTitle = breadcrumb.getByText(name, { exact: true });
  for (const width of [768, 390]) {
    await page.setViewportSize({ width, height: 900 });
    await expect(surfaceTitle).toHaveCSS("text-overflow", "ellipsis");
    await expect.poll(() => heading.evaluate(element =>
      element.clientWidth > 0 && element.scrollWidth <= element.clientWidth && element.scrollHeight <= element.clientHeight
    )).toBe(true);
    await expect(page.getByRole("button", { name: "Run actions", exact: true })).toBeInViewport();
  }
});

test("a tall run overview adds no extra scroll to short question results", async ({ page }) => {
  await page.setViewportSize({ width: 679, height: 916 });
  await page.goto(entry + "?run=demo-onboarding");
  const run = page.locator(".evaluation-results-page");
  const scrollRange = () => run.evaluate(element => element.scrollHeight - element.clientHeight);
  const leaderboard = run.getByRole("table", { name: "Candidate comparison" });
  await expect(leaderboard).toBeVisible();
  await expect(leaderboard).not.toBeInViewport();

  await run.getByRole("tab", { name: "Questions", exact: true }).click();
  const table = run.getByRole("table", { name: "Question results" });
  await expect(table.getByRole("row")).toHaveCount(3);
  await expect.poll(scrollRange).toBe(0);

  await run.getByRole("button", { name: "By question" }).click();
  await expect(table.getByRole("row")).toHaveCount(2);
  await expect.poll(scrollRange).toBe(0);
});

test("the run page keeps its header and restores the filtered attempt table", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding&runTab=questions");
  const runPage = page.locator('acorn-page-content[data-composition-type="tabbed"]');
  const panels = runPage.locator(':scope > acorn-tabs[slot="tabs"] > [data-acorn-tabs-panels]');
  const title = runPage.getByRole("heading", { name: "Support onboarding", level: 1, exact: true });
  const table = runPage.getByRole("table", { name: "Question results" });
  const search = runPage.getByRole("searchbox", { name: "Search questions and answers" });
  await expect(title).toBeVisible();
  await expect(table.getByRole("row")).toHaveCount(3);
  const candidateChips = table.getByRole("cell").locator('acorn-model-chip[presentation="inline"]');
  await expect(candidateChips.filter({ hasText: "GPT-5.4 · Low" })).toHaveAttribute("reasoning-effort", "Low");
  await expect(candidateChips.filter({ hasText: "Claude Haiku 4.5 · Default" })).toHaveAttribute("reasoning-effort", "Default");
  await expect(panels).toHaveCSS("margin-block-start", "16px");
  const verdict = runPage.getByRole("button", { name: "Verdict", exact: true });
  const view = runPage.locator('acorn-collection > [slot="quick-filters"]').getByRole("group", { name: "Question results view" });
  await expect(view).toBeVisible();
  const viewBounds = (await view.getByRole("button", { name: "By attempt", exact: true }).boundingBox())!;
  await expect(verdict).toBeHidden();
  await runPage.getByRole("button", { name: /^Show filters/ }).click();
  const verdictBounds = (await verdict.boundingBox())!;
  const searchBounds = (await search.boundingBox())!;
  expect(viewBounds.y).toBeGreaterThanOrEqual(searchBounds.y + searchBounds.height);
  expect(verdictBounds.y).toBeGreaterThanOrEqual(viewBounds.y + viewBounds.height);
  await verdict.click();
  await runPage.getByRole("option", { name: "Fail", exact: true }).click();
  await runPage.getByRole("listbox").press("Escape");
  await expect(table.getByRole("row")).toHaveCount(2);
  await expect(page).toHaveURL(/verdict=fail/);
  const byQuestion = view.getByRole("button", { name: "By question", exact: true });
  const byAttempt = view.getByRole("button", { name: "By attempt", exact: true });
  await expect(byAttempt).toHaveAttribute("aria-pressed", "true");
  await byQuestion.press("Space");
  await expect(byQuestion).toBeFocused();
  await expect(byQuestion).toHaveAttribute("aria-pressed", "true");
  await expect(table.getByRole("columnheader")).toHaveText(["Question", "Attempts", "Passed", "Needs review"]);
  await expect(table.getByRole("row").nth(1).getByRole("cell")).toHaveText(["2", "1", "1"]);
  await expect(runPage.getByRole("button", { name: "Verdict", exact: true })).toBeHidden();
  await byAttempt.click();
  await expect(byAttempt).toHaveAttribute("aria-pressed", "true");
  await expect(table.getByRole("columnheader")).toHaveText(["Question", "Candidate", "Attempt", "Status", "Verdict"]);
  await expect(table.getByRole("row")).toHaveCount(2);
  await runPage.getByRole("button", { name: "Remove Verdict filter", exact: true }).click();
  await search.fill("does not identify the checklist");
  await expect(table.getByRole("row")).toHaveCount(2);
  await runPage.getByRole("tab", { name: "Overview", exact: true }).click();
  await expect(runPage.getByRole("table", { name: "Candidate comparison" })).toBeVisible();
  await expect(panels).toHaveCSS("margin-block-start", "48px");
  await expect(title).toBeVisible();
  await runPage.getByRole("tab", { name: "Questions", exact: true }).click();
  await expect(search).toHaveValue("does not identify the checklist");
  await expect(table.getByRole("row")).toHaveCount(2);
  const attempt = table.getByRole("button", { name: /Claude Haiku 4\.5.*attempt 1/i });
  const answer = answerPanel(page, "What should I do on my first day?");
  await table.getByRole("cell", { name: "Fail", exact: true }).click();
  await expect(answer).toBeVisible();
  await page.goBack();
  await expect(answer).toBeHidden();
  await attempt.press("Enter");
  await expect(answer.getByText("Consult the onboarding guide.", { exact: true })).toBeVisible();
  await expect(answer.getByRole("heading", { name: "What should I do on my first day?", exact: true })).toBeFocused();
  await expect(table).toBeVisible();
  await expect(attempt).toHaveAttribute("aria-current", "true");
  await expectWorkspaceCompanion(answer);
  expect((await answer.boundingBox())!.x).toBeGreaterThan((await table.boundingBox())!.x);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page).toHaveURL(/answer=answer-2/);
  await answer.getByRole("button", { name: "Close answer", exact: true }).click();
  await expect(attempt).toBeFocused();
  await byQuestion.click();
  await expect(search).toHaveValue("does not identify the checklist");
  await byAttempt.click();
  await expect(search).toHaveValue("does not identify the checklist");
  await page.goto(entry + "?run=demo-onboarding&answer=answer-2");
  await expect(answer.getByText("Consult the onboarding guide.", { exact: true })).toBeVisible();
});

test("the question collection offers explicit attempt statuses and ignores the old question filter", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding&question=obsolete-filter");
  const table = page.getByRole("table", { name: "Question results" });
  await expect(table.getByRole("row")).toHaveCount(3);
  await expect(page.getByRole("button", { name: /^Question(?::|$)/ })).toHaveCount(0);
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  const status = page.getByRole("button", { name: "Attempt status", exact: true });
  const chevron = status.locator("[data-acorn-dropdown-caret]");
  await expect(chevron).toBeVisible();
  await expect(chevron).toHaveAttribute("data-acorn-icon", "chevron-down");
  await expect(status.locator("[data-filter-chip-plus]")).toBeHidden();
  await status.press("Enter");
  await expect(page.getByRole("listbox")).toBeVisible();
  await expect(page.getByRole("option")).toHaveText(["Pending", "Running", "Completed", "Failed", "Cancelled", "Timed out", "Not run", "Unknown"]);
  await page.getByRole("option", { name: "Running", exact: true }).click();
  await expect(page.getByRole("heading", { name: "No matching answers", exact: true })).toBeVisible();
  await expect(page).toHaveURL(/status=running/);
  await expect(page.getByRole("button", { name: "Attempt status: Running", exact: true }).locator("[data-acorn-dropdown-caret]")).toBeVisible();
  await expect(page).not.toHaveURL(/[?&]question=/);
  await page.getByRole("button", { name: "Remove Attempt status filter", exact: true }).click();
  await expect(table.getByRole("row")).toHaveCount(3);
  await expect(status).toBeFocused();
  await expect(page).not.toHaveURL(/status=running/);
  await page.getByRole("button", { name: "Verdict", exact: true }).click();
  await page.getByRole("option", { name: "Fail", exact: true }).click();
  await expect(table.getByRole("row")).toHaveCount(2);
});

test("switching the chart metric sorts the leaderboard from lowest to highest", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding");
  const chart = page.getByRole("region", { name: "Model performance", exact: true });
  const leaderboard = page.getByRole("table", { name: "Candidate comparison", exact: true });
  const firstRow = leaderboard.locator("tbody tr").first();

  await expect(leaderboard.getByRole("columnheader", { name: "Judged accuracy", exact: true })).toHaveAttribute("aria-sort", "descending");
  await expect(firstRow).toContainText("GPT-5.4");

  for (const [tabName, columnName] of [
    ["Tokens", "Tokens per attempt"], ["Latency", "Latency p50 / p90"], ["Cost", "Cost per attempt"],
  ]) {
    await chart.getByRole("tab", { name: tabName, exact: true }).click();
    const header = leaderboard.getByRole("columnheader", { name: columnName, exact: true });
    await expect(header).toHaveAttribute("aria-sort", "ascending");
    await expect(firstRow).toContainText("Claude Haiku 4.5");
    await header.getByRole("button").click();
    await expect(header).toHaveAttribute("aria-sort", "descending");
    await expect(firstRow).toContainText("GPT-5.4");
  }
});

test("the leaderboard combines and clears filters as the chart target changes", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding");
  const leaderboard = page.getByRole("region", { name: "Leaderboard", exact: true });
  const comparison = leaderboard.getByRole("table", { name: "Candidate comparison" });
  const filters = leaderboard.getByRole("group", { name: "Filter candidates" });
  await leaderboard.getByRole('button', { name: /^Show filters\b/ }).click();
  await filters.getByRole("button", { name: "Frontier only", exact: true }).click();
  const meetsTarget = filters.getByRole("button", { name: /^Meets target/ });
  const circle = meetsTarget.locator("[data-filter-chip-circle]");
  const check = meetsTarget.locator("[data-filter-chip-graphic]");
  await expect(meetsTarget).toHaveText("At least 100% judged accuracy");
  await expect(circle).toBeVisible();
  await expect(check).toBeHidden();
  await meetsTarget.press("Enter");
  await expect(meetsTarget).toHaveAttribute("aria-pressed", "true");
  await expect(meetsTarget).toHaveText("At least 100% judged accuracy");
  await expect(circle).toBeHidden();
  await expect(check).toBeVisible();
  await expect(filters.getByRole("listbox")).toBeHidden();
  await expect(comparison.getByRole("row")).toHaveCount(2);
  await expect(comparison.getByRole("row", { name: /^GPT-5\.4/ })).toBeVisible();

  await page.getByRole("button", { name: "Edit accuracy target 100%", exact: true }).click();
  const target = page.getByRole("dialog", { name: "Accuracy target", exact: true });
  await target.getByRole("slider", { name: /^Accuracy target/ }).press("Home");
  await target.getByRole("button", { name: "Save", exact: true }).click();
  await expect(filters.getByRole("button", { name: /Meets target.*0%/ })).toBeVisible();
  await expect(comparison.getByRole("row")).toHaveCount(3);
  await leaderboard.getByRole("button", { name: "Clear filters", exact: true }).click();
  await expect(leaderboard.getByRole("button", { name: "Clear filters", exact: true })).toBeHidden();
  await expect(comparison.getByRole("row")).toHaveCount(3);
});

for (const width of [1440, 1725]) {
  test(`candidate entry keeps the leaderboard stable at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 905 });
    await page.goto(entry + "?run=demo-onboarding");
    const table = page.getByRole("table", { name: "Candidate comparison" });
    const candidate = table.getByRole("button", { name: /Claude Haiku/ });
    await candidate.evaluate(button => button.scrollIntoView({ block: "center" }));
    await page.evaluate(() => document.fonts.ready);
    await candidate.hover();
    const samples = await candidate.evaluateHandle(button => ({ done: new Promise<number[][]>(resolve => {
      const row = button.closest("tr")!;
      const headers = row.closest("table")!.tHead!.rows[0];
      const chart = document.querySelector(".evaluation-overview-split")!;
      const frames: number[][] = [];
      button.addEventListener("click", () => {
        const start = performance.now();
        const sample = () => {
          frames.push([chart.clientWidth, [...headers.cells].filter(cell => cell.offsetWidth).length,
            Math.round(row.getBoundingClientRect().top)]);
          if (performance.now() - start < 650) requestAnimationFrame(sample);
          else resolve(frames);
        };
        sample();
      }, { once: true, capture: true });
    }) }));
    await candidate.click();
    await expect(page.getByRole("button", { name: "Close candidate details" })).toBeVisible();
    const frames = await samples.evaluate(sample => sample.done);
    const widths = frames.map(frame => frame[0]).filter((width, i) => !i || width !== frames[i - 1][0]);
    expect(widths).toHaveLength(2);
    expect(widths[1]).toBeLessThan(widths[0]);
    const columns = frames.map(frame => frame[1]).filter((count, i) => !i || count !== frames[i - 1][1]);
    expect(columns).toHaveLength(2);
    expect(columns[1]).toBeLessThan(columns[0]);
    expect(Math.max(...frames.map(frame => Math.abs(frame[2] - frames[0][2])))).toBeLessThanOrEqual(1);
  });
}

test("an attempt selected during candidate entry keeps its answer open", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding");
  const candidate = page.getByRole("table", { name: "Candidate comparison" }).getByRole("button", { name: /Claude Haiku/ });
  const failed = page.getByRole("grid", { name: "Every attempt" }).getByRole("button", { name: /question 1: failed$/ });
  await candidate.evaluate(async (button, attempt) => {
    (button as HTMLButtonElement).click();
    (attempt as HTMLButtonElement).click();
    await new Promise<void>(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
  }, await failed.elementHandle());
  const question = "What should I do on my first day?";
  await expect(answerPanel(page, question).getByRole("heading", { name: question, exact: true })).toBeFocused();
  await expect(failed).toBeInViewport();
});

test("the leaderboard opens candidate details and filtered questions with sibling answer evidence", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding");
  const leaderboard = page.getByRole("table", { name: "Candidate comparison" });
  const accuracy = leaderboard.getByRole("columnheader", { name: "Judged accuracy", exact: true });
  const sort = accuracy.getByRole("button", { name: "Judged accuracy", exact: true });
  await expect(sort).toHaveCSS("padding-left", "0px");
  await sort.press("Enter");
  await expect(sort).toBeFocused();
  await expect(accuracy).toHaveAttribute("aria-sort", "ascending");
  await expect(leaderboard.locator("tbody tr").first()).toContainText("Claude Haiku 4.5");
  const candidate = leaderboard.getByRole("button", { name: "GPT-5.4 · Low", exact: true });
  const candidateRow = leaderboard.getByRole("row").filter({ has: page.getByRole("button", { name: "GPT-5.4 · Low", exact: true }) });
  await candidateRow.getByRole("cell", { name: "1", exact: true }).click();
  const panel = page.locator('acorn-panel[label="GPT-5.4 · Low"]');
  await expect(panel.getByRole("heading", { name: "GPT-5.4 · Low" })).toBeFocused();
  await expectWorkspaceCompanion(panel);
  await expect(leaderboard).toBeVisible();
  await expect(panel.locator(':scope > [slot="header-content"]').getByRole("tablist", { name: "Candidate sections" })).toHaveAttribute("data-acorn-tabs-list", "underline");
  await expect(panel.getByRole("tab", { name: "Overview" })).toHaveAttribute("aria-selected", "true");
  const overview = panel.getByRole("tabpanel", { name: "Overview" });
  const information = overview.locator('acorn-information-list > dl[aria-label="Candidate overview"]');
  await expect(information.getByText("Task success", { exact: true })).toBeVisible();
  await expect(information.getByText("Support agent", { exact: true })).toBeVisible();
  await expect(information.locator("div").filter({ has: page.getByText("Scored", { exact: true }) }).getByRole("definition")).toHaveText("1 of 1");
  await expect(information.locator("div").filter({ has: page.getByText("Tokens per attempt", { exact: true }) }).getByRole("definition")).toHaveText("189");
  await expect(overview.getByRole("img", { name: /attempt outcomes/ })).toHaveCount(0);
  await panel.getByRole("tab", { name: "Overview" }).press("ArrowRight");
  const questionsTab = panel.getByRole("tab", { name: "Questions" });
  await expect(questionsTab).toBeFocused();
  await expect(questionsTab).toHaveAttribute("aria-selected", "true");
  const questionsPanel = panel.getByRole("tabpanel", { name: "Questions" });
  await expect(questionsPanel).toHaveAttribute("id", (await questionsTab.getAttribute("aria-controls"))!);
  await expect(questionsPanel.getByRole("button", { name: /^Question(?::|$)/ })).toHaveCount(0);
  const table = panel.getByRole("table", { name: "Question results" });
  await expect(table.getByRole("row").filter({ hasText: "first day" })).toContainText("Pass");
  await expect(table.getByRole("row")).toHaveCount(2);
  const search = panel.getByRole("searchbox", { name: "Search questions and answers" });
  await search.fill("missing question");
  await expect(panel.getByRole("heading", { name: "No matching answers", exact: true })).toBeVisible();
  await search.fill("first day");
  await expect(table.getByRole("row")).toHaveCount(2);
  await search.clear();
  await panel.getByRole('button', { name: /^Show filters\b/ }).click();
  await panel.getByRole("button", { name: "Attempt status", exact: true }).press("Enter");
  await expect(panel.getByRole("option", { name: "Running", exact: true })).toBeVisible();
  await panel.getByRole("option", { name: "Completed", exact: true }).click();
  await expect(table.getByRole("row")).toHaveCount(2);
  await panel.getByRole("button", { name: "Remove Attempt status filter", exact: true }).click();
  await panel.getByRole("button", { name: "Verdict", exact: true }).click();
  await panel.getByRole("option", { name: "Fail", exact: true }).click();
  await expect(panel.getByRole("heading", { name: "No matching answers", exact: true })).toBeVisible();
  await panel.getByRole("listbox").press("Escape");
  await panel.getByRole("button", { name: "Remove Verdict filter", exact: true }).click();
  const question = table.getByRole("button", { name: "What should I do on my first day?" });
  await search.fill("first day");
  await table.getByRole("cell", { name: "Pass", exact: true }).click();
  const evidence = answerPanel(page, "What should I do on my first day?").filter({ has: page.getByRole("button", { name: "Close answer", exact: true }) }).last();
  await expect(evidence.getByRole("heading", { name: "What should I do on my first day?", exact: true })).toBeFocused();
  await expect(leaderboard).toBeHidden();
  await expect(question).toBeInViewport({ ratio: 0.9 });
  await expect.poll(async () => (await search.boundingBox())?.width ?? 0).toBeGreaterThan(200);
  await expect(questionsTab).toHaveAttribute("aria-selected", "true");
  await expect.poll(async () => {
    const [left, right] = await Promise.all([panel.boundingBox(), evidence.boundingBox()]);
    return Boolean(left && right && left.x < right.x && Math.abs(left.y - right.y) <= 1);
  }).toBe(true);
  await expect(evidence.getByText("Start with the onboarding checklist in the handbook.", { exact: true }).last()).toBeVisible();
  const conversation = evidence.getByRole("button", { name: "View conversation", exact: true });
  await conversation.press("Enter");
  const expanded = page.locator('acorn-split-layout.evaluation-conversation-workspace');
  await expect(expanded.getByRole("heading", { name: "Candidate conversation", exact: true })).toBeFocused();
  await expect.poll(() => expanded.locator("..").evaluate(host => {
    const pane = host.shadowRoot?.querySelector('[data-pane="companion"]');
    return pane ? getComputedStyle(pane).animationName : undefined;
  })).toBe("acorn-split-panel-expand");
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await expect(expanded.locator(':scope > [slot="primary"]').getByRole("button", { name: "Rerun", exact: true })).toBeVisible();
  await expanded.getByRole("heading", { name: "Candidate conversation", exact: true }).press("Escape");
  await expect(conversation).toBeFocused();
  await evidence.getByRole("button", { name: "Close answer", exact: true }).click();
  await expect(question).toBeFocused();
  await expect(leaderboard).toBeVisible();
  await expect(search).toHaveValue("first day");
  await expect(questionsTab).toHaveAttribute("aria-selected", "true");

  await page.setViewportSize({ width: 390, height: 844 });
  await question.press("Enter");
  const compactAnswer = answerPanel(page, "What should I do on my first day?");
  await expect(compactAnswer.getByRole("heading", { name: "What should I do on my first day?", exact: true })).toBeFocused();
  await expect(panel).toBeHidden();
  await compactAnswer.getByRole("button", { name: "Back to question results", exact: true }).click();
  await expect(question).toBeFocused();
  await expect(search).toHaveValue("first day");
  await page.setViewportSize({ width: 1440, height: 900 });
  await panel.getByRole("button", { name: "Close candidate details", exact: true }).click();
  await expect(panel).toBeHidden();
  await expect(candidateRow).toBeFocused();
  await candidate.press("Enter");
  await expect(panel.getByRole("heading", { name: "GPT-5.4 · Low", exact: true })).toBeFocused();
  await panel.getByRole("tab", { name: "Overview", exact: true }).press("Escape");
  await expect(candidate).toBeFocused();
});

test("chart points open a quick view and full candidate details at desktop and phone widths", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding");
  const chart = page.getByRole("region", { name: "Model performance", exact: true }).and(page.locator("acorn-report-card"));
  await expect(chart.getByRole("heading", { name: "Judged accuracy against cost per attempt", exact: true })).toHaveCount(0);
  await expect(page.getByRole("region", { name: "Leaderboard", exact: true }).and(page.locator("acorn-card"))
    .getByRole("table", { name: "Candidate comparison" })).toBeVisible();
  await expect(page.getByRole("region", { name: "Every attempt", exact: true }).and(page.locator("acorn-card"))
    .getByRole("grid", { name: "Every attempt", exact: true })).toBeVisible();
  const figure = chart.getByRole("figure");
  const fastPoint = chart.locator('[data-chart-mark="scatter"][data-chart-row="1"]');
  await fastPoint.click();
  const quickView = page.getByRole("region", { name: "Claude Haiku 4.5", exact: true }).and(page.locator(".evaluation-candidate-panel"));
  await expect(quickView).toBeVisible();
  const quickMetrics = quickView.locator('acorn-information-list > dl[aria-label="Candidate performance"]');
  await expect(quickMetrics.locator("dt")).toHaveText(["Judged accuracy", "Cost per attempt", "Average latency", "Tokens per attempt"]);
  await expect(quickMetrics.locator("dd")).toHaveText(["0% (1 of 1 scored)", "$0.009", "1.5 s", "104"]);
  await expect(quickView.getByRole("img", { name: /attempt outcomes/ })).toHaveCount(0);
  const splitCard = page.locator("acorn-card").filter({ has: chart });
  await expect(splitCard.getByRole("separator")).toHaveCount(0);
  await expect(splitCard.getByRole("region", { name: "Claude Haiku 4.5", exact: true })).toBeVisible();
  await expect(quickView.locator("acorn-card")).toHaveCount(0);
  await splitCard.screenshot({ path: test.info().outputPath("model-performance-desktop.png") });
  await expect(quickView.getByRole("button", { name: /^Review setup/ })).toHaveCount(0);
  const configuration = quickView.getByRole("button", { name: "Configuration actions", exact: true });
  const menu = page.getByRole("menu", { name: "Configuration actions", exact: true });
  const repeat = menu.getByRole("menuitem", { name: "Run this configuration again", exact: true });
  await configuration.press("Enter");
  await expect(menu).toBeFocused();
  await expect(menu).toHaveAttribute("aria-activedescendant", (await repeat.getAttribute("id"))!);
  await menu.press("Escape");
  await expect(configuration).toBeFocused();
  expect((await quickView.boundingBox())!.x).toBeGreaterThan((await figure.boundingBox())!.x);
  const details = quickView.getByRole("button", { name: "View full details" });
  await details.click();
  const panel = page.locator('acorn-panel[label^="Claude Haiku 4.5"]');
  await expect(panel.getByRole("tab", { name: "Overview" })).toHaveAttribute("aria-selected", "true");
  await expect(quickView).toBeHidden();
  await panel.getByRole("button", { name: "Close candidate details" }).click();
  await expect(details).toBeFocused();
  await quickView.getByRole("button", { name: "Close quick view" }).click();
  await expect(figure).toBeFocused();
  await figure.press("Home");
  await figure.press("Enter");
  const supportView = page.getByRole("region", { name: "GPT-5.4 · Low", exact: true }).and(page.locator(".evaluation-candidate-panel"));
  await expect(supportView).toBeVisible();
  await supportView.getByRole("button", { name: "Close quick view" }).click();

  await page.setViewportSize({ width: 360, height: 844 });
  const runPage = page.locator("acorn-page-content.evaluation-results-page");
  await expect.poll(() => runPage.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  const leaderboard = page.getByRole("table", { name: "Candidate comparison" });
  await expect(leaderboard.getByRole("columnheader", { name: "Candidate", exact: true })).toBeVisible();
  await expect(leaderboard.getByRole("rowheader").filter({ hasText: "Best value at target" })).toContainText("GPT-5.4");
  await fastPoint.click();
  expect((await quickView.boundingBox())!.y).toBeGreaterThan((await figure.boundingBox())!.y);
  await expect.poll(() => splitCard.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await details.scrollIntoViewIfNeeded();
  await page.screenshot({ path: test.info().outputPath("model-performance-phone.png") });
  await expect(quickMetrics.getByText("0% (1 of 1 scored)", { exact: true })).toBeVisible();
  await expect(quickView.getByRole("img", { name: /attempt outcomes/ })).toHaveCount(0);
  await details.click();
  await expect(panel.locator(':scope > [slot="header-content"]').getByRole("tablist", { name: "Candidate sections" })).toHaveAttribute("data-acorn-tabs-list", "underline");
  const overview = panel.getByRole("tabpanel", { name: "Overview" });
  await expect(overview.getByText("Tokens per attempt", { exact: true })).toBeVisible();
  await expect(overview.getByRole("img", { name: /attempt outcomes/ })).toHaveCount(0);
  await panel.getByRole("tab", { name: "Questions" }).click();
  const question = panel.getByRole("button", { name: "What should I do on my first day?", exact: true });
  await question.click();
  const evidence = page.locator('acorn-panel[label="What should I do on my first day?"]');
  const title = evidence.getByRole("heading", { name: "What should I do on my first day?", exact: true });
  await expect(title).toBeVisible();
  if (await title.evaluate(element => element.scrollWidth > element.clientWidth)) {
    await expect(evidence.getByRole("group", { name: "What should I do on my first day?", exact: true })).toBeFocused();
    await page.keyboard.press("Tab");
  }
  await expect(title).toBeFocused();
  await expect(question).toBeHidden();
  await evidence.getByRole("button", { name: "Back to question results" }).click();
  await expect(question).toBeFocused();
  await panel.getByRole("button", { name: "Back to run" }).click();
  await expect(details).toBeFocused();
  await configuration.click();
  await repeat.click();
  const setup = page.getByRole("form", { name: "Set up a repeat run", exact: true });
  await expect(setup.getByRole("list", { name: "Candidates", exact: true }).getByRole("listitem")).toHaveText([/Claude Haiku 4\.5/]);
  await setup.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(configuration).toBeFocused();
});

test("attempt outcomes change from cards to aligned rows on phones", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding");
  const grid = page.getByRole("group", { name: "Attempt outcomes" });
  const cards = grid.locator("acorn-card");
  await expect(cards).toHaveCount(2);
  const layout = () => cards.evaluateAll(items => items.map(item => {
    const label = item.querySelector("dt")!.getBoundingClientRect();
    const count = item.querySelector("dd")!.getBoundingClientRect();
    return { top: Math.round(label.top), right: Math.round(count.right),
      stacked: count.top >= label.bottom, inline: count.left > label.right && count.top < label.bottom };
  }));
  await expect.poll(async () => (await layout()).every(item => item.stacked)).toBe(true);
  const wide = await layout();
  expect(wide[0].top).toBe(wide[1].top);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect.poll(async () => (await layout()).every(item => item.inline)).toBe(true);
  const narrow = await layout();
  expect(new Set(narrow.map(item => item.top)).size).toBe(2);
  expect(new Set(narrow.map(item => item.right)).size).toBe(1);
  await expect(grid.getByRole("button", { name: "Passed attempts, 1" })).not.toHaveAttribute("aria-haspopup");
});

test("attempt counts open the matching filtered tab and focus its heading", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(entry + "?run=demo-onboarding&runTab=overview&questionView=checks&candidate=1&q=stale&answer=answer-2&keep=yes");
  const summary = page.getByRole("region", { name: "Run summary", exact: true });
  const progress = summary.getByRole("region", { name: "Run progress" });
  await expect(progress).not.toContainText(/attempts scored|\$0\.03|elapsed/i);
  await expect(page.getByRole("button", { name: "See details", exact: true })).toHaveCount(0);
  const tabs = page.getByRole("tablist", { name: "Evaluation run sections" });
  const overview = tabs.getByRole("tab", { name: "Overview", exact: true });
  const questions = tabs.getByRole("tab", { name: "Questions", exact: true });
  await expect(tabs.getByRole("tab")).toHaveText(["Overview", "Questions", "Run details"]);
  await tabs.getByRole("tab", { name: "Run details", exact: true }).click();
  const runDetails = page.getByRole("tabpanel", { name: "Run details", exact: true });
  const detailValue = (label: string) => runDetails.locator("dl > div").filter({ has: page.getByText(label, { exact: true }) }).getByRole("definition");
  await expect(detailValue("Attempts scored")).toHaveText("2 of 2");
  await expect(detailValue("Cost")).toHaveText("$0.03 of $2.00 budget");
  await expect(detailValue("Elapsed time")).toHaveText(/^\d+[smhd](?: \d+[smh])?$/);
  await overview.click();
  const metrics = progress.getByRole("group", { name: "Attempt outcomes" });
  const tiles = metrics.locator("acorn-metric-tile[data-acorn-metric-tile-ready]");
  await expect(tiles).toHaveCount(2);
  await expect(progress.getByText("1 question has a failed attempt.", { exact: true })).toHaveCount(0);
  await expect(tiles.locator('dt > .evaluation-outcome-mark[aria-hidden="true"]')).toHaveCount(2);
  await expect(metrics.getByRole("button")).toHaveCount(2);
  const table = page.getByRole("table", { name: "Question results" });

  await metrics.getByRole("button", { name: "Passed attempts, 1", exact: true }).press("Enter");
  await expect(questions).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("heading", { name: "Question results", exact: true })).toBeFocused();
  await expect(page).toHaveURL(/runTab=questions.*verdict=pass/);
  expect(new URL(page.url()).searchParams.get("keep")).toBe("yes");
  expect(new URL(page.url()).searchParams.has("candidate")).toBe(false);
  expect(new URL(page.url()).searchParams.has("answer")).toBe(false);
  expect(new URL(page.url()).searchParams.has("q")).toBe(false);
  await expect(table.getByRole("row")).toHaveCount(2);
  await expect(table.getByRole("cell", { name: "Pass", exact: true })).toBeVisible();
  await page.goBack();
  await expect(overview).toHaveAttribute("aria-selected", "true");

  await metrics.getByRole("button", { name: "Failed attempts, 1", exact: true }).click();
  await expect(questions).toHaveAttribute("aria-selected", "true");
  await expect(page.getByRole("heading", { name: "Question results", exact: true })).toBeFocused();
  await expect(page).toHaveURL(/runTab=questions.*verdict=fail/);
  await expect(table.getByRole("cell", { name: "Fail", exact: true })).toBeVisible();

  await overview.click();
  await expect(metrics.getByRole("button", { name: /, 0$/ })).toHaveCount(0);

  await page.goto(entry + "?run=demo-queued");
  await expect(page.getByRole("group", { name: "Attempt colors" })).toHaveText("Pending");
  await expect(page.getByRole("region", { name: "Model performance", exact: true })).toHaveCount(0);
  await expect(page.getByText("0/0 passed")).toHaveCount(0);
  await metrics.getByRole("button", { name: "Pending, 2", exact: true }).click();
  await expect(table.getByRole("cell", { name: "Pending", exact: true })).toHaveCount(2);
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await expect(page.getByRole("button", { name: "Verdict: Pending", exact: true })).toBeVisible();
});

test("a retry replaces the counted failure while preserving the previous answer", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding&answer=answer-2&questionView=checks");
  await page.getByRole("button", { name: "Rerun", exact: true }).click();
  await page.getByRole("menuitem", { name: "Rerun candidate", exact: true }).click();
  const tabs = page.getByRole("tablist", { name: "Evaluation run sections" });
  await tabs.getByRole("tab", { name: "Overview", exact: true }).click();
  await expect(page.getByRole("button", { name: "Pending, 1", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Failed attempts, 1", exact: true })).toBeHidden();
  await tabs.getByRole("tab", { name: "Questions", exact: true }).click();
  await page.getByRole("button", { name: "By attempt", exact: true }).click();
  const table = page.getByRole("table", { name: "Question results" });
  const priorAttempt = table.getByRole("row").filter({
    has: page.getByRole("button", { name: /Claude Haiku 4\.5, attempt 1$/ }),
  });
  await expect(priorAttempt.getByRole("cell", { name: "Fail", exact: true })).toBeVisible();
  await page.reload();
  await expect(priorAttempt.getByRole("cell", { name: "Fail", exact: true })).toBeVisible();
});

test("Evaluation results clear search and filters independently", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding&runTab=questions&questionView=checks");
  const search = page.getByRole("searchbox", { name: "Search questions and answers", exact: true });
  const clearFilters = page.getByRole("button", { name: "Clear filters", exact: true });
  const clearSearch = page.getByRole("button", { name: "Clear search", exact: true });
  const show = page.getByRole("button", { name: "Question outcome", exact: true });
  const table = page.getByRole("table", { name: "Question results" });
  const question = table.getByRole("row").filter({ hasText: "What should I do on my first day?" });
  const query = "does not identify the checklist";
  await expect(question.getByRole("cell")).toHaveText(["2", "1", "1"]);

  await search.fill(query);
  await expect(question).toBeVisible();
  await expect(clearFilters).toBeHidden();
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await show.click();
  await page.getByRole("option", { name: "All attempts passed", exact: true }).click();
  await page.getByRole("listbox").press("Escape");
  await expect(page.getByRole("heading", { name: "No matching questions", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Remove Question outcome filter", exact: true }).press("Enter");
  await expect(search).toHaveValue(query);
  await expect(question.getByRole("cell")).toHaveText(["1", "0", "1"]);

  await show.click();
  await page.getByRole("option", { name: "Needs review", exact: true }).click();
  await page.getByRole("listbox").press("Escape");
  await clearSearch.click();
  await expect(search).toBeEmpty();
  await expect(page.getByRole("button", { name: "Remove Question outcome filter", exact: true })).toBeVisible();
  await expect(clearFilters).toBeHidden();
  const expand = question.getByRole("button", { name: "What should I do on my first day?", exact: true });
  await question.getByRole("cell", { name: "2", exact: true }).click();
  await expect(expand).toHaveAttribute("aria-expanded", "true");
  const attempt = table.getByRole("button", { name: /GPT-5\.4.*Attempt 1/ });
  await attempt.press("Enter");
  await expect(answerPanel(page, "What should I do on my first day?")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(attempt).toBeFocused();
  await expand.press("Space");
  await expect(expand).toHaveAttribute("aria-expanded", "false");
  await expect(attempt).toBeHidden();
});

test("leaderboard options choose, change, and clear the baseline for deltas", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding");
  const leaderboard = page.getByRole("region", { name: "Leaderboard", exact: true });
  const options = leaderboard.getByRole("button", { name: "Leaderboard options", exact: true });
  const menu = page.getByRole("menu", { name: "Leaderboard options", exact: true });
  const compare = page.getByRole("menuitem", { name: "Display deltas against a baseline agent", exact: true });
  const table = leaderboard.getByRole("table", { name: "Candidate comparison" });
  const fast = table.getByRole("row", { name: /^Claude Haiku 4\.5,/ });
  const support = table.getByRole("row", { name: /^GPT-5\.4 · Low,/ });
  const deltaHeader = table.getByRole("columnheader", { name: "Δ accuracy" });
  const baseline = page.getByRole("menu", { name: "Baseline agent", exact: true });
  const supportOption = baseline.getByRole("menuitemradio", { name: "GPT-5.4 · Low", exact: true });
  const fastOption = baseline.getByRole("menuitemradio", { name: "Claude Haiku 4.5", exact: true });

  await expect(deltaHeader).toBeVisible();
  await expect(support.getByText("Baseline", { exact: true })).toBeVisible();
  await leaderboard.getByRole("button", { name: "Compare settings" }).click();
  const settings = page.getByRole("table", { name: "Configuration comparison" });
  await expect(settings.getByRole("row", { name: /^Model / })).toContainText("GPT-5.4");
  await expect(settings.getByRole("row", { name: /^Reasoning effort/ })).toContainText("Low");
  await page.keyboard.press("Escape");
  await expect(settings).toBeHidden();
  await expect(page.getByRole("button", { name: "Set as baseline", exact: true })).toHaveCount(0);
  await options.press("Enter");
  await expect(menu).toBeFocused();
  await expect(menu).toHaveAttribute("aria-activedescendant", (await compare.getAttribute("id"))!);
  await page.keyboard.press("ArrowRight");
  await expect(baseline).toBeFocused();
  await expect(baseline).toHaveAttribute("aria-activedescendant", (await supportOption.getAttribute("id"))!);
  await page.keyboard.press("Enter");
  await expect(options).toBeFocused();
  await expect(deltaHeader).toBeVisible();
  await expect(support.getByText("Baseline", { exact: true })).toBeVisible();
  const candidatePanel = page.getByRole("region", { name: "GPT-5.4 · Low", exact: true });
  await expect(candidatePanel.getByText("Baseline", { exact: true })).toHaveCount(0);
  await expect(fast.getByText("−100 pts", { exact: true })).toBeVisible();
  await expect(fast).toContainText("× baseline");

  await options.click();
  await compare.click();
  await expect(supportOption).toHaveAttribute("aria-checked", "true");
  await fastOption.click();
  await expect(fast.getByText("Baseline", { exact: true })).toBeVisible();
  await expect(support.getByText("+100 pts", { exact: true })).toBeVisible();
  await expect(support).toHaveAttribute("aria-selected", "true");

  await expect(support).not.toContainText("task success");
  await leaderboard.getByRole("button", { name: "Compare settings" }).click();
  await expect(settings.getByRole("columnheader").nth(1)).toHaveText("Claude Haiku 4.5");
  await page.keyboard.press("Escape");
  await expect(leaderboard.getByRole("button", { name: "Compare settings" })).toBeFocused();

  await options.click();
  await page.getByRole("menuitem", { name: "Hide baseline deltas", exact: true }).click();
  await expect(options).toBeFocused();
  await expect(deltaHeader).toHaveCount(0);
  await expect(table.getByText("Baseline", { exact: true })).toHaveCount(0);
});

test("recorded candidate and judge conversations show their own diagnostics", async ({ page }, info) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding&answer=answer-2&answerLayout=review-conversations");
  const transcript = page.locator("acorn-panel").filter({ has: page.getByRole("region", { name: "Conversation messages", exact: true }) }).last();
  const trigger = transcript.getByRole("button", { name: "View conversation info", exact: true });
  const details = transcript.getByRole("dialog", { name: "Conversation info", exact: true });
  await expect(transcript.getByRole("heading", { name: "Candidate conversation" })).toBeVisible();
  await trigger.press("Enter");
  await expect(details.locator("dd")).toHaveText(["Jordan Lee", "$0.01", "3", "1", "3", "2s"]);
  await page.keyboard.press("Escape");
  await expect(details).toBeHidden();
  await expect(trigger).toBeFocused();

  await page.getByRole("button", { name: "View judge conversation", exact: true }).click();
  await expect(transcript.getByRole("heading", { name: "Judge conversation" })).toBeVisible();
  await trigger.press("Enter");
  await expect(details.locator("dt")).toHaveText(["Owner", "Cost", "Messages", "Tool calls", "Artifacts", "Span"]);
  await expect(details.locator("dd")).toHaveText(["Jordan Lee", "$0.00", "2", "0", "0", "1s"]);
  await page.screenshot({ path: info.outputPath("judge-conversation-info.png"), animations: "disabled" });
  await page.keyboard.press("Escape");
  await expect(details).toBeHidden();
  await expect(trigger).toBeFocused();

  await page.setViewportSize({ width: 390, height: 844 });
  await expect(transcript.getByRole("button", { name: "Return to answer", exact: true })).toBeVisible();
  await trigger.click();
  await expect(details.getByText("Jordan Lee", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("judge-conversation-info-phone.png"), animations: "disabled" });
});

test("answer review fades only while more evidence can be scrolled into view", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 480 });
  await page.goto(entry + "?run=demo-onboarding&answer=answer-2&candidate=1&questionView=checks");
  const evidence = page.locator(".answer-evidence");
  await expect(evidence.getByText("Tokens", { exact: true })).toBeAttached();
  await expect(evidence).toHaveCSS("mask-image", /linear-gradient/);
  await evidence.evaluate(element => { element.scrollTop = element.scrollHeight; });
  await expect(evidence).toHaveCSS("mask-image", "none");
  await expect(evidence.getByText("Tokens", { exact: true })).toBeInViewport();
  await expect(page.getByRole("button", { name: "Back to results", exact: true })).toBeInViewport();

  await evidence.evaluate(element => { element.scrollTop = 0; });
  await expect(evidence).toHaveCSS("mask-image", /linear-gradient/);
  await page.setViewportSize({ width: 390, height: 1400 });
  await expect(evidence).toHaveCSS("mask-image", "none");
});

test("local/lab.evals.results.compare review filters, transcripts and keyboard access fit a phone", async ({ page }, info) => {
  const issues: string[] = [];
  page.on("pageerror", error => issues.push(error.message));
  page.on("console", message => { if (message.type() === "warning" && /^acorn-/.test(message.text())) issues.push(message.text()); });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(entry + "?run=demo-onboarding&answer=answer-2&candidate=1&questionView=checks");
  const answer = answerPanel(page, "What should I do on my first day?");
  await expect(answer).toBeVisible();
  await expect(page.getByRole("table", { name: "Question results" })).toBeHidden();
  const judge = answer.getByRole("button", { name: "View judge conversation", exact: true });
  await judge.press("Enter");
  await expect(page.getByRole("heading", { name: "Judge conversation", exact: true })).toBeFocused();
  await page.getByRole("button", { name: "Return to answer", exact: true }).click();
  await expect(judge).toBeFocused();
  const candidate = answer.getByRole("button", { name: "View conversation", exact: true });
  await candidate.click();
  const transcript = page.getByRole("region", { name: "Conversation messages" });
  await expect(transcript.locator("acorn-composer")).toHaveCount(0);
  await transcript.getByRole("button", { name: "Open Support guide", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Support guide", exact: true })).toBeVisible();
  await expect(page.locator("acorn-generic-artifact-reader").getByText("Handbook", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Close artifact", exact: true }).click();
  await expect(transcript.getByRole("button", { name: "Open Support guide", exact: true })).toBeFocused();
  await transcript.getByRole("button", { name: "Open Onboarding map", exact: true }).click();
  await expect(page.getByRole("alert").getByText("Couldn’t load this map.")).toBeVisible();
  await page.getByRole("button", { name: "Close artifact", exact: true }).click();
  await transcript.getByRole("button", { name: "Open Onboarding follow-up", exact: true }).click();
  await page.getByRole("button", { name: "Close panel", exact: true }).click();
  await expect(transcript.getByRole("button", { name: "Open Onboarding follow-up", exact: true })).toBeFocused();
  await page.getByRole("button", { name: "Return to answer", exact: true }).click();
  await expect(candidate).toBeFocused();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await answer.getByRole("heading", { name: "What should I do on my first day?", exact: true }).scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath("evaluation-review-phone.png") });
  await answer.getByRole("button", { name: "Back to results", exact: true }).click();
  const title = page.getByRole("heading", { name: "Support onboarding", exact: true, level: 1 });
  expect((await title.boundingBox())?.height).toBeLessThan(72);
  const table = page.getByRole("table", { name: "Question results" });
  const question = table.getByRole("button", { name: "What should I do on my first day?", exact: true });
  expect((await question.boundingBox())?.height).toBeLessThan(100);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  const passed = table.getByRole("button", { name: /GPT-5\.4.*Attempt 1/ });
  await expect(table.getByRole("button", { name: /Claude Haiku 4\.5.*Attempt 1/ })).toBeFocused();
  await expect(passed).toBeHidden();
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  await page.getByRole("button", { name: "Remove Candidate filter", exact: true }).click();
  await expect(passed).toBeVisible();
  await table.getByRole("button", { name: /Claude Haiku 4\.5.*Attempt 1/ }).click();
  await expect(page).toHaveURL(/answer=answer-2/);
  expect(issues).toEqual([]);
});

test("local/lab.evals.run.lifecycle re-queues a candidate while preserving its original answer", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding&answer=answer-2&questionView=checks");
  const answer = answerPanel(page, "What should I do on my first day?");
  await answer.locator(':scope > [slot="actions"]').getByRole("button", { name: "Rerun", exact: true }).click();
  const menu = page.getByRole("menu", { name: "Rerun", exact: true });
  await expect(menu.getByRole("menuitem")).toHaveText(["Rerun candidate", "Rerun candidates for this question", "Rerun judge"]);
  await menu.getByRole("menuitem", { name: "Rerun candidate", exact: true }).click();
  await expect(answer.getByText("Consult the onboarding guide.")).toBeVisible();
  await page.getByRole("button", { name: "Close answer", exact: true }).click();
  await expect(page.getByRole("table", { name: "Question results" }).getByRole("button", { name: /Claude Haiku 4\.5.*Attempt 2/ })).toBeVisible();
  await expect(page.getByRole("button", { name: "Cancel run", exact: true })).toBeEnabled();
});

test("evaluation setup searches and selects existing question sets", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(entry);
  await page.getByRole("button", { name: "New evaluation" }).click();
  const wizard = page.getByRole("form", { name: "New evaluation", exact: true });
  const run = wizard.getByRole("button", { name: "Run evaluation", exact: true });
  const picker = wizardQuestionSets(page);
  const field = wizard.locator("acorn-combobox").filter({ has: picker });
  await expect(picker).toHaveAttribute("placeholder", "Search question sets");
  const emptySize = await field.evaluate(element => ({ width: getComputedStyle(element).width, height: getComputedStyle(element).height }));
  await picker.fill("onboarding");
  await expect(page.getByRole("option", { name: "Onboarding essentials", exact: true })).toBeVisible();
  await expect(page.getByRole("option", { name: "Shared policies", exact: true })).toHaveCount(0);
  await selectQuestionSet(page, "Onboarding essentials", "onboarding");
  await expect(field).toHaveCSS("height", emptySize.height);
  await expect(field).toHaveCSS("width", emptySize.width);
  await expect(picker).not.toHaveAttribute("placeholder");
  await page.setViewportSize({ width: 390, height: 844 });
  let compactWidth = emptySize.width;
  await expect.poll(async () => {
    compactWidth = await field.evaluate(element => getComputedStyle(element).width);
    return Number.parseFloat(compactWidth) > 0 && compactWidth !== emptySize.width;
  }, { message: "The question-set picker settles at its compact width" }).toBe(true);
  await selectQuestionSet(page, "Shared policies", "policies");
  await expect(field).toHaveCSS("width", compactWidth);
  const overflow = wizard.getByRole("button", { name: "+1 more selected option", exact: true });
  const firstChip = wizard.getByRole("button", { name: "Remove Onboarding essentials", exact: true });
  await expect(overflow).toHaveText("+1");
  await expect.poll(async () => {
    const bounds = await Promise.all([firstChip.boundingBox(), overflow.boundingBox(), picker.boundingBox()]);
    const centers = bounds.flatMap(box => box ? [box.y + box.height / 2] : []);
    return centers.length === bounds.length && Math.max(...centers) - Math.min(...centers) <= 1;
  }, { message: "Selected question set, overflow count and search field stay on one line" }).toBe(true);
  await chooseSupportAgent(page, wizard);
  await chooseCandidateSettings(page, wizard, "GPT-5.4", "Low");
  await expect(run).toBeEnabled();
  await overflow.press("Enter");
  await expect(picker).toBeFocused();
  const hiddenSet = page.getByRole("option", { name: "Shared policies", exact: true });
  await expect(hiddenSet).toHaveAttribute("aria-selected", "true");
  await hiddenSet.click();
  await picker.press("Escape");
  await expect(overflow).toBeHidden();
  await selectQuestionSet(page, "Shared policies", "policies");
  await wizard.getByRole("button", { name: "Remove Onboarding essentials", exact: true }).click();
  await expect(run).toBeEnabled();
  await wizard.getByRole("button", { name: "Remove Shared policies", exact: true }).click();
  await expect(run).toBeDisabled();
  await expect(picker).toHaveAttribute("placeholder", "Search question sets");
  expect(await wizard.evaluate(form => form.scrollWidth <= form.clientWidth + 1)).toBe(true);
});

test("local/lab.evals.question-sets.manage imports questions and retains recorded tool requirements", async ({ page }) => {
  await page.goto(entry);
  await page.getByRole("tab", { name: "Question sets" }).click();
  await page.getByRole("button", { name: "New question set" }).click();
  await page.getByRole("textbox", { name: "Name", exact: true }).fill("Tool expectations");
  await page.getByText("Upload", { exact: true }).click();
  const picker = page.getByRole("button", { name: "Choose question file", exact: true });
  await expect(picker).toBeVisible();
  await expect(page.getByLabel("Question file", { exact: true })).toBeHidden();
  const selection = page.waitForEvent("filechooser");
  await picker.press("Enter");
  const questionData = JSON.stringify([{ scenario_id: "handbook", turns: [{
    question: "Where is the onboarding guide?", expected_answer: "In the handbook.", required_tool_calls: ["handbook_search"],
  }] }]);
  await (await selection).setFiles({ name: "questions.json", mimeType: "application/json", buffer: Buffer.from(questionData) });
  const createSave = page.getByRole("button", { name: "Save question set", exact: true });
  await page.getByRole("button", { name: "Where is the onboarding guide?", exact: true }).click();
  const review = page.getByRole("dialog", { name: "Edit question 1", exact: true });
  await review.getByRole("textbox", { name: "Expected answer", exact: true }).fill("In the People Operations handbook.");
  await review.getByRole("button", { name: "Update question", exact: true }).click();
  await expect(createSave).toBeEnabled();
  await createSave.click();
  await expect(page.getByRole("heading", { name: "Tool expectations" })).toBeVisible();
  await page.getByRole("button", { name: "Where is the onboarding guide?", exact: true }).click();
  await expect(page.getByRole("textbox", { name: "Expected tools for turn 1" })).toHaveValue("handbook_search");
  await clickSettledClose(page.getByRole("button", { name: "Close question settings" }));
  const download = page.waitForEvent("download");
  await chooseSetAction(setHeader(page), "Export JSON");
  expect((await download).suggestedFilename()).toBe("Tool expectations.json");
  const add = page.getByRole("button", { name: "Add questions", exact: true });
  await add.click();
  await page.getByRole("menuitem", { name: "Paste or import", exact: true }).click();
  const importer = page.getByRole("dialog", { name: "Import questions", exact: true });
  const input = importer.getByRole("textbox", { name: "Question data", exact: true });
  await input.fill(JSON.stringify([{ turns: [{ question: "Where is the handbook?", expected_answer: "In the workspace." }] }]));
  await importer.getByRole("button", { name: "Import questions", exact: true }).click();
  await expect(importer).toBeHidden();
  await expect(add).toBeFocused();
  await expect(page.getByRole("button", { name: "Where is the handbook?", exact: true })).toBeVisible();
});

test("the question drawer uses the floating draft bar and keeps the last field reachable", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 540 });
  await page.goto(`${entry}?tab=sets&set=set-onboarding`);
  await page.getByRole("button", { name: "What should I do on my first day?", exact: true }).click();

  const drawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  const bar = drawer.locator(".drawer-save-overlay");
  const save = drawer.getByRole("button", { name: "Save question", exact: true });
  const floatingSave = bar.getByRole("button", { name: "Save question", exact: true });
  const answer = drawer.getByRole("textbox", { name: "Expected answer", exact: true });
  await expect(drawer).toBeVisible();
  await expect(floatingSave).toHaveCount(0);
  const original = await answer.inputValue();

  await answer.fill("");
  await expect(drawer.getByText("Enter an expected answer.", { exact: true })).toBeVisible();
  await expect(floatingSave).toBeDisabled();
  await answer.fill("Start with the first-day checklist in the support handbook.");
  await expect(drawer.getByText("Enter an expected answer.", { exact: true })).toHaveCount(0);
  await expect(bar.getByText("There are unsaved changes", { exact: true })).toBeVisible();
  await expect(floatingSave).toBeInViewport({ ratio: 1 });
  await bar.getByRole("button", { name: "Clear", exact: true }).click();
  await expect(answer).toHaveValue(original);
  await expect(save).toHaveCount(0);

  await answer.fill("Read the first-day checklist in the support handbook.");
  await expect(save).toBeInViewport({ ratio: 1 });
  const required = drawer.getByRole("textbox", { name: "Expected tools for turn 1" });
  const forbidden = drawer.getByRole("textbox", { name: "Forbidden tools for turn 1" });
  await required.scrollIntoViewIfNeeded();
  await required.focus();
  await page.keyboard.press("Tab");
  await expect(forbidden).toBeFocused();
  await expect(forbidden).toBeInViewport({ ratio: 1 });
  await expect.poll(async () => {
    const [fieldBounds, barBounds] = await Promise.all([forbidden.boundingBox(), bar.boundingBox()]);
    return Boolean(fieldBounds && barBounds && fieldBounds.y + fieldBounds.height <= barBounds.y + 1);
  }).toBe(true);

  await save.click();
  await expect(drawer.getByRole("status").filter({ hasText: "Question saved." })).toBeVisible();
  await expect(save).toHaveCount(0);
});

test("question settings keep mock edits in a responsive companion pane", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(`${entry}?tab=sets&set=set-onboarding`);
  const question = page.getByRole("button", { name: "What should I do on my first day?", exact: true });
  await question.click();
  const drawer = page.getByRole("dialog", { name: "Question 1", exact: true });
  const split = drawer.locator("acorn-split-layout");
  const detailHeader = drawer.getByRole("heading", { name: "Question 1", exact: true });
  const drawerWidth = (await drawer.boundingBox())!.width;
  const saveQuestion = drawer.locator(".drawer-save-overlay").getByRole("button", { name: "Save question", exact: true });
  const chooseTool = drawer.getByRole("button", { name: "Add mocked response" });
  await chooseTool.click();
  const tool = drawer.getByRole("combobox", { name: "Mocked tool" });
  await tool.click();
  await drawer.getByRole("option", { name: "Handbook search", exact: true }).click();
  const load = drawer.getByRole("button", { name: "Load response template" });
  await load.click();
  await expect(split).toHaveAttribute("view", "split");
  const mockHeading = drawer.getByRole("heading", { name: "Mock response", exact: true });
  await expect(mockHeading).toBeFocused();
  expect((await drawer.boundingBox())!.width).toBeCloseTo(drawerWidth);
  expect((await mockHeading.boundingBox())!.y).toBeLessThan((await detailHeader.boundingBox())!.y + 36);
  const response = drawer.getByRole("textbox", { name: "Mock response (JSON)", exact: true });
  await response.fill("{");
  await drawer.getByRole("button", { name: "Use mock response", exact: true }).click();
  await expect(response).toHaveAccessibleDescription("Enter a valid JSON response for this tool.");
  const mock = '{"answer":"Read the support onboarding checklist."}';
  await response.fill(mock);
  await drawer.getByRole("button", { name: "Use mock response", exact: true }).click();
  await expect(split).toHaveAttribute("view", "primary");
  await expect(load).toBeFocused();
  await expect(saveQuestion).toBeVisible();

  const edit = drawer.getByRole("button", { name: "Edit handbook_search", exact: true });
  const close = drawer.getByRole("button", { name: "Close question settings", exact: true });
  const discard = page.getByRole("alertdialog", { name: "Discard mock response changes?" });
  const unapplied = '{"answer":"A response that was never applied."}';
  for (const dismiss of [() => page.keyboard.press("Escape"), () => clickSettledClose(close)]) {
    await edit.click();
    await response.fill(unapplied);
    await dismiss();
    await expect(discard).toBeVisible();
    await discard.getByRole("button", { name: "Keep editing", exact: true }).click();
    await expect(response).toBeFocused();
    await expect(response).toHaveValue(unapplied);
    await dismiss();
    await discard.getByRole("button", { name: "Discard changes", exact: true }).click();
    await expect(split).toHaveAttribute("view", "primary");
    await expect(edit).toBeFocused();
  }

  await page.setViewportSize({ width: 390, height: 844 });
  await edit.click();
  await expect(split).toHaveAttribute("view", "companion");
  await expect(response).toHaveValue(JSON.stringify(JSON.parse(mock), null, 2));
  await expect(drawer.getByRole("textbox", { name: "Expected answer", exact: true })).toBeHidden();
  await expect(saveQuestion).toBeHidden();
  await drawer.getByRole("button", { name: "Back to details", exact: true }).click();
  await expect(edit).toBeFocused();
  await expect(saveQuestion).toBeVisible();
  await edit.click();
  await expect(response).toBeVisible();
  await response.fill(unapplied);
  await drawer.getByRole("button", { name: "Back to details", exact: true }).click();
  await expect(discard).toBeVisible();
  await discard.getByRole("button", { name: "Keep editing", exact: true }).click();
  await expect(response).toBeFocused();
  await expect(response).toHaveValue(unapplied);
  await page.keyboard.press("Escape");
  await discard.getByRole("button", { name: "Discard changes", exact: true }).click();
  await expect(edit).toBeFocused();
  await clickSettledClose(close);
  await expect(drawer).toBeHidden();
  await expect(question).toBeFocused();
  await question.click();
  await edit.click();
  await expect(response).toHaveValue(JSON.stringify(JSON.parse(mock), null, 2));
  await page.keyboard.press("Escape");
  await expect(split).toHaveAttribute("view", "primary");
  await expect(edit).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(question).toBeFocused();
  await page.getByRole("button", { name: "Save question set" }).click();
  await expect(page.getByRole("status").filter({ hasText: "Question set saved." })).toBeVisible();
});

test("saved failure links open the answer with editable Verdict selections", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding&runTab=failures&answer=answer-1&failure=answer-2");
  const tabs = page.getByRole("tablist", { name: "Evaluation run sections" });
  const detail = answerPanel(page, "What should I do on my first day?");
  await expect(tabs.getByRole("tab", { name: "Questions", exact: true })).toHaveAttribute("aria-selected", "true");
  await expect(detail.getByText("The answer does not identify the checklist or where to find it.", { exact: true })).toBeVisible();
  await expect(detail.getByText("Consult the onboarding guide.", { exact: true })).toBeVisible();
  await page.goto(entry + "?run=demo-onboarding&runTab=questions&answer=answer-2&verdict=fail&verdict=error");
  await expect(detail).toBeVisible();
  await detail.getByRole("button", { name: "Close answer", exact: true }).click();

  const table = page.getByRole("table", { name: "Question results" });
  await page.getByRole('button', { name: /^Show filters\b/ }).click();
  const filter = page.getByRole("button", { name: /^Verdict:/ });
  await filter.click();
  const list = page.getByRole("listbox");
  const fail = list.getByRole("option", { name: "Fail", exact: true });
  const error = list.getByRole("option", { name: "Error", exact: true });
  const pass = list.getByRole("option", { name: "Pass", exact: true });
  await expect(fail).toHaveAttribute("aria-selected", "true");
  await expect(error).toHaveAttribute("aria-selected", "true");
  await pass.click();
  await expect(table.getByRole("cell", { name: "Pass", exact: true })).toBeVisible();
  await fail.click();
  await expect(error).toHaveAttribute("aria-selected", "true");
  await list.press("Escape");
  expect(new URL(page.url()).searchParams.getAll("verdict").sort()).toEqual(["error", "pass"]);
  await page.reload();
  await expect(table.getByRole("cell", { name: "Pass", exact: true })).toBeVisible();
  await expect(table.getByRole("cell", { name: "Fail", exact: true })).toHaveCount(0);
});

test("candidate failure review opens Questions scoped to that candidate", async ({ page }) => {
  await page.goto(entry + "?run=demo-onboarding");
  const chart = page.getByRole("region", { name: "Model performance", exact: true }).and(page.locator("acorn-report-card"));
  await chart.locator('[data-chart-mark="scatter"][data-chart-row="1"]').click();
  await page.locator(".evaluation-candidate-panel").getByRole("button", { name: "Review 1 failure", exact: true }).click();
  const params = new URL(page.url()).searchParams;
  expect(params.get("runTab")).toBe("questions");
  expect(params.get("candidate")).toBe("1");
  expect(params.getAll("verdict")).toEqual(["fail", "error"]);
  const table = page.getByRole("table", { name: "Question results" });
  await expect(table.getByRole("cell", { name: "Fail", exact: true })).toBeVisible();
  await expect(table.getByRole("row")).toHaveCount(2);
});

test("the attempt matrix and question rows open the same answer review", async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(entry + "?run=demo-onboarding");
  const sectionNavigation = page.getByRole("navigation", { name: "Agent Lab pages", exact: true });
  await expect(sectionNavigation).toBeVisible();
  const grid = page.getByRole("grid", { name: "Every attempt", exact: true });
  const cells = grid.getByRole("button");
  await expect(cells).toHaveCount(2);
  await expect(grid.locator('button[tabindex="0"]')).toHaveCount(1);
  for (const [name, rate] of [["GPT-5.4", "100%"], ["Claude Haiku 4.5", "0%"]]) {
    const row = grid.getByRole("row").filter({ has: page.getByRole("button", { name: new RegExp(`^${name}`) }) });
    await expect(row.getByRole("gridcell").last()).toHaveText(rate);
  }
  const footer = grid.getByRole("row").filter({ has: page.getByRole("rowheader", { name: "Pass rate per question", exact: true }) });
  await expect(footer.getByRole("gridcell", { name: "Question 1: 50% pass rate", exact: true })).toBeVisible();
  const failed = grid.getByRole("button", { name: /^Claude Haiku 4\.5.*question 1: failed$/ });
  const passed = grid.getByRole("button", { name: /^GPT-5\.4 · Low, question 1: passed$/ });
  const outlineFitsAboveCell = () => passed.evaluate(cell => {
    const scroller = cell.closest(".evaluation-matrix-scroll")!;
    const { outlineStyle, outlineWidth, outlineOffset } = getComputedStyle(cell);
    const outset = Number.parseFloat(outlineWidth) + Number.parseFloat(outlineOffset);
    return outlineStyle !== "none" && cell.getBoundingClientRect().top - outset >= scroller.getBoundingClientRect().top;
  });
  await passed.focus();
  await expect.poll(outlineFitsAboveCell).toBe(true);
  await page.keyboard.press(await failed.evaluate((cell, other) => {
    const a = cell.getBoundingClientRect().top, b = (other as Element).getBoundingClientRect().top;
    return a > b ? "ArrowDown" : "ArrowUp";
  }, await passed.elementHandle()));
  await expect(failed).toBeFocused();
  await expect(failed).toHaveAttribute("tabindex", "0");
  await page.keyboard.press("Enter");
  const split = page.locator("acorn-split-layout.evaluation-run-workspace");
  const question = "What should I do on my first day?";
  const review = answerPanel(page, question);
  const heading = review.getByRole("heading", { name: question, exact: true });
  const evidence = review.locator('dl[aria-label="Answer review"]');
  await expect(split).toHaveAttribute("view", "split");
  await expectWorkspaceCompanion(split.locator(':scope > acorn-panel[slot="companion"]'));
  await expect.poll(() => split.evaluate(element => element.shadowRoot?.getAnimations().some(animation =>
    animation instanceof CSSTransition && animation.transitionProperty === "grid-template-columns" && animation.playState === "running"))).toBe(false);
  await expect(sectionNavigation).toBeHidden();
  await expect(failed).toBeInViewport();
  await expect(heading).toBeFocused();
  await expect(grid.getByRole("gridcell", { selected: true }).getByRole("button")).toHaveAccessibleName(/^Claude Haiku 4\.5/);
  await expect(evidence).toContainText("Consult the onboarding guide.");
  await expect(evidence).toContainText("The answer does not identify the checklist or where to find it.");
  await expect(review.getByRole("button", { name: "Rerun", exact: true })).toBeVisible();
  await expect(review.getByRole("button", { name: "View judge conversation", exact: true })).toBeVisible();
  const failedEvidence = await evidence.innerText();
  const candidate = page.getByRole("table", { name: "Candidate comparison" })
    .getByRole("button", { name: "GPT-5.4 · Low", exact: true });
  await candidate.click();
  const candidatePanel = page.locator('acorn-panel[label="GPT-5.4 · Low"]');
  await expect(candidatePanel.getByRole("heading", { name: "GPT-5.4 · Low", exact: true })).toBeFocused();
  await expect(review).toBeHidden();
  await failed.click();
  await expect(candidatePanel).toBeHidden();
  await expect(heading).toBeFocused();
  await passed.click();
  await expect(heading).toBeFocused();
  await expect(grid.getByRole("gridcell", { selected: true }).getByRole("button")).toHaveAccessibleName(/^GPT-5\.4/);
  await expect.poll(outlineFitsAboveCell).toBe(true);
  await expect(evidence).toContainText("Start with the onboarding checklist in the handbook.");
  await expect(review.getByRole("button", { name: "Open attempt in Questions" })).toHaveCount(0);
  await split.getByRole("button", { name: "Close answer", exact: true }).click();
  await expect(split).toHaveAttribute("view", "primary");
  await expect(passed).toBeFocused();
  await passed.press("Enter");
  await expect(heading).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(passed).toBeFocused();
  await failed.click();
  await review.getByRole("button", { name: "Open attempt in Questions", exact: true }).click();
  await expect(page).toHaveURL(/runTab=questions/);
  await expect(page).toHaveURL(/answer=answer-2/);
  await expect(page).toHaveURL(/verdict=fail/);
  await expect(heading).toBeFocused();
  await review.getByRole("button", { name: "Close answer", exact: true }).click();
  await expect(review).toBeHidden();
  const row = page.getByRole("table", { name: "Question results" }).getByRole("row").filter({ hasText: question });
  await row.getByRole("cell", { name: "Fail", exact: true }).click();
  await expect(heading).toBeFocused();
  await expect(evidence).toHaveText(failedEvidence, { useInnerText: true });
  await expect(review.getByRole("button", { name: "Open attempt in Questions" })).toHaveCount(0);
});

test("answer review on a phone returns to the opening matrix cell", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(entry + "?run=demo-onboarding");
  const grid = page.getByRole("grid", { name: "Every attempt", exact: true });
  const passed = grid.getByRole("button", { name: /^GPT-5\.4 · Low, question 1: passed$/ });
  const split = page.locator("acorn-split-layout.evaluation-run-workspace");
  const scroll = page.locator(".evaluation-matrix-scroll");
  await expect(scroll).toHaveCSS("scrollbar-width", "thin");
  const clearance = await scroll.evaluate(element => {
    element.scrollLeft = element.scrollWidth;
    const chart = element.querySelector('[role="grid"]')!;
    return element.getBoundingClientRect().bottom - chart.getBoundingClientRect().bottom;
  });
  expect(clearance).toBeGreaterThanOrEqual(12);
  await passed.click();
  await expect(split).toHaveAttribute("view", "companion");
  await expect(grid).toBeHidden();
  const title = split.getByRole("heading", { name: "What should I do on my first day?", exact: true });
  await expect(title).toBeVisible();
  if (await title.evaluate(element => element.scrollWidth > element.clientWidth)) {
    await expect(split.getByRole("group", { name: "What should I do on my first day?", exact: true })).toBeFocused();
    await page.keyboard.press("Tab");
  }
  await expect(title).toBeFocused();
  await split.getByRole("button", { name: "Back to attempts", exact: true }).click();
  await expect(split).toHaveAttribute("view", "primary");
  await expect(passed).toBeFocused();
  await expect(passed).toBeInViewport();
});

test("mobile attempts keep the candidate and verdict together and open the graded answer", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(entry + "?run=demo-onboarding&runTab=questions");
  const table = page.getByRole("table", { name: "Question results" });
  const row = table.getByRole("row").filter({ hasText: "Claude Haiku" });
  await expect(row.getByRole("cell", { name: "Fail", exact: true })).toBeInViewport({ ratio: 1 });
  await row.getByRole("button").press("Enter");
  const review = page.locator('dl[aria-label="Answer review"]');
  await expect(review.getByText("Fail", { exact: true })).toBeVisible();
  await expect(review.getByText("Expected answer", { exact: true })).toBeVisible();
  await expect(review.getByText("Judgment", { exact: true })).toBeVisible();
});
