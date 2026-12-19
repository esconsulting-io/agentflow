// The slot rules creation (P06) and Prompt Builder (P10) share: src/lib/agents/prompt-slots.ts.
import assert from "node:assert/strict";
import test from "node:test";
import { insertBySlot, moveAllowed } from "../src/lib/agents/prompt-slots.ts";

// A catalog as Core lists it: a locked block cuts its lane in two.
//   agent_instructions:0          persona, rules
//   agent_instructions:locked:id  identity (locked)
//   agent_instructions:1          tone, instructions
//   conversation_context:0        citations, policy
//   reminders:0                   dates
const catalog = [
  { id: "persona", slot_id: "agent_instructions:0" }, { id: "rules", slot_id: "agent_instructions:0" },
  { id: "identity", slot_id: "agent_instructions:locked:identity" },
  { id: "tone", slot_id: "agent_instructions:1" }, { id: "instructions", slot_id: "agent_instructions:1" },
  { id: "citations", slot_id: "conversation_context:0" }, { id: "policy", slot_id: "conversation_context:0" },
  { id: "dates", slot_id: "reminders:0" },
];

test("a block is inserted after the last selected block of its slot", () => {
  assert.deepEqual(insertBySlot(catalog, ["persona", "tone", "citations", "dates"], "rules"), ["persona", "rules", "tone", "citations", "dates"]);
  assert.deepEqual(insertBySlot(catalog, ["persona", "tone", "policy", "citations"], "instructions"), ["persona", "tone", "instructions", "policy", "citations"]);
  // The order inside a slot is the user's: the new block follows whichever of its slot is last.
  assert.deepEqual(insertBySlot(catalog, ["policy", "dates"], "citations"), ["policy", "citations", "dates"]);
});

test("with none of its slot selected, a block goes where its slot comes among the selected ones", () => {
  assert.deepEqual(insertBySlot(catalog, ["persona", "citations"], "tone"), ["persona", "tone", "citations"]);
  assert.deepEqual(insertBySlot(catalog, ["tone", "dates"], "persona"), ["persona", "tone", "dates"]);
  assert.deepEqual(insertBySlot(catalog, ["persona", "tone"], "dates"), ["persona", "tone", "dates"]);
  assert.deepEqual(insertBySlot(catalog, [], "policy"), ["policy"]);
});

test("an included block is not added twice, an unlisted one goes last, and the input is not changed", () => {
  const selected = ["persona", "citations"];
  assert.deepEqual(insertBySlot(catalog, selected, "persona"), ["persona", "citations"]);
  assert.deepEqual(insertBySlot(catalog, selected, "unknown"), ["persona", "citations", "unknown"]);
  // A selected ID the catalog does not list stays behind the blocks that have a slot.
  assert.deepEqual(insertBySlot(catalog, ["persona", "unknown"], "dates"), ["persona", "dates", "unknown"]);
  assert.deepEqual(selected, ["persona", "citations"]);
});

test("a block moves only among the blocks of its own slot", () => {
  const selected = ["persona", "rules", "tone", "instructions", "citations", "policy", "dates"];
  assert.equal(moveAllowed(catalog, selected, 0, 1), true);
  assert.equal(moveAllowed(catalog, selected, 5, 4), true);
  assert.equal(moveAllowed(catalog, selected, 3, 3), true, "staying in place");
  // Same lane, but the locked block between them makes two slots.
  assert.equal(moveAllowed(catalog, selected, 1, 2), false, "past a locked block of its lane");
  assert.equal(moveAllowed(catalog, selected, 0, 3), false, "over another slot");
  assert.equal(moveAllowed(catalog, selected, 3, 4), false, "into another part of the prompt");
  assert.equal(moveAllowed(catalog, selected, 6, 5), false);
});

test("a move is refused for a position outside the selection or a block the catalog does not list", () => {
  const selected = ["persona", "rules", "unknown"];
  assert.equal(moveAllowed(catalog, selected, 0, 3), false);
  assert.equal(moveAllowed(catalog, selected, -1, 0), false);
  assert.equal(moveAllowed(catalog, selected, 0.5, 1), false);
  assert.equal(moveAllowed(catalog, selected, 2, 2), false);
  assert.equal(moveAllowed(catalog, selected, 1, 2), false);
});
