// P09 · Instructions: the pure parts of the instruction save. The browser spec
// (tests/browser/agent-create-edit/p09-instructions.spec.ts) covers the behaviors end to end.
import assert from "node:assert/strict";
import test from "node:test";
import type { AgentPromptBlocks as AgentPromptBlocksList, AgentPromptBlocks as AgentPromptConfig, PromptBlockCatalogItem } from "../src/lib/responses/prompts.ts";
import { InstructionsSaveError, instructionsBlockDescription, instructionsFromPrompt, instructionsMessages, instructionsReflect, instructionsSavePayload, onInstructionsDetail, reloadInstructionsTarget } from "../src/lib/agents/instructions.ts";
import p09, { instructionsSlice } from "../src/lib/agents/scenes/p09.ts";
import { WriteRejectedError, WriteUnconfirmedError } from "../src/lib/agents/write-outcome.ts";
import type { AgentDetail } from "../src/lib/agents.ts";

const catalog = "a".repeat(64);
const block = (id: string, overrides: Record<string, unknown> = {}) => ({ id, name: id, label: id === "tone" ? "Tone" : "", description: `${id} description`, body: `${id} body`, source_kind: "literal", ownership: "agent", lane: "conversation_context", revision: 1, capabilities: { can_edit: true, can_remove: true, can_reorder: true, can_duplicate: true, can_change_placement: true }, ...overrides }) as unknown as PromptBlockCatalogItem;
const prompt = (blocks: PromptBlockCatalogItem[], ids: string[], effective = ids) => ({ config: { prompt_block_ids: ids, effective_prompt_block_ids: effective, revision: 7, catalog_revision: catalog } as unknown as AgentPromptConfig, blocks: { blocks } as unknown as AgentPromptBlocksList });
const instructions = (body: string | null, overrides: Record<string, unknown> = {}) => block("instructions", { label: "Instructions", body, lane: "agent_instructions", revision: 4, ...overrides });

test("P09 reads the instructions by their dedicated block and lists the other included blocks in saved order", () => {
  const read = instructionsFromPrompt(prompt([block("tone"), instructions("Saved text"), block("safety_rules", { capabilities: { can_edit: false }, ownership: "framework" }), block("current_date", { source_kind: "managed_runtime", body: null, capabilities: { can_edit: false } }), block("unused")], ["safety_rules", "instructions", "current_date", "tone", "missing_block"]));
  assert.equal(read.text, "Saved text");assert.equal(read.exists, true);assert.equal(read.included, true);assert.equal(read.editable, true);assert.equal(read.blockRevision, 4);
  assert.equal(read.revision, 7);assert.equal(read.catalogRevision, catalog);
  assert.deepEqual(read.blockIds, ["safety_rules", "instructions", "current_date", "tone", "missing_block"]);
  // Saved order, without the instructions; a name is never a raw ID.
  assert.deepEqual(read.blocks.map(item => [item.label, item.kind, item.source]), [["Safety Rules", "managed", "safety_rules body"], ["Current Date", "runtime", null], ["Tone", "editable", "tone body"], ["Missing Block", "managed", null]]);
  // Catalogued but not included: no text, and still editable (saving includes it again).
  const excluded = instructionsFromPrompt(prompt([instructions("Old text"), block("tone")], ["tone"]));
  assert.deepEqual([excluded.text, excluded.exists, excluded.included, excluded.editable], ["", true, false, true]);
  // No block at all: the text can be written, which creates it.
  const none = instructionsFromPrompt(prompt([block("tone")], ["tone"]));
  assert.deepEqual([none.text, none.exists, none.included, none.editable, none.blockRevision], ["", false, false, true, null]);
  // A block that does not allow editing, or is not literal text, is not editable here.
  assert.equal(instructionsFromPrompt(prompt([instructions("x", { capabilities: { can_edit: false } })], ["instructions"])).editable, false);
  assert.equal(instructionsFromPrompt(prompt([instructions("x", { source_kind: "template" })], ["instructions"])).editable, false);
  // What the prompt actually includes is what is shown, when Core reports it.
  assert.deepEqual(instructionsFromPrompt(prompt([block("tone"), block("safety_rules")], ["tone"], ["safety_rules", "tone"])).blocks.map(item => item.id), ["safety_rules", "tone"]);
  assert.deepEqual(instructionsFromPrompt(prompt([block("tone")], ["tone"], [])).blocks.map(item => item.id), ["tone"]);
});

test("P09 builds one versioned save: update, create, include again, or leave out", () => {
  const revisions = { expected_revision: 7, expected_catalog_revision: catalog };
  const included = instructionsFromPrompt(prompt([block("tone"), instructions("Saved")], ["tone", "instructions"]));
  // Update in place: the block keeps its position, at its own revision.
  assert.deepEqual(instructionsSavePayload(included, " New text\n"), { prompt_block_ids: ["tone", "instructions"], ...revisions, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 4, body: " New text\n" }] });
  // Cleared (blank counts): the block leaves the prompt and nothing is rewritten.
  assert.deepEqual(instructionsSavePayload(included, ""), { prompt_block_ids: ["tone"], ...revisions });
  assert.deepEqual(instructionsSavePayload(included, " \n\t"), { prompt_block_ids: ["tone"], ...revisions });
  // Created: first in the prompt, with the description Xplor gives it.
  const none = instructionsFromPrompt(prompt([block("tone")], ["tone"]));
  assert.deepEqual(instructionsSavePayload(none, "First text"), { prompt_block_ids: ["instructions", "tone"], ...revisions, block_mutations: [{ action: "create", block_id: "instructions", block_type: "static", body: "First text", description: instructionsBlockDescription, message: "system", mode: "cached", scope: "conversation", tags: [] }] });
  // Catalogued but not included: updated and included again, first.
  const excluded = instructionsFromPrompt(prompt([instructions("Old"), block("tone")], ["tone"]));
  assert.deepEqual(instructionsSavePayload(excluded, "Back"), { prompt_block_ids: ["instructions", "tone"], ...revisions, block_mutations: [{ action: "update", block_id: "instructions", expected_revision: 4, body: "Back" }] });
  // A block without a revision is updated without one.
  assert.deepEqual(instructionsSavePayload(instructionsFromPrompt(prompt([instructions("Saved", { revision: null })], ["instructions"])), "x")?.block_mutations, [{ action: "update", block_id: "instructions", body: "x" }]);
  // Nothing to write: blank text where no instructions are included.
  assert.equal(instructionsSavePayload(none, "  "), null);assert.equal(instructionsSavePayload(excluded, ""), null);
});

test("P09 judges a confirming read against what was sent", () => {
  assert.equal(instructionsReflect("Text", { text: "Text", included: true }), true);
  assert.equal(instructionsReflect(" Text \n", { text: "Text", included: true }), true, "a save the server trimmed is confirmed");
  assert.equal(instructionsReflect("Text", { text: "Other", included: true }), false);
  assert.equal(instructionsReflect("Text", { text: "Text", included: false }), false, "text that is not in the prompt is not saved");
  assert.equal(instructionsReflect("", { text: "", included: false }), true);
  assert.equal(instructionsReflect("  ", { text: " ", included: true }), true);
  assert.equal(instructionsReflect("", { text: "Still here", included: true }), false);
});

const detail = (text: string) => ({ id: "agent", instructions: text, instructionsEditable: true }) as unknown as AgentDetail;
const step = p09.save![0];
const input = (repository: object, draft = "Draft") => ({ agentId: "agent", drafts: { [instructionsSlice]: draft }, baselines: { [instructionsSlice]: "Saved" }, repository, fields: {}, equivalent: () => undefined, unsentSlices: [], confirmedSlices: () => ({}), signal: new AbortController().signal }) as never;

test("P09's pre-save check refuses a Save for a conflict or a failed refresh, and only in live mode", async () => {
  assert.equal(step.kind, "step");assert.equal(step.domain, "instructions");assert.equal((step as { default?: boolean }).default, undefined, "P09's step replaces the foundation default");
  const asked: string[] = [];
  const live = (problem: unknown) => ({ mode: "live", checkInstructions: async (id: string) => { asked.push(id);return problem; } });
  assert.equal(await step.check!(input(live(null))), undefined);
  // A problem is thrown as the typed error, so the registry's refusal carries it as `cause` (kind, reason, target).
  await assert.rejects(async () => step.check!(input(live({ kind: "conflict", reason: instructionsMessages.conflict, target: { ...reloadInstructionsTarget } }))), (error: unknown) => error instanceof InstructionsSaveError && error instanceof WriteRejectedError && error.kind === "conflict" && error.message === instructionsMessages.conflict && error.target?.selector === "#p09-reload-instructions" && error.target.label === "Instructions");
  await assert.rejects(async () => step.check!(input(live({ kind: "refresh", reason: instructionsMessages.refresh }))), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "refresh" && error.target === undefined);
  assert.deepEqual(asked, ["agent", "agent", "agent"]);
  // Preview data has no revisions to check, and its repository rejects operations it lacks.
  assert.equal(await step.check!(input({ mode: "demo", checkInstructions: async () => { throw new Error("unavailable"); } })), undefined);
  assert.equal(await step.check!(input({})), undefined);
});

test("P09's save step reports each write outcome and hands the saved detail to the workspace", async () => {
  if (step.kind !== "step") throw new Error("P09 registers a step");
  const seen: [string, string][] = [];
  const stop = onInstructionsDetail(event => { seen.push([event.kind, event.detail.instructions]); });
  try {
    // Confirmed: the saved text becomes the slice's value, exactly as read back.
    const sent: string[] = [];
    assert.deepEqual(await step.run(input({ saveInstructions: async (_id: string, text: string) => { sent.push(text);return detail("Draft"); } }, "Draft  ")), { status: "confirmed", value: { [instructionsSlice]: "Draft" } });
    assert.deepEqual(sent, ["Draft  "]);assert.deepEqual(seen, [["saved", "Draft"]]);
    // Answered but not applied: the read becomes the baseline and the draft stays.
    const notApplied = await step.run(input({ saveInstructions: async () => { throw new WriteUnconfirmedError("not applied", { observed: { detail: detail("Saved") } }); } }));
    assert.equal(notApplied.status, "unconfirmed");assert.deepEqual((notApplied as { observed?: unknown }).observed, { [instructionsSlice]: "Saved" });
    assert.deepEqual(seen.at(-1), ["baseline", "Saved"]);
    // No answer: unconfirmed with nothing observed, so the session holds the domain until a read.
    const unknown = await step.run(input({ saveInstructions: async () => { throw new WriteUnconfirmedError("no answer"); } }));
    assert.equal(unknown.status, "unconfirmed");assert.equal("observed" in unknown && unknown.observed !== undefined, false);
    // Stopped before writing: a rejection that carries the reason and where to go.
    const conflict = new InstructionsSaveError({ kind: "conflict", reason: instructionsMessages.conflict, target: { ...reloadInstructionsTarget } });
    assert.equal(conflict instanceof WriteRejectedError, true);assert.equal(conflict.guidance, instructionsMessages.conflict);assert.deepEqual(conflict.target, { label: "Instructions", section: "instructions", selector: "#p09-reload-instructions" });
    assert.deepEqual(await step.run(input({ saveInstructions: async () => { throw conflict; } })), { status: "rejected", error: conflict });
    assert.equal(seen.length, 2, "nothing is handed over for a save that did not answer or was refused");
  } finally { stop(); }
  // After unsubscribing nothing is delivered.
  await step.run(input({ saveInstructions: async () => detail("Later") }));
  assert.equal(seen.length, 2);
});

// ---- The repository against the synthetic Core wire (real SDK) --------------------------------------
import { fixtureSession } from "./fixtures/workspace-session.ts";
import { createSdkAgentsRepository } from "../src/lib/sdk-agents-repository.ts";
import { sdkApiFixture, specialistId } from "./fixtures/sdk-agents-api.ts";
import { builderSaved, instructionsBlock, instructionsSavedElsewhere, seedPrompt, wireBlock } from "./fixtures/sdk/instructions.ts";

const signal = () => new AbortController().signal;
const promptPath = /\/prompt-blocks(?:\/|$)/;
async function opened() {
  const api = sdkApiFixture();
  const prompt = seedPrompt(api.state, specialistId, { blocks: [instructionsBlock("Saved text"), wireBlock("tone"), wireBlock("account_context")], blockIds: ["instructions", "tone"] });
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher });
  await repository.list(signal());await repository.detail(specialistId, signal());
  const puts = () => api.calls.filter(call => call.method === "PUT" && promptPath.test(call.path));
  return { api, prompt, repository, puts };
}

test("P09 repository: a changed instructions block is a conflict that only a successful reload ends", async () => {
  const { api, prompt, repository, puts } = await opened();
  assert.deepEqual([repository.instructionsSnapshot(specialistId)?.text, repository.instructionsSnapshot(specialistId)?.conflict], ["Saved text", false]);
  instructionsSavedElsewhere(prompt, "Saved elsewhere");
  // The save reads first, finds the block changed, and writes nothing.
  await assert.rejects(repository.saveInstructions(specialistId, "My draft"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "conflict" && error.target?.selector === "#p09-reload-instructions");
  assert.equal(puts().length, 0);assert.equal(repository.instructionsSnapshot(specialistId)?.conflict, true);
  assert.equal(repository.instructionsSnapshot(specialistId)?.text, "Saved text", "the baseline the draft started from is kept");
  // While in conflict nothing is read or written by a save, and the check says why.
  const before = api.calls.length;
  await assert.rejects(repository.saveInstructions(specialistId, "My draft"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "conflict");
  assert.equal(api.calls.length, before, "a save in conflict sends nothing at all");
  assert.equal((await repository.checkInstructions(specialistId, signal()))?.kind, "conflict");assert.equal(api.calls.length, before);
  // A failed reload keeps the conflict.
  api.failures.set(api.calls.find(call => call.method === "GET" && call.path.endsWith("/prompt-blocks"))!.method + " " + api.calls.find(call => call.path.endsWith("/prompt-blocks"))!.path, 503);
  await assert.rejects(repository.loadInstructions(specialistId, signal()));
  assert.equal(repository.instructionsSnapshot(specialistId)?.conflict, true);
  api.failures.clear();
  // A successful reload is the new baseline; the next save is versioned against it.
  const reloaded = await repository.loadInstructions(specialistId, signal());
  assert.deepEqual([reloaded.text, reloaded.conflict, reloaded.blockRevision, reloaded.revision], ["Saved elsewhere", false, 5, 8]);
  const saved = await repository.saveInstructions(specialistId, "After reload");
  assert.equal(saved.instructions, "After reload");assert.equal(saved.instructionsEditable, true);
  assert.deepEqual(puts().map(call => [call.body.expected_revision, (call.body.block_mutations as { expected_revision: number }[])[0].expected_revision]), [[8, 5]]);
  assert.equal(prompt.blocks[0].body, "After reload");
});

test("P09 repository: other blocks saved elsewhere are rebased onto, by the check and by the save", async () => {
  const { prompt, repository, puts } = await opened();
  builderSaved(prompt, { blockIds: ["account_context", "instructions", "tone"] });
  assert.equal(await repository.checkInstructions(specialistId, signal()), null);
  assert.deepEqual(repository.instructionsSnapshot(specialistId)?.blocks.map(block => block.id), ["account_context", "tone"], "the check moved the baseline to the new selection");
  // Another builder save lands between the check and the save: the save reads again.
  builderSaved(prompt, { blockIds: ["tone", "instructions"] });
  await repository.saveInstructions(specialistId, "Kept draft");
  assert.deepEqual(puts().map(call => [call.body.prompt_block_ids, call.body.expected_revision]), [[["tone", "instructions"], 9]]);
  assert.deepEqual(prompt.config.prompt_block_ids, ["tone", "instructions"]);assert.equal(prompt.blocks[0].body, "Kept draft");
  assert.equal(repository.instructionsSnapshot(specialistId)?.text, "Kept draft");
});

test("P09 repository: nothing is written when the prompt cannot be read, a 409 is a conflict, and an unanswered write is recognised later", async () => {
  const { api, prompt, repository, puts } = await opened();
  const config = api.calls.find(call => call.method === "GET" && call.path.endsWith("/prompt-blocks"))!;
  api.failures.set(`GET ${config.path}`, 503);
  assert.equal((await repository.checkInstructions(specialistId, signal()))?.kind, "refresh");
  await assert.rejects(repository.saveInstructions(specialistId, "Draft"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "refresh" && error instanceof WriteRejectedError);
  assert.equal(puts().length, 0);assert.equal(repository.instructionsSnapshot(specialistId)?.conflict, false, "a failed read is not a conflict");
  api.failures.clear();
  // The write is answered 5xx after being applied: its outcome is unknown, and the text it sent is remembered.
  api.failAfter({ write: `PUT ${config.path}`, read: `GET ${config.path}`, status: 503, times: 1 });
  await assert.rejects(repository.saveInstructions(specialistId, "Sent, never confirmed"), (error: unknown) => error instanceof WriteUnconfirmedError && error.observed === undefined);
  assert.equal(prompt.blocks[0].body, "Sent, never confirmed");assert.equal(puts().length, 1);
  // The next read shows that text at a newer revision: this session's own write, not a conflict.
  assert.equal(await repository.checkInstructions(specialistId, signal()), null);
  assert.deepEqual([repository.instructionsSnapshot(specialistId)?.text, repository.instructionsSnapshot(specialistId)?.blockRevision], ["Sent, never confirmed", 5]);
  // A write refused for its revisions (someone saved between this save's read and its write) is a conflict.
  let raced = false;
  api.setBeforeRequest(async call => { if (!raced && call.method === "PUT") { raced = true;instructionsSavedElsewhere(prompt, "Race winner"); } });
  await assert.rejects(repository.saveInstructions(specialistId, "Race loser"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "conflict");
  api.setBeforeRequest(null);
  assert.equal(prompt.blocks[0].body, "Race winner");assert.equal(repository.instructionsSnapshot(specialistId)?.conflict, true);
  // Taking a fresh read as the baseline (no unsaved text left) ends it.
  await repository.detail(specialistId, signal());
  assert.deepEqual([repository.adoptInstructions(specialistId)?.conflict, repository.instructionsSnapshot(specialistId)?.text], [false, "Race winner"]);
});

test("P09 repository: an answered save that the read does not show is unconfirmed with what was read, and blank text writes nothing when none is included", async () => {
  const { api, prompt, repository, puts } = await opened();
  api.setWritesEnabled(false);
  await assert.rejects(repository.saveInstructions(specialistId, "Not applied"), (error: unknown) => error instanceof WriteUnconfirmedError && (error.observed as { detail: AgentDetail }).detail.instructions === "Saved text");
  api.setWritesEnabled(true);
  assert.equal(repository.instructionsSnapshot(specialistId)?.conflict, false);
  // Cleared: the block leaves the prompt and is not rewritten.
  const cleared = await repository.saveInstructions(specialistId, "  ");
  assert.equal(cleared.instructions, "");assert.deepEqual(prompt.config.prompt_block_ids, ["tone"]);assert.equal(prompt.blocks[0].body, "Saved text");
  assert.equal(puts().at(-1)!.body.block_mutations, undefined);
  // Blank again: nothing to write, and it is still confirmed by a read.
  const count = puts().length;
  assert.equal((await repository.saveInstructions(specialistId, "")).instructions, "");assert.equal(puts().length, count);
  // The published prompt is always the saved one.
  const preview = await repository.publishedPrompt(specialistId, "delegated", signal());
  assert.equal(preview.invocation_mode, "delegated");
  assert.deepEqual(api.calls.at(-1)!.body, { prompt_config: null, invocation_mode: "delegated" });assert.match(api.calls.at(-1)!.path, new RegExp(`/agents/${specialistId}/prompt-blocks/preview$`));
});

test("P09 repository: a refused write names the instructions, and a conflict carries the text that is saved now", async () => {
  const { api, prompt, repository, puts } = await opened();
  const put = `PUT ${api.calls.find(call => call.path.endsWith("/prompt-blocks"))!.path}`;
  // A refusal says which part was refused and where to go; it is not a conflict and can be retried unchanged.
  for (const [status, reason] of [[422, instructionsMessages.refused], [403, instructionsMessages.forbidden]] as const) {
    api.failures.set(put, status);
    await assert.rejects(repository.saveInstructions(specialistId, "Refused text"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "refused" && error.guidance === reason && error.target?.selector === "#agent-instructions" && (error.cause as { status_code?: number }).status_code === status);
    assert.deepEqual([repository.instructionsSnapshot(specialistId)?.conflict, repository.instructionsSnapshot(specialistId)?.conflictText], [false, null]);
  }
  api.failures.clear();
  assert.equal((await repository.saveInstructions(specialistId, "Refused text")).instructions, "Refused text");assert.equal(puts().length, 3);
  // A conflict found by a read keeps that read's text, for the user to see before reloading.
  instructionsSavedElsewhere(prompt, "Newer text");
  assert.equal((await repository.checkInstructions(specialistId, signal()))?.kind, "conflict");
  assert.deepEqual([repository.instructionsSnapshot(specialistId)?.text, repository.instructionsSnapshot(specialistId)?.conflictText], ["Refused text", "Newer text"]);
  // Reloading ends the conflict and that text is simply the saved text.
  assert.deepEqual([(await repository.loadInstructions(specialistId, signal())).text, repository.instructionsSnapshot(specialistId)?.conflictText], ["Newer text", null]);
  // A 409 is judged by a read: the instructions block moved, so it is a conflict and that read's text is kept.
  let raced = false;
  api.setBeforeRequest(async call => { if (!raced && call.method === "PUT") { raced = true;instructionsSavedElsewhere(prompt, "Race winner"); } });
  await assert.rejects(repository.saveInstructions(specialistId, "Loser"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "conflict");
  api.setBeforeRequest(null);
  assert.deepEqual([repository.instructionsSnapshot(specialistId)?.conflict, repository.instructionsSnapshot(specialistId)?.conflictText], [true, "Race winner"]);
  await repository.loadInstructions(specialistId, signal());
  // A 409 whose follow-up read fails proves nothing about the instructions: not a conflict, and nothing to reload.
  raced = false;
  api.setBeforeRequest(async call => { if (!raced && call.method === "PUT") { raced = true;instructionsSavedElsewhere(prompt, "Unseen winner");api.failures.set(put.replace("PUT", "GET"), 503); } });
  await assert.rejects(repository.saveInstructions(specialistId, "Loser"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "refresh");
  api.setBeforeRequest(null);api.failures.clear();
  assert.equal(repository.instructionsSnapshot(specialistId)?.conflict, false);
  // The next save reads, and then it is a conflict.
  await assert.rejects(repository.saveInstructions(specialistId, "Loser"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "conflict");
});

test("P09 repository: a 409 caused only by other blocks is not an instructions conflict, and removing the instructions elsewhere is one", async () => {
  const { api, prompt, repository, puts } = await opened();
  // Prompt Builder saves other blocks between this save's read and its write: the write is refused for the prompt revision alone.
  let raced = false;
  api.setBeforeRequest(async call => { if (!raced && call.method === "PUT") { raced = true;builderSaved(prompt, { blockIds: ["account_context", "instructions", "tone"] }); } });
  await assert.rejects(repository.saveInstructions(specialistId, "Kept draft"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "refused" && /Save again/.test(error.guidance) && error.target === undefined);
  api.setBeforeRequest(null);
  assert.equal(puts().length, 1);assert.equal(prompt.blocks[0].body, "Saved text", "the refused write changed nothing");
  assert.deepEqual([repository.instructionsSnapshot(specialistId)?.conflict, repository.instructionsSnapshot(specialistId)?.conflictText], [false, null]);
  assert.deepEqual(repository.instructionsSnapshot(specialistId)?.blocks.map(block => block.id), ["account_context", "tone"], "the draft is rebased onto the builder's selection");
  // The same Save again writes once, against that selection and revision.
  assert.equal((await repository.saveInstructions(specialistId, "Kept draft")).instructions, "Kept draft");
  assert.deepEqual(puts().slice(1).map(call => [call.body.prompt_block_ids, call.body.expected_revision]), [[["account_context", "instructions", "tone"], 8]]);
  // Another admin takes the instructions out of the prompt (the block itself is untouched): my save must not put them back.
  builderSaved(prompt, { blockIds: ["account_context", "tone"] });
  const before = puts().length;
  await assert.rejects(repository.saveInstructions(specialistId, "Would restore them"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "conflict");
  assert.equal(puts().length, before);assert.deepEqual(prompt.config.prompt_block_ids, ["account_context", "tone"]);
  assert.deepEqual([repository.instructionsSnapshot(specialistId)?.conflict, repository.instructionsSnapshot(specialistId)?.conflictText], [true, ""]);
  // The catalog's revision moved with the block edit above, and the save sent the one it had just read.
  assert.notEqual(prompt.config.catalog_revision, catalog);assert.equal(puts().at(-1)!.body.expected_catalog_revision, catalog);
});

test("P09: the agent's detail and the instructions snapshot read the prompt the same way, with other blocks in the instructions lane", async () => {
  const api = sdkApiFixture();
  // A second block in the agent_instructions lane (the SDK's default lane for a block that names none).
  const prompt = seedPrompt(api.state, specialistId, { blocks: [wireBlock("house_rules", { lane: "agent_instructions", body: "House rules." }), instructionsBlock("Saved text"), wireBlock("tone")] });
  const client = fixtureSession({ endpoint: "https://sdk.example.invalid", strategy: { headers: async () => ({ Authorization: "Bearer synthetic-sdk-test" }) } });
  const repository = createSdkAgentsRepository({ client, providerId: "standalone", scope: null, fetch: api.fetcher });
  await repository.list(signal());
  let detail = await repository.detail(specialistId, signal());
  assert.deepEqual([detail.instructions, detail.instructionsEditable], ["Saved text", true], "only the dedicated block is the agent's instructions");
  assert.deepEqual([repository.adoptInstructions(specialistId)?.text, repository.instructionsSnapshot(specialistId)?.blocks.map(block => block.id)], ["Saved text", ["house_rules", "tone"]]);
  // Not selected: no instructions, still editable. Not catalogued: the same.
  prompt.config.prompt_block_ids = ["house_rules", "tone"];prompt.config.effective_prompt_block_ids = ["house_rules", "tone"];
  detail = await repository.detail(specialistId, signal());assert.deepEqual([detail.instructions, detail.instructionsEditable], ["", true]);
  prompt.blocks.splice(1, 1);
  detail = await repository.detail(specialistId, signal());assert.deepEqual([detail.instructions, detail.instructionsEditable], ["", true]);
  // A prompt that has never been saved has no revision the SDK accepts: the save says so and sends nothing.
  prompt.config.revision = 0;
  await repository.detail(specialistId, signal());repository.adoptInstructions(specialistId);
  await assert.rejects(repository.saveInstructions(specialistId, "First text"), (error: unknown) => error instanceof InstructionsSaveError && /no saved revision/.test(error.guidance));
  assert.equal(api.calls.some(call => call.method === "PUT"), false);
});

test("P09 repository: a 409 when no revision moved is a plain refusal, and through the registry a conflict refusal carries the typed cause", async () => {
  const { api, prompt, repository, puts } = await opened();
  const put = `PUT ${api.calls.find(call => call.path.endsWith("/prompt-blocks"))!.path}`;
  // The server answers 409 for a reason of its own: nothing this save versioned against has moved.
  api.failures.set(put, 409);
  await assert.rejects(repository.saveInstructions(specialistId, "Refused text"), (error: unknown) => error instanceof InstructionsSaveError && error.kind === "refused" && error.guidance === instructionsMessages.refused && error.target?.label === "Instructions");
  assert.equal(repository.instructionsSnapshot(specialistId)?.conflict, false);assert.equal(puts().length, 1);assert.equal(prompt.blocks[0].body, "Saved text", "the refused write changed nothing");
  api.failures.clear();
  // The registry turns P09's thrown check problem into a SaveRefusedError whose cause is the typed error.
  const { checkSave } = await import("../src/lib/agents/scenes/registry.ts");
  const refusal = await checkSave([p09], { agentId: "agent", drafts: { [instructionsSlice]: "Draft" } as never, baselines: { [instructionsSlice]: "Saved" } as never, dirtySlices: [instructionsSlice], repository: { mode: "live", checkInstructions: async () => ({ kind: "conflict", reason: instructionsMessages.conflict, target: { ...reloadInstructionsTarget } }) } as never }, ["instructions"]);
  assert.equal(refusal?.reason, instructionsMessages.conflict);assert.equal(refusal?.section, "instructions");assert.equal(refusal?.scene, "P09");
  assert.deepEqual(refusal?.target, { label: "Instructions", section: "instructions", selector: "#p09-reload-instructions" });
  assert.equal(refusal?.cause instanceof InstructionsSaveError && refusal.cause.kind, "conflict");
});
