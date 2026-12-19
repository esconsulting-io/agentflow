import { tablerIconPath, tablerIconSource } from '@esconsulting-io/acorn-ui-elements';
import type { TablerIconName } from '@esconsulting-io/acorn-ui-vue';
import { appIcons, nativeAppIcon, type AppIconName } from './icons.ts';
import { appIconPaths, type AppSuppliedIconName } from './app-icon-paths.ts';
import { bundledIcon, iconColors } from './agent-icons.ts';

export interface RecordIconFields {
  icon?: string | null;
  iconDisplay?: string | null;
  iconUrl?: string | null;
  iconColor?: string | null;
}

export function sdkRecordIcon(record: { icon?: string | null; icon_display?: string | null; icon_url?: string | null; icon_color?: string | null }): RecordIconFields {
  return { icon: record.icon ?? null, iconDisplay: record.icon_display ?? null, iconUrl: record.icon_url ?? null, iconColor: record.icon_color ?? null };
}

const aliases: Readonly<Record<string, TablerIconName | AppSuppliedIconName>> = {
  'artificial-intelligence': 'brain', rectangle_group: 'hierarchy', light_bulb: 'bulb', document: 'file',
  exclamation_triangle: 'alert-triangle', arrow_path: 'refresh',
  bar_chart: 'chart-bar', bell_alert: 'bell', warning: 'alert-triangle', 'progress-circle-3-of-4': 'refresh',
  agent: 'robot', 'ai-sparkle': 'sparkles', brain: 'brain', chart: 'chart-bar', code: 'code',
  'knowledge-base': 'book', artifact: 'cube', shield: 'shield-check', workflow: 'hierarchy', zap: 'bolt',
  person: 'user', group: 'users', email: 'mail', chat: 'message-circle',
  keyword: 'hash', 'keyword-tag': 'tag', file: 'file-text', dollar: 'currency-dollar',
  task: 'checkbox', insights: 'bulb', kpi: 'chart-line', label: 'tag', 'label-3': 'tags',
  star_outline: 'star', contacts: 'address-book', event: 'calendar-event', clipboard_document_check: 'clipboard-check',
  'agentic-playbook': 'book', article: 'file-text', beaker: 'flask', building_office: 'building', business_center: 'building-store',
  calendar_days: 'calendar', calendar_month: 'calendar', event_available: 'calendar-event',
  chat_bubble_left_right: 'message-circle', chats: 'message', check_circle: 'circle-check', checklist: 'list-details',
  circle_stack: 'database', code_bracket: 'code', command_line: 'terminal', cpu_chip: 'cpu', currency_dollar: 'currency-dollar',
  description: 'file-text', document_magnifying_glass: 'file-search', document_text: 'file-text', error: 'alert-circle',
  film: 'video', globe_alt: 'world', list_bullet: 'list', magnifying_glass: 'search', map_pin: 'map-pin',
  mark_email_unread: 'mail', newspaper: 'news', paid: 'currency-dollar', pause: 'player-pause', pencil_square: 'pencil',
  play: 'player-play', 'plug-2': 'plug', plus_circle: 'plus', presentation_chart_bar: 'presentation',
  queue_list: 'list-details', save: 'device-floppy', sec_seal: 'shield-check', table_cells: 'table',
  user_circle: 'user', user_plus: 'user', view_column: 'layout-columns', 'waveform-lines': 'wave-sine',
  'web-crawl': 'world', wrench_screwdriver: 'tool', x_circle: 'circle-x',
};
const emoji = /^(?:\p{Regional_Indicator}{2}|[#*0-9]\ufe0f?\u20e3|(?=.*\p{Extended_Pictographic})[\p{Extended_Pictographic}\p{Emoji_Component}\u200d\ufe0f]+)$/u;

function imageUrl(value?: string | null): string | null {
  const text = value?.trim();
  if (!text) return null;
  if (text.startsWith('/') && !text.startsWith('//')) return text;
  try { return ['http:', 'https:'].includes(new URL(text).protocol) ? text : null; } catch { return null; }
}

function outline(value: string) {
  const name = aliases[value] ?? value;
  if (Object.hasOwn(appIconPaths, name)) return { name: name as AppSuppliedIconName };
  try { tablerIconPath(name as TablerIconName);return { name: name as TablerIconName }; } catch { return null; }
}

export function resolveRecordIcon(record: RecordIconFields, fallback: AppIconName = 'page.agents', failedImage?: string | null) {
  const url = imageUrl(record.iconUrl) ?? imageUrl(record.iconDisplay) ?? imageUrl(record.icon) ?? bundledIcon(record.iconDisplay) ?? bundledIcon(record.icon);
  if (url && url !== failedImage) return { kind: 'image' as const, url };
  for (const value of [record.iconDisplay, record.icon]) {
    const text = value?.trim();
    if (!text) continue;
    if (emoji.test(text)) return { kind: 'emoji' as const, text };
    const graphic = outline(text);
    if (graphic) return { kind: 'outline' as const, ...graphic };
  }
  return { kind: 'outline' as const, ...outline(appIcons[fallback])! };
}

export function recordIconSource(record: RecordIconFields) {
  const graphic = resolveRecordIcon(record);
  if (graphic.kind === 'emoji') return { kind: 'font' as const, className: 'record-icon-emoji', glyph: graphic.text };
  if (graphic.kind === 'image') return { kind: 'image' as const, src: graphic.url };
  try { return tablerIconSource(graphic.name as TablerIconName); } catch { return tablerIconSource('robot'); }
}

export function recordTablerIcon(record: RecordIconFields, fallback: AppIconName): TablerIconName {
  const graphic = resolveRecordIcon(record, fallback);
  if (graphic.kind === 'outline') {
    try { tablerIconPath(graphic.name as TablerIconName);return graphic.name as TablerIconName; } catch { return nativeAppIcon(fallback); }
  }
  return nativeAppIcon(fallback);
}

export function recordIconColor(color?: string | null): string | undefined {
  const value = color?.trim();
  if (!value) return undefined;
  if (['gray', 'blue', 'purple', 'amber', 'green', 'rose'].includes(value)) return `light-dark(var(--acorn-avatar-palette-light-${value}-foreground), var(--acorn-avatar-palette-dark-${value}-foreground))`;
  if (Object.hasOwn(iconColors, value)) return `light-dark(${iconColors[value]}, color-mix(in srgb, ${iconColors[value]}, white 28%))`;
  if (/^#(?:[\da-f]{3}|[\da-f]{6})$/i.test(value)) return value;
  return undefined;
}
