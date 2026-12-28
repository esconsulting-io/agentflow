import type { BrowserContext, Page } from "@playwright/test";
import { enterAgentEdit } from "../agent-edit-actions";
import { callsTo, connect, expect, expectBody, expectCalls, expectNoWrites, mark, reloadAndReadBack, test, wirePaths } from "./helpers";
import type { SdkApiFixture } from "./helpers";
import { seedCreationCatalogs } from "../../fixtures/sdk/create";
import { seedPrompt } from "../../fixtures/sdk/instructions";
import { builderBlock } from "../../fixtures/sdk/prompt-builder";

const createdId = "90000000-0000-4000-8000-000000000101";
const validName = "Weekly planner";
const createCall = `POST ${wirePaths.agents}`;
const retiredTemplate = "GET /api/v1/agents/new-agent-template/prompt-blocks";
const savedPrompt = `/api/v1/agents/${createdId}/prompt-blocks`;
const dialog = (page: Page) => page.getByRole("dialog", { name: "New agent", exact: true });
const submit = (page: Page) => dialog(page).getByRole("button", { name: "Create agent", exact: true });
const instructions = (page: Page) => page.getByRole("textbox", { name: "Agent instructions", exact: true });
const instructionView = (page: Page, name: string) => page.getByRole("tablist", { name: "Instruction views" }).getByRole("tab", { name, exact: true });
const editLink = (page: Page) => page.getByRole("navigation", { name: "Agent sections" }).getByRole("link", { name: "Instructions", exact: true });

async function openLegacyInstructions(context: BrowserContext, page: Page, prepare?: (api: SdkApiFixture) => void) {
  const { api } = await connect(context, page, undefined, fixture => {
    seedCreationCatalogs(fixture.state);
    prepare?.(fixture);
  }, "/configuration/agents/new/instructions");
  await expect(dialog(page)).toBeVisible();
  await dialog(page).getByRole("textbox", { name: "Name (required)", exact: true }).fill(validName);
  await dialog(page).getByRole("textbox", { name: "Description (required)", exact: true }).fill("Plans the week from open requests.");
  return api;
}

async function openSavedInstructions(page: Page) {
  await expect(page.locator("#agents-page-heading")).toHaveText(validName);
  await editLink(page).click();
  await expect(instructionView(page, "Full Preview")).toBeVisible();
}

test("sdk/config.agents.create.prompt.defaults", async ({ page, context }) => {
  const api = await openLegacyInstructions(context, page);
  expect(callsTo(api, retiredTemplate)).toEqual([]);
  expectNoWrites(api);
  await submit(page).click();
  const body = await expectBody(api, createCall);
  expect(body.prompt_block_ids ?? null).toBeNull();
  expect(body.block_mutations ?? []).toEqual([]);
  await openSavedInstructions(page);
  await instructionView(page, "Block Preview").click();
  await expect(page.getByRole("region", { name: "Other prompt blocks" })).toContainText("No additional prompt blocks are configured.");
});

test("sdk/config.agents.create.prompt.defaults-error", async ({ page, context }) => {
  const api = await openLegacyInstructions(context, page, fixture => fixture.failures.set(retiredTemplate, 403));
  await submit(page).click();
  await openSavedInstructions(page);
  expect(callsTo(api, retiredTemplate)).toEqual([]);
  const since = mark(api);
  await enterAgentEdit(page);
  api.failures.set(`GET ${savedPrompt}`, 403);
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  const builder = page.getByRole("dialog", { name: "Prompt Builder", exact: true });
  await expect(builder.getByRole("alert")).toContainText("You don’t have access to this agent’s prompt.");
  await expect(builder.getByRole("region", { name: "Block library" })).toHaveCount(0);
  expectNoWrites(api, since);
  api.failures.delete(`GET ${savedPrompt}`);
  await builder.getByRole("button", { name: "Retry loading", exact: true }).click();
  await expect(builder.getByRole("region", { name: "Block library" })).toBeVisible();
  expectNoWrites(api, since);
});

test("sdk/config.agents.create.instructions", async ({ page, context }) => {
  const api = await openLegacyInstructions(context, page);
  const createPending = api.hold(createCall);
  await submit(page).dblclick();
  await createPending.held;
  await expect(submit(page)).toBeDisabled();
  await expect(dialog(page).getByRole("textbox", { name: "Description (required)", exact: true })).toBeDisabled();
  expect(callsTo(api, createCall)).toHaveLength(1);
  createPending.release();
  await openSavedInstructions(page);
  await enterAgentEdit(page);
  const description = "Use the due dates and dependencies to prioritize requests.";
  await instructions(page).fill(description);
  const save = `PUT ${savedPrompt}`, since = mark(api), savePending = api.hold(save);
  await page.getByRole("button", { name: "Save instructions", exact: true }).click();
  await savePending.held;
  await expect(instructions(page)).toBeDisabled();
  await expectCalls(api, save, 1, since);
  savePending.release();
  await expect(instructions(page)).toBeEditable();
  await reloadAndReadBack(page, api, async reloaded => {
    await instructionView(reloaded, "Block Preview").click();
    await expect(reloaded.getByRole("region", { name: "Agent instructions", exact: true })).toContainText(description);
  });
});

test("sdk/config.agents.create.prompt.preview", async ({ page, context }) => {
  const api = await openLegacyInstructions(context, page);
  await submit(page).click();
  await openSavedInstructions(page);
  const tone = builderBlock("tone", "conversation_context", { label: "Tone", body: "Use a concise, professional tone." });
  seedPrompt(api.state, createdId, { blocks: [tone], blockIds: [tone.id] });
  await enterAgentEdit(page);
  await page.getByRole("button", { name: "Open Prompt Builder", exact: true }).click();
  const builder = page.getByRole("dialog", { name: "Prompt Builder", exact: true });
  await builder.getByRole("tab", { name: "Preview", exact: true }).click();
  const generate = builder.getByRole("button", { name: "Generate preview", exact: true });
  const preview = `POST ${savedPrompt}/preview`, since = mark(api), pending = api.hold(preview);
  await generate.dblclick();
  await pending.held;
  await expect(generate).toBeDisabled();
  await expectCalls(api, preview, 1, since);
  pending.release();
  await expect(builder.getByRole("group", { name: "Preview from AgentFlow", exact: true })).toBeVisible();
  expectNoWrites(api, since);
});
