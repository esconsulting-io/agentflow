import { prepareSavedDatasetArtifact, sparklineChart } from '@es-agentflow/acorn-ui-elements';
import type {
  DatasetArtifactValue, ReportCardTableOptions, InlineTrend, StructuredContentBlock,
  TablerIconName, StructuredMetricData, StructuredMilestonesData, StructuredQuizData, StructuredWordCloudData,
} from '@es-agentflow/acorn-ui-elements';
import { artifactRecord, artifactRows, artifactText } from './chat-artifact-data.js';
import type { ChatArtifact } from './live-chat.js';

const strings = (value: unknown) => Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
const finite = (value: unknown) => typeof value === 'number' && Number.isFinite(value) ? value : null;
const numberLabel = new Intl.NumberFormat(undefined, { maximumFractionDigits: 4 });

export function combinedChart(id: string, data: Record<string, unknown>, title: string): DatasetArtifactValue {
  const categories = strings(data.categories);
  const input = artifactRows(data.series).filter(row => typeof row.name === 'string' && row.name.trim() && Array.isArray(row.data));
  const series = input.map(row => ({ key: row.name as string, label: row.name as string, kind: row.type }));
  let category = 'Category';
  for (let i = 2; series.some(item => item.label === category); i++) category = 'Category ' + i;
  const rows = categories.map((label, index) => Object.fromEntries([
    [category, label], ...input.map(item => [item.name, finite((item.data as unknown[])[index])]),
  ]));
  const stacked = data.stacked === true && series.every(item => item.kind === 'bar' &&
    rows.every(row => row[item.key] !== null && row[item.key] >= 0));
  return prepareSavedDatasetArtifact(id, series.some(item => item.kind === 'bar') ? 'bar_chart' : 'line_chart', {
    tableOptions: data.tableOptions as ReportCardTableOptions | undefined,
    title: artifactText(data.title) ?? title, label_key: category, y_label: artifactText(data.unit), series, stacked,
    dataset: {
      columns: [{ name: category, label: category }, ...series.map(item => ({ name: item.label, type_family: 'numeric' }))],
      rows, total_rows: rows.length, truncated: false,
    },
  });
}

export function inlineTrend(source: ChatArtifact): InlineTrend | undefined {
  const data = artifactRecord(source.content);
  if (source.type !== 'sparkline' || data.variant !== 'inline' || source.generating) return;
  const { title, values } = data;
  if (typeof title !== 'string' || !title.trim() || !Array.isArray(values) ||
      values.length < 2 || !values.every(Number.isFinite)) return;
  return { title, values };
}

const timelineIcons = new Map<string, TablerIconName>([
  ['calendar', 'calendar'], ['flag', 'flag'], ['check_circle', 'circle-check'], ['progress-circle-3-of-4', 'loader-2'],
  ['clock', 'clock'], ['warning', 'alert-triangle'], ['bolt', 'bolt'], ['email', 'mail'], ['phone', 'phone'],
  ['document_text', 'file-text'], ['building_office', 'building'], ['user', 'user'], ['group', 'users'],
  ['map_pin', 'map-pin'], ['globe_alt', 'world'], ['code_bracket', 'code'], ['currency_dollar', 'currency-dollar'],
  ['presentation_chart_bar', 'presentation'], ['sparkles', 'sparkles'], ['chat', 'message'], ['beaker', 'flask'],
  ['play', 'player-play'], ['pause', 'player-pause'], ['lock', 'lock'], ['link', 'link'],
]);
const progressIcons = { completed: 'circle-check', current: 'loader-2', upcoming: 'clock', error: 'alert-triangle' } as const;

function milestones(data: Record<string, unknown>, title: string): StructuredMilestonesData {
  return { label: title, items: artifactRows(data.items).flatMap((row, index) => {
    const label = artifactText(row.title);
    const status = row.status ?? null;
    if (status !== null && status !== 'completed' && status !== 'current' && status !== 'upcoming' && status !== 'error') {
      throw new TypeError('Unknown timeline status.');
    }
    const icon = row.icon == null ? (status ? progressIcons[status] : 'calendar') : timelineIcons.get(artifactText(row.icon) ?? '');
    if (!icon) throw new TypeError('Unknown timeline icon.');
    return label?.trim() ? [{
      id: String(index), title: label, date: artifactText(row.date), description: artifactText(row.description),
      tags: strings(row.tags), status, icon,
    }] : [];
  }) };
}

function quizChoices(labels: unknown) {
  if (!Array.isArray(labels) || labels.some(label => typeof label !== 'string' || !label.trim()))
    throw new TypeError('Invalid quiz choices.');
  return labels.map((label: string, index) => ({ id: String(index), label }));
}

function quiz(data: Record<string, unknown>, title: string): StructuredQuizData {
  return { label: title, title: artifactText(data.title), description: artifactText(data.description),
    questions: artifactRows(data.questions).map((row, index): StructuredQuizData['questions'][number] => {
      const question = artifactText(row.question);
      if (!question?.trim()) throw new TypeError('Missing quiz question.');
      const base = { id: String(index), question, explanation: artifactText(row.explanation) };
      const { type, correct } = row;
      if (type === 'true_false' && typeof correct === 'boolean') {
        return { ...base, options: quizChoices(['True', 'False']), correctOptionId: correct ? '0' : '1' };
      }
      if ((type === 'fill_blank' || type === 'short_answer') && typeof correct === 'string')
        return { ...base, type, answer: correct };
      if (type === 'numeric' && typeof correct === 'number') return { ...base, type, answer: correct };
      const options = quizChoices(row.options);
      if ((type === undefined || type === 'single_choice') && Number.isInteger(correct))
        return { ...base, options, correctOptionId: String(correct) };
      if (Array.isArray(correct) && correct.every(Number.isInteger)) {
        const correctOptionIds = correct.map(String);
        if (type === 'matching') return { ...base, type, options, matches: quizChoices(row.matches), correctOptionIds };
        if (type === 'multiple_select' || type === 'ordering') return { ...base, type, options, correctOptionIds };
      }
      throw new TypeError('Invalid quiz answer key.');
    }),
  };
}

export function metrics(data: Record<string, unknown>, title: string): StructuredMetricData {
  return { label: title, items: artifactRows(data.kpis).flatMap((row, index) => {
    const name = artifactText(row.title);
    const value = finite(row.value), change = finite(row.change), target = finite(row.target);
    const trend = row.trend;
    const unit = artifactText(row.unit)?.trim();
    const currency = unit && /^\p{Sc}$/u.test(unit);
    const format = (amount: number) => {
      const label = numberLabel.format(amount);
      if (currency) return label.replace(/\d/u, digit => unit + digit);
      return unit === '%' ? label + '%' : label;
    };
    const suffix = currency || unit === '%' || unit?.toLowerCase() === name?.trim().toLowerCase() ? undefined : unit;
    return name?.trim() ? [{
      id: String(index), title: name, value: value === null ? null : format(value),
      unit: suffix, description: artifactText(row.description),
      change: change === null ? undefined : { label: (change > 0 ? '+' : '') + numberLabel.format(change) + '%', period: artifactText(row.period) },
      trend: trend === 'up' || trend === 'down' || trend === 'stable' ? trend : undefined,
      target: target !== null ? {
        label: format(target) + (suffix ? ' ' + suffix : ''),
        percentage: value !== null && target > 0 ? Math.max(0, Math.min(100, 100 * value / target)) : null,
      } : undefined,
    }] : [];
  }) };
}

function cloud(data: Record<string, unknown>, title: string): StructuredWordCloudData {
  const scheme = data.colorScheme;
  return { label: title, title: artifactText(data.title), description: artifactText(data.description),
    showLegend: data.showLegend !== false,
    colorScheme: scheme === 'blue' || scheme === 'sentiment' || scheme === 'category' ? scheme : 'rainbow',
    words: artifactRows(data.words).flatMap((row, index) => {
      const text = artifactText(row.text);
      return text?.trim() ? [{
        id: String(index), text, weight: finite(row.weight) ?? undefined,
        color: artifactText(row.color), category: artifactText(row.category),
      }] : [];
    }),
  };
}

export function visualArtifactBlocks(source: ChatArtifact): readonly StructuredContentBlock[] | undefined {
  const data = artifactRecord(source.content), title = source.title;
  const block = (type: string, value: unknown): readonly StructuredContentBlock[] => [{
    id: source.id, state: 'ready', content: { type, data: value },
  }];
  switch (source.type) {
    case 'sparkline': return block('chart', sparklineChart(title, Array.isArray(data.values) ? data.values.map(finite) : []));
    case 'timeline': return block('milestones', milestones(data, title));
    case 'quiz': return block('quiz', quiz(data, title));
    case 'kpi_card': return block('metrics', metrics(data, title));
    case 'word_cloud': return block('word-cloud', cloud(data, title));
    case 'youtube_video': return block('youtube-video', {
      title, videoId: artifactText(data.videoId) ?? '', channel: artifactText(data.channel), thumbnail: artifactText(data.thumbnail),
    });
  }
}
