import {seedAssignedOnly} from '../../fixtures/sdk/sdk3-domain.ts';
import { viewportValues } from '../viewport-lanes';
import { enterAgentEdit } from "../agent-edit-actions";
import type { Locator, Page } from "@playwright/test";
import { acornWarnings, callsTo, connect, detailPath, expect, expectCalls, expectNoWrites, mark, openSpecialist, specialistId, test } from "./helpers";
import type { DetailSection, SdkApiFixture } from "./helpers";
import { detailIds, seedSkill, wireArtifactType, wireGuardrail, wireKnowledgeBase, wireSkill } from "../../fixtures/sdk/resource-details";
import { clickSettledClose } from '../drawer-actions';

// P13 · Assigned resource detail overlays — 12 behaviors, listed in docs/workflows/scenes/p13.json.
// Every test drives the real app and installed SDK against the synthetic Auth0 and Core boundaries.
// The overlays are read-only: each test proves that opening, switching views and closing write
// nothing. Skill and artifact-type details are fetched; tool, knowledge-base and guardrail details
// come from the catalog lists, never from a per-record detail request.

type Api = SdkApiFixture;
const ids = detailIds;

// ---- Seed --------------------------------------------------------------------------------------
const skillBody = "# Research brief\n\nCollect sources before drafting.\n\n## Steps\n\nGather, then draft.\n";
/** Instructions with a second top-level heading after the title. */
const twoTopBody = "# Research brief\n\nCollect sources before drafting.\n\n# Appendix\n\n## Notes\n\nKeep them short.\n";
const collectScript = "import sources\n\nprint(sources.collect())\n";
const outlineNotes = "## Outline\n\nStart with the customer question.\n";
const palette = { key: "status", label: "Status", kind: "status", options: [{ value: "on_track", label: "On track", tone: "positive" }, { value: "at_risk", label: "At risk", tone: "warning" }] };
const briefSpec = { version: 1, sections: [{ key: "summary", title: "Summary", description: null, fields: [{ key: "headline", label: "Headline", kind: "text" }, palette, { key: "risks", label: "Risks", kind: "list" }] }] };
const briefExample = { headline: "Renewal is on schedule", status: "on_track", risks: ["Pricing review", "Contract dates"] };

/** Every resource type has one or two assigned records on the seeded specialist. */
function seed(api: Api) {
  const { state } = api;
  seedSkill(state, wireSkill(ids.researchSkill, "Research brief", "Collects sources and drafts a brief.", { tags: ["research"], requiredTools: ["web_search"] }), { body: skillBody, files: { "scripts/collect.py": collectScript, "reference/outline.md": outlineNotes, "config/limits.json": "{ \"max_sources\": 5 }\n" } });
  seedSkill(state, wireSkill(ids.plainSkill, "Plain notes", "Keeps short notes."), { body: "Keep notes short.\n" });
  state.catalogs.artifactTypes.push(
    wireArtifactType(ids.briefArtifact, "account_brief", "Account brief", "A one-page account update.", { renderSpec: briefSpec, exampleContent: briefExample, requiresReview: true }),
    wireArtifactType(ids.bareArtifact, "meeting_notes", "Meeting notes", "Notes from one meeting."),
  );
  state.catalogs.knowledgeBases.push(wireKnowledgeBase(ids.handbookKb, "Team handbook", "Policies and onboarding guides.", { group: "People", sourceType: "files", sourcePaths: ["handbook/policies.pdf", "handbook/onboarding.md"], files: 12, documents: 12, chunks: 340, status: "completed", chunkSize: 800, overlap: 10, strategy: "semantic", embeddingModel: "text-embedding-3-large", rerankerModel: "rerank-v3" }));
  state.catalogs.guardrails.push({
    ...wireGuardrail(ids.piiGuardrail, "PII detection", "Blocks replies that expose personal data.", { stage: "response", mode: "blocking", evaluator: "llm", cadence: "every_turn", policy: "Never reveal a customer's personal data.", replacement: "I can’t share that information.", model: "guard-model" }),
    config_schema: { type: "object", properties: {}, required: [] },
  });
  for (const record of [state.configs[specialistId], state.sub] as Record<string, unknown>[]) {
    record.skill_ids = [ids.researchSkill, ids.plainSkill];record.artifact_type_ids = [ids.briefArtifact, ids.bareArtifact];
    record.knowledge_base_ids = [ids.handbookKb];record.guardrail_ids = [ids.piiGuardrail];record.tool_ids = [ids.secondTool];
  }
}
const start = async (context: Parameters<typeof connect>[0], page: Page, section: DetailSection, prepare?: (api: Api) => void) => {
  const { api } = await connect(context, page, undefined, fixture => { seed(fixture);prepare?.(fixture); });
  await openSpecialist(page, section);
  return api;
};

// ---- Wire --------------------------------------------------------------------------------------
const skillDetail = (id: string) => `GET /api/v1/skills/${id}`;
const skillContent = (id: string, file?: string) => (call: { method: string; path: string; search?: string }) => call.method === "GET" && (file===undefined?call.path.startsWith(`/api/v1/skills/${id}/files/`):call.path===`/api/v1/skills/${id}/files/${file.split("/").map(encodeURIComponent).join("/")}`);
const artifactDetail = (id: string) => `GET /api/v1/artifact-types/${id}`;
/** A request for one tool, knowledge base or guardrail by ID. The overlays must never send one. */
const recordDetail = /^GET \/api\/v1\/((knowledge-bases|tools|tenant\/guardrails|guardrails)\/[^/]+|agent\/tools\/(?!catalog$)[^/]+)/;

// ---- Landmarks ---------------------------------------------------------------------------------
const panel = (page: Page) => page.locator("acorn-drawer[open] #agent-resource-details-drawer");
const opener = (page: Page, name: string) => page.locator("main.agents-main").getByRole("button", { name: `View ${name} details`, exact: true, includeHidden: true });
const title = (page: Page, name: string) => panel(page).getByRole("heading", { level: 2, name, exact: true });
const close = (page: Page) => panel(page).getByRole("button", { name: "Close resource details", exact: true });
const fileError = (path: string) => `Couldn’t load ${path}.`;
const retry = (page: Page) => panel(page).getByRole("button", { name: /^Retry loading / });
/** Acorn Button marks a pending action with its `loading` attribute, which also blocks its clicks. */
const busyRetry = (page: Page) => panel(page).locator("acorn-button[loading]").filter({ has: page.getByRole("button", { name: /^Retry loading / }) });
const tab = (page: Page, name: string) => panel(page).getByRole("tab", { name, exact: true });
const tabPanel = (page: Page) => panel(page).getByRole("tabpanel");
const fileTree = (page: Page) => panel(page).getByRole("tree", { name: "Skill files", exact: true, includeHidden: true });
const fileView = (page: Page) => panel(page).locator(".skill-file-reader");
const renderedFile = (page: Page) => fileView(page).locator("[data-acorn-content-preview-rendered]");
const fileTitle = (page: Page) => fileView(page).locator("[data-acorn-content-preview-title]");
const fileRetry = (page: Page) => fileView(page).getByRole("button", { name: "Retry loading file", exact: true });
const skillFilesTab = (page: Page) => panel(page).getByRole("tab", { name: /^Files · / });
const fileItem = (page: Page, path: string) => fileTree(page).getByRole("treeitem", { name: path.split("/").at(-1), exact: true, includeHidden: true });
async function openSkillFileTree(page: Page) {
  if (await skillFilesTab(page).getAttribute("aria-selected") !== "true") await skillFilesTab(page).click();
  const back = panel(page).getByRole("button", { name: "Back to files", exact: true });
  if (await back.isVisible()) await back.click();
}
async function chooseFile(page: Page, path: string) {
  await openSkillFileTree(page);
  await fileItem(page, path).click();
  await expect(fileItem(page, path)).toHaveAttribute("aria-selected", "true");
}
const fact = (page: Page, term: string, scope: Locator = panel(page)) => scope.locator("dl > div").filter({ has: page.locator("dt", { hasText: new RegExp(`^${term}$`) }) }).locator("dd");
const pageHeading = (page: Page) => page.locator("#agents-page-heading");
/** Controls that would change a resource or its assignment. None may appear in a read-only overlay. */
const mutating = (page: Page) => panel(page).getByRole("button", { name: /save|reset|edit|remove|delete|test|run|upload|download|assign|search/i });
const editable = (page: Page) => panel(page).locator([
  "input:enabled:not([type=hidden], [readonly], [aria-readonly=true], acorn-content-preview input[type=radio])",
  "textarea:enabled:not([readonly])",
  "select:enabled:not(acorn-select[readonly] select)",
  "[contenteditable=true]",
].join(", ")).filter({ visible: true });

async function open(page: Page, name: string) {
  await opener(page, name).click();
  await expect(title(page, name)).toBeVisible();
  await expect(title(page, name)).toBeFocused();
  await expect(close(page)).toBeInViewport({ ratio: 1 });
}
async function expectReadOnly(page: Page) {
  await expect(mutating(page)).toHaveCount(0);
  await expect(editable(page)).toHaveCount(0);
}
async function expectSameAgent(page: Page, section: DetailSection) {
  await expect(pageHeading(page)).toContainText("SDK Specialist");
  await expect(page).toHaveURL(new RegExp(`/${specialistId}/${section}(\\?|$)`));
}

test("sdk/config.agents.resources.open-detail", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Two tools share one name and both are assigned; a skill and an artifact type are disabled for new assignments.
  const api = await start(context, page, "skills", fixture => {
    const { state } = fixture;
    Object.assign(state.catalogs.tools.find(tool => tool.id === ids.secondTool)!, { group: "Research", approval_required: true, available: true, kind: "system" });
    state.catalogs.skills.find(skill => skill.id === ids.plainSkill)!.available = false;
    state.catalogs.artifactTypes.find(type => type.id === ids.bareArtifact)!.available = false;
    for (const record of [state.configs[specialistId], state.sub] as Record<string, unknown>[]) record.tool_ids = [ids.firstTool, ids.secondTool];
  });

  // Skill and artifact type: the overlay fetches the record's detail, once.
  let since = mark(api);
  await open(page, "Research brief");
  await expect(panel(page).getByText("Collects sources and drafts a brief.", { exact: true })).toBeVisible();
  await expectCalls(api, skillDetail(ids.researchSkill), 1, since);
  await expectSameAgent(page, "skills");await expectReadOnly(page);
  await expect(opener(page, "Research brief")).toHaveAttribute("aria-expanded", "true");
  await clickSettledClose(close(page));
  await opener(page, "Plain notes").click();
  await expect(title(page, "Plain notes")).toBeFocused();
  await expect(panel(page)).toHaveCount(1);await expect(panel(page).getByRole("heading", { level: 2 })).toHaveCount(1);
  await expect(panel(page).getByText("Keeps short notes.", { exact: true })).toBeVisible();
  // An assigned record that is disabled for new assignments is still read, and says so.
  await expect(fact(page, "Status")).toHaveText("Unavailable");
  await expectCalls(api, skillDetail(ids.plainSkill), 1, since);await expectCalls(api, skillDetail(ids.researchSkill), 1, since);
  expect(callsTo(api, skillDetail(ids.plainSkill), since)[0].search).toBe("");

  await clickSettledClose(close(page));
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href*="/artifacts"]').click();
  await expect(panel(page)).toHaveCount(0);
  since = mark(api);
  await open(page, "Account brief");
  await expect(panel(page).getByText("A one-page account update.", { exact: true })).toBeVisible();
  await expectCalls(api, artifactDetail(ids.briefArtifact), 1, since);
  await expectSameAgent(page, "artifacts");await expectReadOnly(page);
  await clickSettledClose(close(page));
  await opener(page, "Meeting notes").click();
  await expect(title(page, "Meeting notes")).toBeFocused();
  await expect(fact(page, "Status")).toHaveText("Unavailable");
  await expectCalls(api, artifactDetail(ids.bareArtifact), 1, since);
  expect(callsTo(api,artifactDetail(ids.bareArtifact),since)[0].search).toBe("");

  // Tool, knowledge base and guardrail: the catalog record, with no request for the record itself.
  await clickSettledClose(close(page));
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href*="/tools"]').click();
  since = mark(api);
  // Two assigned tools share a name; each row opens its own record, chosen by ID.
  await expect(opener(page, "Same tool name")).toHaveCount(2);
  // The read-only Tools collection keeps the description and catalog status in separate columns.
  // Find each same-named resource by its own description, rather than its position.
  const sameName = (text: string) => page.locator("main.agents-main").getByRole("row", { includeHidden: true }).filter({ hasText: text }).getByRole("button", { name: "View Same tool name details", exact: true, includeHidden: true });
  const tools = { nth: (index: 0 | 1) => sameName(index === 0 ? "First identity" : "Second identity") };
  await tools.nth(1).click();
  await expect(title(page, "Same tool name")).toBeFocused();
  await expect(panel(page).getByText("Second identity", { exact: true })).toBeVisible();
  await expect(panel(page).getByText("First identity", { exact: true })).toHaveCount(0);
  await expect(tools.nth(1)).toHaveAttribute("aria-expanded", "true");await expect(tools.nth(0)).toHaveAttribute("aria-expanded", "false");
  // The tool's own facts, and nothing that would test or edit it.
  await expect(fact(page, "Availability")).toHaveText("Available");
  await expect(fact(page, "Group")).toHaveText("Research");
  await expect(fact(page, "Source")).toHaveText("Built in");
  await expect(fact(page, "Approval")).toHaveText("Required before each use");
  await expectSameAgent(page, "tools");await expectReadOnly(page);
  // Escape closes this Panel too and gives focus back to the row that opened it.
  await page.keyboard.press("Escape");
  await expect(panel(page)).toHaveCount(0);await expect(tools.nth(1)).toBeFocused();
  // The first tool is opened and its catalog read is held; the second is opened and answers; the late
  // answer for the first must not replace it.
  const late = api.hold(`GET /api/v1/tools/${ids.firstTool}`);
  await tools.nth(0).click();await late.held;
  await clickSettledClose(close(page));
  await tools.nth(1).click();
  await expect(panel(page).getByText("Second identity", { exact: true })).toBeVisible();
  late.release();
  await page.waitForTimeout(300);
  await expect(panel(page).getByText("Second identity", { exact: true })).toBeVisible();
  await expect(panel(page).getByText("First identity", { exact: true })).toHaveCount(0);
  await expect(tools.nth(1)).toHaveAttribute("aria-expanded", "true");
  await clickSettledClose(close(page));
  await tools.nth(0).click();
  await expect(panel(page).getByText("First identity", { exact: true })).toBeVisible();
  await expect(fact(page, "Group")).toHaveCount(0);await expect(fact(page, "Approval")).toHaveText("Not required");
  // Close gives focus back to the row whose details were showing, not the row that first opened the Panel.
  await clickSettledClose(close(page));
  await expect(panel(page)).toHaveCount(0);await expect(tools.nth(0)).toBeFocused();

  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href*="/knowledge-bases"]').click();
  await open(page, "Team handbook");
  await expect(panel(page).getByText("Policies and onboarding guides.", { exact: true })).toBeVisible();
  await expectSameAgent(page, "knowledge-bases");await expectReadOnly(page);
  await clickSettledClose(close(page));
  await expect(panel(page)).toHaveCount(0);await expect(opener(page, "Team handbook")).toBeFocused();

  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href*="/guardrails"]').click();
  await open(page, "PII detection");
  await expect(panel(page).getByText("Blocks replies that expose personal data.", { exact: true })).toBeVisible();
  await expectSameAgent(page, "guardrails");await expectReadOnly(page);

  expect(callsTo(api,recordDetail,since).map(call=>call.path)).toEqual([`/api/v1/tools/${ids.secondTool}`,`/api/v1/tools/${ids.firstTool}`,`/api/v1/tools/${ids.secondTool}`,`/api/v1/tools/${ids.firstTool}`,`/api/v1/knowledge-bases/${ids.handbookKb}`,`/api/v1/guardrails/${ids.piiGuardrail}`]);
  // No raw identifier is shown for any resource.
  for (const id of Object.values(ids)) await expect(page.getByText(id, { exact: false })).toHaveCount(0);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.detail-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const cases = [
    { section: "skills", name: "Research brief", other: "Plain notes", read: skillDetail(ids.researchSkill), message: "Couldn’t load this skill.", loaded: "Collects sources and drafts a brief." },
    { section: "artifacts", name: "Account brief", other: "Meeting notes", read: artifactDetail(ids.briefArtifact), message: "Couldn’t load this artifact type.", loaded: "A one-page account update." },
  ] as const;
  const api = await start(context, page, "skills");
  for (const item of cases) {
    if (item.section !== "skills") await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href*="/${item.section}"]`).click();
    api.failures.set(item.read, 503);
    let since = mark(api);
    await open(page, item.name);
    await expect(panel(page).getByRole("alert")).toHaveText(item.message);
    await expect(retry(page)).toHaveAccessibleName(item.section === "skills" ? "Retry loading skill" : "Retry loading artifact type");
    await expect(panel(page).getByText(item.loaded, { exact: true })).toHaveCount(0);
    await expectSameAgent(page, item.section);
    // A failed Retry keeps the error and the action; it reads the same record again.
    await retry(page).click();
    await expectCalls(api, item.read, 2, since);
    await expect(panel(page).getByRole("alert")).toHaveText(item.message);
    await expect(busyRetry(page)).toHaveCount(0);
    // Retry while a request is pending sends one request, not two.
    api.failures.delete(item.read);
    since = mark(api);
    const pending = api.hold(item.read);
    await retry(page).click();await pending.held;
    // While it is pending the error and its action stay in place, and the action shows that it is busy.
    await expect(panel(page).getByRole("alert")).toHaveText(item.message);
    await expect(busyRetry(page)).toHaveCount(1);
    // A second activation, by pointer and by script, sends nothing.
    await retry(page).click({ force: true });await retry(page).evaluate((button: HTMLButtonElement) => button.click());
    await page.waitForTimeout(200);
    expect(callsTo(api, item.read, since)).toHaveLength(1);
    pending.release();
    await expect(panel(page).getByText(item.loaded, { exact: true })).toBeVisible();
    await expect(panel(page).getByRole("alert")).toHaveCount(0);await expect(retry(page)).toHaveCount(0);
    expect(callsTo(api, item.read, since)).toHaveLength(1);
    // The Retry button had focus and is gone: focus is on the Panel's heading, not lost to the page.
    await expect(title(page, item.name)).toBeFocused();
    // The error belonged to that record: another record opened after it loads normally.
    await clickSettledClose(close(page));
    await opener(page, item.other).click();
    await expect(title(page, item.other)).toBeVisible();await expect(panel(page).getByRole("alert")).toHaveCount(0);
    await clickSettledClose(close(page));
  }
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.detail.close", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await start(context, page, "config");
  // An unsaved Config draft exists before the overlay opens.
  await enterAgentEdit(page);
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Draft kept across the overlay");
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href*="/skills"]').click();
  const since = mark(api), assigned = () => [...(api.state.configs[specialistId].skill_ids as string[])];
  const before = assigned();

  // Close button: focus returns to the control that opened the overlay.
  await open(page, "Research brief");
  await clickSettledClose(close(page));
  await expect(panel(page)).toHaveCount(0);
  await expect(opener(page, "Research brief")).toBeFocused();
  await expect(opener(page, "Research brief")).toHaveAttribute("aria-expanded", "false");
  // Escape does the same, from inside the overlay's content.
  await open(page, "Research brief");
  await chooseFile(page, "scripts/collect.py");
  await expect(fileView(page).getByText("print(sources.collect())")).toBeVisible();
  await fileItem(page, "scripts/collect.py").focus();
  await page.keyboard.press("Escape");
  await expect(panel(page)).toHaveCount(0);
  await expect(opener(page, "Research brief")).toBeFocused();
  // Closing while the detail is still loading drops the late answer and leaves nothing behind.
  const pending = api.hold(skillDetail(ids.plainSkill));
  await opener(page, "Plain notes").click();await pending.held;
  await clickSettledClose(close(page));
  await expect(panel(page)).toHaveCount(0);await expect(opener(page, "Plain notes")).toBeFocused();
  pending.release();
  await expect(panel(page)).toHaveCount(0);

  // Same agent, same section, same assignments, same draft; nothing was written.
  await expectSameAgent(page, "skills");
  await expect(opener(page, "Research brief")).toBeVisible();await expect(opener(page, "Plain notes")).toBeVisible();
  expect(assigned()).toEqual(before);
  await expect(page.getByRole("main").getByText("Unsaved changes", { exact: true })).toBeVisible();
  await open(page, "Research brief");
  await page.goBack();
  await expect(panel(page)).toHaveCount(0);
  await expectSameAgent(page, "config");
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Draft kept across the overlay");
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.skill.file-select", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await start(context, page, "skills");
  await open(page, "Research brief");
  await expect(tab(page, "Overview")).toHaveAttribute("aria-selected", "true");
  await openSkillFileTree(page);
  for (const path of ["SKILL.md", "scripts/collect.py", "reference/outline.md", "config/limits.json"]) {
    await expect(fileItem(page, path)).toBeVisible();
  }
  await chooseFile(page, "SKILL.md");
  await expect(fileTitle(page)).toHaveText("SKILL.md");
  await expect(renderedFile(page).getByText("Collect sources before drafting.", { exact: true })).toBeVisible();
  await expect(panel(page).getByRole("heading", { name: "Research brief", exact: true })).toHaveCount(1);
  await expect(fileView(page).getByRole("heading", { level: 3, name: "Steps", exact: true })).toBeVisible();

  const sinceRead = mark(api);
  const pending = api.hold(skillContent(ids.researchSkill, "scripts/collect.py"));
  await chooseFile(page, "scripts/collect.py");await pending.held;
  await expect(fileView(page).getByRole("status")).toContainText("Loading file");
  await expect(fileView(page)).toHaveAttribute("aria-busy", "true");
  await expect(fileView(page).getByText("Collect sources before drafting.", { exact: true })).toHaveCount(0);
  pending.release();
  await expect(fileView(page).getByText("print(sources.collect())")).toBeVisible();
  await expect(fileTitle(page)).toHaveText("scripts/collect.py");
  await expect(fileView(page)).not.toHaveAttribute("aria-busy", "true");
  expect(callsTo(api, skillContent(ids.researchSkill, "scripts/collect.py"), sinceRead)).toHaveLength(1);

  // Markdown file: rendered as formatted text, not as source.
  const since = mark(api);
  await chooseFile(page, "reference/outline.md");
  await expect(fileView(page).getByRole("heading", { name: "Outline", exact: true })).toBeVisible();
  await expect(renderedFile(page).getByText("Start with the customer question.", { exact: true })).toBeVisible();
  await expect(fileView(page).getByText("## Outline").filter({ visible: true })).toHaveCount(0);
  expect(callsTo(api, skillContent(ids.researchSkill, "reference/outline.md"), since)).toHaveLength(1);

  // A file that is no longer there: the file's own error, with the skill detail still shown.
  api.failures.set(`GET /api/v1/skills/${ids.researchSkill}/files/config/limits.json`, 404);
  await chooseFile(page, "config/limits.json");
  await expect(fileView(page).getByRole("alert")).toContainText(fileError("config/limits.json"));
  await expect(title(page, "Research brief")).toBeVisible();
  await expect(tab(page, "Overview")).toBeVisible();
  api.failures.delete(`GET /api/v1/skills/${ids.researchSkill}/files/config/limits.json`);

  await clickSettledClose(close(page));
  await opener(page, "Plain notes").click();
  await expect(title(page, "Plain notes")).toBeVisible();
  await chooseFile(page, "SKILL.md");
  await expect(renderedFile(page).getByText("Keep notes short.", { exact: true })).toBeVisible();
  await expect(fileTree(page).getByRole("treeitem")).toHaveCount(1);

  await expectReadOnly(page);await expectSameAgent(page, "skills");
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.skill.file-switch", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await start(context, page, "skills");
  await open(page, "Research brief");
  const since = mark(api);
  // The first file's answer is held; a second file is chosen and answers first.
  const first = api.hold(skillContent(ids.researchSkill, "scripts/collect.py"));
  await chooseFile(page, "scripts/collect.py");await first.held;
  await chooseFile(page, "reference/outline.md");
  await expect(renderedFile(page).getByText("Start with the customer question.", { exact: true })).toBeVisible();
  // The late answer for the first file must not replace the chosen file's content.
  first.release();
  await expect.poll(() => callsTo(api, skillContent(ids.researchSkill), since).length).toBe(2);
  await page.waitForTimeout(300);
  await expect(fileTitle(page)).toHaveText("reference/outline.md");
  await expect(renderedFile(page).getByText("Start with the customer question.", { exact: true })).toBeVisible();
  await expect(panel(page).getByText("print(sources.collect())")).toHaveCount(0);
  await expect(panel(page).getByText(/^Loading /)).toHaveCount(0);

  // The same holds when the late answer is a failure: no error appears on the chosen file.
  const failing = api.hold(skillContent(ids.researchSkill, "config/limits.json"), { when: "before" });
  await chooseFile(page, "config/limits.json");await failing.held;
  api.failures.set(`GET /api/v1/skills/${ids.researchSkill}/files/config/limits.json`, 503);
  await chooseFile(page, "reference/outline.md");
  failing.release();
  await page.waitForTimeout(300);
  api.failures.delete(`GET /api/v1/skills/${ids.researchSkill}/files/config/limits.json`);
  await expect(panel(page).getByRole("alert")).toHaveCount(0);
  await expect(renderedFile(page).getByText("Start with the customer question.", { exact: true })).toBeVisible();

  // The file whose answer was ignored is read again when it is chosen.
  const again = mark(api);
  await chooseFile(page, "scripts/collect.py");
  await expect(fileView(page).getByText("print(sources.collect())")).toBeVisible();
  expect(callsTo(api, skillContent(ids.researchSkill, "scripts/collect.py"), again)).toHaveLength(1);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.skill.file-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await start(context, page, "skills");
  await open(page, "Research brief");
  const reopen = async () => {
    await clickSettledClose(close(page));
    await expect(panel(page)).toHaveCount(0);
    await expect(opener(page, "Research brief")).toBeFocused();
    await open(page, "Research brief");
  };
  const content=`GET /api/v1/skills/${ids.researchSkill}/files/scripts/collect.py`,file="scripts/collect.py";
  for (const status of [503, 404]) {
    api.failures.set(content, status);
    let since = mark(api);
    await chooseFile(page, file);
    // The chosen path is kept with its error; the rest of the skill detail stays.
    await expect(fileView(page).getByRole("alert")).toContainText(fileError(file));
    await expect(fileItem(page, file)).toHaveAttribute("aria-selected", "true");
    await expect(title(page, "Research brief")).toBeVisible();
    await expect(tab(page, "Overview")).toBeVisible();
    expect(callsTo(api, skillContent(ids.researchSkill, file), since)).toHaveLength(1);

    api.failures.delete(content);
    since = mark(api);
    await fileRetry(page).click();
    await expect(fileView(page).getByText("print(sources.collect())")).toBeVisible();
    await expect(panel(page).getByRole("alert")).toHaveCount(0);
    expect(callsTo(api, skillContent(ids.researchSkill, file), since)).toHaveLength(1);
    expect(callsTo(api, skillDetail(ids.researchSkill), since)).toHaveLength(0);

    // Reopening the detail starts a new read as well.
    const referenceContent=`GET /api/v1/skills/${ids.researchSkill}/files/reference/outline.md`;api.failures.set(referenceContent, status);
    await reopen();
    await chooseFile(page, "reference/outline.md");
    await expect(fileView(page).getByRole("alert")).toContainText(fileError("reference/outline.md"));
    api.failures.delete(referenceContent);
    await reopen();
    since = mark(api);
    await chooseFile(page, "reference/outline.md");
    await expect(renderedFile(page).getByText("Start with the customer question.", { exact: true })).toBeVisible();
    expect(callsTo(api, skillContent(ids.researchSkill, "reference/outline.md"), since)).toHaveLength(1);

    await reopen();
  }
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.artifact.preview", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await start(context, page, "artifacts");
  const since = mark(api);
  // An artifact type with an example: the example is rendered under its own section and field labels.
  await open(page, "Account brief");
  const preview = panel(page).getByRole("region", { name: "Preview", exact: true });
  await expect(preview.getByRole("heading", { level: 3, name: "Preview", exact: true })).toBeVisible();
  await expect(preview.getByText("Summary", { exact: true })).toBeVisible();
  await expect(preview.getByText("Renewal is on schedule", { exact: true })).toBeVisible();
  // A status shows its option's label, not the stored value; a list shows each entry.
  await expect(preview.getByText("On track", { exact: true })).toBeVisible();
  await expect(preview.getByText("Pricing review", { exact: true })).toBeVisible();
  await expect(preview.getByText("Contract dates", { exact: true })).toBeVisible();
  await expect(preview.getByText("on_track")).toHaveCount(0);
  await expect(fact(page, "Review")).toHaveText("Required before use");
  await expectReadOnly(page);

  // An artifact type with no example says so; it is not shown as an empty example or as an error.
  await clickSettledClose(close(page));
  await opener(page, "Meeting notes").click();
  await expect(title(page, "Meeting notes")).toBeVisible();
  const missing = panel(page).getByRole("region", { name: "Preview", exact: true });
  await expect(missing.getByText("No example content is registered for this artifact type.", { exact: true })).toBeVisible();
  await expect(missing.locator("dl")).toHaveCount(0);await expect(panel(page).getByRole("alert")).toHaveCount(0);
  await expectReadOnly(page);

  // Only the two type reads were sent: no artifact instance is created or fetched.
  await expectCalls(api, artifactDetail(ids.briefArtifact), 1, since);await expectCalls(api, artifactDetail(ids.bareArtifact), 1, since);
  expect(callsTo(api, /\/api\/v1\/artifacts(\/|$)/, since).map(call => `${call.method} ${call.path}`)).toEqual([]);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("assigned artifact details render an A2MDX example read-only", async ({ page, context }) => {
  const artifactId = "b1000000-0000-4000-8000-000000000013";
  const summary = "Two renewals are ready for review.";
  const api = await start(context, page, "artifacts", ({ state }) => {
    const artifact = wireArtifactType(artifactId, "renewal_summary", "Renewal summary", "Highlights upcoming renewals.");
    state.catalogs.artifactTypes.push({
      ...artifact,
      mdx_source: '@surface example catalog=basic\n@root\n<Card id="summary" title="Renewals"><Text id="description">{{ /summary }}</Text></Card>',
      example_data: { "/summary": summary },
      has_custom_renderer: true,
    });
    const specialist = state.configs[specialistId] as Record<string, unknown>;
    specialist.artifact_type_ids = [ids.briefArtifact, ids.bareArtifact, artifactId];
  });
  const since = mark(api);
  await open(page, "Renewal summary");
  const preview = panel(page).getByRole("region", { name: "Preview", exact: true });
  await expect(preview.getByText(summary, { exact: true })).toBeVisible();
  await expectReadOnly(page);
  await expectCalls(api, artifactDetail(artifactId), 1, since);
  expect(callsTo(api, /\/api\/v1\/artifacts(\/|$)/, since)).toEqual([]);
  expectNoWrites(api);
});

const knowledgeTabs = ["Overview", "Files", "Content", "Search preview"];
async function openHandbook(context: Parameters<typeof connect>[0], page: Page) {
  const api = await start(context, page, "knowledge-bases");
  const since = mark(api);
  await open(page, "Team handbook");
  await expect(panel(page).getByRole("tablist", { name: "Knowledge base sections", exact: true })).toBeVisible();
  await expect(panel(page).getByRole("tab")).toHaveText(knowledgeTabs);
  await expect(tabPanel(page).getByText("Policies and onboarding guides.", { exact: true })).toBeVisible();
  await expect(tabPanel(page)).toHaveAccessibleName("Overview");
  await expect(tabPanel(page).getByRole("term").first()).toHaveText("Description");
  return { api, since };
}
/** Nothing was requested for the knowledge base itself, its files, its content or a search. */
function expectNoKnowledgeRequests(api: Api, since: number) {
  expect(callsTo(api, /\/api\/v1\/knowledge-bases\/[^/]+\//, since).map(call => `${call.method} ${call.path}`)).toEqual([]);
  expectNoWrites(api);
}
/** A view shows what the record says as facts. A sentence about what the view does not load is an implementation note, and none is shown. */
const implementationNotes = /isn’t loaded|aren’t loaded|can’t be run|in this view|reported/i;
const terms = (page: Page) => tabPanel(page).locator("dl > div > dt");

test("sdk/config.agents.resources.knowledge.overview", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api, since } = await openHandbook(context, page);
  await expect(tab(page, "Overview")).toHaveAttribute("aria-selected", "true");
  await expect(tabPanel(page).getByRole("heading", { name: "Statistics", exact: true })).toBeVisible();
  await expect(fact(page, "Availability")).toHaveText("Available");
  await expect(fact(page, "Status")).toHaveText("Ready");
  await expect(fact(page, "Group")).toHaveText("People");
  await expect(fact(page, "Source")).toHaveText("Files");
  await expect(panel(page).getByText(implementationNotes)).toHaveCount(0);
  await expectReadOnly(page);await expectSameAgent(page, "knowledge-bases");
  await clickSettledClose(close(page));
  // One read of the catalog list, and none of the knowledge base itself.
  expect(callsTo(api, `GET /api/v1/knowledge-bases/${ids.handbookKb}`, since)).toHaveLength(1);
  expectNoKnowledgeRequests(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.knowledge.files", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api, since } = await openHandbook(context, page);
  await tab(page, "Files").click();
  await expect(tab(page, "Files")).toHaveAttribute("aria-selected", "true");
  // The record's own counts and the source paths it names; no list of files, and no claim that files were loaded.
  await expect(terms(page)).toHaveText(["Files", "Documents"]);
  await expect(fact(page, "Files", tabPanel(page))).toHaveText("12");
  await expect(fact(page, "Documents", tabPanel(page))).toHaveText("12");
  await expect(tabPanel(page).getByRole("heading", { level: 3, name: "Sources", exact: true })).toBeVisible();
  await expect(tabPanel(page).getByRole("list", { name: "Sources", exact: true }).getByRole("listitem")).toHaveText(["handbook/policies.pdf", "handbook/onboarding.md"]);
  await expect(tabPanel(page).getByText(/no files/i)).toHaveCount(0);await expect(panel(page).getByText(implementationNotes)).toHaveCount(0);
  await expect(panel(page).getByRole("button", { name: /upload|download|add|remove/i })).toHaveCount(0);
  await expect(panel(page).getByRole("link")).toHaveCount(0);
  await expectReadOnly(page);
  expectNoKnowledgeRequests(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.knowledge.content", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api, since } = await openHandbook(context, page);
  await tab(page, "Content").click();
  await expect(tab(page, "Content")).toHaveAttribute("aria-selected", "true");
  // What the record says about its content: how much there is and how it was chunked. No chunk text is shown.
  await expect(terms(page)).toHaveText(["Chunks", "Chunk size", "Overlap", "Chunking"]);
  await expect(fact(page, "Chunks", tabPanel(page))).toHaveText("340");
  await expect(fact(page, "Chunk size", tabPanel(page))).toHaveText("800");
  await expect(fact(page, "Overlap")).toHaveText("10%");await expect(fact(page, "Chunking")).toHaveText("Semantic");
  // Not shown as an empty knowledge base.
  await expect(tabPanel(page).getByText(/no content|no chunks|empty/i)).toHaveCount(0);await expect(panel(page).getByText(implementationNotes)).toHaveCount(0);
  await expectReadOnly(page);
  expectNoKnowledgeRequests(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.knowledge.search", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api, since } = await openHandbook(context, page);
  await tab(page, "Search preview").click();
  await expect(tab(page, "Search preview")).toHaveAttribute("aria-selected", "true");
  // The record's search settings, as facts.
  await expect(terms(page)).toHaveText(["Embedding model", "Reranker"]);
  await expect(fact(page, "Embedding model").locator("acorn-model-chip")).toHaveAttribute("model", "text-embedding-3-large");
  await expect(fact(page, "Reranker").locator("acorn-model-chip")).toHaveAttribute("model", "rerank-v3");
  // No search box and no search action: nothing here can start a search.
  await expect(panel(page).getByRole("searchbox")).toHaveCount(0);await expect(panel(page).getByRole("textbox")).toHaveCount(0);await expect(panel(page).getByRole("combobox")).toHaveCount(0);
  await expect(panel(page).getByRole("button", { name: /search/i })).toHaveCount(0);
  await expect(panel(page).getByText(implementationNotes)).toHaveCount(0);
  await expectReadOnly(page);
  for (const name of [...knowledgeTabs].reverse()) {
    await tab(page, name).click();
    await expect(tab(page, name)).toHaveAttribute("aria-selected", "true");
    await expect(tabPanel(page)).toHaveAccessibleName(name);
  }
  await expect(title(page, "Team handbook")).toBeVisible();
  expect(callsTo(api, `GET /api/v1/knowledge-bases/${ids.handbookKb}`, since)).toHaveLength(1);
  expect(callsTo(api, /search/, since).map(call => `${call.method} ${call.path}`)).toEqual([]);
  expectNoKnowledgeRequests(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.guardrail.inspect", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await start(context, page, "guardrails");
  const since = mark(api);
  await open(page, "PII detection");
  await expect(panel(page).getByText("Blocks replies that expose personal data.", { exact: true })).toBeVisible();
  await expect(fact(page, "Applies to")).toHaveText("Response");
  await expect(fact(page, "Execution mode")).toHaveText("Blocking");
  await expect(fact(page, "Evaluator")).toHaveText("LLM");
  await expect(panel(page).locator("acorn-configuration-form")).toHaveJSProperty("mode", "display");
  await expect(fact(page, "Model").locator("acorn-model-chip")).toHaveAttribute("model", "guard-model");
  await expect(panel(page).getByRole("textbox", { name: "Policy", exact: true })).toHaveValue("Never reveal a customer's personal data.");
  await expect(panel(page).getByRole("textbox", { name: "Failure message", exact: true })).toHaveValue("I can’t share that information.");
  // Read-only: no field can be edited and nothing can be saved or reset.
  await expectReadOnly(page);await expectSameAgent(page, "guardrails");
  await expect(panel(page).getByRole("button", { name: /save|reset/i })).toHaveCount(0);
  await expect(panel(page).getByRole("switch")).toHaveCount(0);await expect(panel(page).getByRole("checkbox")).toHaveCount(0);
  expect(callsTo(api,recordDetail,since).map(call=>call.path)).toEqual([`/api/v1/guardrails/${ids.piiGuardrail}`]);
  expect(callsTo(api, /\/api\/v1\/agents\/[^/]+\/guardrails/, since).filter(call => call.method !== "GET")).toEqual([]);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

// ---- Beyond the 12 rows ------------------------------------------------------------------------
test("p13/a detail that answers after another record was opened does not replace it", async ({ page, context }) => {
  const api = await start(context, page, "skills");
  const stale = api.hold(skillDetail(ids.researchSkill));
  await opener(page, "Research brief").click();await stale.held;
  // The first load shows a loading state under the resource's heading, not an empty or error state.
  await expect(title(page, "Research brief")).toBeFocused();
  await expect(panel(page).getByRole("status").filter({ hasText: "Loading details…" })).toHaveCount(1);
  await expect(panel(page).locator("[aria-busy=true] acorn-loading-indicator")).toHaveCount(1);
  expect(await panel(page).getByRole("status").evaluateAll(nodes => nodes.some(node => node.closest("[aria-busy=true]")))).toBe(false);
  await expect(panel(page).getByRole("alert")).toHaveCount(0);
  await clickSettledClose(close(page));
  await opener(page, "Plain notes").click();
  await expect(panel(page).getByText("Keeps short notes.", { exact: true })).toBeVisible();
  stale.release();
  await page.waitForTimeout(300);
  await expect(title(page, "Plain notes")).toBeVisible();
  await expect(panel(page).getByText("Keeps short notes.", { exact: true })).toBeVisible();
  await expect(panel(page).getByText("Collects sources and drafts a brief.", { exact: true })).toHaveCount(0);
  await expect(panel(page).getByText("Loading details…", { exact: true })).toHaveCount(0);
  await expect(panel(page).getByRole("combobox")).toHaveCount(0);
  expectNoWrites(api);
});

test("p13/a catalog record that fails to load shows an error with Retry, and a missing record says so without an ID", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await start(context, page, "knowledge-bases", fixture => {
    seedAssignedOnly(fixture.state,'guardrails',{id:'retired_guardrail',label:'Unavailable guardrail',available:false});
    for (const record of [fixture.state.configs[specialistId], fixture.state.sub] as Record<string, unknown>[]) record.guardrail_ids = [ids.piiGuardrail, "retired_guardrail"];
  });
  api.failures.set(`GET /api/v1/knowledge-bases/${ids.handbookKb}`, 503);
  await opener(page, "Team handbook").click();
  await expect(title(page, "Team handbook")).toBeFocused();
  await expect(panel(page).getByRole("alert")).toHaveText("Couldn’t load this knowledge base.");
  api.failures.delete(`GET /api/v1/knowledge-bases/${ids.handbookKb}`);
  await retry(page).click();
  await expect(fact(page, "Files", tabPanel(page))).toHaveText("12");
  await expect(panel(page).getByRole("alert")).toHaveCount(0);
  await clickSettledClose(close(page));

  await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator('a[href*="/guardrails"]').click();
  // The row names the record without its ID, and so does its control.
  const missing = page.getByRole("main").getByRole("button", { name: "View Unavailable guardrail details", exact: true });
  await expect(missing).toHaveCount(1);await expect(page.getByRole("main").getByText("Unavailable guardrail", { exact: true }).first()).toBeVisible();
  await expect(page.getByText("retired_guardrail")).toHaveCount(0);await expect(page.getByText(/Unavailable resource/)).toHaveCount(0);
  await missing.click();
  // The catalog is named once, in the Panel; the row does not say the same thing beside it.
  await expect(page.getByText(/no longer in the (available )?catalog/)).toHaveCount(1);
  await expect(title(page, "Unavailable guardrail")).toBeFocused();
  // What happened, and what to do next.
  await expect(panel(page).getByRole("heading", { level: 3, name: "This guardrail is no longer in the catalog", exact: true })).toBeVisible();
  await expect(panel(page).getByText("Its details aren’t available. To stop using it, remove it from this agent’s guardrails.", { exact: true })).toBeVisible();
  await expect(panel(page).getByRole("alert")).toHaveCount(0);
  await expect(page.getByText("retired_guardrail")).toHaveCount(0);
  await expect(retry(page)).toHaveCount(0);

  // A skill or artifact type that was deleted after the list was read (Core answers 404) is gone as well:
  // the same state, with no Retry that could only fail again.
  for (const [section, name, read, heading] of [["skills", "Plain notes", skillDetail(ids.plainSkill), "This skill is no longer in the catalog"], ["artifacts", "Meeting notes", artifactDetail(ids.bareArtifact), "This artifact type is no longer in the catalog"]] as const) {
    await clickSettledClose(close(page));
    await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href*="/${specialistId}/${section}"]`).click();
    api.failures.set(read, 404);
    const since = mark(api);
    await opener(page, name).click();
    await expect(title(page, name)).toBeFocused();
    await expect(panel(page).getByRole("heading", { level: 3, name: heading, exact: true })).toBeVisible();
    await expect(panel(page).getByRole("alert")).toHaveCount(0);await expect(retry(page)).toHaveCount(0);
    await expectCalls(api, read, 1, since);
    api.failures.delete(read);
  }
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p13/a knowledge base on the catalog's second page, and one disabled for new assignments, both show their details", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const disabledKb = "b1000000-0000-4000-8000-000000000022";
  const api = await start(context, page, "knowledge-bases", fixture => {
    const { state } = fixture;
    // 100 other knowledge bases fill the first page of the list; the assigned handbook is the 101st record.
    state.catalogs.knowledgeBases.unshift(...Array.from({ length: 100 }, (_, index) => wireKnowledgeBase(`c1000000-0000-4000-8000-${String(index).padStart(12, "0")}`, `Filler base ${index}`, "")));
  });
  // The list reads one page, so it cannot name the record; its details find it on the next page.
  const since = mark(api);
  await page.getByRole("main").getByRole("button", { name: /^View .* details$/ }).click();
  await expect(title(page, "Team handbook")).toBeVisible();
  await expect(panel(page).getByText("Policies and onboarding guides.", { exact: true })).toBeVisible();
  await expect(panel(page).getByText(/no longer in the catalog/)).toHaveCount(0);
  expect(callsTo(api, `GET /api/v1/knowledge-bases/${ids.handbookKb}`, since)).toHaveLength(1);expect(callsTo(api,"GET /api/v1/knowledge-bases",since)).toHaveLength(0);
  expect(callsTo(api, "GET /api/v1/knowledge-bases", since).every(call => new URLSearchParams(call.search).get("include_unavailable") === "true")).toBe(true);
  await clickSettledClose(close(page));

  // A knowledge base that is disabled for new assignments is still this agent's: it is listed and its details say so.
  api.state.catalogs.knowledgeBases.splice(0, 100, wireKnowledgeBase(disabledKb, "Archived notes", "Kept for existing agents.", { available: false }));
  for (const record of [api.state.configs[specialistId], api.state.sub] as Record<string, unknown>[]) record.knowledge_base_ids = [disabledKb];
  await page.reload();
  await expect(pageHeading(page)).toContainText("SDK Specialist");
  await open(page, "Archived notes");
  await expect(fact(page, "Availability")).toHaveText("Unavailable for new assignments");
  await expect(panel(page).getByText(/no longer in the catalog/)).toHaveCount(0);
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("p13/details close when their resource stops being assigned, and focus goes to the page heading", async ({ page, context }) => {
  const api = await start(context, page, "tools");
  await enterAgentEdit(page);
  await open(page, "Same tool name");
  await expect(panel(page).getByText("Second identity", { exact: true })).toBeVisible();
  await page.locator("acorn-resource-assignment").evaluate(element => {
    element.dispatchEvent(new CustomEvent("resource-assignment-change-request", { detail: { selectedIds: [], reason: "select" }, bubbles: true }));
  });
  await expect.poll(() => api.state.configs[specialistId].tool_ids).toEqual([]);
  // The row is gone, so the details of a resource this agent no longer has are closed.
  await expect(opener(page, "Same tool name")).toHaveCount(0);
  await expect(panel(page)).toHaveCount(0);
  await expect(pageHeading(page)).toBeFocused();
});

test("p13/every assigned row keeps its View details control, in read mode and in Edit", async ({ page, context }) => {
  const api = await start(context, page, "skills");
  const rows: [DetailSection, string[]][] = [["skills", ["Research brief", "Plain notes"]], ["artifacts", ["Account brief", "Meeting notes"]], ["tools", ["Same tool name"]], ["knowledge-bases", ["Team handbook"]], ["guardrails", ["PII detection"]]];
  for (const editing of [false, true]) {
    if (editing) await enterAgentEdit(page);
    for (const [section, names] of rows) {
      await page.getByRole("navigation", { name: "Agent sections", exact: true }).locator(`a[href*="/${specialistId}/${section}"]`).click();
      await expect(page).toHaveURL(new RegExp(`/${specialistId}/${section}(\\?|$)`));
      for (const name of names) {
        // One control per row, a real button, closed until it is used.
        await expect(opener(page, name)).toHaveCount(1);
        await expect(opener(page, name)).toBeEnabled();
        await expect(opener(page, name)).toHaveAttribute("aria-expanded", "false");
      }
      // Exactly one details control per row, whatever its visible text.
      await expect(page.getByRole("main").getByRole("button", { name: /^View .* details$/ })).toHaveCount(names.length);
      // Every row here is assigned; the heading says so once, and no row repeats it.
      await expect(page.getByRole("main").getByText("Assigned", { exact: true })).toHaveCount(0);
      // It opens that record's details and says so; closing gives focus back to it.
      await open(page, names[0]);
      await expect(panel(page)).toHaveAttribute("aria-modal", "true");
      await expect(page.locator("acorn-split-layout.agents-workspace-split")).toHaveAttribute("view", "primary");
      await expect(opener(page, names[0])).toHaveAttribute("aria-expanded", "true");
      await clickSettledClose(close(page));
      await expect(opener(page, names[0])).toBeFocused();
    }
  }
  expectNoWrites(api);
});

for (const viewport of viewportValues([{ name: "desktop", width: 1440, height: 900 }, { name: "phone", width: 390, height: 844 }], value => value.width)) {
  test(`p13/overlays fit the ${viewport.name} viewport without horizontal scrolling and keep one heading`, { tag: '@viewport-matrix' }, async ({ page, context }) => {
    const warnings = acornWarnings(page);
    await page.setViewportSize(viewport);
    // The section links are in the navigation drawer at phone width, so each section is opened by its URL.
    // A skill with many support files under long paths: the File field must hold them without widening anything.
    const longPaths = Array.from({ length: 9 }, (_, index) => `reference/regulated-financial-services/renewal-playbooks/section-${index + 1}-competitive-positioning-notes.md`);
    const { api } = await connect(context, page, undefined, fixture => {
      seed(fixture);
      seedSkill(fixture.state, wireSkill(ids.longSkill, "Renewal playbook", "Long reference material."), { body: "Read the section that matches the account.\n", files: Object.fromEntries(longPaths.map(path => [path, `## ${path}\n\nNotes.\n`])) });
      for (const record of [fixture.state.configs[specialistId], fixture.state.sub] as Record<string, unknown>[]) record.skill_ids = [...record.skill_ids as string[], ids.longSkill];
    }, detailPath("skills"));
    await expect(pageHeading(page)).toContainText("SDK Specialist");
    const fits = async () => {
      await expect.poll(async () => {
        const box = await panel(page).boundingBox();
        return Boolean(box && box.x >= -1 && Math.abs(box.x + box.width - viewport.width) <= 1);
      }, { message: "the drawer settles inside the viewport" }).toBe(true);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth), "no page-level horizontal scroll").toBe(true);
      expect(await panel(page).evaluate(element => [...element.querySelectorAll<HTMLElement>("acorn-box, acorn-stack, acorn-form-field, acorn-select, section, dl, acorn-markdown")].every(node => node.scrollWidth <= node.clientWidth + 1)), "content does not overflow sideways").toBe(true);
      await expect(panel(page).getByRole("heading", { level: 2 })).toHaveCount(1);
    };
    await opener(page, "Research brief").click();
    await expect(title(page, "Research brief")).toBeFocused();await fits();
    await chooseFile(page, "scripts/collect.py");
    await expect(fileView(page).getByText("print(sources.collect())")).toBeVisible();await fits();
    await clickSettledClose(close(page));
    await opener(page, "Renewal playbook").click();
    await expect(title(page, "Renewal playbook")).toBeFocused();await fits();
    await chooseFile(page, longPaths.at(-1)!);
    await expect(renderedFile(page).getByText("Notes.", { exact: true })).toBeVisible();await fits();
    await clickSettledClose(close(page));
    await opener(page, "Research brief").click();
    await expect(title(page, "Research brief")).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(panel(page)).toHaveCount(0);
    const back = opener(page, "Research brief");
    if (await back.isVisible()) await expect(back).toBeFocused();
    for (const [section, name] of [["artifacts", "Account brief"], ["knowledge-bases", "Team handbook"], ["guardrails", "PII detection"], ["tools", "Same tool name"]] as const) {
      await page.goto(page.url().replace(/\/[a-z-]+(\?|$)/, `/${section}$1`));
      await expect(pageHeading(page)).toContainText("SDK Specialist");
      await opener(page, name).click();
      await expect(title(page, name)).toBeFocused();await fits();
      await clickSettledClose(close(page));
      await expect(panel(page)).toHaveCount(0);
    }
    expectNoWrites(api);
    expect(warnings).toEqual([]);
  });
}

// ---- Fix C (PR #31 F4; PR #45 review round 1) ---------------------------------------------------

test("p13/a second top-level heading in a skill's instructions stays below the Panel's title", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const twoTopId = "b1000000-0000-4000-8000-0000000000aa";
  await connect(context, page, undefined, fixture => {
    seed(fixture);
    seedSkill(fixture.state, wireSkill(twoTopId, "Two-part brief", "Has an appendix."), { body: twoTopBody.replace("# Research brief", "# Two-part brief"), files: { "notes.md": "Short notes.\n" } });
    for (const record of [fixture.state.configs[specialistId], fixture.state.sub] as Record<string, unknown>[]) record.skill_ids = [...record.skill_ids as string[], twoTopId];
  }, detailPath("skills"));
  await open(page, "Two-part brief");
  await chooseFile(page, "SKILL.md");
  await expect(renderedFile(page).getByText("Collect sources before drafting.", { exact: true })).toBeVisible();
  // The title heading is shown once, as the Panel's title, and is its only heading at that level.
  await expect(panel(page).getByRole("heading", { level: 2 })).toHaveCount(1);
  await expect(fileView(page).getByRole("heading", { level: 3, name: "Appendix", exact: true })).toBeVisible();
  await expect(fileView(page).getByRole("heading", { level: 4, name: "Notes", exact: true })).toBeVisible();
  expect(warnings).toEqual([]);
});

const sharedDetails = [
  { section: 'skills', route: '/configuration/skills', resource: 'Research brief', catalogAction: 'Open Research brief', visible: 'SKILL.md' },
  { section: 'artifacts', route: '/configuration/artifacts', resource: 'Account brief', catalogAction: 'View Account brief details', visible: 'A one-page account update.' },
  { section: 'guardrails', route: '/configuration/guardrails', resource: 'PII detection', catalogAction: 'PII detection', visible: 'Blocks replies that expose personal data.' },
  { section: 'tools', route: '/configuration/tools', resource: 'Same tool name', catalogAction: 'View Same tool name', visible: 'Tool details' },
  { section: 'knowledge-bases', route: '/context/knowledge-bases', resource: 'Team handbook', catalogAction: 'Open Team handbook', visible: 'Policies and onboarding guides.' },
] as const;

for (const { section, route, resource, catalogAction, visible } of sharedDetails) {
  test(`shared resource detail: ${section} catalog and agent assignment`, async ({ context, page }) => {
    const api = await start(context, page, section);
    const readAgentFixture = api.fetcher;
    api.fetcher = (input, init) => {
      const requestUrl = new URL(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url);
      if (init?.method === 'GET' && requestUrl.pathname.endsWith('/api/v1/settings')) {
        return Promise.resolve(Response.json({ settings: {}, tenant_name: 'fixture-tenant', user_id: 'fixture-user' }));
      }
      if (init?.method === 'GET' && requestUrl.pathname.endsWith('/api/v1/toolkits')) return Promise.resolve(Response.json([]));
      return readAgentFixture(input, init);
    };
    await open(page, resource);
    const assignedDrawer = panel(page).and(page.locator(`[data-resource-drawer="${section}"]`));
    await expect(assignedDrawer.getByRole('heading', { level: 2, name: resource, exact: true })).toBeFocused();
    const assigned = assignedDrawer.locator(`[data-resource-detail="${section}"]`);
    await expect(assigned).toBeVisible();
    if (section === 'skills') {
      await assigned.getByRole('region', { name: 'Skill playbook' }).locator('summary').press('Enter');
      await expect(assigned.getByRole('region', { name: 'SKILL.md: rendered' })).toBeVisible();
    } else {
      await expect(assigned.getByText(visible, { exact: true }).first()).toBeVisible();
    }
    await expectReadOnly(page);
    if (section === 'knowledge-bases') await expect(tab(page, 'Search preview')).toBeVisible();
    await clickSettledClose(close(page));
    await expect(opener(page, resource)).toBeFocused();

    const contextQuery = new URL(page.url()).search;
    await page.goto(route + contextQuery);
    const catalogButton = section === 'tools'
      ? page.getByRole('row').filter({ hasText: 'Second identity' }).getByRole('button', { name: catalogAction, exact: true })
      : page.getByRole('button', { name: catalogAction, exact: true });
    await catalogButton.click();
    const catalogDrawer = page.locator(`[data-resource-drawer="${section}"]`);
    await expect(catalogDrawer.getByRole('heading', { level: 2, name: resource, exact: true })).toBeVisible();
    const catalog = catalogDrawer.locator(`[data-resource-detail="${section}"]`);
    await expect(catalog).toBeVisible();
    if (section === 'skills') {
      await catalog.getByRole('region', { name: 'Skill playbook' }).locator('summary').press('Enter');
      await expect(catalog.getByRole('region', { name: 'SKILL.md: rendered' })).toBeVisible();
    } else {
      await expect(catalog.getByText(visible, { exact: true }).first()).toBeVisible();
    }
    if (section === 'knowledge-bases') {
      await expect(catalog.getByRole('tab', { name: 'Search preview', exact: true })).toHaveCount(0);
      await expect(page.getByRole('button', { name: 'Preview', exact: true })).toBeVisible();
    }
    expectNoWrites(api);
  });
}
