import assert from "node:assert/strict";
import { it } from "node:test";
import { canExportCsv, exportQuestions, importQuestions } from "../src/lib/evaluations/transfer.ts";
import { questionSetInput, sameQuestionSetContent } from "../src/lib/evaluations/state.ts";

it("keeps tool isolation from import through editing, save and export", () => {
  const source = { scenario_id: "draft", turns: [{ question: "Draft a note", expected_answer: "Draft only" }] };
  const questions = importQuestions(JSON.stringify([{ ...source, tool_effects_mode: "isolated" }]));
  const set = questionSetInput({ name: "Review", eval_environment: null, questions })!;
  assert.equal(set.questions[0]?.tool_effects_mode, "isolated");
  assert.equal(sameQuestionSetContent(set, { ...set, questions: [{ ...questions[0]!, tool_effects_mode: "live" }] }), false);
  assert.equal(importQuestions(exportQuestions(set, "json"))[0]?.tool_effects_mode, "isolated");
  assert.equal(canExportCsv(set), false);
  assert.throws(() => importQuestions(JSON.stringify([{ ...source, tool_effects_mode: "unknown" }])));
});
