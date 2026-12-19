import type { UsageComparison } from '@es-agentflow/sdk';

type WireRow = Record<string, unknown>;
type TokenValues = Record<string, number>;
type DailyBucket = { rows: WireRow[]; noActivity: boolean };

export const cacheSeries = [
  { id: 'uncached', label: 'Uncached' },
  { id: 'writes', label: 'Cache writes' },
  { id: 'reads', label: 'Cache reads' },
];

export const tokenSeries = [
  { id: 'prompt', label: 'Prompt' },
  { id: 'reasoning', label: 'Reasoning' },
  { id: 'completion', label: 'Completion' },
];

export type CostCachingModel = {
  key: string;
  provider: string;
  model: string;
  hitRate: number | null;
  cost: number | null;
  exactCost: string | null;
  calls: number | null;
  input: number | null;
  uncached: number | null;
  reads: number | null;
  writes: number | null;
  reasoning: number | null;
  output: number | null;
};

export type CostCachingTrend =
  | { state: 'ready'; days: { date: string; values: TokenValues }[] }
  | { state: 'empty' | 'unavailable' };

export type CostCachingData = {
  empty: boolean;
  models: CostCachingModel[];
  modelsIncomplete: boolean;
  hitRate: number | null;
  changePoints: number | null;
  cacheTrend: CostCachingTrend;
  tokenTrend: CostCachingTrend;
};

function count(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function money(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function decimal(value: unknown): string | null {
  return typeof value === 'string' && /^-?\d+(?:\.\d+)?$/.test(value) && Number.isFinite(Number(value))
    ? value
    : null;
}

const decimalFormat = new Intl.NumberFormat('en-US', { useGrouping: false, maximumSignificantDigits: 21 });

export function compareCachingCosts(a: CostCachingModel, b: CostCachingModel): number {
  const left = a.exactCost ?? (a.cost === null ? null : decimalFormat.format(a.cost));
  const right = b.exactCost ?? (b.cost === null ? null : decimalFormat.format(b.cost));
  if (left === null || right === null) return Number(left !== null) - Number(right !== null);
  const sign = Number(left.startsWith('-')) - Number(right.startsWith('-'));
  if (sign) return -sign;

  const [leftWhole, leftFraction = ''] = left.replace(/^-?0*(?=\d)/, '').split('.');
  const [rightWhole, rightFraction = ''] = right.replace(/^-?0*(?=\d)/, '').split('.');
  const length = Math.max(leftFraction.length, rightFraction.length);
  const leftDigits = leftWhole!.padStart(rightWhole!.length, '0') + leftFraction.padEnd(length, '0');
  const rightDigits = rightWhole!.padStart(leftWhole!.length, '0') + rightFraction.padEnd(length, '0');
  const order = Number(leftDigits > rightDigits) - Number(leftDigits < rightDigits);
  return left.startsWith('-') ? -order : order;
}

function dateKey(value: unknown): string | null {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const timestamp = Date.parse(value);
  return Number.isFinite(timestamp) && new Date(timestamp).toISOString().startsWith(value) ? value : null;
}

function modelRow(row: WireRow): CostCachingModel | null {
  const { provider, model } = row;
  if (typeof provider !== 'string' || !provider.trim() || typeof model !== 'string' || !model.trim()) return null;
  const input = count(row.input_tokens);
  const output = count(row.output_tokens);
  const reasoning = count(row.reasoning_tokens);
  const reads = count(row.cached_tokens);
  const rate = row.cache_hit_rate;
  return {
    key: JSON.stringify([provider, model]), provider, model,
    hitRate: input && typeof rate === 'number' && rate >= 0 && rate <= 1
      && (reads === null || reads <= input && Math.abs(rate - reads / input) <= Number.EPSILON) ? rate : null,
    cost: money(row.cost_usd), exactCost: decimal(row.cost_usd_exact),
    calls: count(row.requests), input, output,
    uncached: count(row.uncached_input_tokens), reads, writes: count(row.cache_write_tokens),
    reasoning: reasoning !== null && output !== null && reasoning <= output ? reasoning : null,
  };
}

function cacheValues(row: WireRow): TokenValues | null {
  const input = count(row.input_tokens);
  const uncached = count(row.uncached_input_tokens), writes = count(row.cache_write_tokens), reads = count(row.cached_tokens);
  return input !== null && uncached !== null && writes !== null && reads !== null && uncached + writes + reads === input
    ? { uncached, writes, reads }
    : null;
}

function tokenValues(row: WireRow): TokenValues | null {
  const prompt = count(row.input_tokens), output = count(row.output_tokens), reasoning = count(row.reasoning_tokens);
  return prompt !== null && output !== null && reasoning !== null && reasoning <= output
    ? { prompt, reasoning, completion: output - reasoning }
    : null;
}

function sumValues(rows: WireRow[], measure: (row: WireRow) => TokenValues | null, zero: TokenValues): TokenValues | null {
  const totals = { ...zero };
  for (const row of rows) {
    const values = measure(row);
    if (!values) return null;
    for (const [key, value] of Object.entries(values)) totals[key] = totals[key]! + value;
  }
  return totals;
}

function trend(
  dates: Map<string, DailyBucket> | null, rangeRows: WireRow[] | null,
  measure: (row: WireRow) => TokenValues | null, series: { id: string }[],
): CostCachingTrend {
  if (!dates?.size) return { state: 'unavailable' };
  const zero = Object.fromEntries(series.map(({ id }) => [id, 0]));
  const expected = rangeRows && sumValues(rangeRows, measure, zero);
  const totals = { ...zero };
  const days = [];
  for (const [date, { rows, noActivity }] of dates) {
    if (!expected && !rows.length && !noActivity) return { state: 'unavailable' };
    const values = sumValues(rows, measure, zero);
    if (!values) return { state: 'unavailable' };
    for (const [id, value] of Object.entries(values)) totals[id] = totals[id]! + value;
    days.push({ date, values });
  }
  if (expected && Object.keys(zero).some(id => totals[id] !== expected[id])) return { state: 'unavailable' };
  return Object.values(totals).some(Boolean) ? { state: 'ready', days } : { state: 'empty' };
}

function dailyBuckets(days: WireRow[], dailyModels: WireRow[]): Map<string, DailyBucket> | null {
  const dates = new Map<string, DailyBucket>();
  for (const day of days) {
    const date = dateKey(day.date);
    if (!date || dates.has(date)) return null;
    const noActivity = day.requests === 0 && day.input_tokens === 0 && day.output_tokens === 0;
    dates.set(date, { rows: [], noActivity });
  }
  for (const row of dailyModels) {
    if (row.is_embedding === true) continue;
    const date = dateKey(row.date);
    const bucket = date && dates.get(date);
    if (row.is_embedding !== false || !bucket) return null;
    bucket.rows.push(row);
  }
  return new Map([...dates].sort(([a], [b]) => a.localeCompare(b)));
}

function rows(value: unknown): WireRow[] | null {
  return Array.isArray(value) && value.every(row => row && typeof row === 'object' && !Array.isArray(row))
    ? value as WireRow[]
    : null;
}

function countersAgree(models: WireRow[] | null, totals: WireRow, fields: string[]): boolean {
  return models === null || fields.every(field => {
    const total = count(totals[field]);
    if (total === null) return true;
    const values = models.map(model => count(model[field]));
    return values.some(value => value === null)
      || values.reduce<number>((sum, value) => sum + (value ?? 0), 0) === total;
  });
}

export function costCachingData(
  wire: WireRow,
  comparison: Pick<UsageComparison, 'previous_since' | 'previous_until' | 'cache_hit_rate_change_pp'> | null | undefined,
): CostCachingData {
  const rawModels = rows(wire.by_model);
  const llm = rawModels?.filter(row => row.is_embedding === false) ?? [];
  const models = llm.map(modelRow).filter(row => row !== null);
  const unknownModels = rawModels?.some(row => typeof row.is_embedding !== 'boolean') ?? true;
  const totals = wire.totals as WireRow;
  const requests = count(totals.requests);
  const embeddings = count(totals.embedding_requests);
  const dailyModels = rows(wire.by_day_model);
  const reportedCalls = rawModels?.map(row => count(row.requests));
  const completeModels = !unknownModels && reportedCalls?.every(value => value !== null)
    && reportedCalls.reduce((total, value) => total + value, 0) === requests;
  const cacheRateAgrees = countersAgree(rawModels, totals, ['input_tokens', 'cached_tokens']);
  const cacheChartAgrees = cacheRateAgrees && countersAgree(rawModels, totals, ['cache_write_tokens']);
  const tokenChartAgrees = countersAgree(rawModels, totals, ['input_tokens', 'output_tokens', 'reasoning_tokens']);
  const noUsage = requests === 0 && totals.input_tokens === 0 && totals.output_tokens === 0
    && (!rawModels?.length || completeModels) && cacheChartAgrees && tokenChartAgrees;
  const embeddingsOnly = Boolean((completeModels || requests === embeddings) && requests);
  const empty = !llm.length && !dailyModels?.length && (noUsage || embeddingsOnly);
  const modelCoverage = completeModels && llm.length > 0;
  const hasRates = modelCoverage && cacheRateAgrees && llm.every(row => {
    const input = count(row.input_tokens), reads = count(row.cached_tokens);
    return input !== null && reads !== null && reads <= input;
  });
  const input = hasRates ? llm.reduce((total, row) => total + Number(row.input_tokens), 0) : 0;
  const reads = hasRates ? llm.reduce((total, row) => total + Number(row.cached_tokens), 0) : 0;
  const hitRate = input > 0 && reads <= input ? reads / input : null;
  const days = rows(wire.by_day);
  const dates = days && dailyModels?.length ? dailyBuckets(days, dailyModels) : null;

  return {
    empty, models,
    modelsIncomplete: !empty && (!modelCoverage || !cacheChartAgrees || !tokenChartAgrees || models.length !== llm.length),
    hitRate,
    changePoints: wire.range !== 'all' && hitRate !== null && comparison?.previous_since && comparison.previous_until
      ? comparison.cache_hit_rate_change_pp
      : null,
    cacheTrend: empty ? { state: 'empty' }
      : cacheChartAgrees ? trend(dates, modelCoverage ? llm : null, cacheValues, cacheSeries) : { state: 'unavailable' },
    tokenTrend: empty ? { state: 'empty' }
      : tokenChartAgrees ? trend(dates, modelCoverage ? llm : null, tokenValues, tokenSeries) : { state: 'unavailable' },
  };
}
