export type JsonPrimitive = string | number | boolean | null;

export type JsonValue = import("@es-agentflow/sdk").JsonValue;

export interface JsonObject {
  [key: string]: JsonValue;
}

export interface ExtensibleRecord {
  [key: string]: unknown;
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function asRecord(value: unknown, label = "value"): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new TypeError(`${label} must be an object`);
  }
  return value;
}

export function asRecordArray(value: unknown): Record<string, unknown>[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter(isRecord);
}

export function requireString(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  if (typeof value !== "string" || value.length === 0) {
    throw new TypeError(`${key} is required`);
  }
  return value;
}

export function optionalString(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

export function optionalNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) {
    return value;
  }
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export function optionalBoolean(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

export function booleanDefault(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

export function numberDefault(value: unknown, fallback: number): number {
  const parsed = optionalNumber(value);
  return parsed === null ? fallback : parsed;
}

export function stringArray(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === "string")
    : [];
}

export function objectArray(value: unknown): Record<string, unknown>[] {
  return asRecordArray(value);
}

export function objectDefault(value: unknown): Record<string, unknown> {
  return isRecord(value) ? value : {};
}

const EXPLICIT_TIMEZONE_OFFSET = /(?:[zZ]|[+-]\d{2}:?\d{2})$/;

const OFFSETLESS_ISO_DATE_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/;

function normalizeDateInput(value: string | number): string | number {
  if (typeof value === "number") {
    return value;
  }
  const trimmed = value.trim();
  if (EXPLICIT_TIMEZONE_OFFSET.test(trimmed) || !OFFSETLESS_ISO_DATE_TIME.test(trimmed)) {
    return trimmed;
  }
  return `${trimmed}Z`;
}

export function dateOrNull(value: unknown): Date | null {
  if (value instanceof Date) {
    return Number.isNaN(value.getTime()) ? null : value;
  }
  if (typeof value !== "string" && typeof value !== "number") {
    return null;
  }
  const date = new Date(normalizeDateInput(value));
  return Number.isNaN(date.getTime()) ? null : date;
}

export function alias(record: Record<string, unknown>, names: readonly string[]): unknown {
  for (const name of names) {
    if (Object.hasOwn(record, name)) {
      return record[name];
    }
  }
  return undefined;
}
