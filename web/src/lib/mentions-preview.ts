import type { MentionProvider, MentionTypeDetail } from './mentions-repository.ts';

export interface MentionHoverPreview {
  kind: string; title: string; sourceName: string; description?: string; secondaryMeta?: string; targetUrl?: string; iconUrl?: string;
  detailRows?: { label: string; value: string }[]; badges?: { label: string; tone: 'success' | 'neutral' }[];
}
function object(value: unknown): value is Record<string, unknown> { return Boolean(value && typeof value === 'object' && !Array.isArray(value)); }
function text(value: unknown): string | undefined { return typeof value === 'string' && value.trim() ? value.trim() : undefined; }
function value(row: Record<string, unknown>, ...keys: string[]) { for (const key of keys) if (Object.hasOwn(row, key)) return row[key]; }
function meaningful(value: unknown): boolean { return Array.isArray(value) ? value.length > 0 : object(value) ? Object.values(value).some(meaningful) : value !== undefined && value !== null && value !== ''; }
function label(value: string) { const result = value.trim().replace(/[_-]+/g, ' '); return result ? result.charAt(0).toUpperCase() + result.slice(1) : ''; }
export function mentionSource(detail: MentionTypeDetail) { return detail.origin === 'user' || !detail.isSystem ? 'User' : 'System'; }
export function mentionSearchMode(detail: MentionTypeDetail, provider?: MentionProvider) {
  return Array.isArray(detail.sourceConfig.options) ? 'Static options' : Object.keys(detail.sourceConfig).length ? 'Custom source' : provider?.genericSearchAvailable === false ? 'Existing picker' : 'Provider search';
}
export function mentionDisplaySummary(detail: MentionTypeDetail) { return meaningful(detail.displayConfig) ? 'Custom rules' : 'Default'; }
export function mentionDrawerSummary(detail: MentionTypeDetail) { const kind = text(detail.drawerConfig.kind) ?? text(detail.drawerConfig.type) ?? 'none'; return kind === 'none' ? 'No drawer' : label(kind); }
export function mentionHydrationSummary(detail: MentionTypeDetail, providerLabel: string, provider?: MentionProvider) {
  return text(detail.enrichmentConfig.template) ? 'Custom template' : Object.keys(detail.enrichmentConfig).length ? 'Custom enrichment rules' : provider?.genericHydrationAvailable === false ? `${providerLabel} resolver` : 'Provider fields';
}
export function mentionSchemaFields(detail: MentionTypeDetail, provider?: MentionProvider) {
  const schema = provider?.configSchema, properties = object(schema?.properties) ? schema.properties : {};
  const required = new Set(Array.isArray(schema?.required) ? schema.required.filter(item => typeof item === 'string') : []);
  return Object.entries(properties).map(([key, item]) => {
    const field = object(item) ? item : {}, raw = detail.sourceConfig[key], isRequired = required.has(key);
    return { key, label: label(key), type: typeof field.type === 'string' ? field.type : 'any', required: isRequired,
      description: typeof field.description === 'string' ? field.description : '',
      value: raw === null || raw === undefined ? isRequired ? 'Required' : 'Not set' : typeof raw === 'object' ? JSON.stringify(raw) : String(raw) };
  });
}

const examples: Record<string, MentionHoverPreview> = {
  account: { kind: 'account', title: 'Acme Health', sourceName: 'Salesforce', description: 'Strategic renewal account with active expansion signals.', badges: [{ label: 'Customer success', tone: 'success' }], detailRows: [{ label: 'ARR', value: '$420,000' }, { label: 'Owner', value: 'Dana Lee' }, { label: 'Health', value: 'Strong' }] },
  contact: { kind: 'contact', title: 'Maya Chen', sourceName: 'Salesforce', description: 'VP Operations at Acme Health.', detailRows: [{ label: 'Account', value: 'Acme Health' }, { label: 'Email', value: 'maya.chen@acme.example' }, { label: 'Last touch', value: 'May 12, 2026' }] },
  opportunity: { kind: 'opportunity', title: 'Acme Health Renewal', sourceName: 'Salesforce', description: 'Renewal motion with procurement review in progress.', badges: [{ label: 'Commit', tone: 'success' }], detailRows: [{ label: 'Amount', value: '$180,000' }, { label: 'Stage', value: 'Procurement' }, { label: 'Close date', value: 'Jun 30, 2026' }] },
  meeting: { kind: 'meeting', title: 'Renewal planning sync', sourceName: 'Meeting', secondaryMeta: 'May 18, 2026 at 2:00 PM' },
  email: { kind: 'email', title: 'Renewal follow-up and next steps', sourceName: 'Email', description: 'Maya shared procurement timing and requested an updated quote.', secondaryMeta: 'maya.chen@acme.example' },
  file: { kind: 'file', title: 'Renewal Plan.pdf', sourceName: 'Attached File', description: 'Click to view document.' },
  knowledge_base: { kind: 'knowledge_base', title: 'Renewal playbook', sourceName: 'Knowledge Base', description: 'sales/renewals/playbook.md', secondaryMeta: 'Chunk 4' },
  web: { kind: 'web', title: 'Agentic workflow benchmarks for GTM teams', sourceName: 'Example Research', description: 'A web result with source, title, URL, and snippet displayed on hover.', secondaryMeta: 'example.com', targetUrl: 'https://example.com/research/agentic-workflows' },
};
export function mentionHoverPreview(detail: MentionTypeDetail): MentionHoverPreview | null {
  const cfg = detail.displayConfig.hover_preview;
  if (object(cfg) && Object.keys(cfg).length) {
    const rows = value(cfg, 'detailRows', 'detail_rows'), badges = value(cfg, 'badges');
    return { kind: text(value(cfg, 'kind', 'type')) ?? detail.key, title: text(cfg.title) ?? detail.label,
      sourceName: text(value(cfg, 'sourceName', 'source_name')) ?? (detail.provider || detail.providerKey || 'Source'),
      description: text(value(cfg, 'description', 'body', 'snippet')), secondaryMeta: text(value(cfg, 'secondaryMeta', 'secondary_meta')),
      targetUrl: text(value(cfg, 'targetUrl', 'target_url', 'url')), iconUrl: text(value(cfg, 'iconUrl', 'icon_url')),
      detailRows: Array.isArray(rows) ? rows.flatMap(row => object(row) && text(row.label) && text(row.value) ? [{ label: text(row.label)!, value: text(row.value)! }] : []) : [],
      badges: Array.isArray(badges) ? badges.flatMap(row => object(row) && text(row.label) ? [{ label: text(row.label)!, tone: row.tone === 'success' ? 'success' as const : 'neutral' as const }] : []) : [] };
  }
  const key = detail.key.toLowerCase(), known = key === 'email_thread' ? examples.email : examples[key];
  if (known) return structuredClone(known);
  const web = [detail.key, detail.provider, detail.providerKey, detail.refConfig.type, detail.drawerType, detail.drawerConfig.type]
    .some(item => typeof item === 'string' && item.toLowerCase().split(/[\s_-]+/).includes('web'));
  return web ? structuredClone(examples.web) : null;
}
export interface MentionPreview {
  name: string; optionId: string; type: string; typeId?: string; typeKey?: string; system?: string; hover: MentionHoverPreview | null;
}
export function mentionPreview(detail: MentionTypeDetail): MentionPreview {
  const hover = mentionHoverPreview(detail);
  return { name: hover?.title ?? detail.label, optionId: `preview_${detail.key}`, type: detail.key,
    typeId: detail.isSystem ? undefined : detail.id, typeKey: detail.isSystem ? undefined : detail.key,
    system: detail.isSystem ? undefined : 'dynamic', hover };
}
export function mentionPreviewUrl(url?: string) {
  if (!url) return undefined;
  if (/^https?:\/\//i.test(url) || url.startsWith('/') && !url.startsWith('//')) return url;
  return undefined;
}
