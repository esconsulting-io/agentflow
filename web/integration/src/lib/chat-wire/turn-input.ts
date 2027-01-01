import { isRecord } from "./wire-values.js";

export function validateContextRefs(value: unknown): void {
  if (value === null) return;
  if (!Array.isArray(value)) throw new TypeError("context_refs must be an array");
  if (value.length > 25) throw new TypeError("context_refs cannot contain more than 25 entries");
  const required = ["ref_system", "ref_type", "ref_id"] as const;
  const allowed = new Set([...required, "relationship", "label", "metadata"]);
  value.forEach((item, index) => {
    if (!isRecord(item)) throw new TypeError(`context_refs[${index}] must be an object`);
    const unknown = Object.keys(item).filter((key) => !allowed.has(key));
    if (unknown.length > 0) {
      throw new TypeError(
        `context_refs[${index}] contains unsupported field(s): ${unknown.join(", ")}`,
      );
    }
    for (const key of required) validateContextRefString(item[key], key);
    for (const key of ["relationship", "label"] as const) {
      if (key in item) validateContextRefString(item[key], key);
    }
    if ("metadata" in item && !isRecord(item["metadata"])) {
      throw new TypeError(`context_refs[${index}].metadata must be an object`);
    }
  });
}

function validateContextRefString(value: unknown, key: string): void {
  const maximum = ["ref_system", "ref_type", "relationship"].includes(key) ? 64 : 255;
  if (
    typeof value !== "string" ||
    value.length === 0 ||
    value !== value.trim() ||
    value.length > maximum
  ) {
    throw new TypeError(`context_refs.${key} must be an exact non-empty string`);
  }
}

export const SESSION_CONTEXT_MAX_BYTES = 20_000;

export function sessionContextBody(value: unknown): Record<string, unknown> {
  if (!isRecord(value)) throw new TypeError("session_context must be an object");
  let json: string | undefined;
  try {
    json = JSON.stringify(value);
  } catch {
    throw new TypeError("session_context must be JSON-serializable");
  }
  if (json === undefined) throw new TypeError("session_context must be JSON-serializable");
  if (new TextEncoder().encode(json).byteLength > SESSION_CONTEXT_MAX_BYTES) {
    throw new TypeError(`session_context cannot exceed ${SESSION_CONTEXT_MAX_BYTES} bytes`);
  }
  return JSON.parse(json) as Record<string, unknown>;
}

export function validateResponseVariants(value: unknown): void {
  if (value === null) return;
  if (!Array.isArray(value) || value.length < 2 || value.length > 3) {
    throw new TypeError("response_variants must contain between 2 and 3 variants");
  }
  for (const [index, variant] of value.entries()) {
    if (!isRecord(variant)) throw new TypeError(`response_variants[${index}] must be an object`);
    const unknown = Object.keys(variant).filter((key) => key !== "model" && key !== "temperature");
    if (unknown.length > 0) {
      throw new TypeError(
        `response_variants[${index}] contains unsupported field(s): ${unknown.join(", ")}`,
      );
    }
    if (variant["model"] !== undefined && variant["model"] !== null) {
      if (
        typeof variant["model"] !== "string" ||
        variant["model"].length === 0 ||
        variant["model"] !== variant["model"].trim()
      ) {
        throw new TypeError(
          `response_variants[${index}].model must be an exact non-empty model id`,
        );
      }
    }
    const temperature = variant["temperature"];
    if (
      temperature !== undefined &&
      temperature !== null &&
      (typeof temperature !== "number" ||
        !Number.isFinite(temperature) ||
        temperature < 0 ||
        temperature > 2)
    ) {
      throw new TypeError(`response_variants[${index}].temperature must be between 0 and 2`);
    }
  }
}

export function validateRunStringList(key: string, value: unknown, maximum: number, unique = false): void {
  if (value === null) return;
  if (
    !Array.isArray(value) ||
    value.some(
      (item) =>
        typeof item !== "string" || item.length === 0 || item !== item.trim() || item.length > 255,
    )
  ) {
    throw new TypeError(`${key} must be an array of exact non-empty strings`);
  }
  if (value.length > maximum) {
    throw new TypeError(`${key} cannot contain more than ${maximum} entries`);
  }
  if (unique && new Set(value).size !== value.length) {
    throw new TypeError(`${key} cannot contain duplicate values`);
  }
}
