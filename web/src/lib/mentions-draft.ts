import type { MentionTypeDetail } from './mentions-repository.ts';

export const mentionIcons = [
  ['keyword-tag', 'Tag'], ['database', 'Database'], ['file', 'Document'], ['building', 'Company'],
  ['dollar', 'Revenue'], ['user', 'Person'], ['calendar', 'Calendar'], ['mail', 'Email'],
  ['lock', 'Private'], ['message', 'Conversation'], ['users', 'Group'], ['task', 'Task'], ['chart', 'Metric'], ['tag', 'Label'],
].map(([value, label]) => ({ value: value!, label: label! }));
export const mentionColors = ['gray', 'blue', 'green', 'purple', 'red', 'amber'].map(value => ({ value, label: value[0]!.toUpperCase() + value.slice(1) }));
export interface MentionChoice { id: string; name: string; subtitle: string }
export interface MentionDraft {
  key: string; label: string; description: string; trigger: string; icon: string; iconColor: string;
  enabled: boolean; providerKey: string; sourceConfig: Record<string, unknown>; sourceConfigAvailable: boolean;
  displayConfig: Record<string, unknown>; hoverConfig: Record<string, unknown>; enrichmentConfig: Record<string, unknown>;
  drawerConfig: Record<string, unknown>; drawerEdited: boolean; clickAction: 'none' | 'url_template'; clickUrlTemplate: string;
  choices: MentionChoice[];
}
export const createMentionChoice = (): MentionChoice => ({ id: crypto.randomUUID(), name: '', subtitle: '' });
export const isStaticMentionDraft = (draft: MentionDraft) => !draft.providerKey.trim() || draft.providerKey === 'static';
export function buildNewMentionDraft(): MentionDraft {
  return { key:'',label:'',description:'',trigger:'@',icon:'keyword-tag',iconColor:'gray',enabled:true,providerKey:'static',
    sourceConfig:{},sourceConfigAvailable:true,displayConfig:{},hoverConfig:{},enrichmentConfig:{},drawerConfig:{kind:'none'},
    drawerEdited:false,clickAction:'none',clickUrlTemplate:'',choices:[createMentionChoice()] };
}
export function buildMentionDraft(record: MentionTypeDetail): MentionDraft {
  const options = Array.isArray(record.sourceConfig.options) ? record.sourceConfig.options : [];
  const used = new Set<string>();
  const choices = options.flatMap(value => {
    if (!value || typeof value !== 'object' || Array.isArray(value) || typeof value.name !== 'string') return [];
    const id = typeof value.id === 'string' && value.id && !used.has(value.id) ? value.id : crypto.randomUUID();
    used.add(id); return [{ id, name: value.name, subtitle: typeof value.subtitle === 'string' ? value.subtitle : '' }];
  });
  const kind = record.drawerConfig.kind ?? record.drawerConfig.type;
  return { key: record.key, label: record.label, description: record.description, trigger: record.trigger, icon: record.icon,
    iconColor: record.iconColor, enabled: record.enabled, providerKey: record.providerKey,
    sourceConfig: structuredClone(record.sourceConfig), sourceConfigAvailable: record.sourceConfigAvailable,
    displayConfig: structuredClone(record.displayConfig), hoverConfig: structuredClone(record.hoverConfig), enrichmentConfig: structuredClone(record.enrichmentConfig),
    drawerConfig: structuredClone(record.drawerConfig), drawerEdited: false,
    clickAction: kind === 'url_template' ? 'url_template' : 'none',
    clickUrlTemplate: typeof record.drawerConfig.url_template === 'string' ? record.drawerConfig.url_template : '',
    choices: choices.length ? choices : [createMentionChoice()] };
}
export function mentionChoiceErrors(choice: MentionChoice): { name?: string; subtitle?: string } {
  if (!choice.name && !choice.subtitle) return {};
  return { ...(!choice.name || choice.name !== choice.name.trim() ? { name: 'Enter a choice name without leading or trailing spaces.' } : {}),
    ...(choice.subtitle !== choice.subtitle.trim() ? { subtitle: 'Remove leading or trailing spaces from the secondary text.' } : {}) };
}
export function mentionDraftErrors(draft: MentionDraft): Record<string, string> {
  const errors: Record<string, string> = {};
  if (!draft.label || draft.label !== draft.label.trim()) errors.label = 'Enter a name without leading or trailing spaces.';
  if (!/^[a-z][a-z0-9_]*$/.test(draft.key.trim())) errors.key = 'The identifier must start with a lowercase letter and use lowercase letters, numbers or underscores.';
  if (!['@', '#', '/'].includes(draft.trigger)) errors.trigger = 'Choose @, # or /.';
  if (draft.clickAction === 'url_template' && !/^(https:\/\/|\/)/.test(draft.clickUrlTemplate.trim())) errors.link = 'Start the link with https:// or /.';
  if (!draft.sourceConfigAvailable) errors.source = 'The complete saved configuration is unavailable. Reload details before editing.';
  if (isStaticMentionDraft(draft)) {
    for (const choice of draft.choices) for (const [field, message] of Object.entries(mentionChoiceErrors(choice))) errors[`choice:${choice.id}:${field}`] = message;
    if (!draft.choices.some(choice => choice.name.trim() && !Object.keys(mentionChoiceErrors(choice)).length)) errors.choices = 'Enter at least one valid choice.';
  }
  return errors;
}
export function mentionDrawerConfig(draft: MentionDraft): Record<string, unknown> {
  const savedKind = draft.drawerConfig.kind ?? draft.drawerConfig.type;
  const restored = savedKind === draft.clickAction && (savedKind === 'none' || draft.clickUrlTemplate === draft.drawerConfig.url_template);
  return !draft.drawerEdited || restored ? structuredClone(draft.drawerConfig) : draft.clickAction === 'url_template'
    ? { kind: 'url_template', url_template: draft.clickUrlTemplate.trim() } : { kind: 'none' };
}
export function buildMentionSaveInput(draft: MentionDraft) {
  if (Object.keys(mentionDraftErrors(draft)).length) throw new Error('Correct the mention draft before saving.');
  return { label: draft.label, description: draft.description.trim(), trigger: draft.trigger as '@' | '#' | '/', icon: draft.icon.trim() || 'keyword-tag',
    icon_color: draft.iconColor.trim() || 'gray', provider_key: isStaticMentionDraft(draft) ? 'static' : draft.providerKey.trim(),
    source_config: isStaticMentionDraft(draft) ? { ...structuredClone(draft.sourceConfig), options: draft.choices.filter(choice => choice.name).map(choice => ({ id: choice.id, name: choice.name, ...(choice.subtitle ? { subtitle: choice.subtitle } : {}) })) } : structuredClone(draft.sourceConfig),
    display_config: structuredClone(draft.displayConfig), hover_config: structuredClone(draft.hoverConfig), enrichment_config: structuredClone(draft.enrichmentConfig), drawer_config: mentionDrawerConfig(draft) };
}
export function mentionDraftDirty(draft: MentionDraft, baseline: MentionDraft): boolean {
  const comparable = (value: MentionDraft) => ({ ...value, drawerConfig: mentionDrawerConfig(value), drawerEdited: undefined, clickUrlTemplate: value.clickAction === 'url_template' ? value.clickUrlTemplate : '' });
  return JSON.stringify(comparable(draft)) !== JSON.stringify(comparable(baseline));
}
export function buildMentionCreateInput(draft: MentionDraft) {
  if (!isStaticMentionDraft(draft)) throw new Error('Only manual choices can be created here.');
  return { ...buildMentionSaveInput(draft), key:draft.key.trim(), provider_key:'static', is_enabled:draft.enabled };
}
export function moveMentionChoice(choices: readonly MentionChoice[], id: string, offset: -1 | 1): MentionChoice[] {
  const next = [...choices], index = next.findIndex(choice => choice.id === id), target = index + offset;
  if (index < 0 || target < 0 || target >= next.length) return next;
  const [choice] = next.splice(index, 1); next.splice(target, 0, choice!); return next;
}
