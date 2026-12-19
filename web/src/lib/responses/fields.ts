import { alias, asRecord, dateOrNull, isRecord, type JsonValue } from "./types.ts";

export type StrictJsonSchemaDefinition = import("@es-agentflow/sdk").StrictJsonSchemaDefinition;

export type CatalogResourceSource = "system" | "custom";

export function presentField<K extends string, T>(
  raw: Record<string, unknown>,
  key: K,
  parse: (record: Record<string, unknown>, key: K) => T,
): { [P in K]?: T } {
  return Object.hasOwn(raw, key) ? ({ [key]: parse(raw, key) } as { [P in K]?: T }) : {};
}

export function requireKeys(raw: Record<string, unknown>, keys: readonly string[], label: string): void {
  const missing = keys.find((key) => !Object.hasOwn(raw, key));
  if (missing !== undefined) {
    throw new TypeError(`${label} is missing required field ${missing}`);
  }
}

export function requireNullableRecord(
  raw: Record<string, unknown>,
  key: string,
): Record<string, unknown> | null {
  return raw[key] === null ? null : asRecord(raw[key], key);
}

export const RESOURCE_SOURCES = ["system", "custom"] as const;

export function parseJsonValue(value: unknown, label: string): JsonValue {
  if (
    value === null ||
    typeof value === "string" ||
    typeof value === "boolean" ||
    (typeof value === "number" && Number.isFinite(value))
  ) {
    return value;
  }
  if (Array.isArray(value)) {
    return value.map((item, index) => parseJsonValue(item, `${label}[${index}]`));
  }
  if (isRecord(value)) {
    return parseJsonObject(value, label);
  }
  throw new TypeError(`${label} must be valid JSON`);
}

export function parseJsonObject(value: Record<string, unknown>, label: string): Record<string, JsonValue> {
  return Object.fromEntries(
    Object.entries(value).map(([key, item]) => [key, parseJsonValue(item, `${label}.${key}`)]),
  );
}

export function requireNullableDateField(record: Record<string, unknown>, key: string): Date | null {
  if (record[key] === null) return null;
  return requireDateField(record, key);
}

export function parseNullableJsonObjectField(
  raw: Record<string, unknown>,
  key: string,
): Record<string, JsonValue> | null {
  const value = raw[key];
  if (value === null) return null;
  return parseJsonObject(asRecord(value, key), key);
}

export function requireNonEmptyString(value: unknown, label: string): string {
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} is required`);
  }
  if (value !== value.trim()) {
    throw new TypeError(`${label} cannot include leading or trailing whitespace`);
  }
  return value;
}

export function requireExactStringField(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  if (typeof value !== "string") {
    throw new TypeError(`${key} must be a string`);
  }
  return value;
}

export function requireBooleanField(record: Record<string, unknown>, key: string): boolean {
  const value = record[key];
  if (typeof value !== "boolean") {
    throw new TypeError(`${key} must be a boolean`);
  }
  return value;
}

export function requireNullableStringField(record: Record<string, unknown>, key: string): string | null {
  const value = record[key];
  if (value !== null && typeof value !== "string") {
    throw new TypeError(`${key} must be a string or null`);
  }
  return value;
}

export function requireNullableNumberField(record: Record<string, unknown>, key: string): number | null {
  const value = record[key];
  if (value !== null && (typeof value !== "number" || !Number.isFinite(value))) {
    throw new TypeError(`${key} must be a finite number or null`);
  }
  return value;
}

export function requireEnumField<const T extends string>(
  record: Record<string, unknown>,
  key: string,
  values: readonly T[],
): T {
  const value = record[key];
  if (typeof value !== "string" || !values.includes(value as T)) {
    throw new TypeError(`${key} must be one of: ${values.join(", ")}`);
  }
  return value as T;
}

export function requireNumberField(record: Record<string, unknown>, key: string): number {
  const value = record[key];
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new TypeError(`${key} must be a finite number`);
  }
  return value;
}

export function requireRecordField(record: Record<string, unknown>, key: string): Record<string, unknown> {
  return asRecord(record[key], key);
}

export function requireRecordArrayField(
  record: Record<string, unknown>,
  key: string,
): Record<string, unknown>[] {
  const value = record[key];
  if (!Array.isArray(value)) {
    throw new TypeError(`${key} must be an array`);
  }
  return value.map((item, index) => asRecord(item, `${key}[${index}]`));
}

export function requireStringArrayField(record: Record<string, unknown>, key: string): string[] {
  const value = record[key];
  if (!Array.isArray(value)) {
    throw new TypeError(`${key} must be an array`);
  }
  return value.map((item, index) => {
    if (typeof item !== "string") {
      throw new TypeError(`${key}[${index}] must be a string`);
    }
    return item;
  });
}

export function assertOnlyKeys(
  record: Record<string, unknown>,
  allowed: readonly string[],
  label: string,
): void {
  const allowedKeys = new Set(allowed);
  const unknownKey = Object.keys(record).find((key) => !allowedKeys.has(key));
  if (unknownKey !== undefined) {
    throw new TypeError(`${label} contains unsupported field ${unknownKey}`);
  }
}

export function nullableEnumField<const T extends string>(
  record: Record<string, unknown>,
  key: string,
  allowed: readonly T[],
): T | null {
  if (record[key] === undefined || record[key] === null) {
    return null;
  }
  return requireEnumField(record, key, allowed);
}

export function requireIntegerField(
  record: Record<string, unknown>,
  key: string,
  minimum?: number,
): number {
  const value = record[key];
  if (!Number.isInteger(value) || (minimum !== undefined && (value as number) < minimum)) {
    throw new TypeError(
      minimum === undefined
        ? `${key} must be an integer`
        : `${key} must be an integer greater than or equal to ${minimum}`,
    );
  }
  return value as number;
}

export function nullableIntegerField(
  record: Record<string, unknown>,
  key: string,
  minimum?: number,
): number | null {
  if (record[key] === undefined || record[key] === null) {
    return null;
  }
  return requireIntegerField(record, key, minimum);
}

export function nullableStringField(record: Record<string, unknown>, key: string): string | null {
  const value = record[key];
  if (value === undefined || value === null) {
    return null;
  }
  if (typeof value !== "string") {
    throw new TypeError(`${key} must be a string or null`);
  }
  return value;
}

export function nullableRecordField(
  record: Record<string, unknown>,
  key: string,
): Record<string, unknown> | null {
  const value = record[key];
  return value === undefined || value === null ? null : asRecord(value, key);
}

export function requireDateField(record: Record<string, unknown>, key: string): Date {
  const parsed = dateOrNull(record[key]);
  if (parsed === null) {
    throw new TypeError(`${key} must be a valid timestamp`);
  }
  return parsed;
}

export function nullableDateField(record: Record<string, unknown>, key: string): Date | null {
  const value = record[key];
  if (value === undefined || value === null) {
    return null;
  }
  return requireDateField(record, key);
}

export function isObject(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

export function requireAliasString(
  record: Record<string, unknown>,
  names: readonly string[],
  label: string,
): string {
  const value = alias(record, names);
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${label} is required`);
  }
  return value;
}
