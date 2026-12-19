import type { ToolInfo } from './tool-settings';
import type { ToolsHost } from './tools-workspace';

export interface ToolParameter { name: string; type: string; required: boolean; description?: string }
function record(value: unknown): Record<string, unknown> | null { return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null; }
function concrete(value: Record<string, unknown>): Record<string, unknown> {
  if (Array.isArray(value.anyOf)) { const branch = value.anyOf.find(branch => record(branch)?.type !== 'null' && record(branch));if (record(branch)) return concrete(record(branch)!); }
  return value;
}
function parameterType(value: Record<string, unknown>): string {
  const schema = concrete(value);
  if (Array.isArray(schema.enum)) return 'enum';
  const concreteTypes = Array.isArray(schema.type) ? schema.type.filter(type => typeof type === 'string' && type !== 'null') : null;
  const type = concreteTypes?.length === 1 ? concreteTypes[0] : schema.type;
  if (type === 'array') return record(schema.items) ? `${parameterType(record(schema.items)!)}[]` : 'array';
  return typeof type === 'string' ? type : 'any';
}
export function toolParameters(schema?: Record<string, unknown>): ToolParameter[] {
  const properties = record(schema?.properties);if (!properties) return [];
  return Object.entries(properties).map(([name, value]) => {
    const raw = record(value) ?? {}, resolved = concrete(raw), description = resolved.description ?? raw.description;
    return { name, type: parameterType(raw), required: Array.isArray(schema?.required) && schema.required.includes(name), ...(typeof description === 'string' ? { description: description.trim() } : {}) };
  });
}
export const toolParameterMultiline = (type: string) => type === 'object' || type === 'array' || type.endsWith('[]');
export function toolArguments(parameters: ToolParameter[], values: Record<string, string>): Record<string, unknown> {
  const result: Record<string, unknown> = {};
  for (const parameter of parameters) {
    const raw = values[parameter.name] ?? '';if (!raw.trim()) continue;
    let parsed: unknown = raw;
    if (parameter.type === 'number' || parameter.type === 'integer') { const number = Number(raw);if (!Number.isNaN(number)) parsed = number; }
    else if (parameter.type === 'boolean') { if (raw.toLowerCase() === 'true') parsed = true;else if (raw.toLowerCase() === 'false') parsed = false; }
    else if (toolParameterMultiline(parameter.type)) { try { parsed = JSON.parse(raw); } catch {  } }
    Object.defineProperty(result, parameter.name, { value: parsed, enumerable: true, configurable: true, writable: true });
  }
  return result;
}
export function toolRunAgent(info: ToolInfo | undefined, host: ToolsHost): string {
  return info?.agentId?.trim() || host.agents?.find(agent => agent.name === info?.agentName?.trim())?.id || host.mainAgentId || '';
}
