import { asRecord, dateOrNull, type ExtensibleRecord, type JsonValue } from "./types.ts";
import { parseJsonObject, requireBooleanField, requireEnumField, requireExactStringField, requireIntegerField, requireRecordArrayField, requireRecordField, requireStringArrayField, RESOURCE_SOURCES } from "./fields.ts";

export interface SkillFile extends ExtensibleRecord {
  path: string;
  size: number;
}

export interface Skill extends ExtensibleRecord {
  id: string;
  name: string;
  description: string;
  tags: string[];
  required_tools: string[];
  required_skills: string[];
  required_artifacts: string[];
  agents: { id: string; name: string }[];
  available: boolean;
  default_for_new_agent: boolean;
  editable: boolean;
  managed: boolean;
  source: "system" | "custom";
  owner_scope: { provider: string; scope_type: string; scope_id: string } | null;

  files: SkillFile[] | null;
  created_at: Date | null;
  updated_at: Date | null;
  revision: number;
}

export interface SkillDraft extends ExtensibleRecord {
  name: string;
  description: string;
  body: string;
  tags: string[];
  required_tools: string[];
  required_skills: string[];
  required_artifacts: string[];
  files: Record<string, string>;
  frontmatter: Record<string, JsonValue>;
}

export interface SkillDetail extends Skill {
  body: string;
  files: SkillFile[];
  frontmatter: Record<string, JsonValue>;
}

export interface SkillFileContent extends ExtensibleRecord {
  path: string;
  content: string;
}

export function parseSkillFile(value: unknown): SkillFile {
  const raw = asRecord(value, "SkillFile");
  return {
    ...raw,
    path: requireExactStringField(raw, "path"),
    size: requireIntegerField(raw, "size", 0),
  };
}

export function parseSkill(value: unknown): Skill {
  const raw = asRecord(value, "Skill");
  return {
    ...raw,
    id: requireExactStringField(raw, "id"),
    name: requireExactStringField(raw, "name"),
    description: requireExactStringField(raw, "description"),
    tags: requireStringArrayField(raw, "tags"),
    required_tools: requireStringArrayField(raw, "required_tools"),
    required_skills: requireStringArrayField(raw, "required_skills"),
    required_artifacts: requireStringArrayField(raw, "required_artifacts"),
    agents: requireRecordArrayField(raw, "agents").map((agent) => ({
      id: requireExactStringField(agent, "id"),
      name: requireExactStringField(agent, "name"),
    })),
    available: requireBooleanField(raw, "available"),
    default_for_new_agent: requireBooleanField(raw, "default_for_new_agent"),
    editable: requireBooleanField(raw, "editable"),
    managed: requireBooleanField(raw, "managed"),
    source: requireEnumField(raw, "source", RESOURCE_SOURCES),
    owner_scope: parseSkillOwnerScope(raw),
    files:
      raw["files"] === undefined || raw["files"] === null
        ? null
        : requireRecordArrayField(raw, "files").map(parseSkillFile),
    created_at: dateOrNull(raw["created_at"]),
    updated_at: dateOrNull(raw["updated_at"]),
    revision: requireIntegerField(raw, "revision", 1),
  };
}

export function parseSkillOwnerScope(raw: Record<string, unknown>): Skill["owner_scope"] {
  if (raw["owner_scope"] === null) return null;
  const scope = requireRecordField(raw, "owner_scope");
  return {
    provider: requireExactStringField(scope, "provider"),
    scope_type: requireExactStringField(scope, "scope_type"),
    scope_id: requireExactStringField(scope, "scope_id"),
  };
}

export function parseSkillDraft(value: unknown): SkillDraft {
  const raw: Record<string, unknown> = { body: "", tags: [], required_tools: [], required_skills: [], required_artifacts: [], files: {}, frontmatter: {}, ...asRecord(value, "SkillDraft") };
  const files = requireRecordField(raw, "files");
  if (Object.values(files).some((content) => typeof content !== "string")) {
    throw new TypeError("SkillDraft.files must contain string values");
  }
  return {
    ...raw,
    name: requireExactStringField(raw, "name"),
    description: requireExactStringField(raw, "description"),
    body: requireExactStringField(raw, "body"),
    tags: requireStringArrayField(raw, "tags"),
    required_tools: requireStringArrayField(raw, "required_tools"),
    required_skills: requireStringArrayField(raw, "required_skills"),
    required_artifacts: requireStringArrayField(raw, "required_artifacts"),
    files: files as Record<string, string>,
    frontmatter: parseSkillFrontmatter(raw),
  };
}

export function parseSkillDetail(value: unknown): SkillDetail {
  const raw = asRecord(value, "SkillDetail");
  return {
    ...parseSkill(raw),
    body: requireExactStringField(raw, "body"),
    files: requireRecordArrayField(raw, "files").map(parseSkillFile),
    frontmatter: parseSkillFrontmatter(raw),
  };
}

export function parseSkillFrontmatter(raw: Record<string, unknown>): Record<string, JsonValue> {
  return parseJsonObject(requireRecordField(raw, "frontmatter"), "Skill.frontmatter");
}

export function parseSkillFileContent(value: unknown): SkillFileContent {
  const raw = asRecord(value, "SkillFileContent");
  return {
    ...raw,
    path: requireExactStringField(raw, "path"),
    content: requireExactStringField(raw, "content"),
  };
}
