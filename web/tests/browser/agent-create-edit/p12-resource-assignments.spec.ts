import {seedAssignedOnly} from '../../fixtures/sdk/sdk3-domain.ts';
import { viewportWidths } from '../viewport-lanes';
import { enterAgentEdit, expectAgentReadState } from "../agent-edit-actions";
import { removeAssignedResource } from "../agent-assignment-actions";
import type { BrowserContext, Page } from "@playwright/test";
import { expectActionMenuIcons } from "../table-actions";
import { acornWarnings, agentsPath, callsTo, connect, detailPath, expect, expectCalls, expectNoWrites, isWrite, mark, reloadAndReadBack, rootId, specialistId, test, wirePaths, writeSequence, writes } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { creationIds, seedCreationCatalogs, tenantGuardrail } from "../../fixtures/sdk/create";
import { toolApprovals } from "../../fixtures/sdk/resources";
import type { WireCatalogItem } from "../../fixtures/sdk/state";
import { clickSettledClose } from '../drawer-actions';

// P12 · Existing resource assignments and recovery — 54 behaviors, listed in docs/workflows/scenes/p12.json.
// One test per Behavior ID. Auth0 and Core HTTP are synthetic; the app and the installed SDK are real.
// Assignment on a saved agent is immediate: choosing an item in the picker, or Remove on a row, writes at once.

type Section = "skills" | "artifacts" | "tools" | "knowledge-bases" | "guardrails";
type AgentKey = "specialist" | "main";
interface Item { id: string; name: string }
interface Kind { section: Section; nav: string; title: string; one: string; many: string; field: string; catalog: "skills" | "artifactTypes" | "tools" | "knowledgeBases" | "guardrails"; a: Item; b: Item; retired: Record<string, unknown> & { id: string } }

const firstTool = "90000000-0000-4000-8000-000000000010", secondTool = "90000000-0000-4000-8000-000000000011";
const missingTool = "a1000000-0000-4000-8000-0000000000f1", missingSkill = "a1000000-0000-4000-8000-0000000000f2";
const ids = creationIds;
const kinds: Record<Section, Kind> = {
  skills: { section: "skills", nav: "Skills", title: "Skills", one: "skill", many: "skills", field: "skill_ids", catalog: "skills", a: { id: ids.alphaSkill, name: "Alpha skill" }, b: { id: ids.betaSkill, name: "Beta skill" },
    retired: { id: "a1000000-0000-4000-8000-0000000000e1", name: "Retired skill", description: "No longer offered here", available: false, default_for_new_agent: false } },
  artifacts: { section: "artifacts", nav: "Artifacts", title: "Artifacts", one: "artifact type", many: "artifact types", field: "artifact_type_ids", catalog: "artifactTypes", a: { id: ids.reportArtifact, name: "Status report" }, b: { id: ids.timelineArtifact, name: "Project timeline" },
    retired: { id: "a1000000-0000-4000-8000-0000000000e2", name: "retired_type", label: "Retired type", description: "No longer offered here", available: false, auto_open: "never", default_for_new_agent: false } },
  tools: { section: "tools", nav: "Tools", title: "Tools", one: "tool", many: "tools", field: "tool_ids", catalog: "tools", a: { id: ids.findTimeTool, name: "Find a time" }, b: { id: ids.sendEmailTool, name: "Send email" },
    retired: { id: "a1000000-0000-4000-8000-0000000000e3", name: "Retired tool", description: "No longer offered here", available: false } },
  "knowledge-bases": { section: "knowledge-bases", nav: "Knowledge Bases", title: "Knowledge Bases", one: "knowledge base", many: "knowledge bases", field: "knowledge_base_ids", catalog: "knowledgeBases", a: { id: ids.policiesKb, name: "Policies" }, b: { id: ids.docsKb, name: "Product docs" },
    retired: { id: "a1000000-0000-4000-8000-0000000000e4", name: "Retired base", description: "No longer offered here", available: false } },
  guardrails: { section: "guardrails", nav: "Guardrails", title: "Guardrails", one: "guardrail", many: "guardrails", field: "guardrail_ids", catalog: "guardrails", a: { id: ids.piiGuardrail, name: "PII filter" }, b: { id: ids.safetyGuardrail, name: "Safety review" },
    retired: { ...tenantGuardrail("retired-rule", "Retired rule", "No longer offered here", false), available: false } },
};
const allKinds = Object.values(kinds);
const agents = {
  specialist: { id: specialistId, name: "SDK Specialist", patch: new RegExp(`^(PUT|DELETE) ${wirePaths.specialist}/(tools|skills|artifact-types|knowledge-bases)/`), config: `GET ${wirePaths.specialist}` },
  main: { id: rootId, name: "SDK Coordinator", patch: new RegExp(`^(PUT|DELETE) ${wirePaths.root}/(tools|skills|artifact-types|knowledge-bases)/`), config: `GET ${wirePaths.root}` },
} as const;
const bothAgents: AgentKey[] = ["specialist", "main"];
const catalogRead = { skills: "GET /api/v1/skills", artifacts: "GET /api/v1/artifact-types", tools: "GET /api/v1/tools", "knowledge-bases": "GET /api/v1/knowledge-bases", guardrails: "GET /api/v1/guardrails" } as const;
const mainTools = `GET ${wirePaths.root}/tools`;
const guardrailPath = (agent: AgentKey, id: string) => `/api/v1/agents/${agents[agent].id}/guardrails/${id}`;
const approvalPath = (tool: string) => `${wirePaths.root}/tools/${tool}`;

/** The saved ID lists of an agent in the wire fixture. */
const saved = (api: SdkApiFixture, agent: AgentKey = "specialist") => api.state.configs[agents[agent].id] as unknown as Record<string, string[]>;
const assign = (api: SdkApiFixture, kind: Kind, list: string[], agent: AgentKey = "specialist") => { saved(api, agent)[kind.field] = [...list];for(const id of list.filter(id=>!api.state.catalogs[kind.catalog].some(row=>row.id===id)))seedAssignedOnly(api.state,kind.section==="artifacts"?"artifact-types":kind.section,{id,name:`Archived ${kind.one}`,description:'Previously assigned resource outside the global catalog',available:false}); };
const sorted = (list: unknown) => [...(list as string[])].sort();

const main = (page: Page) => page.getByRole("main", { includeHidden: true });
const sections = (page: Page) => page.getByRole("navigation", { name: "Agent sections", exact: true });
// Read the retained count even while the modal drawer makes background navigation inaccessible.
const count = (page: Page, kind: Kind, value: number) => page.getByRole("navigation", { name: "Agent sections", exact: true, includeHidden: true }).getByRole("link", { name: `${kind.nav} ${value}`, exact: true, includeHidden: true });
const editButton = (page: Page) => page.getByRole("button", { name: "Edit agent", exact: true });
const panelHeading = (page: Page, kind: Kind) => main(page).getByRole("heading", { name: kind.title, exact: true, level: 3 });
const addButton = (page: Page, kind: Kind) => main(page).getByRole("button", { name: `Select ${kind.title.toLowerCase()}`, exact: true });
// The picker is Acorn's modal drawer: its search and membership checkboxes stay inside the edge surface.
const drawer = (page: Page, kind: Kind) => page.getByRole("dialog", { name: `Select ${kind.title.toLowerCase()}`, exact: true });
const choice = (page: Page, kind: Kind, label: string) => drawer(page, kind).getByRole("checkbox", { name: new RegExp(`^${label}`) });
const choices = (page: Page, kind: Kind) => drawer(page, kind).getByRole("checkbox");
const groups = (page: Page, kind: Kind) => drawer(page, kind).locator("[data-acorn-assignment-group]");
const drawerSearch = (page: Page, kind: Kind) => drawer(page, kind).getByRole("searchbox", { name: `Search ${kind.title.toLowerCase()}`, exact: true });
const assignedSearch = (page: Page, kind: Kind) => main(page).getByRole("searchbox", { name: `Search assigned ${kind.many}`, exact: true });
const table = (page: Page, kind: Kind) => main(page).getByRole("table", { name: `Selected ${kind.title}`, exact: true, includeHidden: true });
const rows = (page: Page, kind: Kind) => table(page, kind).locator("tbody tr:visible");
const row = (page: Page, kind: Kind, name: string | RegExp) => rows(page, kind).filter({ hasText: name });
const removeButton = (page: Page, name: string) => main(page).getByRole("menuitem", { name: `Remove ${name}`, exact: true, includeHidden: true });
const detailsButton = (page: Page, name: string) => main(page).getByRole("button", { name: `View ${name} details`, exact: true, includeHidden: true });
const emptyHeading = (page: Page, kind: Kind) => main(page).getByRole("heading", { name: `No ${kind.title.toLowerCase()} assigned`, exact: true });
const bulkButton = (page: Page) => main(page).getByRole("button", { name: "Bulk actions", exact: true });
const menuItem = (page: Page, name: "Add all" | "Remove all") => page.getByRole("menuitem", { name, exact: true });
const confirmRemoveAll = (page: Page, kind: Kind) => page.getByRole("alertdialog", { name: `Remove all ${kind.many}?`, exact: true });
const alert = (page: Page) => main(page).getByRole("alert");
const tryAgain = (page: Page) => main(page).getByRole("button", { name: "Try again", exact: true });
const reload = (page: Page, kind: Kind) => main(page).getByRole("button", { name: `Reload ${kind.many}`, exact: true });
const approvalSwitch = (page: Page, name: string) => main(page).getByRole("switch", { name: `Require approval: ${name}`, exact: true });
/** The one line that says a change was saved. */
const savedLine = (page: Page) => main(page).getByRole("status").filter({ hasText: /^Saved\./ });
const announced = (page: Page) => page.getByRole("status").filter({ hasText: /\b(Added|Removed|removed)\b/ });

/** Opens one resource section of a seeded agent, with the creation catalogs seeded, in Edit unless told otherwise. */
async function open(page: Page, context: BrowserContext, kind: Kind, options: { agent?: AgentKey; prepare?: (api: SdkApiFixture) => void; edit?: boolean } = {}) {
  const agent = agents[options.agent ?? "specialist"];
  const { api } = await connect(context, page, undefined, fixture => { seedCreationCatalogs(fixture.state);options.prepare?.(fixture); }, detailPath(kind.section, agent.id));
  await expect(page.locator("#agents-page-heading")).toContainText(agent.name);
  await expect(panelHeading(page, kind)).toBeVisible();
  if (options.edit !== false) { await enterAgentEdit(page);await expect(addButton(page, kind)).toBeVisible(); }
  return api;
}
async function goSection(page: Page, kind: Kind) {
  await sections(page).locator(`a[href*="/${kind.section}"]`).click();
  await expect(panelHeading(page, kind)).toBeVisible();
}
/** The category headings the picker shows, in order. */
async function expectGroups(page: Page, kind: Kind, names: string[]) {
  await expect(groups(page, kind)).toHaveCount(names.length);
  for (const [index, name] of names.entries()) await expect(groups(page, kind).nth(index)).toHaveText(name);
}
async function openPicker(page: Page, kind: Kind) { await addButton(page, kind).click();await expect(drawerSearch(page, kind)).toBeVisible(); }
/** Use the page keyboard so dismissal never steals focus from a failed write's recovery action. */
async function closePicker(page: Page, kind: Kind) {
  if (await drawer(page, kind).isVisible()) await page.keyboard.press("Escape");
  await expect(drawer(page, kind)).toBeHidden();
}
/** After a refused choice: the picker has closed, the notice's action has focus and is in view, and the item is still not selected. */
async function refusedPick(page: Page, kind: Kind, name: string) {
  await expect(drawer(page, kind)).toBeHidden();
  await expect(tryAgain(page)).toBeFocused();await expect(tryAgain(page)).toBeInViewport();
  await openPicker(page, kind);await expect(choice(page, kind, name)).not.toBeChecked();await closePicker(page, kind);
}
async function pick(page: Page, kind: Kind, name: string) { await openPicker(page, kind);await choice(page, kind, name).click(); }
async function bulk(page: Page, item: "Add all" | "Remove all") { await bulkButton(page).click();await menuItem(page, item).click(); }
async function removeAll(page: Page, kind: Kind) { await bulk(page, "Remove all");await confirmRemoveAll(page, kind).getByRole("button", { name: "Remove all", exact: true }).click(); }
/**
 * The exact writes one assignment change sends. Skills, artifact types, knowledge bases and a specialist's
 * tools: one PATCH carrying only the section's complete ID list. The main agent's tools: one PATCH per changed
 * tool, the last carrying the complete list. Guardrails: one PUT per added ID, then one DELETE per removed ID.
 */
async function expectWrite(api: SdkApiFixture, kind: Kind, agent: AgentKey, since: number, change: { ids: string[]; added?: string[]; removed?: string[] }) {
  const added = change.added ?? [], removed = change.removed ?? [];
  const resource = kind.section === "artifacts" ? "artifact-types" : kind.section;
  const path=(id:string)=>`/api/v1/agents/${agents[agent].id}/${resource}/${id}`;
  await expect.poll(()=>writeSequence(api,since)).toEqual([...added.map(id=>`PUT ${path(id)}`),...removed.map(id=>`DELETE ${path(id)}`)]);
  expect(sorted(saved(api, agent)[kind.field]), "the saved IDs on the wire").toEqual(sorted(change.ids));
}
/** Reloads the page and proves from the wire which resources are assigned. */
async function readBack(page: Page, api: SdkApiFixture, kind: Kind, present: string[], absent: string[] = []) {
  await reloadAndReadBack(page, api, async reloaded => {
    await expect(panelHeading(reloaded, kind)).toBeVisible();
    for (const name of present) await expect(row(reloaded, kind, name)).toBeVisible();
    for (const name of absent) await expect(row(reloaded, kind, name)).toHaveCount(0);
    if (!present.length) await expect(emptyHeading(reloaded, kind)).toBeVisible();
  });
}

// ── Shared bodies for the single and bulk assignment rows (P12.C), run for the specialist and the main agent ──

async function addOne(page: Page, context: BrowserContext, kind: Kind) {
  for (const agent of bothAgents) {
    const warnings = acornWarnings(page);
    const api = await open(page, context, kind, { agent, prepare: fixture => assign(fixture, kind, [kind.a.id], agent) });
    await expect(row(page, kind, kind.b.name)).toHaveCount(0);await expect(count(page, kind, 1)).toBeVisible();
    const since = mark(api);
    await openPicker(page, kind);await expect(choice(page, kind, kind.b.name)).not.toBeChecked();
    await choice(page, kind, kind.b.name).click();
    // The saved assignment appears in the list at once; the picker stays open for another choice.
    await expect(row(page, kind, kind.b.name)).toBeVisible();await expect(choice(page, kind, kind.b.name)).toBeChecked();
    await expectWrite(api, kind, agent, since, { ids: [kind.a.id, kind.b.id], added: [kind.b.id] });
    await closePicker(page, kind);
    await expect(count(page, kind, 2)).toBeVisible();await expect(alert(page)).toHaveCount(0);
    await readBack(page, api, kind, [kind.a.name, kind.b.name]);
    expect(warnings).toEqual([]);
  }
}
async function removeOne(page: Page, context: BrowserContext, kind: Kind) {
  for (const agent of bothAgents) {
    const warnings = acornWarnings(page);
    const api = await open(page, context, kind, { agent, prepare: fixture => assign(fixture, kind, [kind.a.id, kind.b.id], agent) });
    await expect(row(page, kind, kind.a.name)).toBeVisible();
    const since = mark(api), catalogSize = api.state.catalogs[kind.catalog].length;
    await removeAssignedResource(page, kind.a.name);
    await expect(row(page, kind, kind.a.name)).toHaveCount(0);await expect(row(page, kind, kind.b.name)).toBeVisible();
    await expectWrite(api, kind, agent, since, { ids: [kind.b.id], removed: [kind.a.id] });
    await expect(count(page, kind, 1)).toBeVisible();
    // The resource itself is kept: the catalog still lists it and it is offered again.
    expect(api.state.catalogs[kind.catalog].length).toBe(catalogSize);
    await openPicker(page, kind);await expect(choice(page, kind, kind.a.name)).not.toBeChecked();await expect(choice(page, kind, kind.a.name)).toBeEnabled();await closePicker(page, kind);
    await readBack(page, api, kind, [kind.b.name], [kind.a.name]);
    expect(warnings).toEqual([]);
  }
}
async function bulkAdd(page: Page, context: BrowserContext, kind: Kind) {
  for (const agent of bothAgents) {
    const warnings = acornWarnings(page);
    // One already assigned, one or more that can be added, and one that cannot be added here.
    const api = await open(page, context, kind, { agent, prepare: fixture => { assign(fixture, kind, [kind.a.id], agent);(fixture.state.catalogs[kind.catalog] as Record<string, unknown>[]).push({ ...kind.retired }); } });
    const others = kind.section === "tools" ? [kind.b.id, firstTool, secondTool] : [kind.b.id], since = mark(api);
    await bulk(page, "Add all");
    await expect(row(page, kind, kind.b.name)).toBeVisible();
    await expect(rows(page, kind)).toHaveCount(1 + others.length);
    await expectWrite(api, kind, agent, since, { ids: [kind.a.id, ...others], added: others });
    // No duplicate of the existing assignment, and nothing that cannot be added.
    expect(saved(api, agent)[kind.field].filter(id => id === kind.a.id)).toHaveLength(1);
    expect(saved(api, agent)[kind.field]).not.toContain(kind.retired.id);
    await bulkButton(page).click();await expect(menuItem(page, "Add all")).toHaveAttribute("aria-disabled", "true");await page.keyboard.press("Escape");
    await readBack(page, api, kind, [kind.a.name, kind.b.name]);
    expect(warnings).toEqual([]);
  }
}
async function bulkRemove(page: Page, context: BrowserContext, kind: Kind) {
  for (const agent of bothAgents) {
    const warnings = acornWarnings(page);
    const api = await open(page, context, kind, { agent, prepare: fixture => assign(fixture, kind, [kind.a.id, kind.b.id], agent) });
    const since = mark(api), catalogSize = api.state.catalogs[kind.catalog].length;
    // Remove all asks first, and Cancel sends nothing.
    await bulk(page, "Remove all");
    await expect(confirmRemoveAll(page, kind)).toContainText(`All 2 assigned ${kind.many} will be removed from ${agents[agent].name} right away. The ${kind.many} themselves are kept.`);
    await confirmRemoveAll(page, kind).getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(confirmRemoveAll(page, kind)).toHaveCount(0);await expect(rows(page, kind)).toHaveCount(2);expectNoWrites(api, since);
    await removeAll(page, kind);
    await expect(emptyHeading(page, kind)).toBeVisible();await expect(count(page, kind, 0)).toBeVisible();
    await expectWrite(api, kind, agent, since, { ids: [], removed: [kind.a.id, kind.b.id] });
    expect(api.state.catalogs[kind.catalog].length, "the resources themselves are kept").toBe(catalogSize);
    await openPicker(page, kind);await expect(choice(page, kind, kind.a.name)).toBeEnabled();await expect(choice(page, kind, kind.b.name)).toBeEnabled();await closePicker(page, kind);
    await readBack(page, api, kind, []);
    expect(warnings).toEqual([]);
  }
}

// ── P12.A · Reading each collection ──

test("sdk/config.agents.resources.read-only", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { edit: false, prepare: fixture => { assign(fixture, kinds.skills, [ids.alphaSkill]);assign(fixture, kinds.tools, [ids.findTimeTool]); } });
  const since = mark(api);
  for (const kind of [kinds.skills, kinds.tools]) {
    await goSection(page, kind);
    // Outside Edit the assignment and its details can be viewed, and nothing can change it.
    await expect(row(page, kind, kind.a.name)).toBeVisible();
    await expect(addButton(page, kind)).toHaveCount(0);await expect(main(page).getByRole("button", { name: `Actions for ${kind.a.name}`, exact: true })).toHaveCount(0);
    await expect(bulkButton(page)).toHaveCount(0);await expect(main(page).getByRole("checkbox")).toHaveCount(0);await expect(main(page).getByRole("switch")).toHaveCount(0);
    await expect(detailsButton(page, kind.a.name)).toHaveAttribute("aria-expanded", "false");
    await detailsButton(page, kind.a.name).click();
    await expect(detailsButton(page, kind.a.name)).toHaveAttribute("aria-expanded", "true");
    await expect(page.locator("#agent-resource-details-drawer")).toBeVisible();
    await clickSettledClose(page.getByRole("button", { name: "Close resource details", exact: true }));
    await expect(detailsButton(page, kind.a.name)).toHaveAttribute("aria-expanded", "false");
  }
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.empty", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { edit: false, prepare: fixture => assign(fixture, kinds.tools, []) });
  for (const kind of allKinds) {
    await goSection(page, kind);
    // The empty state names the type; the count says zero, not loading.
    await expect(emptyHeading(page, kind)).toBeVisible();await expect(count(page, kind, 0)).toBeVisible();
    if (kind.section !== "tools") await expect(main(page).getByText("No resources have been assigned in this section.", { exact: true })).toBeVisible();
    await expect(table(page, kind)).toBeHidden();
  }
  await enterAgentEdit(page);
  await expect(emptyHeading(page, kinds.guardrails)).toBeVisible();
  await expect(main(page).getByText("Choose resources to add them to this section.", { exact: true })).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.loading", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of allKinds) {
    const hold = { release: () => {} }, gate = new Promise<void>(done => { hold.release = done; });
    const { api } = await connect(context, page, undefined, fixture => { seedCreationCatalogs(fixture.state);assign(fixture, kind, [kind.a.id]);fixture.setBeforeRequest(async call => { if (`GET ${call.path}` === catalogRead[kind.section]) await gate; }); });
    await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
    await sections(page).locator(`a[href*="/${kind.section}"]`).click();
    await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
    // Still being fetched: a loading indicator, never an empty or populated assignment list.
    await expect(main(page).getByRole("status", { name: `Loading ${kind.many}`, exact: true })).toBeVisible();
    await expect(page.getByLabel("Loading assignment count", { exact: true })).toHaveCount(5);
    await expect(emptyHeading(page, kind)).toHaveCount(0);await expect(table(page, kind)).toHaveCount(0);
    await enterAgentEdit(page);
    await expect(addButton(page, kind)).toHaveCount(0);await expect(bulkButton(page)).toHaveCount(0);
    hold.release();
    await expect(row(page, kind, kind.a.name)).toBeVisible();await expect(count(page, kind, 1)).toBeVisible();
    await expect(main(page).getByRole("status", { name: `Loading ${kind.many}`, exact: true })).toHaveCount(0);
    expectNoWrites(api);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.eligibility", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const disabledTool = { id: "a1000000-0000-4000-8000-0000000000e9", name: "Switched-off tool", description: "Disabled in the catalog", available: true, enabled: false };
  for (const agent of bothAgents) {
    const api = await open(page, context, kinds.skills, { agent, prepare: fixture => {
      for (const kind of allKinds) { assign(fixture, kind, [kind.a.id], agent);(fixture.state.catalogs[kind.catalog] as Record<string, unknown>[]).push({ ...kind.retired }); }
      fixture.state.catalogs.tools.push(disabledTool);
    } });
    for (const kind of allKinds) {
      await goSection(page, kind);await openPicker(page, kind);
      // Offered: what the returned catalog says can be assigned here and is not assigned yet.
      await expect(choice(page, kind, kind.b.name)).toBeEnabled();await expect(choice(page, kind, kind.b.name)).not.toBeChecked();
      // Not offered: unavailable in this scope, or (a tool) switched off. They are absent, not listed as disabled choices.
      await expect(drawer(page, kind).getByText(String(kind.retired.label ?? kind.retired.name), { exact: true })).toHaveCount(0);
      if (kind === kinds.tools) await expect(drawer(page, kind).getByText("Switched-off tool", { exact: true })).toHaveCount(0);
      // Already assigned: shown as assigned, so it cannot be added a second time.
      await expect(choice(page, kind, kind.a.name)).toBeChecked();
      await expect(drawer(page, kind).getByRole("checkbox", { checked: false })).toHaveCount(kind === kinds.tools ? 3 : 1);
      await closePicker(page, kind);
    }
    expectNoWrites(api);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-identity", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Two tools share the display name "Same tool name": the second identity is assigned, the first is not.
  const first = (target: Page) => row(target, kinds.tools, "First identity"), second = (target: Page) => row(target, kinds.tools, "Second identity");
  const api = await open(page, context, kinds.tools);
  await expect(second(page)).toBeVisible();await expect(first(page)).toHaveCount(0);
  let since = mark(api);
  await openPicker(page, kinds.tools);
  await drawer(page, kinds.tools).getByRole("checkbox", { name: "Same tool name First identity", exact: true }).click();
  await expect(first(page)).toBeVisible();
  await expectWrite(api, kinds.tools, "specialist", since, { ids: [secondTool, firstTool], added: [firstTool] });
  await closePicker(page, kinds.tools);
  // Details open for the row that was activated, by ID, not for the other tool with the same name.
  await first(page).getByRole("button", { name: "View Same tool name details", exact: true, includeHidden: true }).click();
  await expect(first(page).getByRole("button", { name: "View Same tool name details", exact: true, includeHidden: true })).toHaveAttribute("aria-expanded", "true");
  await expect(second(page).getByRole("button", { name: "View Same tool name details", exact: true, includeHidden: true })).toHaveAttribute("aria-expanded", "false");
  await page.keyboard.press("Escape");
  // Remove targets the row's own ID.
  since = mark(api);
  await removeAssignedResource(page, "Same tool name", undefined, second(page));
  await expect(second(page)).toHaveCount(0);await expect(first(page)).toBeVisible();
  await expectWrite(api, kinds.tools, "specialist", since, { ids: [firstTool], removed: [secondTool] });
  await reloadAndReadBack(page, api, async reloaded => { await expect(first(reloaded)).toBeVisible();await expect(second(reloaded)).toHaveCount(0); });
  // Per-tool approval on the main agent is addressed by tool ID as well.
  const root = await open(page, context, kinds.tools, { agent: "main", prepare: fixture => assign(fixture, kinds.tools, [firstTool, secondTool], "main") });
  since = mark(root);
  await second(page).getByRole("switch", { name: "Require approval: Same tool name", exact: true }).check();
  await expectCalls(root, `PUT ${approvalPath(secondTool)}`, 1, since);
  await expect(first(page).getByRole("switch", { name: "Require approval: Same tool name", exact: true })).not.toBeChecked();
  expect(writeSequence(root, since)).toEqual([`PUT ${approvalPath(secondTool)}`]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.availability-status", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of [kinds.skills, kinds.artifacts]) {
    if (kind === kinds.artifacts) await page.setViewportSize({ width: 1440, height: 900 });
    const name = String(kind.retired.label ?? kind.retired.name), other = { ...kind.retired, id: `${kind.retired.id.slice(0, -1)}0`, name: `other_${kind.section}`, label: "Other unavailable" };
    const api = await open(page, context, kind, { edit: false, prepare: fixture => { (fixture.state.catalogs[kind.catalog] as Record<string, unknown>[]).push({ ...kind.retired }, other);assign(fixture, kind, [kind.a.id, kind.retired.id]); } });
    // The unavailable assignment stays visible and counted, and its row says why it is restricted.
    await expect(row(page, kind, name)).toBeVisible();await expect(count(page, kind, 2)).toBeVisible();
    await expect(row(page, kind, name)).toContainText("Not available at Tenant");
    await expect(row(page, kind, kind.a.name)).not.toContainText("Not available");
    if (kind === kinds.artifacts) await test.step("Availability stays visible in the full table while filtering", async () => {
      const header = table(page, kind).getByRole("columnheader", { name: "Availability", exact: true });
      const available = row(page, kind, kind.a.name);
      const unavailable = row(page, kind, name);
      const filter = page.getByRole("group", { name: "Filter assigned artifact types" })
        .getByRole("button", { name: /^Availability(?:: |$)/ });
      await expect(table(page, kind).getByRole("columnheader", { name: "Description" })).toBeVisible();
      await expect(header).toBeVisible();
      await expect(available.getByRole("cell", { name: "Available", exact: true })).toBeVisible();
      await expect(unavailable.getByRole("cell", { name: "Unavailable", exact: true })).toBeVisible();

      await filter.click();
      await page.getByRole("option", { name: "Unavailable", exact: true }).click();
      await expect(header).toBeVisible();
      await expect(unavailable).toBeVisible();
      await expect(available).toHaveCount(0);

      await page.keyboard.press("Escape");
      await page.getByRole("button", { name: "Remove Availability filter", exact: true }).click();
      await expect(available).toBeVisible();

      await page.setViewportSize({ width: 390, height: 844 });
      await expect(header).toHaveCount(0);
      await expect(filter).toBeVisible();
      await page.setViewportSize({ width: 1440, height: 900 });
      await expect(header).toBeVisible();
    });
    await enterAgentEdit(page);await openPicker(page, kind);
    // An unavailable item that is not assigned is not offered; the assigned one is only shown as assigned.
    await expect(drawer(page, kind).getByText(kind === kinds.skills ? "other_skills" : "Other unavailable", { exact: true })).toHaveCount(0);
    await expect(choice(page, kind, name)).toBeChecked();
    await closePicker(page, kind);
    // It can still be removed, and is then no longer offered.
    // It can still be removed, at once like any other. The row itself says beforehand that this cannot be undone here.
    await expect(row(page, kind, name)).toContainText("Not available at Tenant · can’t be added back");
    const since = mark(api);
    await removeAssignedResource(page, name);await expect(page.getByRole("alertdialog")).toHaveCount(0);
    await expect(row(page, kind, name)).toHaveCount(0);
    await expectWrite(api, kind, "specialist", since, { ids: [kind.a.id], removed: [kind.retired.id] });
    await openPicker(page, kind);await expect(drawer(page, kind).getByText(name, { exact: true })).toHaveCount(0);await closePicker(page, kind);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.agent-switch", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools);
  const since = mark(api), hold = api.hold(agents.specialist.patch);
  await pick(page, kinds.tools, kinds.tools.a.name);await hold.held;
  await closePicker(page, kinds.tools);
  // Change the selected agent while the specialist's assignment is still pending.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Coordinator");
  await goSection(page, kinds.tools);
  await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(row(page, kinds.tools, "Second identity")).toBeVisible();
  hold.release();
  await expectCalls(api, agents.specialist.patch, 1, since);
  // The late result belongs to the specialist: the main agent's list, count and messages do not change.
  await expect.poll(() => saved(api).tool_ids).toEqual([secondTool, ids.findTimeTool]);
  await page.waitForTimeout(300);
  await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(row(page, kinds.tools, kinds.tools.a.name)).toHaveCount(0);
  await expect(count(page, kinds.tools, 1)).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(saved(api, "main").tool_ids).toEqual([secondTool]);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  // Back on the specialist, its saved assignment shows.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await goSection(page, kinds.tools);
  await expect(row(page, kinds.tools, kinds.tools.a.name)).toBeVisible();await expect(rows(page, kinds.tools)).toHaveCount(2);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.unavailable-assigned", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { prepare: fixture => { assign(fixture, kinds.tools, [secondTool, missingTool]);assign(fixture, kinds.skills, [missingSkill]); } });
  // An assigned ID the catalog no longer lists is kept, shown as unavailable and counted. Its raw ID is never shown.
  await expect(row(page, kinds.tools, "Unavailable tool")).toContainText("No longer in the catalog");
  await expect(count(page, kinds.tools, 2)).toBeVisible();await expect(count(page, kinds.skills, 1)).toBeVisible();
  await expect(page.getByText(missingTool)).toHaveCount(0);
  // Another assignment change keeps the missing ID instead of silently dropping it.
  let since = mark(api);
  await pick(page, kinds.tools, kinds.tools.a.name);
  await expect(row(page, kinds.tools, kinds.tools.a.name)).toBeVisible();
  await expectWrite(api, kinds.tools, "specialist", since, { ids: [secondTool, missingTool, ids.findTimeTool], added: [ids.findTimeTool] });
  await closePicker(page, kinds.tools);await expect(row(page, kinds.tools, "Unavailable tool")).toBeVisible();
  await reloadAndReadBack(page, api, async reloaded => { await expect(row(reloaded, kinds.tools, "Unavailable tool")).toBeVisible();await expect(rows(reloaded, kinds.tools)).toHaveCount(3); });
  await goSection(page, kinds.skills);
  await expect(row(page, kinds.skills, "Unavailable skill")).toContainText("No longer in the catalog");await expect(page.getByText(missingSkill)).toHaveCount(0);
  // It can be removed on purpose.
  await enterAgentEdit(page);since = mark(api);
  await expect(row(page, kinds.skills, "Unavailable skill")).toContainText("No longer in the catalog · can’t be added back");
  await removeAssignedResource(page, "Unavailable skill");await expect(page.getByRole("alertdialog")).toHaveCount(0);
  await expect(emptyHeading(page, kinds.skills)).toBeVisible();
  await expectWrite(api, kinds.skills, "specialist", since, { ids: [], removed: [missingSkill] });
  expect(warnings).toEqual([]);
});

// ── P12.B · Add picker, bulk menu and search ──

const threeTools = (fixture: SdkApiFixture, agent: AgentKey = "specialist") => assign(fixture, kinds.tools, [secondTool, ids.sendEmailTool, ids.findTimeTool], agent);

test("sdk/config.agents.resources.tool-search", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { edit: false, prepare: threeTools });
  const since = mark(api), names = () => rows(page, kinds.tools).locator("th");
  // Assigned tools are listed category by category (Calendar, Email, then uncategorised).
  await expect(names()).toHaveText([/^Find a time/, /^Send email/, /^Same tool name/]);
  await assignedSearch(page, kinds.tools).fill("send");
  await expect(names()).toHaveText([/^Send email/]);
  // The description is searched too.
  await assignedSearch(page, kinds.tools).fill("MEETING");
  await expect(names()).toHaveText([/^Find a time/]);
  await assignedSearch(page, kinds.tools).fill("identity");
  await expect(names()).toHaveText([/^Same tool name/]);
  await assignedSearch(page, kinds.tools).fill("");
  await expect(names()).toHaveText([/^Find a time/, /^Send email/, /^Same tool name/]);
  expectNoWrites(api, since);await expect(count(page, kinds.tools, 3)).toBeVisible();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-no-match", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { edit: false, prepare: threeTools });
  const since = mark(api);
  await assignedSearch(page, kinds.tools).fill("no such tool");
  // A search with no result says so; it is not the "none assigned" state.
  await expect(main(page).getByRole("heading", { name: "No matching tools", exact: true })).toBeVisible();
  await expect(main(page).getByText("Try a different search.", { exact: true })).toBeVisible();
  await expect(emptyHeading(page, kinds.tools)).toHaveCount(0);await expect(rows(page, kinds.tools)).toHaveCount(0);
  await expect(count(page, kinds.tools, 3)).toBeVisible();
  await assignedSearch(page, kinds.tools).fill("");
  await expect(rows(page, kinds.tools)).toHaveCount(3);await expect(main(page).getByRole("heading", { name: "No matching tools", exact: true })).toBeHidden();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-search.clear", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { edit: false, prepare: threeTools });
  const since = mark(api);
  for (const editing of [false, true]) {
    if (editing) await enterAgentEdit(page);
    await assignedSearch(page, kinds.tools).fill("email");
    await expect(rows(page, kinds.tools)).toHaveCount(1);
    await main(page).getByRole("button", { name: "Clear filters", exact: true }).click();
    // Every tool visible in this context is back, and the query is gone.
    await expect(rows(page, kinds.tools)).toHaveCount(3);await expect(assignedSearch(page, kinds.tools)).toHaveValue("");
    if (editing) for (const name of ["Find a time", "Send email", "Same tool name"]) await expect(removeButton(page, name)).toBeEnabled();
  }
  expectNoWrites(api, since);expect(saved(api).tool_ids).toEqual([secondTool, ids.sendEmailTool, ids.findTimeTool]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.search-add", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools);
  const since = mark(api), options = () => choices(page, kinds.tools);
  await openPicker(page, kinds.tools);
  await expect(options()).toHaveCount(4);await expectGroups(page, kinds.tools, ["Calendar", "Email", "Other"]);
  // By name, by description and by category; what remains keeps its category heading.
  await drawerSearch(page, kinds.tools).fill("find");
  await expect(options()).toHaveCount(1);await expect(choice(page, kinds.tools, "Find a time")).toBeVisible();await expectGroups(page, kinds.tools, ["Calendar"]);
  await drawerSearch(page, kinds.tools).fill("sends a message");
  await expect(options()).toHaveCount(1);await expect(choice(page, kinds.tools, "Send email")).toBeVisible();await expectGroups(page, kinds.tools, ["Email"]);
  await drawerSearch(page, kinds.tools).fill("calendar");
  await expect(options()).toHaveCount(1);await expect(choice(page, kinds.tools, "Find a time")).toBeVisible();
  await drawerSearch(page, kinds.tools).fill("");
  await expect(options()).toHaveCount(4);await expectGroups(page, kinds.tools, ["Calendar", "Email", "Other"]);
  await closePicker(page, kinds.tools);
  // The other types search the same way.
  await goSection(page, kinds.skills);await openPicker(page, kinds.skills);
  await drawerSearch(page, kinds.skills).fill("conflicts");
  await expect(choices(page, kinds.skills)).toHaveCount(1);await expect(choice(page, kinds.skills, "Beta skill")).toBeVisible();
  await drawerSearch(page, kinds.skills).fill("");await expect(choices(page, kinds.skills)).toHaveCount(2);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.search-add.no-match", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools);
  const since = mark(api);
  await openPicker(page, kinds.tools);
  await drawerSearch(page, kinds.tools).fill("no such tool");
  await expect(drawer(page, kinds.tools).getByText("No matching resources.", { exact: true })).toBeVisible();
  await expect(choices(page, kinds.tools)).toHaveCount(0);
  // The assignments behind the picker are untouched.
  await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(count(page, kinds.tools, 1)).toBeVisible();
  await drawerSearch(page, kinds.tools).fill("");
  await expect(choices(page, kinds.tools)).toHaveCount(4);await expect(drawer(page, kinds.tools).getByText("No matching resources.", { exact: true })).toBeHidden();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.search-add.clear", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of [kinds.tools, kinds.guardrails]) {
    const api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
    const since = mark(api), total = kind === kinds.tools ? 4 : 2;
    await openPicker(page, kind);
    await drawerSearch(page, kind).fill(kind.b.name.slice(0, 4));
    await expect(choices(page, kind)).toHaveCount(1);
    await drawer(page, kind).getByRole("button", { name: "Clear search", exact: true }).click();
    // Every choice is back with the state it had; clearing chose nothing.
    await expect(choices(page, kind)).toHaveCount(total);
    await expect(choice(page, kind, kind.a.name)).toBeChecked();await expect(choice(page, kind, kind.b.name)).not.toBeChecked();
    await closePicker(page, kind);
    await expect(rows(page, kind)).toHaveCount(1);
    expectNoWrites(api, since);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.all-assigned", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of allKinds) {
    // Everything that can be added is assigned (one catalog item cannot be added here).
    const everything = kind === kinds.tools ? [kind.a.id, kind.b.id, firstTool, secondTool] : [kind.a.id, kind.b.id];
    const api = await open(page, context, kind, { prepare: fixture => { assign(fixture, kind, everything);(fixture.state.catalogs[kind.catalog] as Record<string, unknown>[]).push({ ...kind.retired }); } });
    let since = mark(api);
    await bulkButton(page).click();
    await expect(menuItem(page, "Add all")).toHaveAttribute("aria-disabled", "true");await expect(menuItem(page, "Remove all")).toBeEnabled();
    // Force skips positioning and hit-target checks as well as the enabled check; hover waits for those first.
    await menuItem(page, "Add all").hover();
    await menuItem(page, "Add all").click({ force: true });
    await page.keyboard.press("Escape");
    await expect(page.getByRole("menuitem")).toHaveCount(0);await expect(bulkButton(page)).toBeFocused();
    expectNoWrites(api, since);
    // Nothing assigned: Remove all has nothing to do.
    await removeAll(page, kind);await expect(emptyHeading(page, kind)).toBeVisible();
    since = mark(api);
    await bulkButton(page).click();
    await expect(menuItem(page, "Remove all")).toHaveAttribute("aria-disabled", "true");await expect(menuItem(page, "Add all")).toBeEnabled();
    await menuItem(page, "Remove all").hover();
    await menuItem(page, "Remove all").click({ force: true });
    await expect(confirmRemoveAll(page, kind)).toHaveCount(0);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("menuitem")).toHaveCount(0);await expect(bulkButton(page)).toBeFocused();
    expectNoWrites(api, since);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.chooser.open", { tag: '@viewport-matrix' }, async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of allKinds) {
    await page.setViewportSize({ width: 1440, height: 844 });
    const api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, []) });
    const since = mark(api);
    await expect(emptyHeading(page, kind)).toBeVisible();
    await addButton(page, kind).click();
    // A searchable list of what can be assigned, with focus in its search; tools keep their categories.
    await expect(drawerSearch(page, kind)).toBeFocused();
    await expect(choice(page, kind, kind.a.name)).toBeEnabled();await expect(choice(page, kind, kind.b.name)).toBeEnabled();
    await expect(drawer(page, kind).getByRole("checkbox", { checked: true })).toHaveCount(0);
    if (kind === kinds.tools) await expectGroups(page, kind, ["Calendar", "Email", "Other"]);
    for (const width of viewportWidths([1440, 390])) {
      await page.setViewportSize({ width, height: 844 });
      await expect.poll(async () => {
        const bounds = await drawer(page, kind).boundingBox();
        return bounds && Math.abs(bounds.x + bounds.width - width) < 1 && bounds.y === 0 && bounds.height === 844;
      }).toBe(true);
      await expect(drawer(page, kind).getByRole("button", { name: "Close", exact: true })).toBeInViewport();
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    }
    await closePicker(page, kind);
    await expect(addButton(page, kind)).toBeFocused();
    // Opening alone changes nothing.
    expectNoWrites(api, since);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.chooser.cancel", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const kind = kinds.skills;
  const api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  const since = mark(api);
  for (const dismiss of ["Escape", "Close"] as const) {
    await openPicker(page, kind);
    if (dismiss === "Escape") await page.keyboard.press("Escape");else await clickSettledClose(drawer(page, kind).getByRole("button", { name: "Close", exact: true }));
    await expect(drawer(page, kind)).toBeHidden();
    await expect(addButton(page, kind)).toBeFocused();
    await expect(rows(page, kind)).toHaveCount(1);
  }
  expectNoWrites(api, since);expect(saved(api).skill_ids).toEqual([kind.a.id]);
  // There is no selection to apply: the picker has no Apply or Save, and choosing writes while it is still open.
  await openPicker(page, kind);
  await expect(drawer(page, kind).getByRole("button", { name: /apply|save|done|confirm/i })).toHaveCount(0);
  await choice(page, kind, kind.b.name).click();
  await expectCalls(api, agents.specialist.patch, 1, since);
  await expect(drawer(page, kind)).toBeVisible();await expect(row(page, kind, kind.b.name)).toBeVisible();
  expect(saved(api).skill_ids).toEqual([kind.a.id, kind.b.id]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.bulk-menu.open", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of allKinds) {
    const api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
    const since = mark(api);
    await bulkButton(page).click();
    // One assigned and at least one that can be added: both actions are available.
    await expect(page.getByRole("menu", { name: `${kind.title} bulk actions`, exact: true })).toBeVisible();
    await expectActionMenuIcons(page.getByRole("menu", { name: `${kind.title} bulk actions`, exact: true }));
    await expect(page.getByRole("menuitem")).toHaveText(["Add all", "Remove all"]);
    await expect(menuItem(page, "Add all")).toBeEnabled();await expect(menuItem(page, "Remove all")).toBeEnabled();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("menuitem")).toHaveCount(0);await expect(bulkButton(page)).toBeFocused();
    await expect(rows(page, kind)).toHaveCount(1);
    expectNoWrites(api, since);
  }
  expect(warnings).toEqual([]);
});

// ── P12.C · Single and bulk assignment, per resource type ──

test("sdk/config.agent.resources.assign", async ({ page, context }) => {
  await addOne(page, context, kinds.skills);
  // Availability: a skill that is not available in the active context cannot be chosen.
  const api = await open(page, context, kinds.skills, { prepare: fixture => { fixture.state.catalogs.skills.push({ ...kinds.skills.retired }); } });
  await openPicker(page, kinds.skills);
  await expect(drawer(page, kinds.skills).getByText("Retired skill", { exact: true })).toHaveCount(0);
  await expect(choices(page, kinds.skills)).toHaveCount(2);
  expectNoWrites(api);
});
test("sdk/config.agents.resources.remove-skill", async ({ page, context }) => { await removeOne(page, context, kinds.skills); /* asserts in removeOne */ });
test("sdk/config.agents.resources.bulk-add-skill", async ({ page, context }) => { await bulkAdd(page, context, kinds.skills); /* asserts in bulkAdd */ });
test("sdk/config.agents.resources.bulk-remove-skill", async ({ page, context }) => { await bulkRemove(page, context, kinds.skills); /* asserts in bulkRemove */ });
test("sdk/config.agents.resources.add-artifact", async ({ page, context }) => { await addOne(page, context, kinds.artifacts); /* asserts in addOne */ });
test("sdk/config.agents.resources.remove-artifact", async ({ page, context }) => { await removeOne(page, context, kinds.artifacts); /* asserts in removeOne */ });
test("sdk/config.agents.resources.bulk-add-artifact", async ({ page, context }) => { await bulkAdd(page, context, kinds.artifacts); /* asserts in bulkAdd */ });
test("sdk/config.agents.resources.bulk-remove-artifact", async ({ page, context }) => { await bulkRemove(page, context, kinds.artifacts); /* asserts in bulkRemove */ });
test("sdk/config.agents.resources.add-tool", async ({ page, context }) => { await addOne(page, context, kinds.tools); /* asserts in addOne */ });
test("sdk/config.agents.resources.remove-tool", async ({ page, context }) => { await removeOne(page, context, kinds.tools); /* asserts in removeOne */ });
test("sdk/config.agents.resources.bulk-add-tool", async ({ page, context }) => { await bulkAdd(page, context, kinds.tools); /* asserts in bulkAdd */ });
test("sdk/config.agents.resources.bulk-remove-tool", async ({ page, context }) => { await bulkRemove(page, context, kinds.tools); /* asserts in bulkRemove */ });
test("sdk/config.agents.resources.add-kb", async ({ page, context }) => { await addOne(page, context, kinds["knowledge-bases"]); /* asserts in addOne */ });
test("sdk/config.agents.resources.remove-kb", async ({ page, context }) => { await removeOne(page, context, kinds["knowledge-bases"]); /* asserts in removeOne */ });
test("sdk/config.agents.resources.bulk-add-kb", async ({ page, context }) => { await bulkAdd(page, context, kinds["knowledge-bases"]); /* asserts in bulkAdd */ });
test("sdk/config.agents.resources.bulk-remove-kb", async ({ page, context }) => { await bulkRemove(page, context, kinds["knowledge-bases"]); /* asserts in bulkRemove */ });
test("sdk/config.agents.resources.add-guardrail", async ({ page, context }) => { await addOne(page, context, kinds.guardrails); /* asserts in addOne */ });
test("sdk/config.agents.resources.remove-guardrail", async ({ page, context }) => { await removeOne(page, context, kinds.guardrails); /* asserts in removeOne */ });
test("sdk/config.agents.resources.bulk-add-guardrail", async ({ page, context }) => { await bulkAdd(page, context, kinds.guardrails); /* asserts in bulkAdd */ });
test("sdk/config.agents.resources.bulk-remove-guardrail", async ({ page, context }) => { await bulkRemove(page, context, kinds.guardrails); /* asserts in bulkRemove */ });

// ── P12.D · Main agent tools: per-tool approval, serialized writes ──

const mainWithTools = (fixture: SdkApiFixture) => assign(fixture, kinds.tools, [ids.findTimeTool, ids.sendEmailTool], "main");

test("sdk/config.agents.resources.tool-approval-activation", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { agent: "main", prepare: fixture => { mainWithTools(fixture);toolApprovals(fixture.state).set(`${rootId}:${ids.sendEmailTool}`, true); } });
  const find = approvalSwitch(page, "Find a time"), send = approvalSwitch(page, "Send email");
  await expect(find).not.toBeChecked();await expect(send).toBeChecked();
  const since = mark(api), hold = api.hold(`PUT ${approvalPath(ids.findTimeTool)}`);
  await find.click();await hold.held;
  // Only that tool is pending: its switch shows the new choice and is disabled; the other tool's stays usable.
  await expect(find).toBeChecked();await expect(find).toBeDisabled();await expect(find).toHaveAttribute("aria-busy", "true");
  await expect(send).toBeEnabled();
  // It is not the row's details action.
  await expect(page.locator("#agent-resource-details-drawer")).toHaveCount(0);await expect(detailsButton(page, "Find a time")).toHaveAttribute("aria-expanded", "false");
  hold.release();
  await expect(find).toBeEnabled();await expect(find).toBeChecked();
  // Exactly one write: that tool's override, and nothing else (no assignment PATCH).
  expect(writeSequence(api, since)).toEqual([`PUT ${approvalPath(ids.findTimeTool)}`]);
  expect(writes(api, since)[0].body).toEqual({ approval_required: true });
  await expectCalls(api, mainTools, { atLeast: 1 }, since);
  expect(toolApprovals(api.state).get(`${rootId}:${ids.findTimeTool}`)).toBe(true);
  await reloadAndReadBack(page, api, async reloaded => {
    // Outside Edit the saved choice reads as text, not as a control.
    await expect(row(reloaded, kinds.tools, "Find a time")).toContainText("Required");await expect(main(reloaded).getByRole("switch")).toHaveCount(0);
  });
  // A refused change restores the displayed choice and says so.
  await enterAgentEdit(page);
  const again = mark(api);api.failNth(`PUT ${approvalPath(ids.sendEmailTool)}`, 1, 422);
  await approvalSwitch(page, "Send email").click();
  await expect(alert(page)).toContainText("Couldn’t change approval for Send email. Nothing was saved.");
  await expect(approvalSwitch(page, "Send email")).toBeChecked();await expect(approvalSwitch(page, "Send email")).toBeEnabled();
  expect(writeSequence(api, again)).toEqual([`PUT ${approvalPath(ids.sendEmailTool)}`]);
  expect(toolApprovals(api.state).get(`${rootId}:${ids.sendEmailTool}`)).toBe(true);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-approval-draft", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Specialist detail: no per-tool approval control, in read mode or in Edit.
  const api = await open(page, context, kinds.tools, { edit: false, prepare: fixture => assign(fixture, kinds.tools, [ids.findTimeTool]) });
  for (const editing of [false, true]) {
    if (editing) await enterAgentEdit(page);
    await expect(row(page, kinds.tools, "Find a time")).toBeVisible();
    await expect(main(page).getByRole("switch")).toHaveCount(0);await expect(table(page, kinds.tools).getByRole("columnheader", { name: "Approval", exact: true })).toHaveCount(0);
  }
  // Approval for handing work to the specialist is a separate, editable agent setting.
  await sections(page).locator('a[href*="/config?"]').click();
  const dispatch = main(page).getByRole("switch", { name: "Requires approval", exact: true });
  await expect(dispatch).toBeEnabled();await dispatch.check();await expect(dispatch).toBeChecked();
  expectNoWrites(api);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);
  await page.goto(`${agentsPath}/new/tools?provider=standalone&scopeType=tenant`);
  const creation = page.getByRole("dialog", { name: "New agent", exact: true });
  await expect(creation.getByRole("textbox")).toHaveCount(2);
  await expect(creation.getByRole("button", { name: "Select tools", exact: true })).toHaveCount(0);
  await expect(creation.getByRole("switch")).toHaveCount(0);
  await creation.getByRole("button", { name: "Close dialog", exact: true }).click();
  expectNoWrites(api);
  // The main agent is the one place it is active.
  const root = await open(page, context, kinds.tools, { agent: "main", prepare: mainWithTools });
  await expect(table(page, kinds.tools).getByRole("columnheader", { name: "Approval", exact: true })).toBeVisible();
  await expect(approvalSwitch(page, "Find a time")).toBeEnabled();
  expectNoWrites(root);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-approval-confirm", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { agent: "main", prepare: mainWithTools });
  const since = mark(api), find = approvalSwitch(page, "Find a time");
  api.failAfter({ write: `PUT ${approvalPath(ids.findTimeTool)}`, read: mainTools, status: 503 });
  await find.click();
  // Accepted, but the readback failed: unconfirmed, not "refused" and not "saved".
  await expect(alert(page)).toContainText("The approval change for Find a time was sent, but whether it was saved isn’t known. Reload the tools to see what is saved.");
  await expect(alert(page)).not.toContainText("Nothing was saved");
  // Nothing else can be changed until the saved override has been read.
  await expect(find).toBeDisabled();await expect(find).not.toBeChecked();await expect(approvalSwitch(page, "Send email")).toBeDisabled();
  await expect(removeButton(page, "Send email")).toBeDisabled();await expect(bulkButton(page)).toBeDisabled();
  await expect(reload(page, kinds.tools)).toBeFocused();
  await approvalSwitch(page, "Send email").click({ force: true });await removeAssignedResource(page, "Send email", { force: true });
  expect(writeSequence(api, since)).toEqual([`PUT ${approvalPath(ids.findTimeTool)}`]);
  const reconciled = mark(api);
  await reload(page, kinds.tools).click();
  // The read shows the override that was saved; the write is not sent again.
  await expect(find).toBeChecked();await expect(find).toBeEnabled();await expect(alert(page)).toHaveCount(0);
  await expect(main(page).getByText("The change was saved.", { exact: true })).toBeVisible();
  await expectCalls(api, mainTools, { atLeast: 1 }, reconciled);expectNoWrites(api, reconciled);
  await expect(removeButton(page, "Send email")).toBeEnabled();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-main-queue", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { agent: "main" });
  const since = mark(api), hold = api.hold(agents.main.patch);
  // Three tools change at once: they are written one at a time, in order.
  await bulk(page, "Add all");await hold.held;
  await expect(removeButton(page, "Same tool name")).toBeDisabled();await expect(bulkButton(page)).toBeDisabled();
  // While the first write is pending the others wait, and a second activation is refused.
  await removeAssignedResource(page, "Same tool name", { force: true });await bulkButton(page).click({ force: true });
  await page.waitForTimeout(250);
  expect(callsTo(api, agents.main.patch, since)).toHaveLength(1);
  hold.release();
  await expect(rows(page, kinds.tools)).toHaveCount(4);
  const sent = callsTo(api, agents.main.patch, since).map(call => call.path.split("/").at(-1));
  expect(sent).toEqual([ids.findTimeTool,ids.sendEmailTool,firstTool]);
  // One tools read after the last write, none between the writes.
  const after = api.calls.slice(since).map(call => `${call.method} ${call.path}`), last = after.findLastIndex(path=>agents.main.patch.test(path)), first = after.findIndex(path=>agents.main.patch.test(path));
  expect(after.slice(first,last).filter(call=>call===mainTools)).toHaveLength(0);
  expect(after.slice(last).filter(call=>call===mainTools).length).toBeGreaterThan(0);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.main.patch), expect.stringMatching(agents.main.patch), expect.stringMatching(agents.main.patch)]);
  await expect(removeButton(page, "Send email")).toBeEnabled();await expect(count(page, kinds.tools, 4)).toBeVisible();
  await readBack(page, api, kinds.tools, ["Find a time", "Send email", "First identity", "Second identity"]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-main-partial", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // A later tool write fails after the first was accepted: the previous display and an error remain.
  let api = await open(page, context, kinds.tools, { agent: "main" });
  let since = mark(api);api.failNth(agents.main.patch, 2, 503);
  await bulk(page, "Add all");
  await expect(alert(page)).toHaveText(/^Couldn’t add 3 tools completely\. Some of the change was saved and the list doesn’t show it yet\. Reload the tools to see what is saved\./);
  // Nothing claims success or rollback: the list and the count are as they were, though the first write is committed.
  await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(count(page, kinds.tools, 1)).toBeVisible();await expect(announced(page)).toHaveCount(0);await expect(savedLine(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.main.patch), expect.stringMatching(agents.main.patch)]);
  expect(saved(api, "main").tool_ids, "the first write is committed").toEqual([secondTool, ids.findTimeTool]);
  // No read was made, so none is said to have failed; and nothing more can be sent until the tools are reloaded.
  const afterLastWrite = api.calls.slice(since).map(call => `${call.method} ${call.path}`);
  expect(afterLastWrite.slice(afterLastWrite.findLastIndex(path=>agents.main.patch.test(path)) + 1).filter(call => call === mainTools || call === agents.main.config)).toEqual([]);
  await expect(removeButton(page, "Same tool name")).toBeDisabled();await expect(bulkButton(page)).toBeDisabled();await expect(tryAgain(page)).toHaveCount(0);
  await expect(reload(page, kinds.tools)).toBeFocused();
  await removeAssignedResource(page, "Same tool name", { force: true });await page.waitForTimeout(200);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.main.patch), expect.stringMatching(agents.main.patch)]);
  // Reconcile first: the read shows what was committed, and only then is the rest offered again.
  since = mark(api);
  await reload(page, kinds.tools).click();
  await expect(row(page, kinds.tools, "Find a time")).toBeVisible();await expect(rows(page, kinds.tools)).toHaveCount(2);
  await expect(alert(page)).toContainText("The change wasn’t fully saved. The list shows the tools saved now.");
  expectNoWrites(api, since);
  // Only the unfinished tools are written.
  await tryAgain(page).click();
  await expect(rows(page, kinds.tools)).toHaveCount(4);await expect(alert(page)).toHaveCount(0);
  expect(callsTo(api,agents.main.patch,since).map(call=>call.path.split("/").at(-1))).toEqual([ids.sendEmailTool,firstTool]);
  // The reload itself can fail: still the previous display, still nothing sent.
  api = await open(page, context, kinds.tools, { agent: "main" });
  since = mark(api);api.failNth(agents.main.patch, 2, 503);
  await bulk(page, "Add all");
  await expect(reload(page, kinds.tools)).toBeFocused();
  api.failNth(mainTools,2,503);
  await reload(page, kinds.tools).click();
  await expect(alert(page)).toContainText("The saved tools still couldn’t be read. Reload them again before making another change.");
  await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(removeButton(page, "Same tool name")).toBeDisabled();
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.main.patch), expect.stringMatching(agents.main.patch)]);
  await reload(page, kinds.tools).click();
  await expect(rows(page, kinds.tools)).toHaveCount(2);await expect(tryAgain(page)).toBeVisible();
  // Every write accepted, then the tools refresh fails.
  api = await open(page, context, kinds.tools, { agent: "main" });
  since = mark(api);api.failAfter({ write: agents.main.patch, read: mainTools, status: 503 });
  await bulk(page, "Add all");
  await expect(alert(page)).toContainText("whether it was saved isn’t known");await expect(rows(page, kinds.tools)).toHaveCount(1);
  await expect.poll(() => saved(api, "main").tool_ids.length).toBe(4);
  const sentBefore = writes(api, since).length;
  await reload(page, kinds.tools).click();
  await expect(rows(page, kinds.tools)).toHaveCount(4);await expect(main(page).getByText("The change was saved.", { exact: true })).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(writes(api, since)).toHaveLength(sentBefore);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-busy", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { prepare: fixture => assign(fixture, kinds.tools, [ids.findTimeTool, secondTool]) });
  const since = mark(api), hold = api.hold(agents.specialist.patch);
  await removeAssignedResource(page, "Find a time");await hold.held;
  // While the write is pending the tool's assignment controls are disabled, in the list and in the picker.
  await expect(removeButton(page, "Find a time")).toBeDisabled();await expect(removeButton(page, "Same tool name")).toBeDisabled();await expect(bulkButton(page)).toBeDisabled();
  await removeAssignedResource(page, "Find a time", { force: true });
  await addButton(page, kinds.tools).click();
  await expect(drawer(page, kinds.tools).getByText("Saving…", { exact: true })).toBeVisible();await expect(choice(page, kinds.tools, "Find a time")).toBeDisabled();
  await page.waitForTimeout(250);
  expect(writes(api, since)).toHaveLength(1);
  hold.release();
  await expect(row(page, kinds.tools, "Find a time")).toHaveCount(0);
  await expect(choice(page, kinds.tools, "Find a time")).toBeEnabled();await expect(choice(page, kinds.tools, "Find a time")).not.toBeChecked();
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  expect(writes(api, since)[0]).toMatchObject({method:"DELETE",path:`${wirePaths.specialist}/tools/${ids.findTimeTool}`,body:{}});
  expect(warnings).toEqual([]);
});

// ── P12.E · Guardrails: assign, detach, reload ──

const toneGuardrail = tenantGuardrail("tone-check", "Tone check", "Keeps replies polite", false);

test("sdk/config.agents.resources.guardrail-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const kind = kinds.guardrails;
  // The request fails, and the saved assignments are loaded again.
  let api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  let since = mark(api);api.failNth(`PUT ${guardrailPath("specialist", kind.b.id)}`, 1, 422);
  await pick(page, kind, kind.b.name);
  await expect(alert(page)).toContainText("Couldn’t add Safety review. Nothing was saved.");
  const failedAt = api.calls.findIndex(call => call.method === "PUT" && call.path === guardrailPath("specialist", kind.b.id));
  await expectCalls(api,`GET ${wirePaths.specialist}/guardrails`,{atLeast:1},failedAt+1);
  await refusedPick(page, kind, kind.b.name);
  await expect(rows(page, kind)).toHaveCount(1);await expect(row(page, kind, kind.a.name)).toBeVisible();await expect(count(page, kind, 1)).toBeVisible();
  await expect(announced(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([`PUT ${guardrailPath("specialist", kind.b.id)}`]);
  // The reload shows what is saved now, even when that differs from what was displayed.
  api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  api.failNth(`DELETE ${guardrailPath("specialist", kind.a.id)}`, 1, 409);
  api.setBeforeRequest(async call => { if (call.method === "DELETE") saved(api).guardrail_ids = [kind.a.id, kind.b.id]; });
  await removeAssignedResource(page, kind.a.name);
  await expect(alert(page)).toContainText("Couldn’t remove PII filter. Nothing was saved.");
  await expect(rows(page, kind)).toHaveCount(2);await expect(row(page, kind, kind.b.name)).toBeVisible();
  // If the reload fails too, the previous list is restored and the error stays.
  api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  since = mark(api);api.failNth(`PUT ${guardrailPath("specialist", kind.b.id)}`, 1, 422);
  api.setBeforeRequest(async call => { if (call.method === "PUT") api.failures.set(`GET ${wirePaths.specialist}/guardrails`,503); });
  await pick(page, kind, kind.b.name);
  await expect(alert(page)).toContainText("Couldn’t add Safety review. Nothing was saved.");
  await closePicker(page, kind);
  await expect(rows(page, kind)).toHaveCount(1);await expect(row(page, kind, kind.a.name)).toBeVisible();await expect(alert(page)).toBeVisible();
  expect(writeSequence(api, since)).toEqual([`PUT ${guardrailPath("specialist", kind.b.id)}`]);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.guardrail-partial", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const kind = kinds.guardrails, seed = (fixture: SdkApiFixture) => { fixture.state.catalogs.guardrails.push({ ...toneGuardrail });assign(fixture, kind, [kind.a.id]); };
  // Two to assign; the first is accepted and the second fails.
  let api = await open(page, context, kind, { prepare: seed });
  let since = mark(api);api.failNth(`PUT ${guardrailPath("specialist", "tone-check")}`, 1, 503);
  await bulk(page, "Add all");
  // Assignments are reloaded: the list shows what is saved now, with the error and no success.
  await expect(alert(page)).toContainText("Couldn’t add 2 guardrails completely. The list shows what is saved now.");
  await expect(row(page, kind, kind.b.name)).toBeVisible();await expect(row(page, kind, "Tone check")).toHaveCount(0);await expect(count(page, kind, 2)).toBeVisible();
  await expect(announced(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([`PUT ${guardrailPath("specialist", kind.b.id)}`, `PUT ${guardrailPath("specialist", "tone-check")}`]);
  expect(saved(api).guardrail_ids, "the first assignment stays committed").toEqual([kind.a.id, kind.b.id]);
  // Trying again sends only what is still missing.
  since = mark(api);
  await tryAgain(page).click();
  await expect(row(page, kind, "Tone check")).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([`PUT ${guardrailPath("specialist", "tone-check")}`]);
  // The reload fails as well: the previous list is restored, the error stays, and nothing is sent until a read succeeds.
  api = await open(page, context, kind, { prepare: seed });
  since = mark(api);api.failNth(`PUT ${guardrailPath("specialist", "tone-check")}`, 1, 503);
  api.setBeforeRequest(async call => { if (call.method === "PUT" && call.path.endsWith("tone-check")) api.failures.set(`GET ${wirePaths.specialist}/guardrails`,503); });
  await bulk(page, "Add all");
  await expect(alert(page)).toContainText("The request to add 2 guardrails was sent, but whether it was saved isn’t known.");
  await expect(rows(page, kind)).toHaveCount(1);await expect(row(page, kind, kind.a.name)).toBeVisible();await expect(announced(page)).toHaveCount(0);
  await expect(removeButton(page, kind.a.name)).toBeDisabled();await expect(bulkButton(page)).toBeDisabled();
  expect(saved(api).guardrail_ids, "a committed write remains possible").toEqual([kind.a.id, kind.b.id]);
  api.failures.delete(`GET ${wirePaths.specialist}/guardrails`);api.setBeforeRequest(null);
  since = mark(api);
  await reload(page, kind).click();
  await expect(row(page, kind, kind.b.name)).toBeVisible();await expect(rows(page, kind)).toHaveCount(2);
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

// ── P12.F · Catalog failure, rejected writes and unconfirmed writes ──

test("sdk/config.agents.resources.tool-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const { api } = await connect(context, page, undefined, fixture => { seedCreationCatalogs(fixture.state);fixture.failures.set(catalogRead.tools, 503); }, detailPath("tools"));
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  // An error, not a loading indicator and not "no tools assigned".
  await expect(alert(page)).toContainText("Couldn’t load tools.");
  await expect(table(page, kinds.tools)).toHaveCount(0);await expect(emptyHeading(page, kinds.tools)).toHaveCount(0);
  await expect(main(page).getByRole("status", { name: "Loading tools", exact: true })).toHaveCount(0);
  // Only this section failed. Its count still comes from the agent's saved IDs, and the other four sections are intact.
  await expect(page.getByLabel("Assignment count unavailable", { exact: true })).toHaveCount(0);await expect(count(page, kinds.tools, 1)).toBeVisible();
  await enterAgentEdit(page);
  await expect(addButton(page, kinds.tools)).toHaveCount(0);await expect(bulkButton(page)).toHaveCount(0);
  await goSection(page, kinds.skills);
  await expect(alert(page)).toHaveCount(0);await openPicker(page, kinds.skills);await expect(choices(page, kinds.skills)).toHaveCount(2);await closePicker(page, kinds.skills);
  await sections(page).locator('a[href*="/tools?"]').click();
  await expect(alert(page)).toContainText("Couldn’t load tools.");
  api.failures.delete(catalogRead.tools);
  await main(page).getByRole("button", { name: "Retry loading tools", exact: true }).click();
  await expect(row(page, kinds.tools, "Second identity")).toBeVisible();await expect(alert(page)).toHaveCount(0);await expect(addButton(page, kinds.tools)).toBeVisible();
  expectNoWrites(api);
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-save-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const agent of bothAgents) {
    const api = await open(page, context, kinds.tools, { agent });
    const since = mark(api);api.failNth(agents[agent].patch, 1, 422);
    await pick(page, kinds.tools, "Find a time");
    await expect(alert(page)).toContainText("Couldn’t add Find a time. Nothing was saved.");
    // The previous saved assignment stays as it was; nothing reads as added.
    await refusedPick(page, kinds.tools, "Find a time");
    await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(row(page, kinds.tools, "Second identity")).toBeVisible();await expect(count(page, kinds.tools, 1)).toBeVisible();
    await expect(announced(page)).toHaveCount(0);await expect(main(page).getByText("The change was saved.", { exact: true })).toHaveCount(0);
    expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents[agent].patch)]);
    expect(saved(api, agent).tool_ids).toEqual([secondTool]);
    await readBack(page, api, kinds.tools, ["Second identity"], ["Find a time"]);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-retry", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const agent of bothAgents) {
    const api = await open(page, context, kinds.tools, { agent, prepare: fixture => assign(fixture, kinds.tools, [ids.findTimeTool, secondTool], agent) });
    const since = mark(api);api.failNth(agents[agent].patch, 1, 422);
    await removeAssignedResource(page, "Find a time");
    await expect(alert(page)).toContainText("Couldn’t remove Find a time. Nothing was saved.");
    await expect(row(page, kinds.tools, "Find a time")).toBeVisible();
    await tryAgain(page).click();
    // The same agent and the same tool are targeted again; the refreshed list shows the saved result.
    await expect(row(page, kinds.tools, "Find a time")).toHaveCount(0);await expect(alert(page)).toHaveCount(0);await expect(count(page, kinds.tools, 1)).toBeVisible();
    const sent = callsTo(api, agents[agent].patch, since);
    expect(sent.map(call=>[call.method,call.path,call.body])).toEqual(Array.from({length:2},()=>["DELETE",`/api/v1/agents/${agents[agent].id}/tools/${ids.findTimeTool}`,{}]));
    expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents[agent].patch),expect.stringMatching(agents[agent].patch)]);
    await readBack(page, api, kinds.tools, ["Second identity"], ["Find a time"]);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.tool-refresh-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const agent of bothAgents) {
    const api = await open(page, context, kinds.tools, { agent });
    const since = mark(api);api.failAfter({ write: agents[agent].patch, read: catalogRead.tools, status: 503 });
    await pick(page, kinds.tools, "Find a time");
    await expect(alert(page)).toContainText("The request to add Find a time was sent, but whether it was saved isn’t known. Reload the tools to see what is saved.");
    await closePicker(page, kinds.tools);
    // The screen keeps its previous display while what is saved is unknown.
    await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(count(page, kinds.tools, 1)).toBeVisible();await expect(announced(page)).toHaveCount(0);
    expect(saved(api, agent).tool_ids, "the write was accepted").toEqual([secondTool, ids.findTimeTool]);
    await reload(page, kinds.tools).click();
    // Loading again shows the accepted assignment. The save is neither repeated nor reversed.
    await expect(row(page, kinds.tools, "Find a time")).toBeVisible();await expect(count(page, kinds.tools, 2)).toBeVisible();await expect(alert(page)).toHaveCount(0);
    expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents[agent].patch)]);
    expect(saved(api, agent).tool_ids).toEqual([secondTool, ids.findTimeTool]);
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.settings-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of [kinds.skills, kinds.artifacts, kinds["knowledge-bases"]]) {
    for (const agent of bothAgents) {
      const api = await open(page, context, kind, { agent, prepare: fixture => assign(fixture, kind, [kind.a.id], agent) });
      const since = mark(api);api.failNth(agents[agent].patch, 1, 422);
      await pick(page, kind, kind.b.name);
      await expect(alert(page)).toContainText(`Couldn’t add ${kind.b.name}. Nothing was saved.`);
      // The failed addition is not shown as assigned anywhere.
      await refusedPick(page, kind, kind.b.name);
      await expect(row(page, kind, kind.b.name)).toHaveCount(0);await expect(rows(page, kind)).toHaveCount(1);await expect(count(page, kind, 1)).toBeVisible();
      await expect(announced(page)).toHaveCount(0);
      expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents[agent].patch)]);expect(saved(api, agent)[kind.field]).toEqual([kind.a.id]);
    }
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.save-rejected", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  // Unsaved Config and Instructions drafts exist when the assignment is refused.
  await sections(page).locator('a[href*="/config?"]').click();
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Draft description kept");
  await sections(page).locator('a[href*="/instructions?"]').click();
  const instructions = main(page).getByRole("textbox").first();
  await instructions.fill("Draft instructions kept");
  await goSection(page, kinds.skills);
  const since = mark(api);api.failNth(agents.specialist.patch, 1, 403);
  await pick(page, kinds.skills, "Beta skill");
  // The assignment's own error, where it was attempted, and no success.
  await expect(alert(page)).toContainText("Couldn’t add Beta skill. Nothing was saved.");
  await closePicker(page, kinds.skills);
  await expect(rows(page, kinds.skills)).toHaveCount(1);await expect(row(page, kinds.skills, "Alpha skill")).toBeVisible();await expect(announced(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);expect(writes(api, since)[0].body).toEqual({});
  expect(saved(api).skill_ids).toEqual([ids.alphaSkill]);
  // The drafts are untouched and still unsaved.
  await expect(main(page).getByText("Unsaved changes", { exact: true })).toBeVisible();
  await sections(page).locator('a[href*="/config?"]').click();
  await expect(page.getByRole("textbox", { name: "Description", exact: true })).toHaveValue("Draft description kept");
  await sections(page).locator('a[href*="/instructions?"]').click();
  await expect(main(page).getByRole("textbox").first()).toHaveValue("Draft instructions kept");
  // The same change can then be made; it saves the assignment only, and the drafts stay unsaved.
  await goSection(page, kinds.skills);
  const retried = mark(api);
  await tryAgain(page).click();
  await expect(row(page, kinds.skills, "Beta skill")).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(writes(api, retried).map(call => call.body)).toEqual([{}]);
  await expect(main(page).getByText("Unsaved changes", { exact: true })).toBeVisible();
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.confirmation-error", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // The write commits and the reload that would confirm it fails: config (skills), tools, guardrails.
  const cases: { kind: Kind; agent: AgentKey; write: string | RegExp; read: string | RegExp }[] = [
    { kind: kinds.skills, agent: "specialist", write: agents.specialist.patch, read: `GET ${wirePaths.specialist}/skills` },
    { kind: kinds.tools, agent: "main", write: agents.main.patch, read: mainTools },
    { kind: kinds.guardrails, agent: "specialist", write: `PUT ${guardrailPath("specialist", ids.safetyGuardrail)}`, read: catalogRead.guardrails },
  ];
  for (const { kind, agent, write, read } of cases) {
    const api = await open(page, context, kind, { agent, prepare: fixture => assign(fixture, kind, [kind.a.id], agent) });
    const since = mark(api);api.failAfter({ write, read, status: 503 });
    await pick(page, kind, kind.b.name);
    await expect(alert(page)).toContainText(`The request to add ${kind.b.name} was sent, but whether it was saved isn’t known. Reload the ${kind.many} to see what is saved.`);
    await closePicker(page, kind);
    // Potentially committed: the previous display stays, and nothing more may be sent until it is read.
    await expect(rows(page, kind)).toHaveCount(1);await expect(count(page, kind, 1)).toBeVisible();await expect(announced(page)).toHaveCount(0);
    await expect(removeButton(page, kind.a.name)).toBeDisabled();await expect(bulkButton(page)).toBeDisabled();
    await expect(reload(page, kind)).toBeFocused();
    await removeAssignedResource(page, kind.a.name, { force: true });
    // The picker has the same state and only points to the notice: one message, one owner.
    await addButton(page, kind).click();
    await expect(drawer(page, kind).getByText("Unavailable until the reload above.", { exact: true })).toBeVisible();await expect(choice(page, kind, kind.a.name)).toBeDisabled();
    await closePicker(page, kind);
    await page.waitForTimeout(200);
    // The accepted write is neither undone nor repeated.
    expect(writeSequence(api, since)).toEqual([write instanceof RegExp?expect.stringMatching(write):write]);
    expect(sorted(saved(api, agent)[kind.field])).toEqual(sorted([kind.a.id, kind.b.id]));
    const reconciled = mark(api);
    await reload(page, kind).click();
    await expect(row(page, kind, kind.b.name)).toBeVisible();await expect(count(page, kind, 2)).toBeVisible();await expect(alert(page)).toHaveCount(0);
    await expect(main(page).getByText("The change was saved.", { exact: true })).toBeVisible();
    expectNoWrites(api, reconciled);await expect(removeButton(page, kind.a.name)).toBeEnabled();
  }
  expect(warnings).toEqual([]);
});

test("sdk/config.agents.resources.retry-confirm", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const kind = kinds["knowledge-bases"];
  // Accepted, readback failed, and the write did in fact land: the read settles it and nothing is resubmitted.
  let api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  let since = mark(api);api.failAfter({ write: agents.specialist.patch, read: `GET ${wirePaths.specialist}/knowledge-bases`, status: 503 });
  await pick(page, kind, kind.b.name);await expect(reload(page, kind)).toBeVisible();await closePicker(page, kind);
  await expect(tryAgain(page)).toHaveCount(0);
  let reconciling = mark(api);
  await reload(page, kind).click();
  await expect(row(page, kind, kind.b.name)).toBeVisible();await expect(alert(page)).toHaveCount(0);
  // The same agent's assignments were read, and no write followed.
  await expectCalls(api,`GET ${wirePaths.specialist}/knowledge-bases`,{atLeast:1},reconciling);expectNoWrites(api, reconciling);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  // Answered as accepted but not applied: the read shows it is unfinished, and only then is it sent again.
  api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  since = mark(api);api.setWritesEnabled(false);api.failAfter({ write: agents.specialist.patch, read: `GET ${wirePaths.specialist}/knowledge-bases`, status: 503 });
  await pick(page, kind, kind.b.name);await expect(reload(page, kind)).toBeVisible();await closePicker(page, kind);
  reconciling = mark(api);
  await reload(page, kind).click();
  await expect(alert(page)).toContainText("The change wasn’t fully saved. The list shows the knowledge bases saved now.");
  await expect(row(page, kind, kind.b.name)).toHaveCount(0);await expect(rows(page, kind)).toHaveCount(1);
  expectNoWrites(api, reconciling);
  api.setWritesEnabled(true);
  const first = api.calls.slice(reconciling).find(call => !isWrite(call));
  expect(first?.method, "the reconciling request is a read").toBe("GET");
  const retried = mark(api);
  await tryAgain(page).click();
  await expect(row(page, kind, kind.b.name)).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(writes(api, retried).map(call => call.body)).toEqual([{}]);
  expect(saved(api).knowledge_base_ids).toEqual([kind.a.id, kind.b.id]);
  // If the read fails again, still nothing is sent.
  api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  api.failAfter({ write: agents.specialist.patch, read: `GET ${wirePaths.specialist}/knowledge-bases`, status: 503, times: 2 });
  await pick(page, kind, kind.b.name);await expect(reload(page, kind)).toBeVisible();await closePicker(page, kind);
  reconciling = mark(api);
  await reload(page, kind).click();
  await expect(alert(page)).toContainText("The saved knowledge bases still couldn’t be read. Reload them again before making another change.");
  await expect(removeButton(page, kind.a.name)).toBeDisabled();await expect(reload(page, kind)).toBeFocused();expectNoWrites(api, reconciling);
  await reload(page, kind).click();
  await expect(row(page, kind, kind.b.name)).toBeVisible();await expect(alert(page)).toHaveCount(0);expectNoWrites(api, reconciling);
  expect(warnings).toEqual([]);
});

// ── Extra checks beyond the 54 Behavior IDs (titled p12/ so coverage stays one test per ID) ──

test("p12/ at phone width the page does not overflow, and adding, the error and its retry all work", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await open(page, context, kinds.tools, { agent: "main", prepare: mainWithTools });
  const overflow = () => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(await overflow(), "the document has no horizontal scroll").toBeLessThanOrEqual(0);
  const since = mark(api);api.failNth(agents.main.patch, 1, 422);
  await pick(page, kinds.tools, "Same tool name First identity");
  await expect(alert(page)).toContainText("Couldn’t add Same tool name. Nothing was saved.");
  await closePicker(page, kinds.tools);
  await expect(tryAgain(page)).toBeInViewport();expect(await overflow()).toBeLessThanOrEqual(0);
  await tryAgain(page).click();
  await expect(row(page, kinds.tools, "First identity")).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.main.patch), expect.stringMatching(agents.main.patch)]);
  // The approval control says its state in words beside the switch.
  await expect(row(page, kinds.tools, "Find a time")).toContainText("Require approval");await expect(approvalSwitch(page, "Find a time")).not.toBeChecked();
  expect(warnings).toEqual([]);
});

test("p12/ preview mode: assignment is immediate through the preview repository, with no approval column", async ({ page }) => {
  const warnings = acornWarnings(page);
  await page.route("**/api/runtime-config", async route => { const response = await route.fetch(), config = await response.json();await route.fulfill({ json: { ...config, mode: "preview", agentflow: { ...config.agentflow, enabled: false } } }); });
  await page.goto("/configuration/agents/10000000-0000-4000-8000-000000000002/tools");
  await expect(panelHeading(page, kinds.tools)).toBeVisible();
  const before = await rows(page, kinds.tools).count();
  expect(before).toBeGreaterThan(0);
  await enterAgentEdit(page);
  await expect(table(page, kinds.tools).getByRole("columnheader", { name: "Approval", exact: true })).toHaveCount(0);await expect(main(page).getByRole("switch")).toHaveCount(0);
  await rows(page, kinds.tools).first().getByRole("button", { name: /^Actions for / }).click();
  await page.getByRole("menuitem", { name: /^Remove / }).click();
  await expect(rows(page, kinds.tools)).toHaveCount(before - 1);await expect(alert(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("p12/ an unconfirmed change blocks every section, and each one shows the notice and its reload", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  const since = mark(api);api.failAfter({ write: agents.specialist.patch, read: catalogRead.tools, status: 503 });
  await pick(page, kinds.tools, "Find a time");await expect(reload(page, kinds.tools)).toBeVisible();await closePicker(page, kinds.tools);
  // On another section the controls are disabled, with the reason and the same reload in view.
  await goSection(page, kinds.skills);
  await expect(alert(page)).toContainText("The request to add Find a time was sent, but whether it was saved isn’t known.");
  await expect(removeButton(page, "Alpha skill")).toBeDisabled();await expect(tryAgain(page)).toHaveCount(0);
  await removeAssignedResource(page, "Alpha skill", { force: true });
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  await reload(page, kinds.tools).click();
  await expect(removeButton(page, "Alpha skill")).toBeEnabled();await expect(alert(page)).toHaveCount(0);await expect(count(page, kinds.tools, 2)).toBeVisible();
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  expect(warnings).toEqual([]);
});

// ── Design review round 1 (PR #34) ──

const manyTools = (fixture: SdkApiFixture, agent: AgentKey = "specialist") => {
  const extra = Array.from({ length: 30 }, (_, index) => ({ id: `a1000000-0000-4000-8000-0000000002${String(index).padStart(2, "0")}`, name: `Bulk tool ${String(index + 1).padStart(2, "0")}`, description: "One of many", available: true }));
  fixture.state.catalogs.tools.push(...extra);assign(fixture, kinds.tools, extra.map(tool => tool.id), agent);
};

test("p12/ the assigned table separates descriptions and keeps a trailing action menu at 1440 and 390", { tag: '@viewport-matrix' }, async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const width of viewportWidths([1440, 390])) {
    await page.setViewportSize({ width, height: 844 });
    const api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
    await expect(table(page, kinds.skills).getByRole("columnheader", { name: "Resource", exact: true })).toBeVisible();
    await expect(table(page, kinds.skills).getByRole("columnheader", { name: "Row actions", exact: true })).toBeVisible();
    const description = table(page, kinds.skills).getByRole("columnheader", { name: "Description", exact: true, includeHidden: true });
    if (width === 1440) await expect(description).toBeVisible();else await expect(description).toBeHidden();
    const actions = row(page, kinds.skills, "Alpha skill").getByRole("cell").last();
    await expect(actions.getByRole("button", { name: "Actions for Alpha skill", exact: true })).toBeInViewport();
    await expect(actions.getByRole("button")).toHaveCount(1);
    // Details open and Remove is still there to use.
    await detailsButton(page, "Alpha skill").click();
    await expect(detailsButton(page, "Alpha skill")).toHaveAttribute("aria-expanded", "true");
    await clickSettledClose(page.getByRole("button", { name: "Close resource details", exact: true }));
    await expect(page.locator("#agent-resource-details-drawer")).toHaveCount(0);
    await expect(detailsButton(page, "Alpha skill")).toBeFocused();
    const since = mark(api);
    await removeAssignedResource(page, "Alpha skill");
    await expect(emptyHeading(page, kinds.skills)).toBeVisible();
    await expectWrite(api, kinds.skills, "specialist", since, { ids: [], removed: [ids.alphaSkill] });
  }
  expect(warnings).toEqual([]);
});

test("p12/ on a long list a refused Remove brings its notice into view with focus on Try again, and bulk actions stay at the top", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { prepare: manyTools });
  await expect(rows(page, kinds.tools)).toHaveCount(30);
  // Bulk actions come before the list, so they are in view without scrolling.
  await expect(bulkButton(page)).toBeInViewport();
  const since = mark(api);api.failNth(agents.specialist.patch, 1, 403);
  await removeAssignedResource(page, "Bulk tool 30");
  await expect(alert(page)).toContainText("Couldn’t remove Bulk tool 30. Nothing was saved. You don’t have permission to change this agent.");
  await expect(tryAgain(page)).toBeFocused();await expect(tryAgain(page)).toBeInViewport();await expect(alert(page)).toBeInViewport();
  await expect(rows(page, kinds.tools)).toHaveCount(30);
  // Trying again from there removes it, and focus is not left on the page body.
  await page.keyboard.press("Enter");
  await expect(rows(page, kinds.tools)).toHaveCount(29);await expect(alert(page)).toHaveCount(0);
  await expect(savedLine(page)).toHaveText("Saved. Removed Bulk tool 30.");
  expect(await page.evaluate(() => document.activeElement === document.body)).toBe(false);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch), expect.stringMatching(agents.specialist.patch)]);
  // The other causes are named too.
  api.failNth(agents.specialist.patch, 1, 422);
  await removeAssignedResource(page, "Bulk tool 29");
  await expect(alert(page)).toContainText("Couldn’t remove Bulk tool 29. Nothing was saved. The server didn’t accept the change.");
  expect(warnings).toEqual([]);
});

test("p12/ bulk actions are hidden while the list is filtered or the catalog is empty, and Remove all confirms with a destructive button", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { prepare: threeTools });
  await expect(bulkButton(page)).toBeVisible();
  // Filtered: "all" would not mean what is on screen.
  await assignedSearch(page, kinds.tools).fill("email");
  await expect(rows(page, kinds.tools)).toHaveCount(1);await expect(bulkButton(page)).toHaveCount(0);
  await main(page).getByRole("button", { name: "Clear filters", exact: true }).click();
  await expect(bulkButton(page)).toBeVisible();
  await bulk(page, "Remove all");
  const confirm = confirmRemoveAll(page, kinds.tools).getByRole("button", { name: "Remove all", exact: true });
  expect(await confirm.evaluate(button => button.closest("acorn-button")?.getAttribute("variant"))).toBe("destructive");
  await confirmRemoveAll(page, kinds.tools).getByRole("button", { name: "Cancel", exact: true }).click();
  expectNoWrites(api);
  // Empty catalog: nothing to add in bulk, and the picker says so in the section's own words.
  const empty = await open(page, context, kinds["knowledge-bases"], { prepare: fixture => { fixture.state.catalogs.knowledgeBases.length = 0; } });
  await expect(bulkButton(page)).toHaveCount(0);
  await addButton(page, kinds["knowledge-bases"]).click();
  await expect(drawer(page, kinds["knowledge-bases"]).getByText("No resources available.", { exact: true })).toBeVisible();
  await expect(drawer(page, kinds["knowledge-bases"]).getByText("No matching resources.", { exact: true })).toHaveCount(0);
  expectNoWrites(empty);
  expect(warnings).toEqual([]);
});

test("p12/ a save in flight and the last confirmed save are announced outside the header with the picker closed", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { prepare: fixture => assign(fixture, kinds.tools, [ids.findTimeTool, secondTool]) });
  await expect(main(page).getByText("Adding or removing saves immediately. Save changes and Cancel don’t apply here.", { exact: true })).toHaveCount(0);
  const hold = api.hold(agents.specialist.patch);
  await removeAssignedResource(page, "Find a time");await hold.held;
  const saving = main(page).getByRole("status").filter({ hasText: "Saving…" });
  await expect(saving).toHaveClass(/\bsr-only\b/);
  await expect(page.locator("[data-p12-assignment-notices]")).toHaveAttribute("hidden", "");
  hold.release();
  await expect(savedLine(page)).toHaveText("Saved. Removed Find a time.");
  await expect(savedLine(page)).toHaveClass(/\bsr-only\b/);
  await expect(page.locator("[data-p12-assignment-notices]")).toHaveAttribute("hidden", "");
  await expect(row(page, kinds.tools, "Find a time")).toHaveCount(0);
  await expect(saving).toHaveCount(0);
  expect(warnings).toEqual([]);
});

// ── Adversarial review round 1 (PR #34) ──

test("p12/ a change is applied to what is saved now: another admin's assignments survive an unrelated add", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const gamma = { id: "a1000000-0000-4000-8000-0000000000c1", name: "Gamma skill", description: "Third", available: true, default_for_new_agent: false };
  // Skills: one PATCH whose list is built from the list saved at that moment.
  let api = await open(page, context, kinds.skills, { prepare: fixture => { fixture.state.catalogs.skills.push(gamma);assign(fixture, kinds.skills, [ids.alphaSkill]); } });
  saved(api).skill_ids = [ids.alphaSkill, ids.betaSkill];
  let since = mark(api);
  await pick(page, kinds.skills, "Gamma skill");
  await expect(row(page, kinds.skills, "Gamma skill")).toBeVisible();
  expect(writes(api, since).map(call => ({path:call.path,body:call.body}))).toEqual([{path:`${wirePaths.specialist}/skills/${gamma.id}`,body:{}}]);
  // The page then shows the other admin's skill as well.
  await expect(row(page, kinds.skills, "Beta skill")).toBeVisible();await expect(count(page, kinds.skills, 3)).toBeVisible();
  // Guardrails: only the chosen one is assigned; nothing is detached.
  api = await open(page, context, kinds.guardrails, { prepare: fixture => { fixture.state.catalogs.guardrails.push({ ...toneGuardrail });assign(fixture, kinds.guardrails, [ids.piiGuardrail]); } });
  saved(api).guardrail_ids = [ids.piiGuardrail, ids.safetyGuardrail];
  since = mark(api);
  await pick(page, kinds.guardrails, "Tone check");
  await expect(row(page, kinds.guardrails, "Tone check")).toBeVisible();await expect(row(page, kinds.guardrails, "Safety review")).toBeVisible();
  expect(writeSequence(api, since)).toEqual([`PUT ${guardrailPath("specialist", "tone-check")}`]);
  expect(sorted(saved(api).guardrail_ids)).toEqual(sorted([ids.piiGuardrail, ids.safetyGuardrail, "tone-check"]));
  expect(warnings).toEqual([]);
});

test("p12/ Try again repeats only the refused change, and goes away when that change is already saved", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const kind = kinds.guardrails;
  // Remove PII filter is refused; the reload brings in a guardrail assigned elsewhere meanwhile.
  let api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
  api.failNth(`DELETE ${guardrailPath("specialist", kind.a.id)}`, 1, 409);
  api.setBeforeRequest(async call => { if (call.method === "DELETE") saved(api).guardrail_ids = [kind.a.id, kind.b.id]; });
  await removeAssignedResource(page, kind.a.name);
  await expect(alert(page)).toContainText("Couldn’t remove PII filter. Nothing was saved. The agent or the item has changed since this page loaded.");
  await expect(rows(page, kind)).toHaveCount(2);
  api.setBeforeRequest(null);
  let since = mark(api);
  await tryAgain(page).click();
  await expect(row(page, kind, kind.a.name)).toHaveCount(0);await expect(alert(page)).toHaveCount(0);
  // Only the guardrail the user removed is removed.
  expect(writeSequence(api, since)).toEqual([`DELETE ${guardrailPath("specialist", kind.a.id)}`]);
  await expect(row(page, kind, kind.b.name)).toBeVisible();expect(saved(api).guardrail_ids).toEqual([kind.b.id]);
  await expect(main(page).getByRole("status").filter({ hasText: "Saved. Removed PII filter." })).toBeVisible();
  // The refused change was made elsewhere in the meantime: Try again sends nothing and the notice goes.
  api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id, kind.b.id]) });
  api.failNth(`DELETE ${guardrailPath("specialist", kind.a.id)}`, 1, 409);
  api.setBeforeRequest(async call => { if (call.method === "DELETE") saved(api).guardrail_ids = [kind.b.id]; });
  await removeAssignedResource(page, kind.a.name);
  await expect(alert(page)).toContainText("Couldn’t remove PII filter.");
  await expect(rows(page, kind)).toHaveCount(1);
  api.setBeforeRequest(null);
  since = mark(api);
  await tryAgain(page).click();
  await expect(alert(page)).toHaveCount(0);await expect(row(page, kind, kind.b.name)).toBeVisible();
  expectNoWrites(api, since);
  expect(warnings).toEqual([]);
});

test("p12/ every assigned row has View <name> details in read mode and in Edit, for all five types and both agents", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const agent of bothAgents) {
    const api = await open(page, context, kinds.skills, { agent, edit: false, prepare: fixture => { for (const kind of allKinds) assign(fixture, kind, [kind.a.id, kind === kinds.guardrails ? "gone-rule" : `a1000000-0000-4000-8000-0000000000f${allKinds.indexOf(kind)}`], agent); } });
    for (const editing of [false, true]) {
      if (editing) await enterAgentEdit(page);
      for (const kind of allKinds) {
        await goSection(page, kind);
        // A catalog record and a record the catalog no longer has both open details; the missing one is named by type.
        for (const name of [kind.a.name, `Unavailable ${kind.one}`]) {
          const view = detailsButton(page, name);
          await expect(view).toHaveAttribute("aria-expanded", "false");
          await view.click();
          await expect(view).toHaveAttribute("aria-expanded", "true");
          await expect(page.locator("#agent-resource-details-drawer")).toBeVisible();
          await clickSettledClose(page.getByRole("button", { name: "Close resource details", exact: true }));
          await expect(view).toHaveAttribute("aria-expanded", "false");
          await expect(page.locator("#agent-resource-details-drawer")).toHaveCount(0);
          await expect(page.locator(".agents-workspace-split")).toHaveAttribute("view", "primary");
        }
      }
    }
    expectNoWrites(api);
  }
  expect(warnings).toEqual([]);
});

test("p12/ details can be opened for a row straight after it was assigned, and stay open", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of [kinds.skills, kinds.tools]) {
    await open(page, context, kind, { prepare: fixture => assign(fixture, kind, []) });
    await pick(page, kind, kind.a.name);
    await expect(row(page, kind, kind.a.name)).toBeVisible();await closePicker(page, kind);
    await detailsButton(page, kind.a.name).click();
    await page.waitForTimeout(400);
    await expect(detailsButton(page, kind.a.name)).toHaveAttribute("aria-expanded", "true");
    await expect(page.locator("#agent-resource-details-drawer")).toBeVisible();
  }
  expect(warnings).toEqual([]);
});

test("p12/ approval can be switched off, a success is announced in words, and Remove all says how many cannot be added again", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { agent: "main", prepare: fixture => {
    fixture.state.catalogs.tools.push({ ...kinds.tools.retired } as WireCatalogItem);
    assign(fixture, kinds.tools, [ids.findTimeTool, String(kinds.tools.retired.id), missingTool], "main");toolApprovals(fixture.state).set(`${rootId}:${ids.findTimeTool}`, true);
  } });
  const find = approvalSwitch(page, "Find a time");
  await expect(find).toBeChecked();
  let since = mark(api);
  await find.click();
  await expect(find).not.toBeChecked();
  await expect(savedLine(page)).toHaveText("Saved. Find a time no longer asks for approval.");
  expect(writes(api, since).map(call => [`${call.method} ${call.path}`, call.body])).toEqual([[`PUT ${approvalPath(ids.findTimeTool)}`, { approval_required: false }]]);
  expect(toolApprovals(api.state).get(`${rootId}:${ids.findTimeTool}`)).toBe(false);
  // A missing record has no approval control.
  await expect(row(page, kinds.tools, "Unavailable tool").getByRole("switch")).toHaveCount(0);
  // Adding announces what was added, by name.
  since = mark(api);
  await pick(page, kinds.tools, "Send email");
  await closePicker(page, kinds.tools);
  await expect(savedLine(page)).toHaveText("Saved. Added Send email.");
  await expect(savedLine(page)).toHaveClass(/\bsr-only\b/);
  // Remove all counts the two that are unavailable here.
  await bulk(page, "Remove all");
  await expect(confirmRemoveAll(page, kinds.tools)).toContainText("All 4 assigned tools will be removed from SDK Coordinator right away. The tools themselves are kept. 2 of them are unavailable here and can’t be added again.");
  await confirmRemoveAll(page, kinds.tools).getByRole("button", { name: "Cancel", exact: true }).click();
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.main.patch)]);
  expect(warnings).toEqual([]);
});

test("p12/ a notice belongs to its agent, and after an unconfirmed change read mode still offers the reload", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools);
  api.failNth(agents.specialist.patch, 1, 422);
  await pick(page, kinds.tools, "Find a time");
  await expect(alert(page)).toContainText("Couldn’t add Find a time.");
  // Another agent starts clean, and coming back does not bring the old notice with it.
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "SDK Coordinator", exact: true }).click();
  await goSection(page, kinds.tools);
  await expect(alert(page)).toHaveCount(0);await expect(tryAgain(page)).toHaveCount(0);
  await page.getByRole("link", { name: "Back to agents", exact: true }).click();
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await goSection(page, kinds.tools);
  await expect(alert(page)).toHaveCount(0);await expect(rows(page, kinds.tools)).toHaveCount(1);
  // Unconfirmed, then the user leaves Edit: the notice keeps its Reload, because nothing else can settle it.
  await enterAgentEdit(page);
  api.failAfter({ write: agents.specialist.patch, read: catalogRead.tools, status: 503 });
  const since = mark(api);
  await pick(page, kinds.tools, "Find a time");
  await expect(reload(page, kinds.tools)).toBeVisible();
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);
  await expect(alert(page)).toContainText("whether it was saved isn’t known");
  await reload(page, kinds.tools).click();
  await expect(row(page, kinds.tools, "Find a time")).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  expect(warnings).toEqual([]);
});

// ── Design review round 1, rulings ──

for (const kind of allKinds) test(`p12/ ${kind.title} has exactly one heading while loading, loaded, empty and after a failed read`, async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const named = () => main(page).getByRole("heading", { name: kind.title, exact: true }), any = () => main(page).getByRole("heading", { name: new RegExp(`^(${kind.title}|${kind.nav})$`) });
  // The agent's detail is still loading.
  let release = () => {};
  const detail = new Promise<void>(done => { release = done; });
  await connect(context, page, undefined, fixture => { seedCreationCatalogs(fixture.state);assign(fixture, kind, [kind.a.id]);fixture.setBeforeRequest(async call => { if (call.path.endsWith("/prompts/blocks")) await detail; }); });
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await sections(page).locator(`a[href*="/${kind.section}"]`).click();
  await expect(page.locator("#agents-page-heading")).toContainText("SDK Specialist");
  await expect(any()).toHaveCount(1);
  release();
  await expect(row(page, kind, kind.a.name)).toBeVisible();
  await expect(any()).toHaveCount(1);await expect(named()).toHaveCount(1);
  // The catalog is still loading, then cannot be read.
  let open = () => {};
  const catalog = new Promise<void>(done => { open = done; });
  const { api } = await connect(context, page, undefined, fixture => { seedCreationCatalogs(fixture.state);fixture.failures.set(catalogRead[kind.section], 503);fixture.setBeforeRequest(async call => { if (`GET ${call.path}` === catalogRead[kind.section]) await catalog; }); });
  await page.getByRole("link", { name: "SDK Specialist", exact: true }).click();
  await sections(page).locator(`a[href*="/${kind.section}"]`).click();
  await expect(main(page).getByRole("status", { name: `Loading ${kind.many}`, exact: true })).toBeVisible();
  await expect(any()).toHaveCount(1);await expect(named()).toHaveCount(1);
  open();
  await expect(alert(page)).toContainText(`Couldn’t load ${kind.many}.`);
  await expect(any()).toHaveCount(1);await expect(named()).toHaveCount(1);
  // The whole read failing (the agent's saved config) is the same.
  api.failures.set(agents.specialist.config, 503);
  await main(page).getByRole("button", { name: `Retry loading ${kind.many}`, exact: true }).click();
  await expect(alert(page)).toContainText(`Couldn’t load ${kind.many}.`);await expect(any()).toHaveCount(1);
  expect(warnings).toEqual([]);
});

// ── Review round 2 (PR #34) ──

test("p12/ notices stay below the title, bulk stays beside Add, and the generic autosave description is absent", { tag: '@viewport-matrix' }, async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const width of viewportWidths([1440, 390])) {
    await page.setViewportSize({ width, height: 844 });
    const api = await open(page, context, kinds.tools, { prepare: threeTools });
    const top = async (locator: ReturnType<typeof alert>) => (await locator.boundingBox())!.y;
    const title = panelHeading(page, kinds.tools);
    await expect(main(page).getByText("Adding or removing saves immediately. Save changes and Cancel don’t apply here.", { exact: true })).toHaveCount(0);
    // Bulk actions is in the title's row with Add, before it.
    const bulkBox = (await bulkButton(page).boundingBox())!, addBox = (await addButton(page, kinds.tools).boundingBox())!;
    expect(Math.abs(bulkBox.y - addBox.y)).toBeLessThan(8);expect(bulkBox.x).toBeLessThan(addBox.x);
    api.failNth(agents.specialist.patch, 1, 422);
    await removeAssignedResource(page, "Send email");
    await expect(alert(page)).toBeVisible();
    // Title, contextual alert, then the list.
    expect(await top(title)).toBeLessThan(await top(alert(page)));
    expect(await top(alert(page))).toBeLessThan(await top(assignedSearch(page, kinds.tools)));
    await tryAgain(page).click();
    await expect(savedLine(page)).toHaveText("Saved. Removed Send email.");
    await expect(savedLine(page)).toHaveClass(/\bsr-only\b/);
    await expect(page.locator("[data-p12-assignment-notices]")).toHaveAttribute("hidden", "");
  }
  expect(warnings).toEqual([]);
});

test("p12/ the saved line is only for a save that was sent, and goes with the section and with Edit", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  // Someone else removes Alpha skill; then this page removes it: nothing is sent, the fresh list shows, and nothing says Saved.
  saved(api).skill_ids = [];
  let since = mark(api);
  await removeAssignedResource(page, "Alpha skill");
  await expect(emptyHeading(page, kinds.skills)).toBeVisible();
  expectNoWrites(api, since);await expect(savedLine(page)).toHaveCount(0);await expect(alert(page)).toHaveCount(0);
  // A real save says so; changing section clears it.
  since = mark(api);
  await pick(page, kinds.skills, "Beta skill");await closePicker(page, kinds.skills);
  await expect(savedLine(page)).toHaveText("Saved. Added Beta skill.");
  await goSection(page, kinds.tools);
  await expect(savedLine(page)).toHaveCount(0);
  await goSection(page, kinds.skills);
  await expect(savedLine(page)).toHaveCount(0);await expect(row(page, kinds.skills, "Beta skill")).toBeVisible();
  // So does leaving Edit.
  await removeAssignedResource(page, "Beta skill");
  await expect(savedLine(page)).toHaveText("Saved. Removed Beta skill.");
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);await expect(savedLine(page)).toHaveCount(0);
  expect(warnings).toEqual([]);
});

test("p12/ after any refusal the section is read again, so the picker stops offering what can no longer be added", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const kind of [kinds.skills, kinds.tools, kinds["knowledge-bases"]]) {
    const api = await open(page, context, kind, { prepare: fixture => assign(fixture, kind, [kind.a.id]) });
    // The item becomes unavailable here after the page loaded; adding it is refused before anything is sent.
    const record = (api.state.catalogs[kind.catalog] as { id: string; available: boolean }[]).find(item => item.id === kind.b.id)!;
    record.available = false;
    const since = mark(api);
    await pick(page, kind, kind.b.name);
    await expect(alert(page)).toContainText(`Couldn’t add ${kind.b.name}. Nothing was saved. A selected resource is unavailable.`);
    expectNoWrites(api, since);
    await openPicker(page, kind);
    await expect(choice(page, kind, kind.b.name)).toHaveCount(0);await expect(choice(page, kind, kind.a.name)).toBeChecked();
    await closePicker(page, kind);
    // The retry is refused the same way and does not loop.
    await expect(tryAgain(page)).toBeEnabled();
  }
  expect(warnings).toEqual([]);
});

test("p12/ one change reads only its own section's catalog, and Retry loading reads only the failed one", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  let since = mark(api);
  await pick(page, kinds.skills, "Beta skill");
  await expect(row(page, kinds.skills, "Beta skill")).toBeVisible();await closePicker(page, kinds.skills);
  const reads = (from: number) => api.calls.slice(from).filter(call => call.method === "GET").map(call => call.path);
  // The saved IDs and the skills catalog, before and after the write; no other catalog.
  expect(reads(since).filter(path => path !== "/api/v1/skills" && path !== `${wirePaths.specialist}/skills`)).toEqual([]);
  expect(reads(since).filter(path => path === "/api/v1/skills").length).toBeLessThanOrEqual(2);
  // A failed catalog is retried on its own.
  const failed = await connect(context, page, undefined, fixture => { seedCreationCatalogs(fixture.state);fixture.failures.set(catalogRead.tools, 503); }, detailPath("tools"));
  await expect(alert(page)).toContainText("Couldn’t load tools.");
  failed.api.failures.delete(catalogRead.tools);
  since = mark(failed.api);
  await main(page).getByRole("button", { name: "Retry loading tools", exact: true }).click();
  await expect(row(page, kinds.tools, "Second identity")).toBeVisible();
  expect(failed.api.calls.slice(since).filter(call => ["/api/v1/skills", "/api/v1/artifact-types", "/api/v1/knowledge-bases", "/api/v1/tenant/guardrails"].includes(call.path))).toEqual([]);
  expect(warnings).toEqual([]);
});

test("p12/ a notice shows only on its own section, and a new change replaces it so there is nothing stale to retry", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  api.failNth(agents.specialist.patch, 1, 422);
  await pick(page, kinds.tools, "Find a time");
  await expect(alert(page)).toContainText("Couldn’t add Find a time.");
  // A refused tools change says nothing on Skills, and Skills stays usable.
  await goSection(page, kinds.skills);
  await expect(alert(page)).toHaveCount(0);await expect(tryAgain(page)).toHaveCount(0);await expect(removeButton(page, "Alpha skill")).toBeEnabled();
  await goSection(page, kinds.tools);
  await expect(alert(page)).toContainText("Couldn’t add Find a time.");
  // Starting another change removes the notice at once, before that change has finished.
  const hold = api.hold(agents.specialist.patch), since = mark(api);
  await pick(page, kinds.tools, "Send email");await hold.held;
  await expect(main(page).locator("acorn-text[role=status]")).toHaveText("Saving…");
  await expect(alert(page)).toHaveCount(0);await expect(tryAgain(page)).toHaveCount(0);
  hold.release();
  await expect(row(page, kinds.tools, "Send email")).toBeVisible();
  // A new change replaces the old notice, so there is nothing stale to retry.
  await expect(alert(page)).toHaveCount(0);await expect(tryAgain(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  expect(warnings).toEqual([]);
});

test("p12/ while unconfirmed the picker's own Retry does what Reload does, and the picker is closed so it cannot cover Reload at 390", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  await page.setViewportSize({ width: 390, height: 844 });
  const api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  api.failAfter({ write: agents.specialist.patch, read: `GET ${wirePaths.specialist}/skills`, status: 503 });
  const since = mark(api);
  await pick(page, kinds.skills, "Beta skill");
  // The picker closed by itself; Reload has focus and is in view.
  await expect(reload(page, kinds.skills)).toBeFocused();await expect(reload(page, kinds.skills)).toBeInViewport();
  await expect(drawer(page, kinds.skills)).toBeHidden();
  // Opening the picker again offers the component's Retry, which reads and settles the state like Reload.
  await addButton(page, kinds.skills).click();
  await drawer(page, kinds.skills).getByRole("button", { name: "Retry", exact: true }).click();
  await expect(row(page, kinds.skills, "Beta skill")).toBeVisible();await expect(alert(page)).toHaveCount(0);
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  expect(warnings).toEqual([]);
});

test("p12/ if the component's internal anchors are not found, the notices and bulk actions still render, directly above it", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // Stand in for an Acorn version without the markers P12AssignmentInternals.ts looks for.
  await page.addInitScript(() => {
    const original = Element.prototype.querySelector;
    Element.prototype.querySelector = function (this: Element, selector: string) { return /data-acorn-assignment-header/.test(selector) ? null : original.call(this, selector); } as typeof original;
  });
  const api = await open(page, context, kinds.tools, { prepare: threeTools });
  const top = async (locator: ReturnType<typeof alert>) => (await locator.boundingBox())!.y;
  // Bulk actions is there and works; it sits above the section instead of beside Add.
  await expect(bulkButton(page)).toBeVisible();
  expect(await top(bulkButton(page))).toBeLessThan(await top(panelHeading(page, kinds.tools)));
  api.failNth(agents.specialist.patch, 1, 422);
  await removeAssignedResource(page, "Send email");
  await expect(alert(page)).toContainText("Couldn’t remove Send email. Nothing was saved.");
  expect(await top(alert(page))).toBeLessThan(await top(panelHeading(page, kinds.tools)));
  await expect(tryAgain(page)).toBeFocused();
  const since = mark(api);
  await tryAgain(page).click();
  await expect(row(page, kinds.tools, "Send email")).toHaveCount(0);await expect(savedLine(page)).toHaveText("Saved. Removed Send email.");
  expect(writeSequence(api, since)).toEqual([expect.stringMatching(agents.specialist.patch)]);
  await bulk(page, "Remove all");
  await expect(confirmRemoveAll(page, kinds.tools)).toBeVisible();
  expect(warnings).toEqual([]);
});

// ── Review round 3 (PR #34) ──

test("p12/ a saved approval is what the Tools page shows after a change in another section, in Edit and in read mode", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  for (const start of [false, true]) {
    const api = await open(page, context, kinds.tools, { agent: "main", prepare: fixture => { mainWithTools(fixture);toolApprovals(fixture.state).set(`${rootId}:${ids.findTimeTool}`, start); } });
    const find = approvalSwitch(page, "Find a time");
    await find.click();
    await expect(savedLine(page)).toHaveText(`Saved. Find a time ${start ? "no longer asks" : "now asks"} for approval.`);
    expect(toolApprovals(api.state).get(`${rootId}:${ids.findTimeTool}`)).toBe(!start);
    // Another section changes, then back to Tools: the switch shows the saved value.
    await goSection(page, kinds.skills);
    await pick(page, kinds.skills, "Alpha skill");await expect(row(page, kinds.skills, "Alpha skill")).toBeVisible();await closePicker(page, kinds.skills);
    await goSection(page, kinds.tools);
    if (start) await expect(find).not.toBeChecked();else await expect(find).toBeChecked();
    await expect(approvalSwitch(page, "Send email")).not.toBeChecked();
    // And in read mode after leaving Edit.
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expectAgentReadState(page);
    await expect(row(page, kinds.tools, "Find a time")).toContainText(start ? "Not required" : "Required");
    await expect(row(page, kinds.tools, "Find a time")).not.toContainText(start ? /(^|[^t] )Required/ : "Not required");
  }
  expect(warnings).toEqual([]);
});

test("p12/ a slow re-read after a refusal cannot replace what a newer confirmed change showed", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  api.failNth(agents.specialist.patch, 1, 422);
  // Config reads from here: the change's starting read, then the re-read after the refusal, which is held.
  const hold=api.hold(`GET ${wirePaths.specialist}/skills`,{nth:2});
  await pick(page, kinds.skills, "Beta skill");
  await expect(alert(page)).toContainText("Couldn’t add Beta skill.");await hold.held;await closePicker(page,kinds.skills);
  await tryAgain(page).click();
  await expect(row(page, kinds.skills, "Beta skill")).toBeVisible();await expect(count(page, kinds.skills, 2)).toBeVisible();
  hold.release();
  await page.waitForTimeout(400);
  // The held read is older than the confirmed change and is dropped.
  await expect(row(page, kinds.skills, "Beta skill")).toBeVisible();await expect(rows(page, kinds.skills)).toHaveCount(2);await expect(count(page, kinds.skills, 2)).toBeVisible();
  expect(warnings).toEqual([]);
});

test("p12/ row details: the opener controls the drawer, unavailable rows show only why, and opening details preserves the table width", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  await page.setViewportSize({ width: 1440, height: 900 });
  const api = await open(page, context, kinds.tools, { agent: "main", prepare: fixture => { fixture.state.catalogs.tools.push({ ...kinds.tools.retired } as WireCatalogItem);assign(fixture, kinds.tools, [ids.findTimeTool, String(kinds.tools.retired.id)], "main"); } });
  // Nothing to say and no bulk change hidden: the host element for notices takes no room.
  await expect(page.locator("[data-p12-assignment-notices]")).toHaveAttribute("hidden", "");
  // With something to say it is shown; an Edit with no bulk change possible hides the other one the same way.
  await expect(page.locator("[data-p12-assignment-actions]")).not.toHaveAttribute("hidden", "");
  // An unavailable row says why and the consequence, not the catalog's description as well.
  await expect(row(page, kinds.tools, "Retired tool")).toContainText("Not available at Tenant · can’t be added back");
  await expect(row(page, kinds.tools, "Retired tool")).not.toContainText("No longer offered here");
  await expect(row(page, kinds.tools, "Find a time")).toContainText("Suggests meeting slots");
  // The switch's visible label is part of its name, and pressing the label toggles it.
  const find = approvalSwitch(page, "Find a time");
  await expect(row(page, kinds.tools, "Find a time").locator("label")).toHaveText("Require approval");
  const since = mark(api);
  await row(page, kinds.tools, "Find a time").locator("label").getByText("Require approval", { exact: true }).click();
  await expect(find).toBeChecked();
  await expect(savedLine(page)).toHaveText("Saved. Find a time now asks for approval.");
  expect(writeSequence(api, since)).toEqual([`PUT ${approvalPath(ids.findTimeTool)}`]);
  // The opener names the Panel it controls while it is open.
  const view = detailsButton(page, "Find a time");
  await expect(view).not.toHaveAttribute("aria-controls", /.+/);
  await view.click();
  await expect(view).toHaveAttribute("aria-controls", "agent-resource-details-drawer");await expect(page.locator("#agent-resource-details-drawer")).toBeVisible();
  await clickSettledClose(page.getByRole("button", { name: "Close resource details", exact: true }));
  await open(page, context, kinds.tools, { prepare: threeTools });
  const assignment = page.locator("acorn-resource-assignment");
  const before = await assignment.boundingBox();
  await detailsButton(page, "Send email").click();
  await expect(page.locator("#agent-resource-details-drawer")).toHaveAttribute("aria-modal", "true");
  expect(await assignment.boundingBox()).toEqual(before);
  await page.keyboard.press("Escape");
  await expect(main(page).getByRole("button", { name: "Actions for Send email", exact: true })).toBeInViewport({ ratio: 1 });
  expect(warnings).toEqual([]);
});

test("p12/ leaving Edit clears a refusal notice and keeps the assignments", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill, ids.betaSkill]) });
  api.failNth(agents.specialist.patch, 1, 422);
  await removeAssignedResource(page, "Alpha skill");
  await expect(alert(page)).toContainText("Couldn’t remove Alpha skill.");
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);
  await expect(alert(page)).toHaveCount(0);await expect(tryAgain(page)).toHaveCount(0);await expect(rows(page, kinds.skills)).toHaveCount(2);
  expect(warnings).toEqual([]);
});

// ── After the merge with P14: the host's immediate-save seam ──

test("p12/ Cancel says assignments were already saved, and says nothing about discarding when no draft was discarded", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  // A dirty Config draft plus an immediate add: Cancel discards the draft and says the assignment stays.
  let api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, []) });
  await sections(page).locator('a[href*="/config?"]').click();
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Draft to discard");
  await goSection(page, kinds.skills);
  await pick(page, kinds.skills, "Alpha skill");await expect(row(page, kinds.skills, "Alpha skill")).toBeVisible();await closePicker(page, kinds.skills);
  const since = mark(api);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);
  await expect(main(page).getByText("Draft changes discarded. Skill assignments were already saved.", { exact: true })).toBeVisible();
  // The assignment is still there, and Cancel wrote nothing.
  await expect(row(page, kinds.skills, "Alpha skill")).toBeVisible();expectNoWrites(api, since);expect(saved(api).skill_ids).toEqual([ids.alphaSkill]);
  // Only immediate saves in that Edit: nothing was discarded, so nothing says so.
  api = await open(page, context, kinds.tools, { agent: "main", prepare: mainWithTools });
  await approvalSwitch(page, "Find a time").click();
  await expect(savedLine(page)).toHaveText("Saved. Find a time now asks for approval.");
  await removeAssignedResource(page, "Send email");
  await expect(row(page, kinds.tools, "Send email")).toHaveCount(0);
  await page.getByRole("button", { name: "Cancel", exact: true }).click();
  await expectAgentReadState(page);
  await expect(main(page).getByText(/discarded/i)).toHaveCount(0);
  await expect(row(page, kinds.tools, "Find a time")).toContainText("Required");await expect(row(page, kinds.tools, "Send email")).toHaveCount(0);
  expect(warnings).toEqual([]);
});

// ── Review round 4 (PR #34) ──

const dirtyConfig = async (page: Page, kind: Kind) => {
  await sections(page).locator('a[href*="/config?"]').click();
  await page.getByRole("textbox", { name: "Description", exact: true }).fill("Draft to discard");
  await goSection(page, kind);
};
const cancelEdit = async (page: Page) => { await page.getByRole("button", { name: "Cancel", exact: true }).click();await expectAgentReadState(page); };

test("p12/ a read that started before an approval change cannot bring the old approval back", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.tools, { agent: "main", prepare: mainWithTools });
  // An add is refused; its re-read of the main agent's tools (the second read of them from here) is held.
  api.failNth(agents.main.patch, 1, 422);
  const late=api.hold(mainTools,{nth:3});
  await pick(page, kinds.tools, "Same tool name First identity");
  await expect(alert(page)).toContainText("Couldn’t add Same tool name.");await late.held;await closePicker(page,kinds.tools);
  const find = approvalSwitch(page, "Find a time");
  await find.click();
  await expect(savedLine(page)).toHaveText("Saved. Find a time now asks for approval.");await expect(find).toBeChecked();
  late.release();
  await page.waitForTimeout(400);
  // The held read is older than the approval change: neither the screen nor later reads take its value.
  await expect(find).toBeChecked();
  await goSection(page, kinds.skills);
  await pick(page, kinds.skills, "Alpha skill");await expect(row(page, kinds.skills, "Alpha skill")).toBeVisible();await closePicker(page, kinds.skills);
  await goSection(page, kinds.tools);
  await expect(find).toBeChecked();
  expect(toolApprovals(api.state).get(`${rootId}:${ids.findTimeTool}`)).toBe(true);
  expect(warnings).toEqual([]);
});

test("p12/ a read of another section that finishes during an approval change does not report the tools as unreadable", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const api = await open(page, context, kinds.skills, { agent: "main", prepare: mainWithTools });
  // A skill add is refused; its re-read's config GET (the second from here) is held.
  api.failNth(agents.main.patch, 1, 422);
  const read=api.hold(`GET ${wirePaths.root}/skills`,{nth:2});
  await pick(page, kinds.skills, "Alpha skill");
  await expect(alert(page)).toContainText("Couldn’t add Alpha skill.");await read.held;await closePicker(page,kinds.skills);
  await goSection(page, kinds.tools);
  const write = api.hold(`PUT ${approvalPath(ids.findTimeTool)}`);
  const find = approvalSwitch(page, "Find a time");
  await find.click();await write.held;
  // The old read finishes while the approval write is in flight.
  read.release();
  await page.waitForTimeout(400);
  await expect(main(page).getByText("Couldn’t load tools.", { exact: true })).toHaveCount(0);await expect(rows(page, kinds.tools)).toHaveCount(2);
  write.release();
  await expect(savedLine(page)).toHaveText("Saved. Find a time now asks for approval.");
  await expect(find).toBeChecked();await expect(find).toBeEnabled();
  await expect(main(page).getByText("Couldn’t load tools.", { exact: true })).toHaveCount(0);await expect(rows(page, kinds.tools)).toHaveCount(2);
  // And the tools are still readable for the next change in another section.
  await goSection(page, kinds.guardrails);
  await pick(page, kinds.guardrails, "PII filter");await expect(row(page, kinds.guardrails, "PII filter")).toBeVisible();await closePicker(page, kinds.guardrails);
  await goSection(page, kinds.tools);
  await expect(rows(page, kinds.tools)).toHaveCount(2);await expect(find).toBeChecked();
  expect(warnings).toEqual([]);
});

test("p12/ Cancel names every immediate save of that Edit, including ones confirmed by Reload or part saved, and nothing that was not saved", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const discarded = (text: string) => main(page).getByText(text, { exact: true });
  // An unconfirmed add that Reload then confirms.
  let api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, []) });
  await dirtyConfig(page, kinds.skills);
  api.failAfter({ write: agents.specialist.patch, read: `GET ${wirePaths.specialist}/skills`, status: 503 });
  await pick(page, kinds.skills, "Alpha skill");
  await reload(page, kinds.skills).click();
  await expect(row(page, kinds.skills, "Alpha skill")).toBeVisible();await expect(alert(page)).toHaveCount(0);
  await cancelEdit(page);
  await expect(discarded("Draft changes discarded. Skill assignments were already saved.")).toBeVisible();
  // A part-saved guardrail change.
  api = await open(page, context, kinds.guardrails, { prepare: fixture => { fixture.state.catalogs.guardrails.push({ ...toneGuardrail });assign(fixture, kinds.guardrails, []); } });
  await dirtyConfig(page, kinds.guardrails);
  api.failNth(`PUT ${guardrailPath("specialist", "tone-check")}`, 1, 503);
  await bulk(page, "Add all");
  await expect(alert(page)).toContainText("completely");await expect(row(page, kinds.guardrails, "PII filter")).toBeVisible();
  await cancelEdit(page);
  await expect(discarded("Draft changes discarded. Guardrail assignments were already saved.")).toBeVisible();
  // Tools use their own label; a refused change and one that sent nothing are not named.
  api = await open(page, context, kinds.tools, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  await dirtyConfig(page, kinds.tools);
  await pick(page, kinds.tools, "Find a time");await expect(row(page, kinds.tools, "Find a time")).toBeVisible();await closePicker(page, kinds.tools);
  await goSection(page, kinds.skills);
  await expect(row(page, kinds.skills, "Alpha skill")).toBeVisible();
  api.failNth(agents.specialist.patch, 1, 422);
  const refusedRead = api.hold(`GET ${wirePaths.specialist}/skills`, { nth: 2 });
  await pick(page, kinds.skills, "Beta skill");await expect(alert(page)).toContainText("Couldn’t add Beta skill.");
  await refusedRead.held;
  saved(api).skill_ids = [];
  refusedRead.release();
  const since = mark(api);
  await removeAssignedResource(page, "Alpha skill");await expect(emptyHeading(page, kinds.skills)).toBeVisible();
  expectNoWrites(api, since);
  await cancelEdit(page);
  await expect(discarded("Draft changes discarded. Tool assignments were already saved.")).toBeVisible();
  // An approval change has its own label.
  api = await open(page, context, kinds.tools, { agent: "main", prepare: mainWithTools });
  await dirtyConfig(page, kinds.tools);
  await approvalSwitch(page, "Find a time").click();
  await expect(savedLine(page)).toHaveText("Saved. Find a time now asks for approval.");
  await cancelEdit(page);
  await expect(discarded("Draft changes discarded. Tool approval settings were already saved.")).toBeVisible();
  // Only refused and nothing-sent changes: the draft is discarded and no assignment is claimed.
  api = await open(page, context, kinds.skills, { prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill]) });
  await dirtyConfig(page, kinds.skills);
  api.failNth(agents.specialist.patch, 1, 422);
  await pick(page, kinds.skills, "Beta skill");await expect(alert(page)).toContainText("Couldn’t add Beta skill.");
  await cancelEdit(page);
  await expect(main(page).getByText(/already saved/)).toHaveCount(0);await expect(main(page).getByText(/discarded/i)).toBeVisible();
  expect(warnings).toEqual([]);
});

// ── Fix C: follow-ups from the final walkthrough and the reviews of PR #31 and #34 ──

test("p12/ long skill identities and descriptions stay bounded, searchable and readable through the native drawer and details", async ({ page, context }) => {
  const name = "International customer onboarding and brand communications ".repeat(3).trim();
  const description = "Use this skill for tenant-branded or company-context deliverables: slide decks, documents, reports, one-pagers, emails, marketing copy, charts, templates, screenshots, and reviews that mention branding. Keep the complete instructions searchable and readable in details.";
  await page.setViewportSize({ width: 1440, height: 1000 });
  await open(page, context, kinds.skills, { prepare: api => {
    const skill = api.state.catalogs.skills.find(item => item.id === ids.alphaSkill)!;
    Object.assign(skill, { name, description });
    api.state.catalogs.skills.push(kinds.skills.retired);
    assign(api, kinds.skills, [ids.alphaSkill, ids.betaSkill, kinds.skills.retired.id]);
  } });
  const selected = row(page, kinds.skills, name), identity = detailsButton(page, name);
  const actions = main(page).getByRole("button", { name: `Actions for ${name}`, exact: true });
  await expect(table(page, kinds.skills).getByRole("columnheader", { name: "Description", exact: true })).toBeVisible();
  expect(await selected.locator("[data-acorn-table-icon]").evaluate(element => element.getBoundingClientRect().width)).toBe(16);
  expect(await selected.locator("[data-acorn-assignment-description] p").evaluate(element => {
    const box = element.getBoundingClientRect(), cell = element.closest("td")!.getBoundingClientRect();
    return box.right <= cell.right + 1 && box.height <= parseFloat(getComputedStyle(element).lineHeight) * 2 + 1;
  })).toBe(true);
  await identity.focus();await page.keyboard.press("Tab");await page.keyboard.press("Shift+Tab");await expect(identity).toBeFocused();
  await expect(page.getByRole("tooltip")).toContainText(name);await page.keyboard.press("Escape");
  await assignedSearch(page, kinds.skills).fill("complete instructions searchable");await expect(rows(page, kinds.skills)).toHaveCount(1);
  await assignedSearch(page, kinds.skills).fill("");
  const descriptionSort = table(page, kinds.skills).getByRole("button", { name: "Description", exact: true });
  await descriptionSort.click();await expect(descriptionSort).toBeFocused();
  await table(page, kinds.skills).getByRole("button", { name: "Resource", exact: true }).click();
  for (const width of [728, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await expect(actions).toBeInViewport({ ratio: 1 });
    await expect(row(page, kinds.skills, "Retired skill")).toContainText("can’t be added back");
    expect(await row(page, kinds.skills, "Retired skill").locator("[data-acorn-assignment-unavailable]").evaluate(element => {
      const text = document.createRange();text.selectNodeContents(element);
      return text.getBoundingClientRect().right <= element.getBoundingClientRect().right + 1;
    })).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
  await actions.press("Enter");const remove = page.getByRole("menuitem", { name: `Remove ${name}`, exact: true });
  await expect(remove).toBeVisible();await expect(remove.locator("svg")).toHaveAttribute("aria-hidden", "true");
  await page.keyboard.press("Escape");await expect(actions).toBeFocused();
  await identity.click();const companion = page.locator("#agent-resource-details-drawer");
  await expect(companion).toContainText(description);await page.keyboard.press("Escape");await expect(identity).toBeFocused();
  await openPicker(page, kinds.skills);await expect(drawerSearch(page, kinds.skills)).toBeFocused();
  await expect(drawer(page, kinds.skills).getByRole("button", { name: /Save|Cancel|Done/ })).toHaveCount(0);
  await closePicker(page, kinds.skills);await expect(addButton(page, kinds.skills)).toBeFocused();
});

test("p12/ row and identity inspection preserve their own focus, with the primary identity visible at phone width", async ({ page, context }) => {
  const warnings = acornWarnings(page);
  const companion = page.locator("#agent-resource-details-drawer"), close = page.getByRole("button", { name: "Close resource details", exact: true });
  const rowOf = (name: string) => row(page, kinds.skills, name), label = (name: string) => rowOf(name).locator("[data-acorn-assignment-resource-label]");
  for (const edit of [false, true]) {
    await page.setViewportSize({ width: 390, height: 844 });
    const api = await open(page, context, kinds.skills, { edit, prepare: fixture => assign(fixture, kinds.skills, [ids.alphaSkill, ids.betaSkill]) });
    const since = mark(api);
    // The primary identity remains visible alongside the row menu.
    await expect(label("Alpha skill")).toBeInViewport({ ratio: 1 });await expect(detailsButton(page, "Alpha skill")).toBeInViewport({ ratio: 1 });
    await label("Alpha skill").click();
    await expect(companion).toBeVisible();await expect(companion.getByRole("heading", { name: "Alpha skill", exact: true })).toBeVisible();
    await expect(detailsButton(page, "Alpha skill")).toHaveAttribute("aria-expanded", "true");
    // The identity opens its details and receives focus again on return.
    await close.click();
    await expect(companion).toBeHidden();await expect(detailsButton(page, "Alpha skill")).toBeFocused();
    // Pressing noninteractive row padding uses the row as the return target.
    await rowOf("Alpha skill").getByRole("rowheader").click({ position: { x: 2, y: 2 } });
    await expect(companion).toBeVisible();await close.click();await expect(rowOf("Alpha skill")).toBeFocused();
    // Keyboard: Enter or Space on the row.
    await page.setViewportSize({ width: 1440, height: 900 });
    await rowOf("Beta skill").focus();await page.keyboard.press("Enter");
    await expect(companion.getByRole("heading", { name: "Beta skill", exact: true })).toBeVisible();
    await page.keyboard.press("Escape");await expect(companion).toBeHidden();await expect(rowOf("Beta skill")).toBeFocused();
    await page.keyboard.press("Space");await expect(companion.getByRole("heading", { name: "Beta skill", exact: true })).toBeVisible();
    await close.click();await expect(companion).toBeHidden();
    // The row's own controls keep their own action: View opens, and Remove removes without opening anything.
    await detailsButton(page, "Alpha skill").click();await expect(companion.getByRole("heading", { name: "Alpha skill", exact: true })).toBeVisible();
    await close.click();await expect(companion).toHaveCount(0);await expect(detailsButton(page, "Alpha skill")).toBeFocused();
    // Still exactly one control named for the row.
    await expect(main(page).getByRole("button", { name: "View Alpha skill details", exact: true })).toHaveCount(1);
    if (edit) { await removeAssignedResource(page, "Beta skill");await expect(rowOf("Beta skill")).toHaveCount(0);await expect(companion).toBeHidden(); }
    // Opening details writes nothing.
    expect(writeSequence(api, since)).toEqual(edit ? [expect.stringMatching(agents.specialist.patch)] : []);
  }
  // Pressing the approval label switches approval and does not also open the row's details.
  await open(page, context, kinds.tools, { agent: "main", prepare: mainWithTools });
  await row(page, kinds.tools, "Find a time").locator("label").getByText("Require approval", { exact: true }).click();
  await expect(approvalSwitch(page, "Find a time")).toBeChecked();await expect(companion).toBeHidden();
  expect(warnings).toEqual([]);
});
