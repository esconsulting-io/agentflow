// P11 · New or edited prompt block: the form's rules and what Add to prompt and an edit stage.
// The browser spec (tests/browser/agent-create-edit/p11-prompt-block.spec.ts) covers the behaviors
// end to end; this file covers the pure functions' edges, and checks every mutation they produce
// against the synthetic Core's rules for a block mutation and for a selection.
import assert from "node:assert/strict";
import test from "node:test";
import type { PromptBlockCatalogItem } from "../src/lib/responses/prompts.ts";
import { PromptBuilderSaveError, discardStagedBlock, includeBlock, libraryBlocks, refusedTextReason, scanTemplate, templateRefusal } from "../src/lib/agents/prompt-builder.ts";
import { blockIdProblem, blockLimits, blockMessages, blockTextProblem, builderBlocks, compositionDraft, compositionReflects, compositionTextProblem, emptyNewBlock, maxPromptBlocks, newBlockDirty, newBlockMutation, newBlockProblems, promptBuilderMessages, removeBlock, stageBlockText, stageNewBlock, withBlockMode, withBlockPlacement, withBlockScope, withBlockType } from "../src/lib/agents/prompt-builder.ts";
import type { NewBlockForm, PromptComposition } from "../src/lib/agents/prompt-builder.ts";
import { instructionsBlock } from "./fixtures/sdk/instructions.ts";
import { builderBlock, coreTemplateInputs, mutationRefusal, requiredBlock, seedBuilderPrompt, selectionRefusal } from "./fixtures/sdk/prompt-builder.ts";
import { createWireState, specialistId } from "./fixtures/sdk/state.ts";

/** A prompt seeded as the browser spec seeds it, read back as the SDK's catalog. */
function seeded() {
  const state = createWireState();
  const prompt = seedBuilderPrompt(state, specialistId, {
    blocks: [
      instructionsBlock("Saved instructions."),
      builderBlock("tone", "conversation_context", { label: "Tone", body: "Be warm." }),
      builderBlock("account_context", "conversation_context", { label: "Account context", body: "Pro plan.", ownership: "agent", owner_agent_id: specialistId, revision: 3 }),
      requiredBlock("safety_rules", "conversation_context", { label: "Safety rules", body: "Never share secrets." }),
      builderBlock("glossary", "conversation_context", { label: "Glossary", body: "A seat is a user." }),
      builderBlock("sign_off", "reminders", { label: "Sign-off", body: "Close politely.", capabilities: { can_edit: false } }),
    ],
    blockIds: ["instructions", "tone", "account_context"],
  });
  return { prompt, catalog: () => prompt.blocks as unknown as PromptBlockCatalogItem[] };
}
const draft = (blockIds: string[], rest: Partial<PromptComposition> = {}): PromptComposition => ({ blockIds, mutations: [], ...rest });
const form = (rest: Partial<NewBlockForm>): NewBlockForm => ({ ...emptyNewBlock(), ...rest });

test("P11 judges a new block's ID: blank, format, length, taken and reserved", () => {
  const taken = ["tone", "instructions", "staged_one"];
  assert.equal(blockIdProblem("", taken), blockMessages.idBlank);
  for (const id of [" ", "Tone", "1st", "_lead", "a-b", "a b", "a ", " a", "é", "a.b", "a".repeat(blockLimits.id + 1)]) assert.equal(blockIdProblem(id, taken), blockMessages.idFormat, JSON.stringify(id));
  for (const id of ["tone", "instructions", "staged_one", "request_context", "system_reminders", "system_events"]) assert.equal(blockIdProblem(id, taken), blockMessages.idTaken, id);
  for (const id of ["a", "tone2", "a_b_c", "a1_", "a".repeat(blockLimits.id)]) assert.equal(blockIdProblem(id, taken), null, id);
  // The guidance names every part of the rule.
  for (const word of ["unique", "lowercase letter", "numbers", "underscores"]) assert.ok(blockMessages.idHelp.includes(word), word);
});

test("P11 judges a block's text: blank, Core's limits, and a template value AgentFlow does not offer", () => {
  for (const body of ["", " ", "\n\t "]) for (const type of ["static", "dynamic"] as const) assert.equal(blockTextProblem(body, type, coreTemplateInputs), blockMessages.textRequired);
  assert.equal(blockTextProblem("x".repeat(blockLimits.body), "static"), null);
  assert.equal(blockTextProblem("x".repeat(blockLimits.body + 1), "static"), blockMessages.textTooLong);
  // A dynamic template has a lower limit of its own.
  assert.equal(blockTextProblem("x".repeat(blockLimits.template), "dynamic"), null);
  assert.equal(blockTextProblem("x".repeat(blockLimits.template + 1), "dynamic"), blockMessages.templateTooLong);
  assert.equal(blockTextProblem("x".repeat(blockLimits.template + 1), "static"), null);
  // Values: any spacing inside the braces; the first unknown one is named. Fixed text is not a template.
  assert.equal(blockTextProblem("Hi {{user_name}} and {{  agent_name  }}.", "dynamic", coreTemplateInputs), null);
  assert.equal(blockTextProblem("Hi {{ user_name }}, {{ plan }} and {{ other }}.", "dynamic", coreTemplateInputs), blockMessages.unknownValue("{{ plan }}"));
  assert.equal(blockTextProblem("Hi {{ plan }}.", "static", coreTemplateInputs), null);
  // Core's own rule for what a template may hold is the next test's.
  assert.equal(blockTextProblem("{{ user_name | upper }}", "dynamic", []), blockMessages.templateSyntaxNoValues);
  assert.equal(blockTextProblem("{{ user_name | upper }} {% tag %}", "static", coreTemplateInputs), null, "fixed text is not a template");
  // With no values listed there is nothing to judge a reference against.
  assert.equal(blockTextProblem("Hi {{ plan }}.", "dynamic", []), null);
  assert.deepEqual(newBlockProblems(form({ id: "Bad", body: " " }), []), { id: blockMessages.idFormat, body: blockMessages.textRequired });
  assert.deepEqual(newBlockProblems(form({ id: "good", body: "Text." }), []), { id: null, body: null });
});

test("P11 derives message, mode and scope from the type and the scope, and keeps the rest of the form", () => {
  const start = form({ id: "note", description: "About", body: "Text." });
  assert.equal(newBlockDirty(emptyNewBlock()), false);
  for (const change of [{ id: "a" }, { description: " " }, { body: "\n" }, { type: "dynamic" }] as Partial<NewBlockForm>[]) assert.equal(newBlockDirty(form(change)), true, JSON.stringify(change));
  // Dynamic starts from the same defaults and offers the rest.
  const dynamic = withBlockType(start, "dynamic");
  assert.deepEqual([dynamic.type, dynamic.scope, dynamic.message, dynamic.mode, dynamic.id, dynamic.description, dynamic.body], ["dynamic", "conversation", "system", "cached", "note", "About", "Text."]);
  assert.equal(withBlockType(dynamic, "dynamic"), dynamic, "the same choice changes nothing");
  // Placement and Resolution change independently, for a Conversation context block only.
  const placed = withBlockPlacement(dynamic, "user");
  assert.deepEqual([placed.message, placed.mode, placed.scope], ["user", "cached", "conversation"]);
  const live = withBlockMode(placed, "real_time");
  assert.deepEqual([live.message, live.mode, live.scope], ["user", "real_time", "conversation"]);
  // Every user turn derives both; back to Conversation context they are system and cached again.
  const turn = withBlockScope(withBlockMode(dynamic, "cached"), "turn");
  assert.deepEqual([turn.message, turn.mode, turn.scope], ["user", "real_time", "turn"]);
  assert.equal(withBlockPlacement(turn, "system"), turn);assert.equal(withBlockMode(turn, "cached"), turn);
  const back = withBlockScope(withBlockScope(live, "turn"), "conversation");
  assert.deepEqual([back.message, back.mode, back.scope], ["system", "cached", "conversation"]);
  // Fixed text resets all three, and none of the three can be changed for it.
  const fixed = withBlockType(live, "static");
  assert.deepEqual([fixed.type, fixed.message, fixed.mode, fixed.scope, fixed.body], ["static", "system", "cached", "conversation", "Text."]);
  assert.equal(withBlockScope(fixed, "turn"), fixed);assert.equal(withBlockPlacement(fixed, "user"), fixed);assert.equal(withBlockMode(fixed, "real_time"), fixed);
  // The mutation: the description trimmed, the text exactly as written, and a fixed block always system / cached / conversation.
  assert.deepEqual(newBlockMutation(form({ id: "note", description: "  About  ", body: "  Text.\n", type: "static", message: "user", mode: "real_time", scope: "turn" })), { action: "create", block_id: "note", block_type: "static", body: "  Text.\n", description: "About", message: "system", mode: "cached", scope: "conversation", tags: [] });
});

test("P11 stages a new block where Core will list it, and every form it can stage is one Core accepts", () => {
  const { prompt, catalog } = seeded();
  const start = draft(["instructions", "tone", "account_context"]);
  const variants: Partial<NewBlockForm>[] = [
    { type: "static" },
    { type: "dynamic", scope: "conversation", message: "system", mode: "cached" }, { type: "dynamic", scope: "conversation", message: "system", mode: "real_time" },
    { type: "dynamic", scope: "conversation", message: "user", mode: "cached" }, { type: "dynamic", scope: "conversation", message: "user", mode: "real_time" },
    { type: "dynamic", scope: "turn", message: "user", mode: "real_time" },
  ];
  let value = start;
  variants.forEach((variant, index) => {
    const staged = stageNewBlock(value, form({ id: `new_${index}`, body: "Hello {{ user_name }}.", ...variant }), catalog());
    assert.equal(staged.refused, null);
    value = staged.draft!;
    const sent = compositionDraft(value);
    assert.equal(mutationRefusal(prompt, sent.block_mutations as never), null, `Core accepts the mutation of ${JSON.stringify(variant)}`);
    assert.equal(selectionRefusal(prompt, sent.prompt_block_ids, sent.block_mutations as never), null, `Core accepts the selection with ${JSON.stringify(variant)}`);
  });
  assert.equal(value.mutations.length, variants.length);
  // A fixed block joins Agent instructions, right after the instruction text; the others follow their lanes.
  assert.deepEqual(value.blockIds.slice(0, 2), ["instructions", "new_0"]);
  const lanes = Object.fromEntries(builderBlocks({ blocks: catalog() }, value).filter(block => block.staged).map(block => [block.id, block.lane]));
  assert.deepEqual(lanes, { new_0: "agent_instructions", new_1: "conversation_context", new_2: "conversation_context", new_3: "user_turn_context", new_4: "user_turn_context", new_5: "user_turn_context" });
  // What the form may never stage is what Core refuses: fixed text outside system / conversation, a system block every turn.
  const refused = (mutation: Record<string, unknown>) => mutationRefusal(prompt, [{ ...newBlockMutation(form({ id: "bad", body: "Text." })), ...mutation }] as never)?.status;
  assert.equal(refused({ message: "user" }), 422);assert.equal(refused({ scope: "turn", message: "user" }), 422);
  assert.equal(refused({ block_type: "dynamic", scope: "turn", message: "system" }), 422);
  assert.equal(refused({ body: " " }), 422);assert.equal(refused({ body: "x".repeat(blockLimits.body + 1) }), 422);assert.equal(refused({ block_id: "Bad" }), 422);
  assert.equal(refused({ block_id: "tone" }), 400);assert.equal(refused({ block_type: "dynamic", body: "{{ plan }}" }), 400);
  assert.equal(refused({ body: "{{ user_name | upper }}" }), undefined, "fixed text is not parsed");
  // A full prompt, or as many staged changes as one save carries, takes no more.
  const full = draft(Array.from({ length: maxPromptBlocks }, (_, index) => `b${index}`));
  assert.deepEqual(stageNewBlock(full, form({ id: "one_more", body: "Text." }), catalog()), { draft: null, refused: promptBuilderMessages.full });
  const many = draft(["tone"], { mutations: Array.from({ length: maxPromptBlocks }, (_, index) => newBlockMutation(form({ id: `m${index}`, body: "Text." }))) });
  assert.deepEqual(stageNewBlock(many, form({ id: "one_more", body: "Text." }), catalog()), { draft: null, refused: promptBuilderMessages.staged });
});

test("P11 stages an edit of a block's text as one update, with the revision of a block this agent owns", () => {
  const { prompt, catalog } = seeded();
  const start = draft(["instructions", "tone", "account_context"]);
  // A shared block: no revision to check. A block this agent owns: its revision.
  const tone = stageBlockText(start, "tone", "Be direct.", catalog())!;
  assert.deepEqual(tone.mutations, [{ action: "update", block_id: "tone", body: "Be direct." }]);
  const both = stageBlockText(tone, "account_context", "Team plan.", catalog())!;
  assert.deepEqual(both.mutations[1], { action: "update", block_id: "account_context", expected_revision: 3, body: "Team plan." });
  assert.equal(mutationRefusal(prompt, both.mutations as never), null);
  // One update per block: a further edit replaces it in place; the same text again changes nothing.
  const again = stageBlockText(both, "tone", "Be brief.", catalog())!;
  assert.deepEqual(again.mutations.map(mutation => [mutation.block_id, (mutation as { body: string }).body]), [["tone", "Be brief."], ["account_context", "Team plan."]]);
  assert.equal(stageBlockText(again, "tone", "Be brief.", catalog()), again);
  // The saved text typed back leaves nothing staged for that block; an untouched block stays untouched.
  assert.deepEqual(stageBlockText(again, "tone", "Be warm.", catalog())!.mutations.map(mutation => mutation.block_id), ["account_context"]);
  assert.equal(stageBlockText(start, "tone", "Be warm.", catalog()), start);
  // Blank text is staged as typed (the draft is what the field shows); the pre-save check refuses it.
  const blank = stageBlockText(start, "tone", "  ", catalog())!;
  assert.deepEqual(blank.mutations, [{ action: "update", block_id: "tone", body: "  " }]);
  const blocks = builderBlocks({ blocks: catalog() }, blank);
  assert.deepEqual(compositionTextProblem(blank, blocks, coreTemplateInputs), { blockId: "tone", field: blockMessages.textRequired, save: "Tone has no prompt text. Add text in Prompt Builder, or remove the block.", preview: "Tone has no prompt text. Add text in Build to preview." });
  assert.equal(compositionTextProblem(both, builderBlocks({ blocks: catalog() }, both), coreTemplateInputs), null);
  const unknown = stageBlockText(start, "tone", "Plan: {{ plan }}.", catalog())!;
  assert.equal(compositionTextProblem(unknown, builderBlocks({ blocks: catalog() }, unknown), coreTemplateInputs)?.save, `Tone can’t be saved: ${blockMessages.unknownValue("{{ plan }}")}`);
  // A block that is only staged keeps its create, with the new text; there is never a second mutation for it.
  const created = stageNewBlock(start, form({ id: "fresh", body: "First." }), catalog()).draft!;
  const edited = stageBlockText(created, "fresh", "Second.", catalog())!;
  assert.deepEqual(edited.mutations, [{ ...newBlockMutation(form({ id: "fresh", body: "First." })), body: "Second." }]);
  assert.equal(stageBlockText(edited, "fresh", "Second.", catalog()), edited);
  // The instruction text, a managed block and an unknown block are never staged here.
  for (const id of ["instructions", "sign_off", "safety_rules", "no_such_block"]) assert.equal(stageBlockText(start, id, "Changed.", catalog()), start, id);
  // One save carries a limited number of changes: one more is not taken, and an existing one can still change.
  const many = draft(["tone"], { mutations: Array.from({ length: maxPromptBlocks }, (_, index) => newBlockMutation(form({ id: `m${index}`, body: "Text." }))) });
  assert.equal(stageBlockText(many, "tone", "Be direct.", catalog()), null);
  assert.equal((stageBlockText(many, "m3", "Changed.", catalog())!.mutations[3] as { body: string }).body, "Changed.");
});

test("P11 keeps what is staged for a block that is left out, and a save's read confirms an edit exactly", () => {
  const { catalog } = seeded();
  const start = draft(["instructions", "tone", "account_context"]);
  const edited = stageBlockText(stageBlockText(start, "tone", "Be direct.", catalog())!, "account_context", "Team plan.", catalog())!;
  // Left out of the prompt, a block keeps its staged text: only the selection changes, and the save still carries the edit.
  const without = removeBlock(edited, "tone");
  assert.deepEqual([without.blockIds, without.mutations], [["instructions", "account_context"], edited.mutations]);
  assert.deepEqual(compositionDraft(without).block_mutations, edited.mutations);
  assert.equal(builderBlocks({ blocks: catalog() }, without).find(block => block.id === "tone")?.body, "Be direct.");
  // The same for a block that is only staged: it stays a block of the library, and including it again restores it as it was.
  const created = stageNewBlock(start, form({ id: "fresh", description: "Typed once", body: "Typed carefully." }), catalog()).draft!;
  const unticked = removeBlock(created, "fresh");
  assert.deepEqual([unticked.blockIds, unticked.mutations], [start.blockIds, created.mutations]);
  const listed = builderBlocks({ blocks: catalog() }, unticked).find(block => block.id === "fresh")!;
  assert.deepEqual([listed.staged, listed.body, listed.description, libraryBlocks(builderBlocks({ blocks: catalog() }, unticked)).some(block => block.id === "fresh")], [true, "Typed carefully.", "Typed once", true]);
  assert.deepEqual(includeBlock(unticked, "fresh", builderBlocks({ blocks: catalog() }, unticked)), created);
  assert.equal(removeBlock(start, "glossary"), start, "a block that is not included: nothing changes");
  // The confirming read reflects the draft only when each staged text is exactly what the block now holds.
  const read = (bodies: Record<string, string>) => ({ blockIds: edited.blockIds, blocks: catalog().map(block => bodies[block.id] === undefined ? block : { ...block, body: bodies[block.id] }) });
  assert.equal(compositionReflects(edited, read({ tone: "Be direct.", account_context: "Team plan." })), true);
  assert.equal(compositionReflects(edited, read({ tone: "Be direct. ", account_context: "Team plan." })), false, "whitespace counts");
  assert.equal(compositionReflects(edited, read({ tone: "Be direct." })), false, "one of two edits is not the save");
});

/**
 * The review's inputs (round 2) with what Core's checkout answers for each as a dynamic template,
 * from running `validate_user_prompt_template` (framework/prompts/user_templates.py) on them.
 */
const coreVerdicts: [string, "ok" | "refuse"][] = [
  ["Hi {{ user_name }}", "ok"], ["Hi {{user_name}}", "ok"], ["Hi {{  user_name\n}}", "ok"],
  ["{{ user_name | upper }}", "refuse"], ["{{ user.name }}", "refuse"], ["{{ user_name() }}", "refuse"], ["{% if user_name %}x{% endif %}", "refuse"],
  ["{{ user_name", "refuse"], ["user_name }}", "ok"], ["Total: 5 %} off", "ok"], ["a #} b", "ok"],
  ["{# note #}Hi {{ user_name }}", "ok"], ["{# open comment {{ user_name }}", "refuse"],
  ["{{ 'text' }}", "ok"], ["{{ 42 }}", "ok"], ["{{ true }}", "ok"], ["{{ none }}", "ok"], ["{{- user_name -}}", "ok"], ["{{ (user_name) }}", "ok"],
  ["{{{ user_name }}}", "refuse"], ["{{ user_name }}}", "ok"], ["{ {{ user_name }} }", "ok"], ["{{ user_name {# c #} }}", "refuse"], ["{# {# a #} #} x", "ok"],
  ["{% raw %}{{ x | y }}{% endraw %}", "ok"], ["{{ user_name ~ agent_name }}", "refuse"], ["{{ if }}", "refuse"], ["{{ not }}", "refuse"],
  ["{{ user_name }} costs {{", "refuse"], ['JSON: {"a": {"b": 1}}', "ok"], ["{{ user_name }}{{ agent_name }}", "ok"], ["{{ user_name[0] }}", "refuse"],
  ["{{ 'a }} b' }}", "ok"], ["## heading\n# line {{ user_name }}", "ok"], ["{{ user_name if user_name }}", "refuse"], ["{{\tuser_name\t}}", "ok"],
];

test("P11 never refuses a template Core accepts, refuses what Core certainly refuses, and the synthetic Core answers as Core does", () => {
  const { prompt } = seeded();
  const core = (body: string) => mutationRefusal(prompt, [{ ...newBlockMutation(form({ id: "probe", body, type: "dynamic" })) }] as never);
  for (const [body, verdict] of coreVerdicts) {
    // The synthetic Core: the same answer as Core for every input, 400 for a refusal.
    assert.equal(core(body)?.status, verdict === "ok" ? undefined : 400, `synthetic Core on ${JSON.stringify(body)}`);
    // The app: what Core accepts is never refused.
    if (verdict === "ok") assert.equal(blockTextProblem(body, "dynamic", coreTemplateInputs), null, `the app must accept ${JSON.stringify(body)}`);
  }
  // What the app refuses itself is what Core certainly refuses: unclosed braces or comment, a tag, a filter, attribute access, a call, a subscript, ~, a brace inside, an unknown name.
  const certain = ["{{ user_name | upper }}", "{{ user.name }}", "{{ user_name() }}", "{% if user_name %}x{% endif %}", "{{ user_name", "{# open comment {{ user_name }}", "{{{ user_name }}}", "{{ user_name {# c #} }}", "{{ user_name ~ agent_name }}", "{{ user_name }} costs {{", "{{ user_name[0] }}", "{% raw %}never closed", "{{ }}", "{{ 'open string }}"];
  for (const body of certain) { assert.equal(blockTextProblem(body, "dynamic", coreTemplateInputs), blockMessages.templateSyntax, body);assert.equal(core(body)?.status, 400, `synthetic Core on ${JSON.stringify(body)}`); }
  assert.equal(blockTextProblem("{{ if }}", "dynamic", coreTemplateInputs), blockMessages.unknownValue("{{ if }}"));
  // What it cannot be sure of goes to Core, whose refusal is then shown beside the field.
  assert.equal(blockTextProblem("{{ user_name if user_name }}", "dynamic", coreTemplateInputs), null);
  // Names: outside comments and raw text only, constants are not names, each once.
  assert.deepEqual(scanTemplate("{# {{ a }} #}{% raw %}{{ b }}{% endraw %}{{ user_name }} {{- agent_name -}} {{ true }} {{ user_name }} {{ 'c' }}"), { invalid: false, names: ["user_name", "agent_name"], plain: false });
  // `plain`: every value is one name, constant, number or string, with nothing else the page cannot vouch for.
  for (const body of ["No values.", "{{ user_name }} and {{agent_name}}", "{{ 'text' }} {{ 42 }} {{ true }}", "{# c #}{% raw %}{{ x | y }}{% endraw %}{{ user_name }}"]) assert.equal(scanTemplate(body).plain, true, body);
  for (const body of ["{{ user_name if user_name }}", "{{- user_name -}}", "{{ (user_name) }}", "{{ a + b }}", "{{ not x }}"]) assert.equal(scanTemplate(body).plain, false, body);
});

test("P11 turns Core's refusal of a template into the block's own message, and discards one staged block", () => {
  const { catalog } = seeded();
  const start = draft(["instructions", "tone", "account_context"]);
  const edited = stageBlockText(start, "tone", "{{ user_name if user_name }}", catalog())!;
  const blocks = builderBlocks({ blocks: catalog() }, edited);
  // Core's 400, as the SDK reports it (message and parsed body), for each kind of reason.
  const answered = (error: string) => ({ status_code: 400, message: "Invalid prompt block mutation", body: { detail: { message: "Invalid prompt block mutation", error } } });
  assert.deepEqual(templateRefusal(answered("Prompt templates cannot use CondExpr"), edited, blocks), { kind: "refused", reason: `Tone can’t be saved: ${blockMessages.templateSyntax}`, target: { label: "Prompt Builder", section: "instructions", selector: "#p10-prompt-builder" }, fields: { tone: { body: "{{ user_name if user_name }}", reason: blockMessages.templateSyntax } } });
  assert.equal(templateRefusal(answered("Invalid prompt template: unexpected 'end of print statement'"), edited, blocks)?.fields?.tone.reason, blockMessages.templateUnreadable);
  assert.equal(templateRefusal(answered("Unknown prompt template variables: ['plan', 'zed']"), edited, blocks)?.fields?.tone.reason, blockMessages.unknownValue("{{ plan }}"));
  // The fixture's one-line detail reads the same.
  assert.equal(templateRefusal({ status_code: 400, message: "Invalid prompt block mutation: Prompt templates cannot use Filter", body: null }, edited, blocks)?.reason, `Tone can’t be saved: ${blockMessages.templateSyntax}`);
  // Another refusal, or no staged template: not this message.
  assert.equal(templateRefusal(answered("Prompt block 'tone' is managed and cannot be edited"), edited, blocks), null);
  assert.equal(templateRefusal(answered("Prompt templates cannot use Filter"), start, builderBlocks({ blocks: catalog() }, start)), null);
  // Core does not say which block. A staged template the page can vouch for is not blamed: only the one it cannot judge is named and marked,
  // whichever was staged first.
  const two = stageNewBlock(edited, form({ id: "second", body: "{{ agent_name }}", type: "dynamic" }), catalog()).draft!;
  const one = templateRefusal(answered("Prompt templates cannot use CondExpr"), two, builderBlocks({ blocks: catalog() }, two), coreTemplateInputs)!;
  assert.deepEqual([one.reason, Object.keys(one.fields!)], [`Tone can’t be saved: ${blockMessages.templateSyntax}`, ["tone"]]);
  const reversed = { ...two, mutations: [...two.mutations].reverse() };
  assert.deepEqual(Object.keys(templateRefusal(answered("Prompt templates cannot use CondExpr"), reversed, builderBlocks({ blocks: catalog() }, reversed), coreTemplateInputs)!.fields!), ["tone"]);
  // An unknown value points at the texts that output it.
  const named = stageNewBlock(edited, form({ id: "third", body: "Plan: {{ plan }}", type: "dynamic" }), catalog()).draft!;
  const unknown = templateRefusal(answered("Unknown prompt template variables: ['plan']"), named, builderBlocks({ blocks: catalog() }, named), coreTemplateInputs)!;
  assert.deepEqual([unknown.reason, Object.keys(unknown.fields!)], [`Third can’t be saved: ${blockMessages.unknownValue("{{ plan }}")}`, ["third"]]);
  // A value the list does not offer makes a text suspect for any refusal, though the page did not refuse it itself.
  assert.deepEqual(Object.keys(templateRefusal(answered("Invalid prompt template: boom"), stageBlockText(named, "tone", "{{ user_name }}", catalog())!, builderBlocks({ blocks: catalog() }, named), coreTemplateInputs)!.fields!), ["third"]);
  // Several the page cannot judge: all are named, and each gets the reason.
  const several = stageNewBlock(edited, form({ id: "fourth", body: "{{ a + b }}", type: "dynamic" }), catalog()).draft!;
  const both = templateRefusal(answered("Prompt templates cannot use CondExpr"), several, builderBlocks({ blocks: catalog() }, several), coreTemplateInputs)!;
  assert.deepEqual([both.reason, Object.keys(both.fields!)], [`One of Tone and Fourth can’t be saved: ${blockMessages.templateSyntax}`, ["tone", "fourth"]]);
  assert.deepEqual(new PromptBuilderSaveError(both).fields, both.fields);
  // Core refused what looks plain to the page: nothing can be ruled out, so every staged template is a candidate.
  const plain = stageNewBlock(stageBlockText(start, "tone", "{{ user_name }}", catalog())!, form({ id: "second", body: "{{ agent_name }}", type: "dynamic" }), catalog()).draft!;
  assert.deepEqual(Object.keys(templateRefusal(answered("Invalid prompt template: boom"), plain, builderBlocks({ blocks: catalog() }, plain), coreTemplateInputs)!.fields!), ["tone", "second"]);
  // The reason is a block's while it holds the text that was sent.
  const error = new PromptBuilderSaveError(one);
  assert.deepEqual([refusedTextReason(error, "tone", "{{ user_name if user_name }}"), refusedTextReason(error, "tone", "changed"), refusedTextReason(error, "second", "{{ agent_name }}"), refusedTextReason(new Error("other"), "tone", "{{ user_name if user_name }}")], [blockMessages.templateSyntax, "", "", ""]);
  // Discarding one staged block drops its mutation and its place; a saved block and other staged work are untouched.
  assert.deepEqual(discardStagedBlock(two, "second"), edited);
  assert.equal(discardStagedBlock(two, "tone"), two, "a saved block with a staged edit is not a staged block");
  assert.equal(discardStagedBlock(two, "glossary"), two);
  const unticked = removeBlock(two, "second");
  assert.deepEqual(discardStagedBlock(unticked, "second"), edited);
});
