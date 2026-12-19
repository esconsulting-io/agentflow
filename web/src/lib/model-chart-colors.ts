import type { ChartLegendItem } from '@esconsulting-io/acorn-ui-vue';

type ModelIdentity = { provider?: string | null; model?: string | null };
type ModelLegendEntry = { id: string; label: string; providerGroup?: string };

const providers = new Map([
  ['openrouter', { label: 'OpenRouter', category: 'violet' }],
  ['openai', { label: 'OpenAI', category: 'aqua' }],
  ['anthropic', { label: 'Anthropic', category: 'coral' }],
  ['google', { label: 'Google', category: 'amber' }],
  ['xai', { label: 'xAI', category: 'sky' }],
  ['bedrock', { label: 'Amazon Bedrock', category: 'green' }],
  ['azure', { label: 'Azure OpenAI', category: 'berry' }],
]);

const providerAliases = new Map([
  ['gemini', 'google'], ['googlegemini', 'google'], ['vertexai', 'google'],
  ['openaiapi', 'openai'], ['azureopenai', 'azure'],
  ['aws', 'bedrock'], ['awsbedrock', 'bedrock'], ['amazonbedrock', 'bedrock'],
]);
const fallbackCategories = ['orange', 'teal', 'orchid', 'rose'] as const;
const categoryPaint = (category: string) => `var(--acorn-chart-category-${category})`;
const shades = [
  '',
  'var(--acorn-app-foreground) 29%',
  'var(--acorn-app-surface-background) 21%',
  'var(--acorn-app-foreground) 45%',
  'var(--acorn-app-surface-background) 34%',
];

export const otherModelColor = 'var(--acorn-chart-axis-color)';

function hash(value: string) {
  return [...value].reduce((result, char) => Math.imul(result ^ char.charCodeAt(0), 16777619), 2166136261) >>> 0;
}

export function modelProviderStyle({ provider, model }: ModelIdentity) {
  const id = model?.trim().toLowerCase() ?? '';
  const explicit = provider?.trim() || (id.includes('/') ? id.split('/')[0] : '');
  const inferred = /^(gpt-|o\d(?:-|$))/.test(id) ? 'openai'
    : id.startsWith('claude-') ? 'anthropic'
    : id.startsWith('gemini-') ? 'google'
    : id.startsWith('grok-') ? 'xai'
    : '';
  const name = (explicit || inferred).toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
  const key = providerAliases.get(name) ?? name;
  const known = providers.get(key);
  const category = known?.category ?? fallbackCategories[hash(key) % fallbackCategories.length];
  return {
    key,
    label: known?.label ?? (explicit || 'Unknown'),
    paint: categoryPaint(category),
  };
}

export function groupChartModels<T extends ModelIdentity>(models: readonly T[]): (T & { providerGroup: string })[] {
  const groups = new Map<string, (T & { providerGroup: string })[]>();
  for (const model of models) {
    const { key, label } = modelProviderStyle(model);
    const group = groups.get(key) ?? [];
    group.push({ ...model, providerGroup: group[0]?.providerGroup ?? label });
    groups.set(key, group);
  }
  return [...groups.values()].flat();
}

export function modelChartLegend(entries: readonly ModelLegendEntry[], target: 'row' | 'series'): ChartLegendItem[] {
  return entries.map(({ id, label, providerGroup }) => ({
    id,
    label,
    group: providerGroup,
    targets: [target === 'row' ? { kind: 'row', rowId: id } : { kind: 'series', seriesId: id }],
  }));
}

export function modelChartColors(models: readonly (ModelIdentity & { id: string })[]) {
  const colors = new Map<string, string>();
  const usedByFamily = new Map<string, Set<number>>();
  const familySizes = new Map<string, number>();
  const styles = models.map(modelProviderStyle);
  const familyByProvider = new Map<string, string>();
  const taken = new Set<string>();
  const collisions = new Map<string, string>();
  for (const { key, paint } of [...styles].sort((a, b) => a.key.localeCompare(b.key, 'en'))) {
    if (familyByProvider.has(key)) continue;
    if (taken.has(paint)) {
      collisions.set(key, paint);
    } else {
      familyByProvider.set(key, paint);
      taken.add(paint);
    }
  }
  const available = fallbackCategories.map(categoryPaint).filter(paint => !taken.has(paint));
  for (const [key, preferred] of collisions) familyByProvider.set(key, available.shift() ?? preferred);

  const identities = models.map((model, index) => {
    const provider = styles[index];
    const paint = familyByProvider.get(provider.key) ?? provider.paint;
    familySizes.set(paint, (familySizes.get(paint) ?? 0) + 1);
    return { id: model.id, name: model.model?.trim().toLowerCase() || model.id, paint };
  });
  identities.sort((a, b) => a.name.localeCompare(b.name, 'en') || a.id.localeCompare(b.id, 'en'));
  for (const model of identities) {
    const { paint } = model;
    const used = usedByFamily.get(paint) ?? new Set<number>();
    const preferred = familySizes.get(paint) === 1 ? 0 : hash(model.name) % shades.length;
    const slot = shades.map((_, offset) => (preferred + offset) % shades.length)
      .find(candidate => !used.has(candidate)) ?? used.size;
    used.add(slot);
    usedByFamily.set(paint, used);
    const mix = shades[slot] ?? `var(--acorn-app-foreground) ${64 + 24 * (1 - 0.8 ** (slot - shades.length))}%`;
    colors.set(model.id, mix ? `color-mix(in srgb, ${paint}, ${mix})` : paint);
  }
  return colors;
}
