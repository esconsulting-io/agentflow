export interface ToolInfo {
  source: 'custom' | 'system' | 'custom-api' | 'toolkit' | 'mcp';
  agentId: string | null;
  name: string;
  revision: number;
  agentName?: string;
  inputSchema?: Record<string, unknown>;
  agents?: {id:string;name:string}[];
}
export interface ToolSettings extends ToolInfo {
  id: string;
  description: string;
  group: string | null;
  tags: string[];
  enabled: boolean;
  requiresApproval: boolean;
}
export interface ToolDraft { description: string; group: string; tags: string; enabled: boolean; requiresApproval: boolean }
export type ToolMetadataPatch = { expected_revision: number; description?: string | null; group?: string | null; tags?: string[] };
export class ToolsOperationError extends Error {
  readonly status: number;
  constructor(message: string, status = 0) { super(message);this.status = status; }
}
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Invalid current tool values.');
  return value as Record<string, unknown>;
}
export function parseToolInfo(value: unknown): ToolInfo {
  const info = object(value);
  if (!['custom', 'system', 'custom-api', 'toolkit', 'mcp'].includes(String(info.source)) ||
      !(info.agentId === null || typeof info.agentId === 'string' && info.agentId.trim()) ||
      typeof info.name !== 'string' || !info.name.trim()) throw new Error('Invalid current tool values.');
  if (!Number.isSafeInteger(info.revision) || Number(info.revision) < 1) throw new Error('A usable tool revision is required.');
  if (info.agentName !== undefined && typeof info.agentName !== 'string') throw new Error('Invalid tool agent name.');
  if (info.inputSchema !== undefined) object(info.inputSchema);
  if (info.agents !== undefined && (!Array.isArray(info.agents) || info.agents.some(value => {const agent=object(value);return typeof agent.id!=='string'||!agent.id.trim()||typeof agent.name!=='string';}))) throw new Error('Invalid assigned agents.');
  return { source: info.source as ToolInfo['source'], agentId: info.agentId as string | null, name: info.name, revision: Number(info.revision),
    ...(typeof info.agentName === 'string' ? { agentName: info.agentName } : {}), ...(info.inputSchema !== undefined ? { inputSchema: structuredClone(info.inputSchema as Record<string, unknown>) } : {}), ...(info.agents !== undefined ? {agents:structuredClone(info.agents) as ToolInfo['agents']} : {}) };
}
export function parseToolSettings(value: unknown): ToolSettings {
  const item = object(value), info = parseToolInfo(item);
  if (typeof item.id !== 'string' || !item.id.trim() || typeof item.description !== 'string' ||
      !(item.group === null || typeof item.group === 'string') || !Array.isArray(item.tags) || item.tags.some(tag => typeof tag !== 'string') ||
      typeof item.enabled !== 'boolean' || typeof item.requiresApproval !== 'boolean') throw new Error('Invalid current tool values.');
  return { ...info, id: item.id, description: item.description, group: item.group as string | null, tags: [...item.tags] as string[], enabled: item.enabled, requiresApproval: item.requiresApproval };
}
export function toolDraft(item: ToolSettings): ToolDraft {
  return { description: item.description, group: item.group ?? '', tags: item.tags.join(', '), enabled: item.enabled, requiresApproval: item.requiresApproval };
}
export function normalizedToolTags(value: string): string[] { return [...new Set(value.split(',').map(tag => tag.trim()).filter(Boolean))]; }
export function toolMetadataPatch(item: ToolSettings, draft: ToolDraft): ToolMetadataPatch | null {
  if (!['custom','toolkit'].includes(item.source) || !item.agentId) return null;
  const patch: ToolMetadataPatch = { expected_revision: item.revision };
  if (draft.description !== item.description) patch.description = draft.description.trim() || null;
  if ((draft.group.trim() || null) !== item.group) patch.group = draft.group.trim() || null;
  const tags = normalizedToolTags(draft.tags);
  if (JSON.stringify(tags) !== JSON.stringify(item.tags)) patch.tags = tags;
  return Object.keys(patch).length > 1 ? patch : null;
}
