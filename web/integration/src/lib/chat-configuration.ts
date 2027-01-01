type EffectiveConfig = Pick<EffectiveConfigResponse, 'provider_id' | 'path' | 'sources' | 'config'>;

export interface AgentDisplayName {id:string;name:string;display_name:string;default_display_name:string;override_display_name:string|null}
import type { EffectiveConfigResponse } from '@es-agentflow/sdk';
import type { ScopeRefResponse as ScopeRef } from '@es-agentflow/sdk';
import { sameRef, type WorkspaceContext } from './workspace-scope.js';

export const chatBackgrounds = [
  { id: 'default', label: 'Default', css: '' },
  { id: 'calm-ocean', label: 'Calm Ocean', css: 'linear-gradient(135deg, #eff6ff 0%, #dbeafe 30%, #e0f2fe 60%, #ecfeff 100%)' },
  { id: 'blue-green', label: 'Blue to Green', css: 'linear-gradient(135deg, #dbeafe 0%, #93c5fd 30%, #6ee7b7 70%, #d1fae5 100%)' },
  { id: 'indigo-mint', label: 'Indigo Mint', css: 'linear-gradient(120deg, #eef2ff 0%, #e0e7ff 25%, #dcfce7 75%, #f0fdf4 100%)' },
  { id: 'sunrise', label: 'Sunrise', css: 'linear-gradient(135deg, #fff7ed 0%, #ffedd5 35%, #e0e7ff 75%, #eef2ff 100%)' },
];
export const chatSwitches = [
  { key: 'streaming', section: 'general', field: 'streaming_enabled', wire: 'streamingEnabled', label: 'Streaming responses', help: 'Show answer text as it is generated.' },
  { key: 'verbose', section: 'general', field: 'verbose_enabled', wire: 'verboseEnabled', label: 'Show tool and sub-agent activity', help: 'Includes steps from earlier responses in the timeline.' },
  { key: 'reasoning', section: 'general', field: 'show_reasoning', wire: 'showReasoning', label: 'Show reasoning', help: 'Reasoning is available for some models.' },
  { key: 'autocomplete', section: 'autocomplete', field: 'enabled', wire: 'enabled', label: 'Auto-complete prompts' },
  { key: 'followUp', section: 'general', field: 'follow_up_enabled', wire: 'followUpEnabled', label: 'Follow-up suggestions' },
] as const;
const defaultAgentField = { key: 'agentId', section: 'model', field: 'selected_chat_agent_id', wire: 'selectedChatAgentId', label: 'Default agent' } as const;
const fields = [
  ...chatSwitches,
  { key: 'titleInterval', section: 'general', field: 'title_regeneration_interval', wire: 'titleRegenerationInterval', label: 'Conversation title refresh' },
  { key: 'background', section: 'appearance', field: 'chat_background_css', wire: 'chatBackgroundCss', label: 'Chat background' },
  defaultAgentField,
] as const;
type SwitchKey = typeof chatSwitches[number]['key'];
export type ChatPreferences = Record<SwitchKey, boolean> & { titleInterval: number; background: string; agentId: string | null };
export type ChatChoice = { id: string; label: string };
export type ChatHelper = 'welcome_intro' | 'follow_up_suggestions';
export const chatHelpers: { key: ChatHelper; label: string }[] = [
  { key: 'welcome_intro', label: 'Welcome message model' },
  { key: 'follow_up_suggestions', label: 'Follow-up questions model' },
];
export type ChatHelperSettings = {
  assignments: Record<string, string | null>;
  resolved: Partial<Record<ChatHelper, string | null>>;
  models: (ChatChoice & { provider?: string; selectable: boolean; json: boolean })[];
};
export type ChatHierarchySetting = { key: string; label: string; value: string; source: string; inherited: boolean };
export type ChatConfigurationSnapshot = {
  owner: string;
  tenant: string;
  preferences: ChatPreferences;
  preferenceOwner: 'personal' | 'tenant';
  canSetPreferences: boolean;
  agents: ChatChoice[] | null;
  identity: AgentDisplayName | null;
  canSetIdentity: boolean;
  helpers: ChatHelperSettings | 'denied' | 'unavailable';
  hierarchy: ChatHierarchySetting[] | 'unavailable' | null;
};
export type ChatConfigurationChange =
  | { area: 'preferences'; values: Partial<ChatPreferences> }
  | { area: 'identity'; id: string; value: string | null }
  | { area: 'helpers'; key: ChatHelper; value: string | null | undefined };
export interface ChatConfigurationRepository {
  key: string;
  read(signal: AbortSignal): Promise<ChatConfigurationSnapshot>;
  save(before: ChatConfigurationSnapshot, change: ChatConfigurationChange, signal: AbortSignal): Promise<ChatConfigurationSnapshot>;
  pending(owner: string): ChatConfigurationChange | undefined;
  confirm(before: ChatConfigurationSnapshot, signal: AbortSignal): Promise<{ snapshot: ChatConfigurationSnapshot; saved: boolean }>;
  retire?(): void;
}
export class ChatConfigurationError extends Error {
  readonly kind: 'denied' | 'conflict' | 'uncertain' | 'session';
  constructor(kind: ChatConfigurationError['kind'], message: string) {
    super(message);
    this.kind = kind;
  }
}
export const chatObject = (value: unknown): Record<string, unknown> | null =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;

function fieldValue(document: unknown, field: typeof fields[number]): unknown {
  const group = chatObject(chatObject(document)?.[field.section]);
  if (!group) return undefined;
  if (field.wire !== field.field && Object.hasOwn(group, field.wire) && Object.hasOwn(group, field.field) && group[field.wire] !== group[field.field]) {
    throw new Error('Chat settings contain conflicting field values.');
  }
  return Object.hasOwn(group, field.wire) ? group[field.wire] : group[field.field];
}

function validField(key: keyof ChatPreferences, value: unknown): boolean {
  if (key === 'titleInterval') return typeof value === 'number' && Number.isSafeInteger(value) && value >= 1;
  if (key === 'agentId') return value === null || typeof value === 'string' && value.length <= 255 && value.length > 0 && value.trim() === value;
  if (key === 'background') return typeof value === 'string';
  return typeof value === 'boolean';
}

export function chatDefaultAgentId(settings: unknown): string | null | undefined {
  const value = fieldValue(settings, defaultAgentField);
  if (value === undefined || value === null) return value;
  if (typeof value !== 'string' || !validField(defaultAgentField.key, value)) {
    throw new Error('The default chat agent could not be verified.');
  }
  return value;
}

export function chatShowsReasoning(settings: unknown): boolean {
  const general = chatObject(chatObject(settings)?.general);
  return [general?.showReasoning, general?.show_reasoning].every(value => value === undefined || value === true);
}

export function parseChatPreferences(document: unknown): ChatPreferences {
  return Object.fromEntries(fields.map(field => {
    const value = fieldValue(document, field);
    if (!validField(field.key, value)) throw new Error('Chat settings could not be verified.');
    return [field.key, value];
  })) as ChatPreferences;
}

export function chatTitleInterval(value: string): number | null {
  const number = Number(value);
  return /^\d+$/.test(value.trim()) && Number.isSafeInteger(number) && number >= 1 ? number : null;
}

export function chatPreferenceChanges(before: ChatPreferences, draft: ChatPreferences): Partial<ChatPreferences> {
  return Object.fromEntries(fields.filter(({ key }) => before[key] !== draft[key]).map(({ key }) => [key, draft[key]]));
}

export function chatPreferencePatch(changes: Partial<ChatPreferences>) {
  const patch: Record<string, Record<string, unknown>> = {};
  for (const [key, value] of Object.entries(changes)) {
    const field = fields.find(field => field.key === key);
    if (!field || !validField(field.key, value)) throw new Error('This chat setting cannot be saved.');
    (patch[field.section] ??= {})[field.field] = value;
  }
  return patch;
}

export function chatHelperValue(value: ChatHelperSettings, key: ChatHelper): string | null | undefined {
  return Object.hasOwn(value.assignments, key) ? value.assignments[key] : undefined;
}

export function chatHelperAssignments(value: ChatHelperSettings, key: ChatHelper, assignment: string | null | undefined) {
  const assignments = { ...value.assignments };
  if (assignment === undefined) delete assignments[key];
  else assignments[key] = assignment;
  return assignments;
}

export function chatChangeMatches(snapshot: ChatConfigurationSnapshot, change: ChatConfigurationChange): boolean {
  if (change.area === 'preferences') return Object.entries(change.values).every(([key, value]) => snapshot.preferences[key as keyof ChatPreferences] === value);
  if (change.area === 'identity') return snapshot.identity?.id === change.id && snapshot.identity.override_display_name === change.value;
  return typeof snapshot.helpers === 'object' && chatHelperValue(snapshot.helpers, change.key) === change.value;
}

export function priorChatChange(snapshot: ChatConfigurationSnapshot, change: ChatConfigurationChange): ChatConfigurationChange | null {
  if (change.area === 'preferences') return { ...change, values: Object.fromEntries(Object.keys(change.values).map(key => [key, snapshot.preferences[key as keyof ChatPreferences]])) };
  if (change.area === 'identity') return snapshot.identity?.id === change.id ? { ...change, value: snapshot.identity.override_display_name } : null;
  return typeof snapshot.helpers === 'object' ? { ...change, value: chatHelperValue(snapshot.helpers, change.key) } : null;
}

function hierarchyValue(key: string, value: unknown): string {
  if (typeof value === 'boolean') return value ? 'On' : 'Off';
  if (key === 'background') return chatBackgrounds.find(preset => preset.css === value)?.label ?? 'Custom background';
  return value === null ? 'No agent selected' : String(value);
}

function verifiedHierarchySettings(context: WorkspaceContext, result: EffectiveConfig, selectedFields: readonly (typeof fields[number])[]) {
  const path = context.path?.path ?? [];
  if (result.provider_id !== context.provider.provider_id || result.path.length !== path.length || result.path.some((ref, index) => !sameRef(ref, path[index]))) {
    throw new Error('The returned Chat Configuration scope does not match the selected workspace.');
  }
  const scopedSources = new Map<number, unknown>();
  for (const source of result.sources) {
    if (source.source_type !== 'override') continue;
    const ref: ScopeRef = { provider: source.provider ?? '', scope_type: source.scope_type ?? '', scope_id: source.scope_id ?? '' };
    const index = path.findIndex(segment => sameRef(ref, segment));
    if (index < 0 || scopedSources.has(index)) throw new Error('Chat Configuration scope sources could not be verified.');
    scopedSources.set(index, source.document.settings);
  }
  return selectedFields.flatMap(field => {
    const value = fieldValue(result.config.settings, field);
    if (value === undefined) return [];
    const index = path.map((_, index) => fieldValue(scopedSources.get(index), field) !== undefined).lastIndexOf(true);
    const segment = context.path?.segments[index];
    if (!segment || !validField(field.key, value) || fieldValue(scopedSources.get(index), field) !== value) throw new Error('Chat settings inheritance could not be verified.');
    return [{ key: field.key, label: field.label, value, source: segment.display_name || segment.label, inherited: index < path.length - 1 }];
  });
}

export function chatHierarchySettings(context: WorkspaceContext, result: EffectiveConfig): ChatHierarchySetting[] {
  return verifiedHierarchySettings(context, result, fields).map(setting => ({
    ...setting, value: hierarchyValue(setting.key, setting.value),
  }));
}

export function scopedChatDefaultAgentId(context: WorkspaceContext, result: EffectiveConfig): string | null | undefined {
  const [setting] = verifiedHierarchySettings(context, result, [defaultAgentField]);
  return setting?.value as string | null | undefined;
}
