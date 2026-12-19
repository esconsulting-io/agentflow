// P15 · Aggregate Save and partial completion: the framework-free parts (src/lib/agents/aggregate-save.ts).
import assert from "node:assert/strict";
import test from "node:test";
import { accessDenied, aggregateSaveOrder, dueDomains, instructionsConflict, refusalStatus, savedLabels } from "../src/lib/agents/aggregate-save.ts";
import { InstructionsSaveError } from "../src/lib/agents/instructions.ts";
import { compositionSlice } from "../src/lib/agents/prompt-builder.ts";
import { instructionsSlice } from "../src/lib/agents/scenes/p09.ts";
import { SaveRefusedError } from "../src/lib/agents/scenes/registry.ts";

const dirty = (slices: string[], config = false, instructions = false) => ({ config, instructions, anyDirty: (keys: readonly string[]) => keys.some(key => slices.includes(key)) });

test("p15: a Save sends its dirty domains in the aggregate order, and a section Save only its own", () => {
  assert.deepEqual([...aggregateSaveOrder], ["builder", "instructions", "config"]);
  const all = dirty([compositionSlice, instructionsSlice], true);
  assert.deepEqual(dueDomains("all", all), ["builder", "instructions", "config"]);
  assert.deepEqual(dueDomains("instructions", all), ["builder", "instructions"]);
  assert.deepEqual(dueDomains("config", all), ["config"]);
  // Clean domains are skipped; the workspace's own text draft counts before it has been mirrored into the session.
  assert.deepEqual(dueDomains("all", dirty([], true)), ["config"]);
  assert.deepEqual(dueDomains("all", dirty([], false, true)), ["instructions"]);
  assert.deepEqual(dueDomains("all", dirty([compositionSlice])), ["builder"]);
  assert.deepEqual(dueDomains("all", dirty([])), []);
});

test("p15: an access refusal is recognised through the typed errors a step wraps it in, and nothing else is", () => {
  const forbidden = Object.assign(new Error("Forbidden"), { status_code: 403 });
  assert.equal(refusalStatus(forbidden), 403);
  assert.equal(accessDenied(forbidden), true);
  const wrapped = new InstructionsSaveError({ kind: "refused", reason: "You don’t have permission to change these instructions, so nothing was saved." }, { cause: forbidden });
  assert.equal(accessDenied(wrapped), true);
  assert.equal(accessDenied(new SaveRefusedError({ reason: "No.", section: "instructions", scene: "P09" }, { cause: wrapped })), true);
  for (const other of [Object.assign(new Error("Unprocessable"), { status_code: 422 }), Object.assign(new Error("Unavailable"), { status_code: 503 }), new Error("offline"), null, undefined, "403"]) assert.equal(accessDenied(other), false);
  // A cycle of causes ends.
  const loop: { cause?: unknown } = {};loop.cause = loop;
  assert.equal(refusalStatus(loop), undefined);
});

test("p15: only the instructions conflict is a conflict", () => {
  assert.equal(instructionsConflict(new InstructionsSaveError({ kind: "conflict", reason: "Changed." })), true);
  assert.equal(instructionsConflict(new InstructionsSaveError({ kind: "refresh", reason: "Unread." })), false);
  assert.equal(instructionsConflict(new Error("conflict")), false);
});

test("p15: Cancel names what a Save already wrote, in the aggregate order, as plural noun phrases", () => {
  assert.deepEqual(savedLabels(["config", "builder"]), ["Prompt Builder changes", "Config changes"]);
  assert.deepEqual(savedLabels(["instructions"]), ["Instructions"]);
  assert.deepEqual(savedLabels([]), []);
  assert.deepEqual(savedLabels(["unknown"]), []);
});
