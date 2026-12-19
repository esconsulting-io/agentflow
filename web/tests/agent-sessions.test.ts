import assert from "node:assert/strict";
import { test } from "node:test";
import { createCreationSession } from "../src/lib/agents/creation-session.ts";
import { NestedEditorConflictError, createNestedEditor } from "../src/lib/agents/draft.ts";
import { createEditSession } from "../src/lib/agents/edit-session.ts";
import type { EditSaveStep } from "../src/lib/agents/edit-session.ts";
import { WriteRejectedError, WriteUnconfirmedError, classifyWriteError, confirmRead, confirmed, isDefiniteRejection, outcomeOf, rejected, runWriteSteps, unconfirmed } from "../src/lib/agents/write-outcome.ts";

interface Drafts { "config.identity": { name: string; description: string }; "config.approval": { enabled: boolean; attempts: number }; instructions: string; builder: string[] }
function deferred<T = void>() { let resolve!: (value: T) => void, reject!: (error: unknown) => void;const promise = new Promise<T>((done, fail) => { resolve = done;reject = fail; });return { promise, resolve, reject }; }
function ready(id = "agent-1") {
  const session = createEditSession<Drafts>(id);
  session.hydrate("config.identity", { name: "Saved", description: "Saved description" }, session.beginRead());
  session.hydrate("config.approval", { enabled: false, attempts: 3 }, session.beginRead());
  session.hydrate("instructions", "Saved text", session.beginRead());session.hydrate("builder", ["a", "b"], session.beginRead());
  session.startEditing();
  return session;
}
const echo = (domain: string, slices: (keyof Drafts)[], ran?: string[]): EditSaveStep<Drafts> => ({ domain, run: async drafts => { ran?.push(domain);return confirmed(Object.fromEntries(slices.map(slice => [slice, drafts[slice]]))); } });
const refused = () => new WriteRejectedError("refused");

// ---- write outcomes -------------------------------------------------------------------------

test("write outcomes keep rejected, accepted-but-unconfirmed and partially saved apart", async () => {
  assert.equal((await outcomeOf(async () => { throw new Error("refused"); })).status, "rejected");
  assert.equal((await outcomeOf(async () => { throw new WriteUnconfirmedError(); })).status, "unconfirmed");
  assert.deepEqual(await outcomeOf(async () => 7), { status: "confirmed", value: 7 });
  const ran: string[] = [];
  const step = (id: string, result: () => ReturnType<typeof confirmed> | ReturnType<typeof rejected>) => ({ id, run: async () => { ran.push(id);return result(); } });
  const first = await runWriteSteps([step("builder", () => rejected(new Error("no"))), step("config", () => confirmed(1))]);
  assert.equal(first.status, "rejected");assert.deepEqual(ran, ["builder"]);
  ran.length = 0;
  const cause = new Error("read failed");
  const later = await runWriteSteps([step("builder", () => confirmed(1)), step("instructions", () => unconfirmed(cause)), step("config", () => confirmed(1))]);
  assert.deepEqual(later, { status: "partial", completed: ["builder"], failed: "instructions", remaining: ["config"], cause: "unconfirmed", error: cause });
  assert.deepEqual(ran, ["builder", "instructions"]);
  assert.deepEqual(await runWriteSteps([step("a", () => confirmed(1)), step("b", () => confirmed(2))]), { status: "confirmed", value: ["a", "b"] });
});
test("a step that throws is reported in the outcome instead of losing the earlier commits", async () => {
  const committed: string[] = [];
  const outcome = await runWriteSteps([{ id: "builder", run: async () => confirmed(1) }, { id: "config", run: async () => { throw new WriteUnconfirmedError("lost"); } }, { id: "later", run: async () => confirmed(1) }], id => committed.push(id));
  assert.equal(outcome.status, "partial");
  if (outcome.status === "partial") { assert.deepEqual(outcome.completed, ["builder"]);assert.equal(outcome.failed, "config");assert.equal(outcome.cause, "unconfirmed");assert.deepEqual(outcome.remaining, ["later"]); }
  assert.deepEqual(committed, ["builder"]);
  assert.equal((await runWriteSteps([{ id: "only", run: async () => { throw new Error("boom"); } }])).status, "rejected");
});
test("only a definite refusal counts as rejected, and a failed confirming read is unconfirmed", async () => {
  assert.equal(isDefiniteRejection(new WriteRejectedError()), true);
  assert.equal(isDefiniteRejection(Object.assign(new Error("validation"), { status_code: 422 })), true);
  assert.equal(isDefiniteRejection(Object.assign(new Error("conflict"), { status_code: 409 })), true);
  for (const unknown of [new Error("network"), Object.assign(new Error("server"), { status_code: 503 }), Object.assign(new Error("no status"), { status_code: null }), new WriteUnconfirmedError(), "timeout"]) assert.equal(isDefiniteRejection(unknown), false);
  assert.equal(await confirmRead(async () => "saved"), "saved");
  const cause = new Error("503");
  await assert.rejects(confirmRead(async () => { throw cause; }, "could not confirm"), (error: unknown) => error instanceof WriteUnconfirmedError && error.message === "could not confirm" && error.cause === cause);
});

// ---- edit session ---------------------------------------------------------------------------

test("edit session tracks dirty state per save domain and discards only the named drafts", () => {
  const session = ready();
  assert.equal(session.snapshot().dirty, false);assert.equal(session.snapshot().editing, true);
  session.change("config.identity", { name: "Draft", description: "Saved description" });session.change("instructions", "Draft text");
  assert.deepEqual(session.snapshot().dirtyDomains.sort(), ["config", "instructions"]);assert.equal(session.isDirty("builder"), false);assert.equal(session.isDirty("config"), true);assert.equal(session.isDirty(), true);
  session.discard(["instructions"]);
  assert.equal(session.draft("instructions"), "Saved text");
  assert.equal(session.draft("config.identity")?.name, "Draft", "discarding one slice leaves the others");assert.deepEqual(session.snapshot().dirtyDomains, ["config"]);
  session.change("config.identity", { name: "Saved", description: "Saved description" });
  assert.equal(session.isDirty("config"), false, "returning to the saved value is clean again");
  session.change("builder", ["b"]);session.discard();
  assert.deepEqual(session.draft("builder"), ["a", "b"]);assert.equal(session.snapshot().dirty, false);
});
test("drafts cannot change before load, outside Edit, or be aliased by callers", () => {
  const cold = createEditSession<Drafts>("agent-2");
  cold.startEditing();assert.throws(() => cold.change("instructions", "x"), /not loaded/);assert.equal(cold.draft("instructions"), undefined);
  cold.markUnavailable("instructions");assert.equal(cold.snapshot().slices.instructions?.status, "unavailable");assert.throws(() => cold.change("instructions", "x"), /not loaded/);
  const viewing = createEditSession<Drafts>("agent-3");viewing.hydrate("instructions", "Saved", viewing.beginRead());
  assert.throws(() => viewing.change("instructions", "typed"), /Enter Edit/);
  const session = ready();const mine = ["x"];
  session.change("builder", mine);mine.push("mutated after change");
  assert.deepEqual(session.draft("builder"), ["x"]);
  session.draft("builder")!.push("mutated a returned copy");assert.deepEqual(session.draft("builder"), ["x"]);
  session.snapshot().slices.builder!.baseline!.push("mutated a snapshot");assert.deepEqual(session.snapshot().slices.builder?.baseline, ["a", "b"]);
});
test("leaving Edit is refused while dirty or busy, and discarding restores the saved values", async () => {
  const session = ready();const gate = deferred();
  session.change("instructions", "Draft text");
  assert.equal(session.stopEditing(), false);assert.equal(session.snapshot().editing, true);assert.equal(session.draft("instructions"), "Draft text");
  const saving = session.save([{ domain: "instructions", run: async drafts => { await gate.promise;return confirmed({ instructions: drafts.instructions }); } }]);
  assert.equal(session.stopEditing({ discard: true }), false, "a running save cannot be abandoned");assert.equal(session.snapshot().editing, true);
  gate.resolve();await saving;
  session.change("instructions", "Another draft");
  assert.equal(session.stopEditing({ discard: true }), true);
  assert.equal(session.snapshot().editing, false);assert.equal(session.draft("instructions"), "Draft text", "the earlier confirmed save is not undone");
  assert.throws(() => session.change("instructions", "after edit"), /Enter Edit/);
});
test("aggregate save skips clean domains, commits each confirmed step and keeps unfinished drafts", async () => {
  const session = ready();const ran: string[] = [];let config: "ok" | "rejected" | "unconfirmed" = "rejected";
  session.change("builder", ["b", "a"]);session.change("instructions", "Draft text");session.change("config.approval", { enabled: true, attempts: 2 });
  const seen: unknown[] = [];
  const steps: EditSaveStep<Drafts>[] = [echo("builder", ["builder"], ran), echo("instructions", ["instructions"], ran),
    { domain: "config", run: async (drafts, baselines) => { ran.push("config");seen.push(drafts, baselines);return config === "ok" ? confirmed({ "config.identity": drafts["config.identity"], "config.approval": drafts["config.approval"] }) : config === "rejected" ? rejected(refused()) : unconfirmed(new Error("read failed")); } }];
  const partial = await session.save(steps);
  assert.equal(partial.status, "partial");
  if (partial.status === "partial") { assert.deepEqual(partial.completed, ["builder", "instructions"]);assert.equal(partial.failed, "config");assert.equal(partial.cause, "rejected");assert.deepEqual(partial.remaining, []); }
  assert.deepEqual(seen[0], { "config.identity": { name: "Saved", description: "Saved description" }, "config.approval": { enabled: true, attempts: 2 } }, "a step receives only its own domain's drafts");
  assert.deepEqual(seen[1], { "config.identity": { name: "Saved", description: "Saved description" }, "config.approval": { enabled: false, attempts: 3 } });
  const after = session.snapshot();
  assert.deepEqual(after.slices.builder?.baseline, ["b", "a"]);assert.equal(after.slices.instructions?.baseline, "Draft text");
  assert.deepEqual(after.dirtyDomains, ["config"]);assert.deepEqual(session.draft("config.approval"), { enabled: true, attempts: 2 });
  assert.equal(after.busy, false);assert.deepEqual(after.lastOutcome, partial);assert.equal(session.stopEditing(), false, "a partial save stays in Edit");
  ran.length = 0;config = "ok";
  const retry = await session.save(steps);
  assert.deepEqual(retry, { status: "confirmed", value: ["config"] });assert.deepEqual(ran, ["config"], "retry runs only unfinished work");
  assert.equal(session.snapshot().dirty, false);assert.equal(session.stopEditing(), true);
  session.startEditing();assert.equal(session.snapshot().lastOutcome, null, "a new edit starts without the old outcome");
  assert.deepEqual(await session.save(steps), { status: "confirmed", value: [] }, "a clean save runs nothing");assert.deepEqual(ran, ["config"]);
});
test("a save step that throws leaves a recorded outcome and a usable session", async () => {
  const session = ready();
  session.change("builder", ["b"]);session.change("config.identity", { name: "Draft", description: "" });
  const outcome = await session.save([echo("builder", ["builder"]), { domain: "config", run: async () => { throw new Error("exploded"); } }]);
  assert.equal(outcome.status, "partial");
  if (outcome.status === "partial") { assert.deepEqual(outcome.completed, ["builder"]);assert.equal(outcome.cause, "rejected"); }
  const state = session.snapshot();
  assert.deepEqual(state.lastOutcome, outcome);assert.equal(state.busy, false);assert.deepEqual(state.dirtyDomains, ["config"]);assert.deepEqual(state.slices.builder?.baseline, ["b"]);
});
test("edit session is busy during a save and refuses overlapping saves and edits", async () => {
  const session = ready();const gate = deferred();const seen: boolean[] = [];
  session.subscribe(snapshot => seen.push(snapshot.busy));
  session.change("instructions", "Draft text");
  const saving = session.save([{ domain: "instructions", run: async drafts => { await gate.promise;return confirmed({ instructions: drafts.instructions }); } }]);
  assert.equal(session.snapshot().busy, true);
  await assert.rejects(session.save([]), /already in progress/);assert.throws(() => session.change("instructions", "typed while saving"), /in progress/);
  gate.resolve();await saving;
  assert.equal(session.snapshot().busy, false);assert.equal(seen.at(-1), false);assert.ok(seen.includes(true), "subscribers saw the busy state");
});
test("switching agents during a save never sends the next agent's drafts to the previous agent", async () => {
  const session = ready("agent-A");const gate = deferred();const configRuns: unknown[] = [];
  session.change("builder", ["A draft"]);session.change("config.identity", { name: "A name", description: "A" });
  const saving = session.save([
    { domain: "builder", run: async drafts => { await gate.promise;return confirmed({ builder: drafts.builder }); } },
    { domain: "config", run: async drafts => { configRuns.push(drafts);return confirmed({ "config.identity": drafts["config.identity"] }); } },
  ]);
  session.retarget("agent-B");
  assert.equal(session.snapshot().busy, false, "the new agent is not blocked by the old agent's save");assert.equal(session.snapshot().editing, false);assert.deepEqual(session.snapshot().slices, {});
  session.hydrate("config.identity", { name: "B saved", description: "B" }, session.beginRead());session.hydrate("builder", ["B saved"], session.beginRead());session.startEditing();
  session.change("config.identity", { name: "B draft", description: "B" });
  gate.resolve();const outcome = await saving;
  assert.deepEqual(configRuns, [], "the old save stopped before its next step");assert.notEqual(outcome.status, "confirmed");
  const state = session.snapshot();
  assert.equal(state.agentId, "agent-B");assert.equal(state.lastOutcome, null);assert.equal(state.busy, false);
  assert.deepEqual(state.slices.builder?.baseline, ["B saved"], "the old agent's confirmed value did not land on the new agent");
  assert.deepEqual(session.draft("config.identity"), { name: "B draft", description: "B" });
  assert.equal(session.isCurrent("agent-A", 0), false);assert.equal(session.isCurrent("agent-B", session.token()), true);
});
test("a read that started before a newer save or switch cannot replace the newer baseline", async () => {
  const session = ready();
  const stale = session.beginRead();
  session.change("instructions", "new");
  await session.save([echo("instructions", ["instructions"])]);
  assert.equal(session.hydrate("instructions", "old", stale), false);
  assert.equal(session.snapshot().slices.instructions?.baseline, "new");assert.equal(session.draft("instructions"), "new");
  assert.equal(session.hydrate("builder", ["fresh"], stale), true, "a slice that did not change since the read still takes it");
  const fresh = session.beginRead();assert.equal(session.hydrate("instructions", "newer", fresh), true);assert.equal(session.draft("instructions"), "newer");
  const beforeSwitch = session.beginRead();session.retarget("agent-2");
  assert.equal(session.hydrate("instructions", "for agent-1", beforeSwitch), false);assert.equal(session.snapshot().slices.instructions, undefined);
});
test("a background refresh keeps a dirty draft until it is explicitly resolved", () => {
  const session = ready();
  session.hydrate("builder", ["a", "b", "c"], session.beginRead());
  assert.deepEqual(session.draft("builder"), ["a", "b", "c"], "a clean slice takes the refreshed value");
  session.change("instructions", "My draft");session.hydrate("instructions", "Changed elsewhere", session.beginRead());
  let state = session.snapshot().slices.instructions!;
  assert.equal(state.draft, "My draft");assert.equal(state.baseline, "Saved text");assert.equal(state.incoming, "Changed elsewhere");
  session.resolveIncoming("instructions", "keep-draft");state = session.snapshot().slices.instructions!;
  assert.equal(state.baseline, "Changed elsewhere");assert.equal(state.draft, "My draft");assert.equal(state.dirty, true);assert.equal(state.incoming, undefined);
  session.hydrate("instructions", "Changed again", session.beginRead());session.resolveIncoming("instructions", "take-incoming");
  assert.equal(session.draft("instructions"), "Changed again");assert.equal(session.isDirty(), false);
  session.resolveIncoming("instructions", "take-incoming");assert.equal(session.draft("instructions"), "Changed again", "resolving with nothing pending is a no-op");
});
test("a refresh back to the baseline clears the pending value, so discard lands on what is saved now", () => {
  const session = ready();
  session.change("instructions", "D");session.hydrate("instructions", "B", session.beginRead());session.hydrate("instructions", "Saved text", session.beginRead());
  assert.equal(session.snapshot().slices.instructions?.incoming, undefined);
  session.discard();assert.equal(session.draft("instructions"), "Saved text");
  session.change("instructions", "D");session.hydrate("instructions", "B", session.beginRead());session.discard(["instructions"]);
  assert.equal(session.draft("instructions"), "B", "with a newer value still pending, discard lands on it");assert.equal(session.snapshot().slices.instructions?.baseline, "B");
});
test("reconciling an unconfirmed write clears the dirty state so a retry does not resend it", async () => {
  const session = ready();const ran: string[] = [];
  session.change("instructions", "Accepted text");session.change("builder", ["later"]);
  const steps: EditSaveStep<Drafts>[] = [{ domain: "instructions", run: async () => { ran.push("instructions");return unconfirmed(new Error("read failed")); } }, echo("builder", ["builder"], ran)];
  assert.equal((await session.save(steps)).status, "unconfirmed");assert.equal(session.isDirty("instructions"), true);
  assert.deepEqual(session.snapshot().unreconciledDomains, ["instructions"]);
  ran.length = 0;
  const immediate = await session.save(steps);
  assert.equal(immediate.status, "unconfirmed", "an immediate retry is refused, not resent");assert.deepEqual(ran, [], "neither the accepted write nor a later step ran");
  session.hydrate("instructions", "Accepted text", session.beginRead());
  assert.deepEqual(session.snapshot().unreconciledDomains, []);
  assert.equal(session.isDirty("instructions"), false, "the read shows the write landed");assert.equal(session.snapshot().slices.instructions?.baseline, "Accepted text");
  ran.length = 0;
  assert.deepEqual(await session.save(steps), { status: "confirmed", value: ["builder"] });assert.deepEqual(ran, ["builder"], "the accepted write is not sent again");
});
test("a nested editor copies the parent draft, applies into it without saving and cancels only itself", () => {
  const session = ready();
  session.change("config.identity", { name: "Parent draft", description: "Saved description" });
  const editor = session.nested("config.approval");
  assert.equal(editor.open, false);assert.equal(editor.value, undefined);assert.throws(() => editor.set({ enabled: true, attempts: 1 }), /Open the editor/);assert.throws(() => editor.apply(), /Open the editor/);
  const copy = editor.start();assert.deepEqual(copy, { enabled: false, attempts: 3 });
  copy.attempts = 99;assert.deepEqual(editor.value, { enabled: false, attempts: 3 }, "the returned copy is not the editor's value");assert.equal(editor.dirty, false);
  (editor.value as { attempts: number }).attempts = 98;assert.deepEqual(editor.value, { enabled: false, attempts: 3 });
  editor.set({ enabled: true, attempts: 5 });
  assert.equal(editor.dirty, true);assert.deepEqual(session.draft("config.approval"), { enabled: false, attempts: 3 }, "the parent is untouched before Apply");
  editor.cancel();
  assert.equal(editor.open, false);assert.deepEqual(session.draft("config.approval"), { enabled: false, attempts: 3 });assert.equal(session.draft("config.identity")?.name, "Parent draft");
  editor.start();assert.equal(editor.apply(), false, "an unchanged Apply reports no change");assert.equal(session.isDirty("config") && session.draft("config.approval")?.enabled, false);
  editor.start();editor.set({ enabled: true, attempts: 5 });assert.equal(editor.apply(), true);assert.equal(editor.open, false);
  assert.deepEqual(session.draft("config.approval"), { enabled: true, attempts: 5 });
  assert.deepEqual(session.snapshot().slices["config.approval"]?.baseline, { enabled: false, attempts: 3 }, "Apply never changes the confirmed baseline");
  const attempts = session.nested("config.approval", { get: parent => parent.attempts, set: (parent, value: number) => ({ ...parent, attempts: value }) });
  attempts.start();attempts.set(1);attempts.apply();
  assert.deepEqual(session.draft("config.approval"), { enabled: true, attempts: 1 }, "a lens changes only its part");
});
test("a nested editor cannot apply into another agent or silently drop another editor's change", () => {
  const session = ready("agent-A");
  const editor = session.nested("config.approval");
  editor.start();editor.set({ enabled: true, attempts: 5 });
  session.retarget("agent-B");session.hydrate("config.approval", { enabled: false, attempts: 1 }, session.beginRead());session.startEditing();
  assert.equal(editor.open, false, "switching agents closes the editor");assert.throws(() => editor.apply(), /Open the editor/);
  assert.deepEqual(session.draft("config.approval"), { enabled: false, attempts: 1 });
  const first = session.nested("config.approval"), second = session.nested("config.approval");
  first.start();second.start();
  first.set({ enabled: true, attempts: 1 });second.set({ enabled: false, attempts: 4 });
  assert.equal(first.apply(), true);
  assert.throws(() => second.apply(), NestedEditorConflictError);assert.equal(second.open, true, "the conflicting editor keeps its work");
  assert.deepEqual(session.draft("config.approval"), { enabled: true, attempts: 1 });
  const lensA = session.nested("config.approval", { get: parent => parent.enabled, set: (parent, value: boolean) => ({ ...parent, enabled: value }) });
  const lensB = session.nested("config.approval", { get: parent => parent.attempts, set: (parent, value: number) => ({ ...parent, attempts: value }) });
  lensA.start();lensB.start();lensA.set(false);lensB.set(2);lensA.apply();lensB.apply();
  assert.deepEqual(session.draft("config.approval"), { enabled: false, attempts: 2 }, "editors on different parts both apply");
  const leaving = session.nested("instructions");session.hydrate("instructions", "text", session.beginRead());leaving.start();
  assert.equal(session.stopEditing({ discard: true }), true);assert.equal(leaving.open, false, "leaving Edit closes open editors");
});

// ---- creation session -----------------------------------------------------------------------

test("creation keeps a local draft, starts fresh on reopen and writes nothing before submit", () => {
  const session = createCreationSession<Drafts>();
  assert.throws(() => session.change("instructions", "x"), /Open creation/);assert.equal(session.snapshot().open, false);
  const defaults = { "config.identity": { name: "", description: "" }, builder: ["default"] };
  session.start(defaults);defaults.builder.push("mutated after start");
  assert.equal(session.snapshot().dirty, false);assert.equal(session.snapshot().open, true);assert.deepEqual(session.value("builder"), ["default"]);
  session.change("config.identity", { name: "New agent", description: "Does things" });session.change("builder", []);
  assert.equal(session.snapshot().dirty, true);assert.deepEqual(session.value("builder"), []);
  session.value("builder")!.push("mutated a returned copy");assert.deepEqual(session.value("builder"), []);
  session.restore("builder");assert.deepEqual(session.value("builder"), ["default"]);assert.equal(session.value("config.identity")?.name, "New agent", "restoring one slice leaves the others");
  session.change("instructions", "Added");session.restore("instructions");assert.equal(session.value("instructions"), undefined, "a slice with no default is removed");
  assert.equal(session.cancel(), true);assert.equal(session.snapshot().open, false);assert.deepEqual(session.snapshot().values, {});
  session.start({ "config.identity": { name: "", description: "" } });
  assert.deepEqual(session.value("config.identity"), { name: "", description: "" });assert.equal(session.value("builder"), undefined);
  const editor = session.nested("config.identity", { get: parent => parent.name, set: (parent, value: string) => ({ ...parent, name: value }) });
  editor.start();editor.set("From the nested editor");assert.equal(session.value("config.identity")?.name, "");editor.apply();
  assert.deepEqual(session.value("config.identity"), { name: "From the nested editor", description: "" });
});
test("a definite refusal keeps the draft and a retry creates exactly once more", async () => {
  const session = createCreationSession<Drafts>();let creates = 0;
  session.start({ "config.identity": { name: "New agent", description: "Does things" } });
  const first = await session.submit({ create: async () => { creates++;throw Object.assign(new Error("name taken"), { status_code: 409 }); } });
  assert.equal(first.status, "rejected");assert.equal(session.snapshot().phase, "idle");assert.equal(session.snapshot().createdId, null);assert.equal(session.snapshot().busy, false);assert.deepEqual(session.snapshot().lastOutcome, first);
  assert.deepEqual(session.value("config.identity"), { name: "New agent", description: "Does things" });
  session.change("config.identity", { name: "Another name", description: "Does things" });
  const created = await session.submit({ create: async values => { creates++;assert.equal(values["config.identity"]?.name, "Another name");return "new-id"; } });
  assert.deepEqual(created, { status: "confirmed", value: "new-id" });assert.equal(creates, 2);assert.equal(session.snapshot().phase, "done");
  assert.deepEqual(await session.submit({ create: async () => { creates++;return "second-id"; } }), { status: "confirmed", value: "new-id" });
  assert.equal(creates, 2, "submitting again after success never creates another agent");
  assert.throws(() => session.change("instructions", "after create"), /already been submitted/);
  assert.equal(session.cancel(), true, "a finished creation can be closed");
});
test("the draft cannot change while a create is running", async () => {
  const session = createCreationSession<Drafts>();const gate = deferred<string>();
  session.start({ instructions: "draft" });
  const pending = session.submit({ create: () => gate.promise });
  assert.equal(session.snapshot().busy, true);assert.equal(session.snapshot().phase, "creating");
  assert.throws(() => session.change("instructions", "typed while creating"), /in progress/);assert.throws(() => session.restore("instructions"), /in progress/);
  assert.equal(session.cancel(), false);assert.throws(() => session.start({}), /Finish or reconcile/);
  gate.resolve("id");await pending;assert.equal(session.value("instructions"), "draft");
});
test("a failed setup step keeps the created ID and a retry resumes only unfinished steps", async () => {
  const session = createCreationSession<Drafts>();let creates = 0, failBinding = true;const ran: string[] = [];
  session.start({ instructions: "" });
  const operation = {
    create: async () => { creates++;return "new-id"; },
    setup: (id: string) => [
      { id: "suppress-inheritance", run: async () => { ran.push(`suppress:${id}`); } },
      { id: "enable-scope", run: async () => { ran.push(`enable:${id}`);if (failBinding) throw refused(); } },
      { id: "refresh", run: async () => { ran.push("refresh"); } },
    ],
  };
  const pending = session.submit(operation);
  assert.equal(session.snapshot().busy, true);await assert.rejects(session.submit(operation), /already in progress/);
  const partial = await pending;
  assert.equal(partial.status, "partial");
  if (partial.status === "partial") { assert.deepEqual(partial.completed, ["create", "suppress-inheritance"]);assert.equal(partial.failed, "enable-scope");assert.deepEqual(partial.remaining, ["refresh"]);assert.equal(partial.cause, "rejected"); }
  let state = session.snapshot();
  assert.equal(state.createdId, "new-id");assert.equal(state.phase, "setup");assert.deepEqual(state.completedSteps, ["suppress-inheritance"]);assert.deepEqual(state.pendingSteps, ["enable-scope", "refresh"]);assert.equal(state.uncertainStep, null);assert.equal(state.busy, false);
  assert.equal(session.cancel(), false, "unfinished setup cannot be silently dropped");assert.throws(() => session.start({}), /Finish or reconcile/);
  failBinding = false;ran.length = 0;
  assert.deepEqual(await session.submit(operation), { status: "confirmed", value: "new-id" });
  assert.equal(creates, 1, "retry never creates again");assert.deepEqual(ran, ["enable:new-id", "refresh"]);
  state = session.snapshot();assert.equal(state.phase, "done");assert.deepEqual(state.pendingSteps, []);assert.deepEqual(state.completedSteps, ["suppress-inheritance", "enable-scope", "refresh"]);
});
test("a setup step that cannot succeed has a defined exit that keeps the agent and reports what is unfinished", async () => {
  const session = createCreationSession<Drafts>();
  assert.throws(() => session.leaveSetup(), /no unfinished setup/);
  session.start({ instructions: "x" });
  const operation = { create: async () => "new-id", setup: () => [{ id: "suppress-inheritance", run: async () => {} }, { id: "enable-scope", run: async () => { throw refused(); } }] };
  await session.submit(operation);await session.submit(operation);
  assert.equal(session.snapshot().phase, "setup");
  assert.deepEqual(session.leaveSetup(), { createdId: "new-id", completedSteps: ["suppress-inheritance"], pendingSteps: ["enable-scope"] });
  const closed = session.snapshot();
  assert.equal(closed.open, false);assert.equal(closed.phase, "idle");assert.equal(closed.createdId, null);assert.deepEqual(closed.values, {});
  session.start({ instructions: "next" });assert.equal(session.value("instructions"), "next", "creation can be opened again");
});
test("an unconfirmed setup step is not run twice: it must be reconciled first", async () => {
  const session = createCreationSession<Drafts>();const ran: string[] = [];
  session.start({ instructions: "" });
  const operation = { create: async () => "new-id", setup: () => [{ id: "enable-scope", run: async () => { ran.push("enable-scope");if (ran.length === 1) throw new WriteUnconfirmedError(); } }, { id: "refresh", run: async () => { ran.push("refresh"); } }] };
  const partial = await session.submit(operation);
  assert.equal(partial.status === "partial" && partial.cause, "unconfirmed");assert.equal(session.snapshot().uncertainStep, "enable-scope");
  await assert.rejects(session.submit(operation), /Reconcile the unconfirmed setup step/);assert.throws(() => session.leaveSetup(), /Reconcile/);
  session.reconcileStep(true);
  assert.equal(session.snapshot().uncertainStep, null);assert.deepEqual(session.snapshot().pendingSteps, ["refresh"]);
  assert.deepEqual(await session.submit(operation), { status: "confirmed", value: "new-id" });assert.deepEqual(ran, ["enable-scope", "refresh"], "the accepted step did not run again");
  const other = createCreationSession<Drafts>();other.start({ instructions: "" });ran.length = 0;
  await other.submit(operation);other.reconcileStep(false);
  await other.submit(operation);assert.deepEqual(ran, ["enable-scope", "enable-scope", "refresh"], "a step proven not applied runs again");
  assert.throws(() => other.reconcileStep(true), /no unconfirmed setup step/);
});
test("an unknown create outcome blocks another create until existence is reconciled", async () => {
  for (const failure of [new WriteUnconfirmedError("response lost"), new TypeError("Failed to fetch"), Object.assign(new Error("gateway"), { status_code: 502 }), Object.assign(new Error("aborted"), { name: "AbortError" })]) {
    const session = createCreationSession<Drafts>();let creates = 0;
    session.start({ instructions: "" });
    const operation = { create: async () => { creates++;if (creates === 1) throw failure;return "second-id"; }, setup: () => [{ id: "enable-scope", run: async () => {} }] };
    assert.equal((await session.submit(operation)).status, "unconfirmed");assert.equal(session.snapshot().phase, "uncertain");
    await assert.rejects(session.submit(operation), /Reconcile/);assert.equal(creates, 1);
    assert.equal(session.cancel(), false);assert.throws(() => session.leaveSetup(), /no unfinished setup/);
    session.reconcile("found-id");
    assert.equal(session.snapshot().phase, "setup");assert.equal(session.snapshot().createdId, "found-id");
    assert.deepEqual(await session.submit(operation), { status: "confirmed", value: "found-id" });assert.equal(creates, 1, "a found agent is adopted, not created again");
  }
  const absent = createCreationSession<Drafts>();let creates = 0;absent.start({ instructions: "" });
  assert.throws(() => absent.reconcile(null), /no uncertain create/);
  const operation = { create: async () => { creates++;if (creates === 1) throw Object.assign(new Error("timeout"), { name: "TimeoutError" });return "second-id"; } };
  await absent.submit(operation);absent.reconcile(null);
  assert.equal(absent.snapshot().phase, "idle");
  assert.deepEqual(await absent.submit(operation), { status: "confirmed", value: "second-id" });
});

// ---- second review round ---------------------------------------------------------------------

test("a thrown write error is rejected only when nothing can have been saved", () => {
  for (const nothingSaved of [new WriteRejectedError(), Object.assign(new Error("invalid"), { status_code: 422 }), new Error("A selected resource is unavailable."), new TypeError("verbosity must be one of: low, medium, high"), new RangeError("out of range")]) assert.equal(classifyWriteError(nothingSaved), "rejected");
  for (const maybeSaved of [new WriteUnconfirmedError(), Object.assign(new Error("server"), { status_code: 503 }), Object.assign(new Error("connection"), { status_code: null }), new TypeError("Failed to fetch"), new TypeError("NetworkError when attempting to fetch resource."), Object.assign(new Error("aborted"), { name: "AbortError" }), Object.assign(new Error("slow"), { name: "TimeoutError" }), "a string", null]) assert.equal(classifyWriteError(maybeSaved), "unknown");
});
test("a confirmed step commits only its own domain and never resets another domain's draft", async () => {
  const session = createEditSession<Drafts & { "resources.tools": string[] }>("agent-1");
  session.hydrate("config.identity", { name: "Saved", description: "Saved" }, session.beginRead());session.hydrate("resources.tools", ["a", "b"], session.beginRead());session.startEditing();
  session.change("config.identity", { name: "Saved", description: "Edited" });session.change("resources.tools", []);
  const seen: unknown[] = [];
  const outcome = await session.save([
    { domain: "config", run: async drafts => confirmed({ "config.identity": drafts["config.identity"], "resources.tools": ["a", "b"] }) },
    { domain: "resources", run: async drafts => { seen.push(drafts["resources.tools"]);return confirmed({ "resources.tools": drafts["resources.tools"] }); } },
  ]);
  assert.deepEqual(seen, [[]], "the later step still sees the user's change");assert.equal(outcome.status, "confirmed");
  assert.deepEqual(session.snapshot().slices["resources.tools"]?.baseline, []);assert.equal(session.snapshot().dirty, false);
});
test("a dirty domain with no save step is reported instead of a clean confirmed", async () => {
  const session = ready();const ran: string[] = [];
  session.change("builder", ["x"]);
  const nothing = await session.save([echo("config", ["config.identity"], ran)]);
  assert.equal(nothing.status, "rejected");assert.match(String(((nothing.status === "rejected" && nothing.error) as Error).message), /Nothing saves the builder changes/);
  session.change("instructions", "Draft");
  const some = await session.save([echo("instructions", ["instructions"], ran)]);
  assert.equal(some.status, "partial");
  if (some.status === "partial") { assert.deepEqual(some.completed, ["instructions"]);assert.equal(some.failed, "builder"); }
  assert.deepEqual(session.snapshot().dirtyDomains, ["builder"]);assert.deepEqual(ran, ["instructions"]);
  session.change("instructions", "Again");
  assert.deepEqual(await session.save([echo("instructions", ["instructions"])], { leave: ["builder"] }), { status: "confirmed", value: ["instructions"] }, "a domain deliberately left for later is not a failure");
  assert.deepEqual(session.snapshot().dirtyDomains, ["builder"]);
});
test("an older save finishing does not release the busy state of a newer save, and tickets do not survive a round trip", async () => {
  const fresh = createEditSession<Drafts>("agent-A"), early = fresh.beginRead();
  fresh.retarget("agent-B");fresh.retarget("agent-A");
  assert.equal(fresh.hydrate("instructions", "read for the first visit", early), false, "a ticket from before a round trip is stale even for a slice never loaded");
  const session = ready("agent-A");const first = deferred(), second = deferred();
  const ticket = session.beginRead();
  session.change("instructions", "A1");
  const old = session.save([{ domain: "instructions", run: async drafts => { await first.promise;return confirmed({ instructions: drafts.instructions }); } }]);
  session.retarget("agent-B");session.retarget("agent-A");
  assert.equal(session.hydrate("instructions", "late read for the first visit", ticket), false, "the same agent ID after a round trip is a new target");
  session.hydrate("instructions", "A saved", session.beginRead());session.startEditing();session.change("instructions", "A2");
  const current = session.save([{ domain: "instructions", run: async drafts => { await second.promise;return confirmed({ instructions: drafts.instructions }); } }]);
  first.resolve();await old;
  assert.equal(session.snapshot().busy, true, "the newer save is still running");assert.equal(session.snapshot().lastOutcome, null);
  second.resolve();assert.deepEqual(await current, { status: "confirmed", value: ["instructions"] });
  assert.equal(session.snapshot().busy, false);assert.equal(session.draft("instructions"), "A2");
});
test("an unavailable read does not destroy a dirty draft, and a new edit starts without the old outcome", async () => {
  const session = ready();
  session.change("instructions", "My draft");session.markUnavailable("instructions");
  const kept = session.snapshot().slices.instructions!;
  assert.equal(kept.status, "ready");assert.equal(kept.draft, "My draft");assert.equal(kept.baseline, "Saved text");
  session.discard();session.markUnavailable("instructions");assert.equal(session.snapshot().slices.instructions?.status, "unavailable");
  session.markPending("builder");assert.equal(session.snapshot().slices.builder?.status, "ready", "a loaded slice stays usable while it reloads");
  session.change("builder", ["x"]);
  await session.save([{ domain: "builder", run: async () => rejected(refused()) }]);
  assert.equal(session.snapshot().lastOutcome?.status, "rejected");
  assert.equal(session.stopEditing({ discard: true }), true);assert.equal(session.snapshot().lastOutcome, null);
  await assert.rejects(async () => session.hydrate("builder", ["no ticket"], undefined as never), /beginRead/);
});
test("a reused nested editor stays tracked across every switch and is released when it closes", () => {
  const session = createEditSession<Drafts>("agent-A");const load = () => { session.hydrate("config.approval", { enabled: false, attempts: 3 }, session.beginRead());session.startEditing(); };
  load();const editor = session.nested("config.approval");
  editor.start();session.retarget("agent-B");load();
  editor.start();editor.set({ enabled: true, attempts: 9 });
  session.retarget("agent-C");load();
  assert.equal(editor.open, false, "the second switch closes the reused editor too");assert.throws(() => editor.apply(), /Open the editor/);
  assert.deepEqual(session.draft("config.approval"), { enabled: false, attempts: 3 }, "B's edit did not land on C although the slices were equal");
  editor.start();editor.set({ enabled: true, attempts: 2 });assert.equal(editor.apply(), true);assert.deepEqual(session.draft("config.approval"), { enabled: true, attempts: 2 }, "the editor works again on the current agent");
});
test("a nested editor never shares objects with its parent", () => {
  const parent = { value: { list: ["a"] } };
  const editor = createNestedEditor<{ list: string[] }>({ read: () => parent.value, write: value => { parent.value = value; } });
  const copy = editor.start();copy.list.push("mutated the returned copy");
  assert.deepEqual(parent.value.list, ["a"]);assert.deepEqual(editor.value, { list: ["a"] });
  parent.value.list.push("parent changed underneath");
  assert.equal(editor.dirty, false, "the editor compares against its own copy of the parent");
  editor.set({ list: ["b"] });assert.throws(() => editor.apply(), NestedEditorConflictError);
  editor.cancel();editor.start();const next = { list: ["c"] };editor.set(next);next.list.push("mutated after set");editor.apply();
  assert.deepEqual(parent.value, { list: ["c"] });
});
test("errors before any request keep the creation draft retryable; a sent request with no answer does not", async () => {
  for (const before of [new WriteRejectedError("The create request is missing name."), new TypeError("sub-agent create requires the complete tool_ids snapshot"), new Error("Enter an agent name.")]) {
    const session = createCreationSession<Drafts>();let creates = 0;
    session.start({ instructions: "draft" });
    const outcome = await session.submit({ create: async () => { creates++;throw before; } });
    assert.equal(outcome.status, "rejected");assert.equal(session.snapshot().phase, "idle");assert.equal(session.value("instructions"), "draft");
    session.change("instructions", "fixed");assert.equal(session.cancel(), true, "nothing was sent, so creation can simply be closed");
    assert.equal(creates, 1);
  }
});
test("a setup step that fails without an answer is reconciled, and setup cannot be left mid-step", async () => {
  const session = createCreationSession<Drafts>();const gate = deferred();const ran: string[] = [];let fail = true;
  session.start({ instructions: "" });
  const operation = { create: async () => "new-id", setup: () => [{ id: "enable-scope", run: async () => { ran.push("enable-scope");await gate.promise;if (fail) throw new TypeError("Failed to fetch"); } }] };
  const pending = session.submit(operation);
  await Promise.resolve();await Promise.resolve();
  assert.equal(session.snapshot().phase, "setup");assert.throws(() => session.leaveSetup(), /Wait for the running setup step/);
  gate.resolve();const outcome = await pending;
  assert.equal(outcome.status === "partial" && outcome.cause, "unconfirmed");assert.equal(session.snapshot().uncertainStep, "enable-scope");
  await assert.rejects(session.submit(operation), /Reconcile the unconfirmed setup step/);assert.deepEqual(ran, ["enable-scope"], "the step did not run again blindly");
  fail = false;session.reconcileStep(false);await session.submit(operation);assert.deepEqual(ran, ["enable-scope", "enable-scope"]);
});
test("replacing the creation draft closes nested editors so they cannot apply into the next draft", () => {
  const session = createCreationSession<Drafts>();
  session.start({ instructions: "first" });
  const editor = session.nested("instructions");
  editor.start();editor.set("edited in the first draft");
  session.cancel();session.start({ instructions: "first" });
  assert.equal(editor.open, false);assert.throws(() => editor.apply(), /Open the editor/);assert.equal(session.value("instructions"), "first");
  editor.start();editor.set("second draft edit");session.start({ instructions: "third" });
  assert.equal(editor.open, false, "starting again also closes it");assert.equal(session.value("instructions"), "third");
});

// ---- third review round ------------------------------------------------------------------------

test("an unconfirmed step that read the saved state back adopts it and does not hold the domain", async () => {
  const session = ready();const sent: unknown[] = [];
  session.change("config.identity", { name: "Saved", description: "Trailing space " });
  const step: EditSaveStep<Drafts> = { domain: "config", run: async drafts => { sent.push(drafts["config.identity"]);return sent.length === 1 ? unconfirmed(new Error("not applied"), { "config.identity": { name: "Saved", description: "Server value" }, instructions: "not this domain" }) : confirmed({ "config.identity": drafts["config.identity"] }); } };
  const first = await session.save([step]);
  assert.equal(first.status, "unconfirmed");
  const state = session.snapshot();
  assert.deepEqual(state.slices["config.identity"]?.baseline, { name: "Saved", description: "Server value" }, "the read is the new baseline");
  assert.deepEqual(session.draft("config.identity"), { name: "Saved", description: "Trailing space " }, "the draft is kept");assert.equal(state.slices.instructions?.baseline, "Saved text");
  assert.deepEqual(state.unreconciledDomains, [], "that read already reconciled the write");
  assert.deepEqual(await session.save([step]), { status: "confirmed", value: ["config"] }, "the user is not stuck: the next save sends again");assert.equal(sent.length, 2);
  session.change("config.identity", { name: "Saved", description: "again" });
  session.discard();assert.equal(session.snapshot().dirty, false, "and discarding always settles the slice");
});
test("an unconfirmed later step is held for reconciliation, and switching agents releases the hold", async () => {
  const session = ready();const ran: string[] = [];
  session.change("builder", ["x"]);session.change("instructions", "Draft");
  const steps: EditSaveStep<Drafts>[] = [echo("builder", ["builder"], ran), { domain: "instructions", run: async () => { ran.push("instructions");return unconfirmed(new Error("lost")); } }];
  const outcome = await session.save(steps);
  assert.equal(outcome.status === "partial" && outcome.cause, "unconfirmed");assert.deepEqual(session.snapshot().unreconciledDomains, ["instructions"]);
  ran.length = 0;await session.save(steps);assert.deepEqual(ran, [], "the held domain is not sent again");
  session.retarget("agent-2");
  assert.deepEqual(session.snapshot().unreconciledDomains, []);
  session.hydrate("instructions", "Other", session.beginRead());session.startEditing();session.change("instructions", "Other draft");
  assert.equal((await session.save([echo("instructions", ["instructions"], ran)])).status, "confirmed");assert.deepEqual(ran, ["instructions"], "the next agent is not held by the previous agent's write");
});
test("a domain that cannot be saved is reported last and never stops another domain", async () => {
  const session = ready();const ran: string[] = [];
  session.change("builder", ["x"]);session.change("instructions", "Draft");session.change("config.identity", { name: "N", description: "" });
  const outcome = await session.save([echo("builder", ["builder"], ran), { domain: "instructions", blocked: new Error("two owners"), run: async () => { ran.push("instructions");return confirmed({}); } }, echo("config", ["config.identity"], ran)]);
  assert.deepEqual(ran, ["builder", "config"], "the blocked step never runs and the later domain still saves");
  assert.equal(outcome.status, "partial");
  if (outcome.status === "partial") { assert.deepEqual(outcome.completed, ["builder", "config"]);assert.equal(outcome.failed, "instructions");assert.match(String((outcome.error as Error).message), /two owners/); }
  assert.deepEqual(session.snapshot().dirtyDomains, ["instructions"]);
});
test("a read older than a pending refresh cannot replace it", () => {
  const session = ready();
  session.change("instructions", "Draft");
  const early = session.beginRead();
  session.hydrate("instructions", "Newer refresh", session.beginRead());
  assert.equal(session.hydrate("instructions", "Older read", early), false);
  assert.equal(session.snapshot().slices.instructions?.incoming, "Newer refresh");
});
test("nested step sequences merge their completed and remaining steps into the outer outcome", async () => {
  const inner = { status: "partial" as const, completed: ["config.patch"], failed: "config.read", remaining: ["config.notify"], cause: "unconfirmed" as const, error: new Error("read failed"), observed: { seen: true } };
  const outcome = await runWriteSteps([{ id: "builder", run: async () => confirmed(1) }, { id: "config", run: async () => inner }, { id: "later", run: async () => confirmed(1) }]);
  assert.deepEqual(outcome, { ...inner, completed: ["builder", "config.patch"], remaining: ["config.notify", "later"] });
  const carried = await runWriteSteps([{ id: "a", run: async () => confirmed(1) }, { id: "b", run: async () => unconfirmed(new Error("x"), { saved: 1 }) }]);
  assert.deepEqual(carried.status === "partial" && carried.observed, { saved: 1 }, "what a step observed survives into the partial outcome");
  assert.equal(classifyWriteError(new TypeError("Unexpected token in JSON"), true), "unknown", "after a request left, an unparseable answer proves nothing");
  assert.equal(classifyWriteError(new TypeError("Failed to fetch"), false), "rejected");assert.equal(classifyWriteError(Object.assign(new Error("no"), { status_code: 409 }), true), "rejected");
});
test("removing a default from the creation draft counts as a change", () => {
  const session = createCreationSession<Drafts>();
  session.start({ instructions: "default", builder: ["a"] });
  assert.equal(session.snapshot().dirty, false);
  session.change("config.identity", { name: "x", description: "" });session.restore("config.identity");
  assert.equal(session.snapshot().dirty, false, "a slice with no default that is removed again is clean");
  session.change("builder", ["a"]);assert.equal(session.snapshot().dirty, false);
  session.change("builder", []);assert.equal(session.snapshot().dirty, true);session.restore("builder");assert.equal(session.snapshot().dirty, false);
});

// ---- fourth review round -----------------------------------------------------------------------

test("a dirty slice a confirmed step did not return stays dirty and the Save is not reported as confirmed", async () => {
  const session = ready();
  session.change("config.identity", { name: "Sent", description: "" });session.change("config.approval", { enabled: true, attempts: 1 });
  const outcome = await session.save([{ domain: "config", run: async drafts => confirmed({ "config.identity": drafts["config.identity"] }) }]);
  assert.equal(outcome.status, "partial", "part of the domain was saved, so the outcome is partial, never refused");
  if (outcome.status === "partial") { assert.deepEqual(outcome.within, { domain: "config", saved: ["config.identity"], unsaved: ["config.approval"], reason: "unsent" });assert.equal(outcome.failed, "config");assert.deepEqual(outcome.completed, []);assert.match(String((outcome.error as Error).message), /Not saved: config\.approval/); }
  assert.deepEqual(session.snapshot().lastOutcome, outcome);
  const state = session.snapshot();
  assert.deepEqual(state.slices["config.identity"]?.baseline, { name: "Sent", description: "" }, "what the step did send is committed");assert.equal(state.slices["config.identity"]?.dirty, false);
  assert.deepEqual(session.draft("config.approval"), { enabled: true, attempts: 1 });assert.deepEqual(state.slices["config.approval"]?.baseline, { enabled: false, attempts: 3 });assert.deepEqual(state.dirtyDomains, ["config"]);
  assert.equal(session.stopEditing(), false);
  const none = await session.save([{ domain: "config", run: async () => confirmed({}) }]);
  assert.equal(none.status, "rejected", "an owner that confirms without returning its slices is flagged");assert.equal(session.isDirty("config"), true);
  session.change("instructions", "Draft");
  const later = await session.save([echo("instructions", ["instructions"]), { domain: "config", run: async () => confirmed({}) }]);
  assert.equal(later.status === "partial" && later.failed, "config");assert.equal(session.draft("instructions"), "Draft");assert.equal(session.isDirty("instructions"), false);
});

test("a value that cannot be copied leaves its slice untouched instead of half loaded", () => {
  const session = createEditSession<{ a: unknown }>("agent-1");
  assert.throws(() => session.hydrate("a", { fn: () => {} }, session.beginRead()));
  assert.notEqual(session.snapshot().slices.a?.status, "ready");assert.equal(session.draft("a"), undefined);
  session.hydrate("a", { ok: true }, session.beginRead());
  assert.throws(() => session.hydrate("a", { fn: () => {} }, session.beginRead()));
  assert.deepEqual(session.snapshot().slices.a?.baseline, { ok: true }, "a loaded slice keeps its last good value");
});

test("an unconfirmed save remembers what it sent for each changed slice until a read of that slice arrives", async () => {
  const session = ready();
  session.change("config.identity", { name: "Sent", description: "" });session.change("builder", ["later"]);
  await session.save([{ domain: "config", run: async () => unconfirmed(new Error("no answer")) }, echo("builder", ["builder"])]);
  assert.deepEqual(session.snapshot().unconfirmedSent, { "config.identity": { name: "Sent", description: "" } }, "only the slices that save changed, in the domain that was not confirmed");
  session.change("config.identity", { name: "Edited again", description: "" });
  assert.deepEqual(session.snapshot().unconfirmedSent, { "config.identity": { name: "Sent", description: "" } }, "a later edit does not rewrite what was sent");
  session.hydrate("config.approval", { enabled: false, attempts: 3 }, session.beginRead());
  assert.equal(Object.keys(session.snapshot().unconfirmedSent).length, 1);
  session.hydrate("config.identity", { name: "Sent", description: "" }, session.beginRead());
  assert.deepEqual(session.snapshot().unconfirmedSent, {});assert.deepEqual(session.snapshot().slices["config.identity"]?.incoming, { name: "Sent", description: "" }, "the read is kept aside while the user's newer draft stands");
  const other = ready();other.change("instructions", "x");
  await other.save([{ domain: "instructions", run: async () => unconfirmed(new Error("no answer")) }]);other.retarget("agent-2");
  assert.deepEqual(other.snapshot().unconfirmedSent, {});
});
