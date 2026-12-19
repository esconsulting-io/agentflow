import type { ToolkitImportResult, ToolkitValidationPreview } from "./responses/toolkits.ts";
import type { ToolkitValidateRequest as ToolkitValidateOptions } from '@es-agentflow/sdk';

export type ToolModuleDraft = ToolkitValidateOptions & { filename: string };
export type ToolModulePreview = ToolkitValidationPreview;
export type ToolModuleImportResult = ToolkitImportResult;
export const TOOL_MODULE_MAX_BYTES = 500_000;
export function assertToolModuleSize(source: string): void {
  if (new TextEncoder().encode(source).byteLength > TOOL_MODULE_MAX_BYTES) throw new Error('Tool modules must be 500 KB or smaller.');
}
const extension = /^[^/\\]+\.(js|mjs|ts|mts)$/i;
const moduleNamePattern = /^[a-z][a-z0-9_-]{0,62}$/;
const functionPattern = /\bexport\s+(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(/g;

export function moduleNameFromFile(filename: string): string {
  if (!extension.test(filename)) throw new Error('Choose a .js, .mjs, .ts, or .mts module with no path.');
  let name = filename.replace(/\.(js|mjs|ts|mts)$/i, '').normalize('NFKD').toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|[-_]+$/g, '');
  if (!name) throw new Error('The filename must include a module name.');
  if (!/^[a-z]/.test(name)) name = 'toolkit-' + name;
  name = name.slice(0, 63).replace(/[-_]+$/g, '');
  if (!moduleNamePattern.test(name)) throw new Error('The filename could not be converted to a module name.');
  return name;
}
function declaration(source: string, exportName: string): number {
  const matches = [...source.matchAll(functionPattern)].filter(match => match[1] === exportName);
  if (matches.length !== 1) throw new Error('Export ' + exportName + ' must have one named function declaration.');
  return matches[0]!.index;
}
function docRange(source: string, exportName: string): { start: number; end: number } {
  const start = declaration(source, exportName), before = source.slice(0, start), end = before.trimEnd().length;
  const docStart = before.endsWith('*/', end) ? before.lastIndexOf('/**', end) : -1;
  if (docStart < 0) return { start, end: start };
  return { start: docStart, end };
}
function groupDefaults(source: string): string {
  let result = source;
  for (const match of [...source.matchAll(functionPattern)].reverse()) {
    const range = docRange(result, match[1]!), doc = result.slice(range.start, range.end);
    if (!/(?:^|\s)@tool(?:\s|$)/m.test(doc)) continue;
    const lines = doc.split(/\r?\n/), newline = doc.includes('\r\n') ? '\r\n' : '\n';
    const groups = lines.map((line, index) => ({ index, match: line.match(/^\s*\*\s*@(group|category)(?:\s+(.*?))?\s*$/) })).filter(item => item.match);
    if (groups.some(item => item.match?.[2]?.trim())) continue;
    const prefix = lines.map(line => line.match(/^(\s*\*)/)?.[1]).find(Boolean) ?? ' *';
    const line = prefix + ' @group Custom Tools';
    if (groups[0]) lines[groups[0].index] = line;
    else { const closing = lines.map(line => line.trim()).lastIndexOf('*/');if (closing >= 0) lines.splice(closing, 0, line);else { result = result.slice(0, range.start) + doc.replace(/\s*\*\/\s*$/, newline + ' * @group Custom Tools' + newline + ' */') + result.slice(range.end);continue; } }
    result = result.slice(0, range.start) + lines.join(newline) + result.slice(range.end);
  }
  return result;
}
export function prepareToolModule(filename: string, source: string): ToolModuleDraft {
  if (!source.trim()) throw new Error('The module cannot be empty.');
  const prepared = groupDefaults(source);assertToolModuleSize(prepared);
  return { filename, module_name: moduleNameFromFile(filename), source: prepared };
}
export const moduleFingerprint = (draft: ToolModuleDraft) => JSON.stringify([draft.filename, draft.module_name, draft.source]);
export function renameModuleExport(source: string, exportName: string, toolName: string): string {
  if (!/^[A-Za-z_][A-Za-z0-9_]{0,127}$/.test(toolName)) throw new Error('Tool name must start with a letter or underscore and contain only letters, numbers, or underscores (128 characters maximum).');
  const range = docRange(source, exportName), original = source.slice(range.start, range.end), newline = source.includes('\r\n') ? '\r\n' : '\n';
  let doc = original || '/**' + newline + ' */';
  if (!doc.includes('\n')) doc = '/**' + newline + ' * ' + doc.slice(3, -2).trim() + newline + ' */';
  const lines = doc.split(/\r?\n/).filter(line => !/^\s*\*\s*@name(?:\s|$)/.test(line));
  const closing = lines.map(line => line.trim()).lastIndexOf('*/');
  if (closing < 0) throw new Error('Export ' + exportName + ' has malformed JSDoc.');
  const prefix = lines.map(line => line.match(/^(\s*\*)/)?.[1]).find(Boolean) ?? ' *';
  lines.splice(closing, 0, prefix + ' @name ' + toolName);
  return source.slice(0, range.start) + lines.join(newline) + (original ? '' : newline) + source.slice(range.end);
}
export function namedToolModule(draft: ToolModuleDraft, names: Record<string, string>): ToolModuleDraft {
  let source = draft.source;
  for (const [exportName, name] of Object.entries(names)) source = renameModuleExport(source, exportName, name);
  assertToolModuleSize(source);return { ...draft, source };
}
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid module response.');
  return value as Record<string, unknown>;
}
export function parseModulePreview(value: unknown): ToolModulePreview {
  const preview = object(value);
  if (preview.valid !== true) throw new Error('The module did not pass validation.');
  if (typeof preview.module_name !== 'string' || !preview.module_name.trim() || typeof preview.sha256 !== 'string' || !Array.isArray(preview.tools)) throw new Error('Invalid module preview.');
  const exports = new Set<string>();
  const tools = preview.tools.map(raw => {
    const tool = object(raw);
    for (const key of ['export_name', 'name', 'description']) if (typeof tool[key] !== 'string') throw new Error('Invalid discovered tool.');
    if (!tool.export_name || !tool.name || exports.has(String(tool.export_name))) throw new Error('Invalid discovered export identity.');
    exports.add(String(tool.export_name));object(tool.args_schema);
    if (!Array.isArray(tool.integration_dependencies) || !Array.isArray(tool.network_allowlist) || !Array.isArray(tool.tags) || [...tool.network_allowlist, ...tool.tags].some(value => typeof value !== 'string')) throw new Error('Invalid discovered tool metadata.');
    for (const dependency of tool.integration_dependencies) { const item = object(dependency);if (typeof item.integration_id !== 'string' || !['required', 'optional', 'runtime_only'].includes(String(item.mode))) throw new Error('Invalid integration dependency.'); }
    return structuredClone(tool) as unknown as ToolModulePreview['tools'][number];
  });
  return { valid: true, module_name: preview.module_name, sha256: preview.sha256, tools };
}
export function parseModuleImport(value: unknown): ToolModuleImportResult {
  const result = object(value);
  if (['module_name', 'sha256', 's3_key'].some(key => typeof result[key] !== 'string') || !Array.isArray(result.tools)) throw new Error('Invalid module import result.');
  for (const raw of result.tools) {
    const tool = object(raw);
    if (['name', 'tool_id', 'export_name'].some(key => typeof tool[key] !== 'string' || !tool[key]) || !['created', 'updated'].includes(String(tool.status)) || !Number.isSafeInteger(tool.revision) || Number(tool.revision) < 1) throw new Error('Invalid imported tool result.');
  }
  return structuredClone(result) as unknown as ToolModuleImportResult;
}
export async function demoModulePreview(draft: ToolModuleDraft): Promise<ToolModulePreview> {
  const tools = [...draft.source.matchAll(functionPattern)].map(match => {
    const exportName = match[1]!, range = docRange(draft.source, exportName), doc = draft.source.slice(range.start, range.end);
    const tag = (name: string) => doc.match(new RegExp('@' + name + '\\s+([^\\r\\n*]+)'))?.[1]?.trim();
    return { export_name: exportName, name: tag('name') || exportName, description: tag('description') || '', group: tag('group') || 'Custom Tools', args_schema: { type: 'object', properties: {} }, integration_dependencies: [], network_allowlist: [], tags: [] };
  });
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(draft.source));
  const sha256 = [...new Uint8Array(hash)].map(byte => byte.toString(16).padStart(2, '0')).join('');
  return { valid: true, module_name: draft.module_name, sha256, tools };
}
