// Synthetic Core wire handlers: structured response format (llm_config.response_format). Owner: P03 (see docs/workflows/scenes/README.md).
// Shapes must follow the installed SDK 2.2.23 parsers; never invent a response shape.
//
// Core validates a response format before it applies an agent PATCH
// (validate_response_format in framework/llm/response_formats.py of the Core checkout) and
// answers 422 with `{ detail }` when it refuses one. This hook applies the outer rules of that
// validator, written here independently of the application's own checks, so a format the app
// should never send is refused instead of being stored. An accepted format is stored by the
// config module's PATCH route: `llm_config` merges per key and null removes the key.
import type { WireDomain } from "./types.ts";

const record = (value: unknown): value is Record<string, unknown> => value !== null && typeof value === "object" && !Array.isArray(value);
const keys = (value: Record<string, unknown>, expected: string[]) => Object.keys(value).length === expected.length && expected.every(key => key in value);

/** Why Core would refuse this `response_format`, or null. Null and absent values are not formats and pass. */
export function responseFormatRefusal(value: unknown): string | null {
  if (!record(value)) return "'response_format' must be an object";
  if (value.type === "json_object") return keys(value, ["type"]) ? null : "'response_format' for 'json_object' must contain exactly 'type'";
  if (value.type !== "json_schema") return "'response_format.type' must be 'json_object' or 'json_schema'";
  if (!keys(value, ["type", "json_schema"])) return "'response_format' must contain exactly 'type' and 'json_schema'";
  const definition = value.json_schema;
  if (!record(definition) || !keys(definition, ["name", "strict", "schema"])) return "'response_format.json_schema' must contain exactly 'name', 'strict', and 'schema'";
  if (typeof definition.name !== "string" || !/^[A-Za-z0-9_-]{1,64}$/.test(definition.name)) return "'response_format.json_schema.name' must be 1-64 letters, numbers, underscores, or hyphens";
  if (definition.strict !== true) return "'response_format.json_schema.strict' must be true";
  const schema = definition.schema;
  if (!record(schema)) return "'response_format.json_schema.schema' must be an object";
  if (schema.type !== "object") return "'response_format.json_schema.schema.type' must be 'object'";
  const properties = record(schema.properties) ? Object.keys(schema.properties) : [], required = Array.isArray(schema.required) ? schema.required : [];
  if (required.length !== properties.length || properties.some(name => !required.includes(name))) return "'response_format.json_schema.schema.required' must include every property exactly once";
  if (schema.additionalProperties !== false) return "'response_format.json_schema.schema.additionalProperties' must be false";
  return null;
}

export const responseFormatDomain: WireDomain = {
  name: "response-format",
  patch({ request, fields }) {
    const llm = fields.llm_config;
    if (!record(llm) || llm.response_format === undefined || llm.response_format === null) return undefined;
    const refusal = responseFormatRefusal(llm.response_format);
    return refusal ? request.fail(422, refusal) : undefined;
  },
};
