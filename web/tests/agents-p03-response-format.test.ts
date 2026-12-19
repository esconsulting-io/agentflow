// P03 · Response format: the framework-free parts (builder, schema checks, editor state, registry).
import assert from "node:assert/strict";
import { test } from "node:test";
import type { JsonSchemaResponseFormat, ResponseFormat } from "../src/lib/responses/models.ts";
import { createCreationSession } from "../src/lib/agents/creation-session.ts";
import { applyResponseEditor, needsSummary, backNeedsReset, editorFingerprint, fieldsProblem, fieldsProblems, responseEditorErrors, fieldsToSchema, newAllowedValue, newSchemaField, openResponseEditor, parseResponseFormat, parseSchemaText, resetToBuilder, returnToBuilder, schemaNameProblem, schemaProblem, schemaToFields, showJsonEditor, showPreview, summarizeResponseFormat } from "../src/lib/agents/response-format.ts";
import type { SchemaField } from "../src/lib/agents/response-format.ts";
import { agentScenes } from "../src/lib/agents/scenes/index.ts";
import p03 from "../src/lib/agents/scenes/p03.ts";
import { composeCreatePayload, composeSaveSteps } from "../src/lib/agents/scenes/registry.ts";
import type { AgentFields, FieldsRepository, SdkAgentConfig } from "../src/lib/agents/fields.ts";
import { unappliedFields } from "../src/lib/agents/fields.ts";
import { responseFormatRefusal } from "./fixtures/sdk/response-format.ts";

type Json = Record<string, unknown>;
const field = (patch: Partial<SchemaField>): SchemaField => ({ ...newSchemaField(), ...patch });
const object = (properties: Json) => ({ type: "object", additionalProperties: false, properties, required: Object.keys(properties) });
const format = (schema: Json, name = "agent_response"): JsonSchemaResponseFormat => ({ type: "json_schema", json_schema: { name, strict: true, schema } });
const slice = "config.responseFormat";

test("P03 builder: every field type round-trips through a strict schema", () => {
  const fields = [
    field({ name: " summary ", description: " One line " }), field({ name: "score", type: "number", required: false }), field({ name: "count", type: "integer" }), field({ name: "done", type: "boolean" }),
    field({ name: "status", type: "choice", allowedValues: [newAllowedValue("Open"), newAllowedValue(" Closed ")] }),
    field({ name: "labels", type: "multi_choice", required: false, allowedValues: [newAllowedValue("a")] }),
    field({ name: "details", type: "object", children: [field({ name: "note" }), field({ name: "inner", type: "object", required: false, children: [field({ name: "deep", type: "boolean" })] })] }),
    field({ name: "tags", type: "array", itemType: "integer" }),
    field({ name: "rows", type: "array", itemType: "object", children: [field({ name: "id" })] }),
    // Data the selected type does not use is kept in the field but never written.
    field({ name: "plain", children: [field({ name: "hidden" })], allowedValues: [newAllowedValue("hidden")] }),
  ];
  assert.equal(fieldsProblem(fields), null);
  const schema = fieldsToSchema(fields);
  assert.deepEqual(schema, object({
    summary: { type: "string", description: "One line" }, score: { anyOf: [{ type: "number" }, { type: "null" }] }, count: { type: "integer" }, done: { type: "boolean" },
    status: { type: "string", enum: ["Open", "Closed"] }, labels: { anyOf: [{ type: "array", items: { type: "string", enum: ["a"] } }, { type: "null" }] },
    details: object({ note: { type: "string" }, inner: { anyOf: [object({ deep: { type: "boolean" } }), { type: "null" }] } }),
    tags: { type: "array", items: { type: "integer" } }, rows: { type: "array", items: object({ id: { type: "string" } }) }, plain: { type: "string" },
  }));
  assert.equal(schemaProblem(schema), null);
  assert.equal(responseFormatRefusal(format(schema)), null);
  const reopened = schemaToFields(schema);
  assert.ok(reopened);
  assert.deepEqual(fieldsToSchema(reopened), schema);
  assert.deepEqual(reopened.map(item => [item.name, item.type, item.required]).slice(0, 2), [["summary", "string", true], ["score", "number", false]]);
  // A property named like an Object.prototype member is an ordinary property.
  assert.ok(JSON.stringify(fieldsToSchema([field({ name: "__proto__" })])).includes('"__proto__":{"type":"string"}'));
});

test("P03 builder: a schema it cannot reproduce exactly is advanced, never reshaped", () => {
  const advanced: Json[] = [
    { type: "string", format: "email" }, { type: "string", enum: ["a"], minLength: 1 }, { type: "number", minimum: 0 }, { type: ["string", "null"] }, { $ref: "#/$defs/x" },
    { type: "array", items: { type: "string", description: "kept" } }, { type: "array", items: { type: "array", items: { type: "string" } } }, { type: "string", enum: [" padded "] }, { type: "string", enum: ["a", "a"] },
    { type: "string", description: "" }, { type: "string", title: "T" }, { anyOf: [{ type: "string" }, { type: "number" }] },
  ];
  for (const property of advanced) assert.equal(schemaToFields(object({ answer: property })), null, JSON.stringify(property));
  // Optional by omission from `required`, an open object, a root description and a padded name are not the builder's shape either.
  assert.equal(schemaToFields({ type: "object", additionalProperties: false, properties: { a: { type: "string" } } }), null);
  assert.equal(schemaToFields({ type: "object", properties: { a: { type: "string" } }, required: ["a"] }), null);
  assert.equal(schemaToFields({ ...object({ a: { type: "string" } }), description: "root" }), null);
  assert.equal(schemaToFields(object({ " a": { type: "string" } })), null);
  // Schemas the builder could read but would rewrite on a no-op Apply stay in JSON too.
  assert.equal(schemaToFields({ type: "object", additionalProperties: false, properties: { a: { type: "string" }, b: { type: "string" } }, required: ["b", "a"] }), null);
  assert.equal(schemaToFields(object({ a: { type: "string", description: " padded " } })), null);
  assert.equal(schemaToFields(object({ a: { type: "object", additionalProperties: false, properties: {} } })), null);
  assert.equal(schemaToFields(object({ a: { type: "array", items: { type: "object", additionalProperties: false, properties: {} } } })), null);
  assert.deepEqual(schemaToFields(object({})), []);
});

test("P03 builder: fields named like numbers reopen in the builder", () => {
  // JSON lists integer-like property names first, whatever order they were added in.
  const named = (name: string): SchemaField => ({ ...newSchemaField(), name });
  const written = fieldsToSchema([named("b"), named("1"), { ...named("nested"), type: "object", children: [named("z"), named("10"), named("2")] }]);
  assert.deepEqual(written.required, Object.keys(written.properties as Json));
  // What Core stores and returns is the JSON, so the test reads it back through text.
  const saved = JSON.parse(JSON.stringify(written)) as Json;
  assert.deepEqual(saved.required, ["1", "b", "nested"]);
  const reopened = schemaToFields(saved);
  assert.ok(reopened, "the builder opens the schema it wrote");
  assert.deepEqual(reopened.map(field => field.name), ["1", "b", "nested"]);
  assert.deepEqual(reopened[2].children.map(field => field.name), ["2", "10", "z"]);
  assert.deepEqual(fieldsToSchema(reopened), saved);
  assert.equal(openResponseEditor(format(saved)).view, "fields");
});

test("P03 builder: problems name the field by its position", () => {
  const named = (name: string, patch: Partial<SchemaField> = {}) => field({ name, ...patch });
  assert.equal(fieldsProblem([]), "Add at least one field.");
  assert.equal(fieldsProblem([], { allowEmpty: true }), null);
  assert.equal(fieldsProblem([named("a"), named("  ")]), "Field 2 needs a name.");
  assert.match(fieldsProblem([named("a"), named(" a ")])!, /must be unique.*“a”/);
  assert.equal(fieldsProblem([named("a", { type: "object", children: [named("b"), named("")] })]), "Field 1.2 needs a name.");
  assert.match(fieldsProblem([named("a", { type: "array", itemType: "object", children: [named("b"), named("b")] })])!, /must be unique/);
  // Hidden children are not checked: they are not part of the schema.
  assert.equal(fieldsProblem([named("a", { children: [named("")] })]), null);
  assert.equal(fieldsProblem([named("a", { type: "choice" })]), "Field 1 needs at least one allowed value.");
  assert.equal(fieldsProblem([named("a", { type: "multi_choice", allowedValues: [newAllowedValue(" ")] })]), "Allowed values for field 1 can’t be blank.");
  assert.equal(fieldsProblem([named("a", { type: "choice", allowedValues: [newAllowedValue("x"), newAllowedValue(" x ")] })]), "Allowed values for field 1 must be unique.");
  // The same name in different objects is fine.
  assert.equal(fieldsProblem([named("id"), named("meta", { type: "object", children: [named("id")] })]), null);
});

test("P03 schema checks follow Core's rules", () => {
  const wrap = (property: unknown, extra: Json = {}) => ({ ...object({ a: property as Json }), ...extra });
  const nest = (levels: number) => { let node: Json = { type: "string" };for (let level = 0; level < levels; level++) node = { anyOf: [node] };return node; };
  const many = (total: number, size = 2) => Array.from({ length: total }, (_, index) => `${index}`.padEnd(size, "x"));
  const refused: [unknown, RegExp][] = [
    [[], /JSON object/], [{ type: "string" }, /type.*object/], [object({}), /at least one field/],
    [wrap({ type: "string", minLength: 1 }), /minLength isn’t supported/], [wrap({ type: "string", pattern: "a" }), /regex/], [wrap({ type: "object", patternProperties: {} }), /regex/],
    [wrap({ type: "string", format: "uri" }), /format/], [wrap({ type: "number", format: "date" }), /format/], [wrap({ type: "text" }), /JSON Schema type/], [wrap({ type: 7 }), /JSON Schema type/],
    [wrap({ properties: {} }), /object constraints/], [wrap({ type: "array" }), /items is required/], [wrap({ type: "string", items: { type: "string" } }), /items needs/],
    [wrap({ type: "object", properties: { b: { type: "string" } }, required: ["b"] }), /additionalProperties to false/],
    [{ type: "object", properties: { a: { type: "string" }, b: { type: "string" } }, required: ["a", "a"], additionalProperties: false }, /required.*every property/],
    [wrap(true), /properties\.a must be a JSON Schema object/], [wrap({ type: "array", items: true }), /items must be a JSON Schema object/],
    [wrap({ $ref: "#/$defs/missing" }), /\$ref must resolve/], [wrap({ $ref: "other.json#/a" }), /\$ref must resolve/], [wrap({ $ref: 3 }), /\$ref must resolve/],
    // Numeric keywords, as Core's schema check has them.
    [wrap({ type: "array", items: { type: "string" }, minItems: -1 }), /minItems must be a whole number/], [wrap({ type: "array", items: { type: "string" }, minItems: 1.5 }), /minItems must be a whole number/],
    [wrap({ type: "array", items: { type: "string" }, maxItems: -2 }), /maxItems must be a whole number/], [wrap({ type: "number", multipleOf: 0 }), /multipleOf must be greater than 0/], [wrap({ type: "number", multipleOf: -1 }), /multipleOf must be greater than 0/],
    [wrap({ type: "number", minimum: "0" }), /minimum must be a number/], [wrap({ anyOf: [] }), /anyOf/],
    [wrap(nest(9)), /nesting depth of 10/], [wrap({ type: "string", enum: many(1001, 4) }), /1,000 enum values/], [wrap({ type: "string", enum: many(251, 70) }), /15,000 characters/],
    [object(Object.fromEntries(many(5001, 5).map(name => [name, { type: "string" }]))), /5,000 properties/],
    [wrap({ type: "string", enum: many(200, 700) }), /120,000 characters/],
  ];
  for (const [schema, reason] of refused) assert.match(schemaProblem(schema) ?? "accepted", reason, JSON.stringify(schema).slice(0, 80));
  const accepted = [
    wrap({ $ref: "#/$defs/answer" }, { $defs: { answer: { type: "string" } } }), wrap({ $ref: "#" }), wrap(nest(8)), wrap({ type: "string", enum: many(1000, 4) }),
    wrap({ type: "string", format: "email" }), wrap({ type: ["string", "null"] }), wrap({ type: "string", enum: [] }), wrap({ $ref: "#/required" }), wrap({ $ref: "" }), wrap({ $ref: "#/properties/a" }),
    wrap({ type: "array", items: { type: "string" }, minItems: 0, maxItems: 3 }), wrap({ type: "number", multipleOf: 0.5 }), wrap({ type: "number", minimum: 0, maximum: 5 }), wrap({ type: "array", items: { type: "string" }, minItems: 1 }),
  ];
  for (const schema of accepted) assert.equal(schemaProblem(schema), null, JSON.stringify(schema).slice(0, 80));
  assert.deepEqual(parseSchemaText("{"), { error: "Enter valid JSON." });
  assert.deepEqual(parseSchemaText("null"), { error: "The schema must be a JSON object." });
  assert.equal(schemaNameProblem("  "), null);assert.equal(schemaNameProblem("a-b_C9"), null);assert.equal(schemaNameProblem("n".repeat(64)), null);
  for (const name of ["has space", "dot.name", "n".repeat(65), "é"]) assert.match(schemaNameProblem(name) ?? "", /1–64/);
});

test("P03 editor: views, the builder snapshot and Apply", () => {
  const parent = format(object({ summary: { type: "string" } }), "review");
  const state = openResponseEditor(parent);
  assert.deepEqual([state.mode, state.view, state.name, state.fields.length], ["json_schema", "fields", "review", 1]);
  // Viewing keeps the fields; unchanged JSON returns without a reset.
  showPreview(state);assert.equal(state.view, "preview");assert.equal(backNeedsReset(state), false);
  showJsonEditor(state);assert.equal(state.view, "json");assert.equal(backNeedsReset(state), false);
  returnToBuilder(state);assert.equal(state.fields[0].name, "summary");
  // Applying from the builder or its preview applies the fields.
  showPreview(state);
  assert.deepEqual(applyResponseEditor(state), { format: parent });
  // Changed JSON needs a reset; until then the text is what Apply uses.
  showJsonEditor(state);state.text = JSON.stringify(object({ email: { type: "string", format: "email" } }));
  assert.equal(backNeedsReset(state), true);
  assert.deepEqual(applyResponseEditor(state), { format: format(object({ email: { type: "string", format: "email" } }), "review") });
  state.text = "{";
  const refused = applyResponseEditor(state) as { error: string; errors: { json?: string; summary: string } };
  assert.equal(refused.error, "Enter valid JSON.");assert.equal(refused.errors.json, "Enter valid JSON.");assert.equal(refused.errors.summary, "Fix the highlighted field, then apply.");
  resetToBuilder(state);
  assert.deepEqual([state.view, state.fields.length, state.snapshot], ["fields", 0, null]);
  assert.equal((applyResponseEditor(state) as { error: string }).error, "Add at least one field.");
  // An empty builder can be viewed, and still cannot be applied.
  showPreview(state);assert.equal(state.view, "preview");assert.equal((applyResponseEditor(state) as { error: string }).error, "Add at least one field.");
  // An incomplete builder cannot be shown as JSON.
  returnToBuilder(state);state.fields.push(newSchemaField());showPreview(state);
  assert.equal(state.view, "fields");assert.equal(state.error, "Field 1 needs a name.");
  // Name: blank uses the default, an invalid one blocks.
  state.fields[0].name = "a";state.name = " ";
  assert.deepEqual(applyResponseEditor(state), { format: format(object({ a: { type: "string" } })) });
  state.name = "bad name";assert.match((applyResponseEditor(state) as { error: string }).error, /Schema name/);
  state.mode = "json_object";assert.deepEqual(applyResponseEditor(state), { format: { type: "json_object" } });

  // An advanced schema opens as read-only JSON with no snapshot, and applies unchanged.
  const advanced = format(object({ email: { type: "string", format: "email" } }), "contact"), opened = openResponseEditor(advanced);
  assert.deepEqual([opened.view, opened.snapshot, backNeedsReset(opened)], ["preview", null, true]);
  assert.deepEqual(applyResponseEditor(opened), { format: advanced });
  assert.equal(openResponseEditor({ type: "json_object" }).mode, "json_object");
  assert.equal(openResponseEditor(null).mode, "json_object");

  // Every problem is reported, each on its control; the summary counts the marked ones.
  const many = openResponseEditor(format(object({ a: { type: "string" } })));
  many.name = "bad name";many.fields.push(newSchemaField(), field({ name: "a" }), field({ name: "c", type: "choice", allowedValues: [newAllowedValue("x"), newAllowedValue(""), newAllowedValue(" x ")] }), field({ name: "d", type: "multi_choice" }));
  const found = responseEditorErrors(many)!;
  assert.deepEqual(found.fields.map(item => [item.part, item.message]), [
    ["name", "Field 2 needs a name."], ["name", "Field names must be unique within an object. “a” is used more than once."],
    ["value", "Allowed values for field 4 can’t be blank."], ["value", "Allowed values for field 4 must be unique."], ["type", "Field 5 needs at least one allowed value."],
  ]);
  assert.equal(found.fields[2].valueId, many.fields[3].allowedValues[1].id);assert.equal(found.fields[0].fieldId, many.fields[1].id);
  assert.match(found.name!, /Schema name must be/);assert.equal(found.summary, "Fix the 6 highlighted fields, then apply.");
  // A nested problem carries the fields it is inside, so they can be opened.
  const outer = field({ name: "o", type: "object", children: [field({ name: "i", type: "array", itemType: "object", children: [newSchemaField()] })] });
  assert.deepEqual(fieldsProblems([outer]).map(item => [item.message, item.ancestors]), [["Field 1.1.1 needs a name.", [outer.id, outer.children[0].id]]]);
  // The fingerprint changes with the editor's work and not otherwise.
  const pristine = openResponseEditor(format(object({ a: { type: "string" } }))), print = editorFingerprint(pristine);
  pristine.error = "x";assert.equal(editorFingerprint(pristine), print);
  pristine.fields[0].description = "d";assert.notEqual(editorFingerprint(pristine), print);
});

test("P03 summary and saved-format parsing", () => {
  assert.equal(summarizeResponseFormat(null), "Off");
  assert.equal(summarizeResponseFormat({ type: "json_object" }), "Valid JSON");
  assert.equal(summarizeResponseFormat(format(object({ a: {} }))), "1 defined field");
  assert.equal(summarizeResponseFormat(format(object({ a: {}, b: {} }))), "2 defined fields");
  assert.equal(summarizeResponseFormat(format({ type: "object" })), "Defined fields");
  assert.equal(parseResponseFormat(undefined), null);assert.equal(parseResponseFormat({ type: "text" }), null);
  assert.deepEqual(parseResponseFormat({ type: "json_object" }), { type: "json_object" });
  const saved = format(object({ a: { type: "string" } }), "n");
  assert.deepEqual(parseResponseFormat(saved), saved);assert.notEqual(parseResponseFormat(saved), saved);
});

test("P03 registry: hydrate, the Config save fields, their confirmation and the create payload", async () => {
  const schema = format(object({ a: { type: "string" } }));
  const config = (value?: ResponseFormat) => ({ llm_config: { model: "m", ...(value ? { response_format: value } : {}) }, parent_ids: [] }) as unknown as SdkAgentConfig;
  assert.deepEqual(p03.hydrate!(config(schema), { id: "a", specialist: true }), { [slice]: schema });
  assert.deepEqual(p03.hydrate!(config(), { id: "a", specialist: true }), { [slice]: null });
  assert.deepEqual(p03.previewSlices!({ id: "a" }), { [slice]: null });

  const contribution = p03.save![0];
  assert.ok(contribution.kind === "fields");
  const fields = (draft: ResponseFormat | null, baseline: ResponseFormat | null) => contribution.fields({ agentId: "a", drafts: { [slice]: draft }, baselines: { [slice]: baseline }, repository: {} as FieldsRepository }) as AgentFields;
  assert.deepEqual(fields(schema, schema), {});
  assert.deepEqual(fields(schema, null), { llm_config: { response_format: schema } });
  assert.deepEqual(fields(null, schema), { llm_config: { response_format: null } });
  // Confirmation compares the whole format: a saved schema that kept a removed property is not the one sent.
  const stale = format(object({ a: { type: "string" }, removed: { type: "string" } }));
  const missing = (sent: AgentFields, read: SdkAgentConfig) => unappliedFields(sent as Json, read as unknown as Json, contribution.equivalent);
  assert.deepEqual(missing(fields(schema, null), config(schema)), []);
  assert.deepEqual(missing(fields(schema, null), config(stale)), ["llm_config.response_format"]);
  // The same properties and the same `required`, with one key the save removed still there.
  const kept = format(object({ a: { type: "string", description: "Removed by this save." } }));
  assert.deepEqual(kept.json_schema.schema.required, schema.json_schema.schema.required);
  assert.deepEqual(missing(fields(schema, null), config(kept)), ["llm_config.response_format"]);
  assert.deepEqual(missing(fields(schema, null), config()), ["llm_config.response_format"]);
  assert.deepEqual(missing(fields(null, schema), config()), []);
  assert.deepEqual(missing(fields(null, schema), config(schema)), ["llm_config.response_format"]);

  // In the composed save the format is one field of the single Config update.
  const writes: AgentFields[] = [];
  const repository: FieldsRepository = { readAgentConfig: async () => config(), cachedAgentConfig: () => config(), updateAgentFields: async (_id, sent) => { writes.push(sent);return config(schema); } };
  const [step] = composeSaveSteps([p03], { agentId: "a", specialist: true, repository }, ["config"]);
  const outcome = await step.run({ [slice]: schema } as never, { [slice]: null } as never);
  assert.deepEqual(writes, [{ llm_config: { response_format: schema } }]);
  assert.deepEqual(outcome, { status: "confirmed", value: { [slice]: schema } });

  // Create: the format joins P01's llm_config; nothing is sent when it is off.
  assert.deepEqual(p03.createPayload!({ [slice]: schema }), { llm_config: { response_format: schema } });
  assert.deepEqual(p03.createPayload!({}), {});
  const creation = createCreationSession();
  creation.start({ "config.identity": { name: "Weekly planner", description: "Plans the week.", label: "", iconColor: null }, "config.parents": [], "config.model": "", "resources.skills": [], "resources.artifacts": [], "resources.tools": [], "resources.knowledge-bases": [], "resources.guardrails": { useDefaults: false, ids: [] } } as never);
  creation.change("create.resolved" as never, { model: "model-ready", guardrailIds: [], knowledgeBases: true } as never);
  creation.change(slice as never, schema as never);
  assert.deepEqual(composeCreatePayload(agentScenes, creation.snapshot().values).llm_config, { model: "model-ready", response_format: schema });
  creation.restore(slice as never);
  assert.equal(creation.snapshot().dirty && slice in creation.snapshot().values, false);
  assert.deepEqual(composeCreatePayload(agentScenes, creation.snapshot().values).llm_config, { model: "model-ready" });
});

test("P03 wire fixture refuses what Core's outer validation refuses", () => {
  assert.equal(responseFormatRefusal({ type: "json_object" }), null);
  assert.match(responseFormatRefusal({ type: "json_object", extra: 1 })!, /exactly 'type'/);
  assert.match(responseFormatRefusal({ type: "text" })!, /json_object' or 'json_schema/);
  assert.match(responseFormatRefusal(format(object({ a: {} }), "bad name"))!, /name/);
  assert.match(responseFormatRefusal({ type: "json_schema", json_schema: { name: "n", strict: false, schema: object({}) } })!, /strict/);
  assert.match(responseFormatRefusal(format({ type: "string" }))!, /schema.type/);
  assert.match(responseFormatRefusal(format({ type: "object", properties: { a: {} }, additionalProperties: false }))!, /required/);
  assert.match(responseFormatRefusal(format({ type: "object", properties: {}, required: [] }))!, /additionalProperties/);
});

test("P03 editor: the summary alert is left out only for a lone JSON problem", () => {
  const editor = openResponseEditor(format(object({ a: { type: "string" } })));
  showJsonEditor(editor);editor.text = "{";
  const json = responseEditorErrors(editor)!;
  assert.equal(json.json, "Enter valid JSON.");assert.equal(needsSummary(json), false);
  editor.name = "not a name";
  assert.equal(needsSummary(responseEditorErrors(editor)!), true);
  const builder = openResponseEditor(format(object({ a: { type: "string" } })));
  builder.fields[0].name = "";
  assert.equal(needsSummary(responseEditorErrors(builder)!), true);
});
