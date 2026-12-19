// Agent repository domain: structured response format. Owner: P03 (see docs/workflows/scenes/README.md).
//
// This module holds everything about a response format that
// needs no framework: the draft slice, the field builder's model and its mapping to and from a
// strict JSON Schema, the checks Core applies to a schema (framework/llm/response_formats.py in
// the Core checkout), and the response-format editor's local state. The Vue components render it.
// The format is saved with Config (scenes/p03.ts adds it to the one PATCH and to the create
// request), so this domain has no repository operation of its own.
import type { ResponseFormat } from "../responses/models.ts";
import { clone, deepEqual } from "./draft.ts";
import { operations } from "./errors.ts";
import type { SdkAgentsContext } from "./sdk-context.ts";

/** The draft slice, in both sessions: the saved or chosen format, or null for none. */
export const responseFormatSlice = "config.responseFormat";
declare module "./drafts.ts" {
  interface EditDrafts { "config.responseFormat": ResponseFormat | null }
  interface CreationDrafts { "config.responseFormat": ResponseFormat | null }
}
type Json = Record<string, unknown>;
type SchemaFormat = Extract<ResponseFormat, { type: "json_schema" }>;
const record = (value: unknown): value is Json => value !== null && typeof value === "object" && !Array.isArray(value);

export const validJsonFormat: ResponseFormat = { type: "json_object" };
export const defaultSchemaName = "agent_response";
const emptySchema = (): Json => ({ type: "object", additionalProperties: false, properties: {}, required: [] });

/** The response format in a saved `llm_config`, or null when none is set. The SDK has already checked its shape. */
export function parseResponseFormat(value: unknown): ResponseFormat | null {
  if (!record(value)) return null;
  if (value.type === "json_object") return { type: "json_object" };
  if (value.type !== "json_schema" || !record(value.json_schema) || typeof value.json_schema.name !== "string" || !record(value.json_schema.schema)) return null;
  return { type: "json_schema", json_schema: { name: value.json_schema.name, strict: true, schema: clone(value.json_schema.schema) } };
}
/** What the Config section shows for a format. */
export function summarizeResponseFormat(format: ResponseFormat | null | undefined): string {
  if (!format) return "Off";
  if (format.type === "json_object") return "Valid JSON";
  const names = definedFieldNames(format);
  return names.length === 0 ? "Defined fields" : `${names.length} defined ${names.length === 1 ? "field" : "fields"}`;
}
/** The top-level field names of a defined format, in order. */
export function definedFieldNames(format: ResponseFormat | null | undefined): string[] {
  const properties = format?.type === "json_schema" ? format.json_schema.schema.properties : null;
  return record(properties) ? Object.keys(properties) : [];
}
/** Whether a saved format is the one that was sent: the whole value, in any key order. */
export const sameResponseFormat = (sent: unknown, saved: unknown) => deepEqual(sent ?? null, saved ?? null);

// ---- Field builder -------------------------------------------------------------------------------
export const fieldTypes = [
  { value: "string", label: "Text" }, { value: "number", label: "Number" }, { value: "integer", label: "Whole number" }, { value: "boolean", label: "Yes/no" },
  { value: "choice", label: "Single choice" }, { value: "multi_choice", label: "Multiple choice" }, { value: "object", label: "Object" }, { value: "array", label: "List" },
] as const;
export type FieldType = typeof fieldTypes[number]["value"];
export type ItemType = Exclude<FieldType, "array" | "choice" | "multi_choice">;
export const itemTypes = fieldTypes.filter((type): type is Extract<typeof fieldTypes[number], { value: ItemType }> => !["array", "choice", "multi_choice"].includes(type.value));
/**
 * One field of the builder. `children` and `allowedValues` are kept whatever the type is, so
 * switching the type away and back before Apply loses nothing; only what the selected type uses
 * is written to the schema.
 */
export interface SchemaField { id: string; name: string; type: FieldType; description: string; required: boolean; itemType: ItemType; children: SchemaField[]; allowedValues: { id: string; value: string }[] }
const newId = () => globalThis.crypto.randomUUID();
export const newSchemaField = (): SchemaField => ({ id: newId(), name: "", type: "string", description: "", required: true, itemType: "string", children: [], allowedValues: [] });
export const newAllowedValue = (value = "") => ({ id: newId(), value });
/** True when the field's nested fields are part of its schema. */
export const hasChildren = (field: SchemaField) => field.type === "object" || field.type === "array" && field.itemType === "object";
export const hasChoices = (field: SchemaField) => field.type === "choice" || field.type === "multi_choice";

const primitive = new Set<unknown>(["string", "number", "integer", "boolean"]);
const onlyKeys = (value: Json, keys: readonly string[]) => Object.keys(value).every(key => keys.includes(key));
/**
 * The builder's fields for a schema, or null when the schema uses anything the builder cannot
 * reproduce exactly. Only an exact round trip is accepted, so opening and applying a saved schema
 * in the builder never drops a constraint.
 */
export function schemaToFields(schema: unknown): SchemaField[] | null {
  const plain = (text: unknown): text is string => typeof text === "string" && text.trim() === text && text !== "";
  function choices(value: unknown): SchemaField["allowedValues"] | null {
    if (!Array.isArray(value) || !value.length || !value.every(plain) || new Set(value).size !== value.length) return null;
    return value.map(item => newAllowedValue(item as string));
  }
  function readObject(node: unknown, root = false): SchemaField[] | null {
    if (!record(node) || node.type !== "object" || node.additionalProperties !== false || !record(node.properties) || !onlyKeys(node, ["type", "properties", "required", "additionalProperties", ...(root ? [] : ["description"])])) return null;
    const names = Object.keys(node.properties), required = node.required;
    if (!Array.isArray(required) || required.length !== names.length || new Set(required).size !== names.length || names.some(name => !required.includes(name) || !plain(name))) return null;
    const fields: SchemaField[] = [];
    for (const name of names) {
      let value = node.properties[name], isRequired = true;
      // Optional values are a nullable branch, because a strict schema lists every property as required.
      if (record(value) && onlyKeys(value, ["anyOf"]) && Array.isArray(value.anyOf) && value.anyOf.length === 2 && record(value.anyOf[1]) && value.anyOf[1].type === "null" && Object.keys(value.anyOf[1]).length === 1) { value = value.anyOf[0];isRequired = false; }
      if (!record(value) || value.description !== undefined && (typeof value.description !== "string" || !value.description)) return null;
      const field: SchemaField = { ...newSchemaField(), name, required: isRequired, description: (value.description as string | undefined) ?? "" };
      if (value.type === "object") {
        const children = readObject(value);
        if (!children) return null;
        field.type = "object";field.children = children;
      } else if (value.type === "array") {
        const item = value.items;
        if (!onlyKeys(value, ["type", "description", "items"]) || !record(item)) return null;
        field.type = "array";
        if (item.type === "object") {
          const children = item.description === undefined ? readObject(item) : null;
          if (!children) return null;
          field.itemType = "object";field.children = children;
        } else if (item.type === "string" && "enum" in item) {
          const allowed = onlyKeys(item, ["type", "enum"]) ? choices(item.enum) : null;
          if (!allowed) return null;
          field.type = "multi_choice";field.allowedValues = allowed;
        } else if (primitive.has(item.type) && onlyKeys(item, ["type"])) field.itemType = item.type as ItemType;
        else return null;
      } else if (value.type === "string" && "enum" in value) {
        const allowed = onlyKeys(value, ["type", "description", "enum"]) ? choices(value.enum) : null;
        if (!allowed) return null;
        field.type = "choice";field.allowedValues = allowed;
      } else if (primitive.has(value.type) && onlyKeys(value, ["type", "description"])) field.type = value.type as FieldType;
      else return null;
      fields.push(field);
    }
    return fields;
  }
  const fields = readObject(schema, true);
  // The builder is offered only when Apply without a change would give back this very schema.
  // Anything it would rewrite (the order of `required`, padded text) stays in JSON instead.
  return fields && deepEqual(fieldsToSchema(fields), schema) ? fields : null;
}
/**
 * One thing that stops the builder's fields from being a schema, and where it is: the field (by
 * its client id, with the ids of the fields it is nested in), and the control to mark.
 *   part "name"    the field's Name
 *   part "type"    the field's Type (a choice type with no allowed values)
 *   part "value"   one allowed value, `valueId`
 *   part "builder" the builder as a whole (no fields)
 * The message names the field by its position, as the builder labels it: "Field 2", "Field 2.1".
 */
export interface FieldProblem { message: string; part: "name" | "type" | "value" | "builder"; fieldId?: string; valueId?: string; ancestors: string[] }
/** Everything that stops these fields from being a schema, in the order the builder shows them. */
export function fieldsProblems(fields: readonly SchemaField[], options: { allowEmpty?: boolean } = {}): FieldProblem[] {
  const problems: FieldProblem[] = [];
  if (!fields.length && !options.allowEmpty) problems.push({ message: "Add at least one field.", part: "builder", ancestors: [] });
  function check(rows: readonly SchemaField[], prefix: string, ancestors: string[]) {
    const seen = new Set<string>();
    for (const [index, field] of rows.entries()) {
      const path = `${prefix}${index + 1}`, name = field.name.trim(), at = { fieldId: field.id, ancestors };
      if (!name) problems.push({ ...at, part: "name", message: `Field ${path} needs a name.` });
      else if (seen.has(name)) problems.push({ ...at, part: "name", message: `Field names must be unique within an object. “${name}” is used more than once.` });
      seen.add(name);
      if (hasChoices(field)) {
        const values = new Set<string>();
        if (!field.allowedValues.length) problems.push({ ...at, part: "type", message: `Field ${path} needs at least one allowed value.` });
        for (const entry of field.allowedValues) {
          const value = entry.value.trim();
          if (!value) problems.push({ ...at, part: "value", valueId: entry.id, message: `Allowed values for field ${path} can’t be blank.` });
          else if (values.has(value)) problems.push({ ...at, part: "value", valueId: entry.id, message: `Allowed values for field ${path} must be unique.` });
          values.add(value);
        }
      }
      if (hasChildren(field)) check(field.children, `${path}.`, [...ancestors, field.id]);
    }
  }
  check(fields, "", []);
  return problems;
}
/** The first of `fieldsProblems`, as text, or null. */
export const fieldsProblem = (fields: readonly SchemaField[], options: { allowEmpty?: boolean } = {}): string | null => fieldsProblems(fields, options)[0]?.message ?? null;
/** The strict schema for valid fields (see `fieldsProblem`). Names and allowed values are trimmed. */
export function fieldsToSchema(fields: readonly SchemaField[]): Json {
  const objectSchema = (rows: readonly SchemaField[]): Json => {
    // A null-prototype map, so a field named "__proto__" is an ordinary property.
    const properties: Json = Object.create(null) as Json;
    for (const field of rows) {
      const values = field.allowedValues.map(entry => entry.value.trim());
      const schema: Json = field.type === "object" ? objectSchema(field.children)
        : field.type === "array" ? { type: "array", items: field.itemType === "object" ? objectSchema(field.children) : { type: field.itemType } }
        : field.type === "choice" ? { type: "string", enum: values }
        : field.type === "multi_choice" ? { type: "array", items: { type: "string", enum: values } }
        : { type: field.type };
      if (field.description.trim()) schema.description = field.description.trim();
      properties[field.name.trim()] = field.required ? schema : { anyOf: [schema, { type: "null" }] };
    }
    // `required` follows the order JSON gives the properties (integer-like names first), which is the
    // order a saved schema is read back in, so what the builder writes it can always reopen.
    return { type: "object", additionalProperties: false, properties: { ...properties }, required: Object.keys(properties) };
  };
  return objectSchema(fields);
}

// ---- Schema checks (the rules Core applies before it accepts a response format) -------------------
const allowedKeywords = new Set(["$defs", "$ref", "type", "properties", "required", "additionalProperties", "items", "anyOf", "enum", "const", "description", "title", "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems"]);
const stringFormats = ["date", "date-time", "duration", "email", "hostname", "ipv4", "ipv6", "time", "uuid"];
const schemaTypes = new Set<unknown>(["string", "number", "integer", "boolean", "object", "array", "null"]);
const limits = { depth: 10, properties: 5000, stringChars: 120000, enumValues: 1000, largeEnum: 250, largeEnumChars: 15000 };
const count = (value: number) => value.toLocaleString("en-US");
const namePattern = /^[A-Za-z0-9_-]{1,64}$/;

/** The schema name that will be sent: blank means the default. */
export const effectiveSchemaName = (name: string) => name.trim() || defaultSchemaName;
export function schemaNameProblem(name: string): string | null {
  return namePattern.test(effectiveSchemaName(name)) ? null : "Schema name must be 1–64 letters, numbers, underscores or hyphens.";
}
/** Resolves a reference inside the schema itself ("#" or a "#/…" JSON pointer). Anything else does not resolve. */
function resolves(root: Json, reference: string): boolean {
  if (reference === "#" || reference === "") return true;
  if (!reference.startsWith("#/")) return false;
  let node: unknown = root;
  for (const part of reference.slice(2).split("/")) {
    let key: string;
    try { key = decodeURIComponent(part).replaceAll("~1", "/").replaceAll("~0", "~"); } catch { return false; }
    if (Array.isArray(node)) node = /^\d+$/.test(key) ? node[Number(key)] : undefined;
    else if (record(node) && Object.hasOwn(node, key)) node = node[key];
    else return false;
  }
  return node !== undefined;
}
/**
 * The first reason Core would refuse this schema, or null. `schema` is any parsed JSON value.
 * This mirrors Core's structural rules; it is not a full JSON Schema meta-validation (the app has
 * no validator dependency), so Core remains the authority when Config is saved.
 */
export function schemaProblem(schema: unknown): string | null {
  if (!record(schema)) return "The schema must be a JSON object.";
  if (schema.type !== "object") return "The schema’s “type” must be “object”, with the fields under “properties”.";
  const pending: { node: Json; path: string; depth: number }[] = [{ node: schema, path: "schema", depth: 1 }];
  let properties = 0, stringChars = 0, enumValues = 0;
  while (pending.length) {
    const { node, path, depth } = pending.pop()!;
    if (depth > limits.depth) return `${path} exceeds the maximum nesting depth of ${limits.depth}.`;
    if ("pattern" in node || "patternProperties" in node) return `${path} can’t use regex constraints.`;
    const unsupported = Object.keys(node).find(key => !allowedKeywords.has(key));
    if (unsupported) return `${path}.${unsupported} isn’t supported in a response format.`;
    const types = Array.isArray(node.type) ? node.type : node.type === undefined ? [] : [node.type];
    if (types.some(type => !schemaTypes.has(type)) || new Set(types).size !== types.length || Array.isArray(node.type) && !types.length) return `${path}.type must be a JSON Schema type: ${[...schemaTypes].join(", ")}.`;
    for (const key of ["description", "title"]) if (key in node && typeof node[key] !== "string") return `${path}.${key} must be text.`;
    for (const key of ["minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"]) if (key in node && (typeof node[key] !== "number" || !Number.isFinite(node[key]))) return `${path}.${key} must be a number.`;
    if ("multipleOf" in node && (node.multipleOf as number) <= 0) return `${path}.multipleOf must be greater than 0.`;
    for (const key of ["minItems", "maxItems"]) if (key in node && (!Number.isInteger(node[key]) || (node[key] as number) < 0)) return `${path}.${key} must be a whole number, 0 or more.`;
    const isObject = types.includes("object"), isArray = types.includes("array");
    if ("format" in node && (!types.includes("string") || !stringFormats.includes(node.format as string))) return `${path}.format needs a string type and one of: ${stringFormats.join(", ")}.`;
    if (["properties", "required", "additionalProperties"].some(key => key in node) && !isObject) return `${path} uses object constraints without the type “object”.`;
    if (isArray && !("items" in node)) return `${path}.items is required for the type “array”.`;
    if ("items" in node && !isArray) return `${path}.items needs the type “array”.`;
    if ("properties" in node && !record(node.properties)) return `${path}.properties must be an object of fields.`;
    if ("$defs" in node && !record(node.$defs)) return `${path}.$defs must be an object of definitions.`;
    if ("anyOf" in node && (!Array.isArray(node.anyOf) || !node.anyOf.length)) return `${path}.anyOf must be a list of at least one schema.`;
    if ("enum" in node && !Array.isArray(node.enum)) return `${path}.enum must be a list of values.`;
    if ("required" in node && (!Array.isArray(node.required) || node.required.some(name => typeof name !== "string"))) return `${path}.required must be a list of property names.`;
    if (isObject) {
      const names = Object.keys((node.properties ?? {}) as Json), required = (node.required ?? []) as string[];
      properties += names.length;stringChars += names.join("").length;
      if (new Set(required).size !== required.length || required.length !== names.length || names.some(name => !required.includes(name))) return `Every property must be listed in “required” exactly once (${path}.required must list every property). To make a field optional, let it be null instead.`;
      if (node.additionalProperties !== false) return `Objects can’t accept extra properties: set ${path}.additionalProperties to false.`;
    }
    stringChars += Object.keys((node.$defs ?? {}) as Json).join("").length;
    const values = (node.enum ?? []) as unknown[], enumChars = values.reduce<number>((total, value) => total + (typeof value === "string" ? value.length : 0), 0);
    enumValues += values.length;stringChars += enumChars;
    if (typeof node.const === "string") stringChars += node.const.length;
    if (properties > limits.properties) return `The schema can’t contain more than ${count(limits.properties)} properties.`;
    if (stringChars > limits.stringChars) return `The schema’s property, definition, enum and const text can’t exceed ${count(limits.stringChars)} characters.`;
    if (enumValues > limits.enumValues) return `The schema can’t contain more than ${count(limits.enumValues)} enum values.`;
    if (values.length > limits.largeEnum && enumChars > limits.largeEnumChars) return `An enum with more than ${limits.largeEnum} values can’t exceed ${count(limits.largeEnumChars)} characters.`;
    if (typeof node.$ref === "string" ? !resolves(schema, node.$ref) : "$ref" in node) return `${path}.$ref must resolve to something inside this schema.`;
    const children: [string, unknown][] = [];
    for (const key of ["$defs", "properties"] as const) for (const [name, child] of Object.entries((node[key] ?? {}) as Json)) children.push([`${path}.${key}.${name}`, child]);
    for (const [index, child] of ((node.anyOf ?? []) as unknown[]).entries()) children.push([`${path}.anyOf[${index}]`, child]);
    if ("items" in node) children.push([`${path}.items`, node.items]);
    for (const [childPath, child] of children) {
      if (!record(child)) return `${childPath} must be a JSON Schema object.`;
      pending.push({ node: child, path: childPath, depth: depth + 1 });
    }
  }
  if (!Object.keys((schema.properties ?? {}) as Json).length) return "Add at least one field to the schema.";
  return null;
}
/** Parses the JSON editor's text into a checked schema. */
export function parseSchemaText(text: string): { schema: Json } | { error: string } {
  let parsed: unknown;
  try { parsed = JSON.parse(text); } catch { return { error: "Enter valid JSON." }; }
  if (!record(parsed)) return { error: "The schema must be a JSON object." };
  const problem = schemaProblem(parsed);
  return problem ? { error: problem } : { schema: parsed };
}
const schemaText = (schema: Json) => JSON.stringify(schema, null, 2);

// ---- The response-format editor's local state ----------------------------------------------------
/**
 * What the editor holds while it is open. Nothing here is the Config draft: Apply produces a
 * format for the parent draft, and Cancel drops this state.
 *   view "fields"   the field builder
 *   view "preview"  read-only JSON: of the builder's fields (snapshot set) or of an advanced schema (snapshot null)
 *   view "json"     editable JSON text
 * `snapshot` is the JSON the builder produced when it was last left. Returning to the builder
 * needs a reset whenever the JSON differs from it, or when there is none.
 */
export interface ResponseEditorState {
  mode: "json_object" | "json_schema";
  name: string;
  view: "fields" | "preview" | "json";
  fields: SchemaField[];
  text: string;
  snapshot: string | null;
  /** Why the last Apply or view change was refused, for the editor's summary. Cleared by the next edit. */
  error: string | null;
}
/** What a refused Apply found, by the control it belongs to. `summary` is for the editor's one alert. */
export interface ResponseEditorErrors { summary: string; name?: string; json?: string; fields: FieldProblem[] }
export function openResponseEditor(parent: ResponseFormat | null | undefined): ResponseEditorState {
  if (parent?.type !== "json_schema") return { mode: "json_object", name: defaultSchemaName, view: "fields", fields: [], text: schemaText(emptySchema()), snapshot: null, error: null };
  const schema = parent.json_schema.schema, fields = schemaToFields(schema);
  return { mode: "json_schema", name: parent.json_schema.name, view: fields ? "fields" : "preview", fields: fields ?? [], text: schemaText(schema), snapshot: null, error: null };
}
/** A value that changes whenever the editor's work does, to tell unapplied changes from an untouched editor. */
export const editorFingerprint = (state: ResponseEditorState) => JSON.stringify([state.mode, state.name, state.view === "fields" ? state.fields : state.text, state.view === "fields"]);
/** Why the builder's fields cannot be shown as JSON yet, or null. An empty builder can be. */
export const jsonUnavailableReason = (state: ResponseEditorState) => state.view === "fields" ? fieldsProblem(state.fields, { allowEmpty: true }) : null;
/** Leave the builder for JSON: the text and the snapshot become what the fields produce. False when they cannot. */
function leaveBuilder(state: ResponseEditorState): boolean {
  if (state.view !== "fields") return true;
  const problem = fieldsProblem(state.fields, { allowEmpty: true });
  if (problem) { state.error = problem;return false; }
  state.text = state.snapshot = schemaText(fieldsToSchema(state.fields));
  return true;
}
/** View as JSON. */
export function showPreview(state: ResponseEditorState) { if (leaveBuilder(state)) { state.error = null;state.view = "preview"; } }
/** Edit JSON, after the user confirmed it. The same text becomes editable; the snapshot is kept. */
export function showJsonEditor(state: ResponseEditorState) { if (leaveBuilder(state)) { state.error = null;state.view = "json"; } }
/** True when going back to the builder would lose JSON the builder does not hold. */
export const backNeedsReset = (state: ResponseEditorState) => state.view !== "fields" && (state.snapshot === null || state.text !== state.snapshot);
/** Back to the builder with its fields as they were. Only when `backNeedsReset` is false. */
export function returnToBuilder(state: ResponseEditorState) { state.error = null;state.view = "fields"; }
/** Reset and switch: the JSON is discarded and the builder starts empty. */
export function resetToBuilder(state: ResponseEditorState) { state.fields = [];state.text = schemaText(emptySchema());state.snapshot = null;state.error = null;state.view = "fields"; }
/** True when Apply uses the builder's fields: in the builder and in its read-only preview. */
export const appliesFields = (state: ResponseEditorState) => state.mode === "json_schema" && (state.view === "fields" || state.view === "preview" && state.snapshot !== null);
/** Everything that stops Apply, by control. Null when the editor can be applied. */
export function responseEditorErrors(state: ResponseEditorState): ResponseEditorErrors | null {
  if (state.mode === "json_object") return null;
  const errors: ResponseEditorErrors = { summary: "", fields: [] }, name = schemaNameProblem(state.name);
  if (name) errors.name = name;
  let general: string | null = null;
  if (appliesFields(state)) {
    errors.fields = fieldsProblems(state.fields);
    general = errors.fields.find(problem => problem.part === "builder")?.message ?? null;
    if (!errors.fields.length) general = schemaProblem(fieldsToSchema(state.fields));
  } else {
    const parsed = parseSchemaText(state.text);
    if ("error" in parsed) errors.json = parsed.error;
  }
  const marked = errors.fields.filter(problem => problem.part !== "builder").length + (errors.name ? 1 : 0) + (errors.json ? 1 : 0);
  if (!marked && !general) return null;
  errors.summary = general ?? (marked === 1 ? "Fix the highlighted field, then apply." : `Fix the ${marked} highlighted fields, then apply.`);
  return errors;
}
/** Whether a refusal needs the editor's summary alert. A lone JSON problem is already said on the JSON field, which takes focus. */
export const needsSummary = (errors: ResponseEditorErrors) => !(errors.json && !errors.name && !errors.fields.length);
/** The format Apply would put in the parent draft, or why it cannot: `error` is the first reason, `errors` all of them. */
export function applyResponseEditor(state: ResponseEditorState): { format: ResponseFormat } | { error: string; errors: ResponseEditorErrors } {
  if (state.mode === "json_object") return { format: { type: "json_object" } };
  const errors = responseEditorErrors(state);
  if (errors) return { error: errors.fields[0]?.message ?? errors.json ?? errors.name ?? errors.summary, errors };
  const schema = appliesFields(state) ? fieldsToSchema(state.fields) : (parseSchemaText(state.text) as { schema: Json }).schema;
  return { format: { type: "json_schema", json_schema: { name: effectiveSchemaName(state.name), strict: true, schema } } as SchemaFormat };
}

// ---- Repository ----------------------------------------------------------------------------------
/** No operation of its own: the format is read with the agent's config and saved with Config or Create. */
export interface ResponseFormatRepository {}
export const responseFormatOperations = operations<ResponseFormatRepository>()([]);
export function sdkResponseFormat(_context: SdkAgentsContext): ResponseFormatRepository { return {}; }
