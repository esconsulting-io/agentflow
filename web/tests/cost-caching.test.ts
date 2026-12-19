import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { parseCostSummary } from '../src/lib/cost.ts';
import { compareCachingCosts } from '../src/lib/cost-caching.ts';
import { createDemoCostRepository } from '../src/lib/demo-cost-repository.ts';
import { defaultDemoContext } from '../src/lib/demo-scope-directory.ts';
import { costApi } from './fixtures/cost-api.ts';
import { cachingSummary } from './fixtures/cost-caching-api.ts';

const fixture = () => cachingSummary(costApi().records.summary);

test('Cost Caching uses weighted LLM input, keeps zero UTC dates and partitions cache and reasoning without double counting', () => {
  const { caching } = parseCostSummary(fixture());
  assert.equal(caching.hitRate, 0.17);
  assert.equal(caching.changePoints, 5);
  assert.deepEqual(caching.models.map(row => [row.model, row.hitRate]), [
    ['gpt-4.1-mini', 0.8], ['claude-sonnet-4-5', 0.1],
  ]);
  assert.deepEqual(caching.cacheTrend, { state: 'ready', days: [
    { date: '2026-04-12', values: { uncached: 100, writes: 100, reads: 800 } },
    { date: '2026-04-13', values: { uncached: 0, writes: 0, reads: 0 } },
    { date: '2026-04-14', values: { uncached: 8000, writes: 100, reads: 900 } },
  ] });
  assert.deepEqual(caching.tokenTrend, { state: 'ready', days: [
    { date: '2026-04-12', values: { prompt: 1000, reasoning: 40, completion: 60 } },
    { date: '2026-04-13', values: { prompt: 0, reasoning: 0, completion: 0 } },
    { date: '2026-04-14', values: { prompt: 9000, reasoning: 40, completion: 60 } },
  ] });
  assert.equal(parseCostSummary({ ...fixture(), range: 'all' }).caching.changePoints, null);
});

test('Cost Caching keeps missing cache and reasoning telemetry distinct from recorded zeros', () => {
  const source = fixture();
  const zeroRow = { ...source.by_model[0]!, cached_tokens: 0, cache_hit_rate: 0, uncached_input_tokens: 900 };
  const daily = { ...zeroRow, date: source.by_day[0]!.date };
  const wire = {
    ...source, by_model: [zeroRow], by_day_model: [daily],
    totals: {
      ...source.totals, requests: 1, embedding_requests: 0, input_tokens: 1000, output_tokens: 100,
      cached_tokens: 0, cache_write_tokens: 100, reasoning_tokens: 40,
    },
  };
  assert.equal(parseCostSummary(wire).caching.hitRate, 0);
  const missingReasoning = parseCostSummary({ ...wire, by_day_model: [{ ...daily, reasoning_tokens: undefined }] }).caching;
  assert.equal(missingReasoning.cacheTrend.state, 'ready');
  assert.equal(missingReasoning.tokenTrend.state, 'unavailable');

  const missingReads = parseCostSummary({ ...wire, by_model: [{ ...zeroRow, cached_tokens: undefined }], by_day_model: [] });
  assert.equal(missingReads.by_model[0]!.cached_tokens, 0);
  assert.equal(missingReads.caching.models[0]!.reads, null);
  assert.equal(missingReads.caching.hitRate, null);
  assert.equal(missingReads.caching.cacheTrend.state, 'unavailable');
  assert.equal(missingReads.caching.tokenTrend.state, 'unavailable');
});

test('Cost Caching distinguishes embedding-only usage from unknown classification or a partial daily series', () => {
  const source = fixture();
  const embedding = source.by_model.find(row => row.is_embedding)!;
  const result = parseCostSummary({
    ...source, by_model: [embedding], by_day_model: [],
    totals: {
      ...source.totals, requests: 1, embedding_requests: 1, input_tokens: 5000, output_tokens: 0,
      cached_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0,
    },
  }).caching;
  assert.equal(result.empty, true);
  const unknown = parseCostSummary({ ...source, by_model: [{ ...embedding, is_embedding: undefined }], by_day_model: [] }).caching;
  assert.equal(unknown.empty, false);
  assert.equal(unknown.modelsIncomplete, true);
  const partialDaily = parseCostSummary({ ...source, by_day_model: source.by_day_model.slice(0, 1) }).caching;
  assert.equal(partialDaily.cacheTrend.state, 'unavailable');
  assert.equal(partialDaily.tokenTrend.state, 'unavailable');
  assert.equal(partialDaily.models.length, 2);
  const missingModelRollup = parseCostSummary({ ...source, by_model: [], by_day_model: source.by_day_model.slice(0, 1) }).caching;
  assert.equal(missingModelRollup.cacheTrend.state, 'unavailable');
  assert.equal(missingModelRollup.tokenTrend.state, 'unavailable');
});

test('Cost Caching withholds contradictory cache totals while retaining supported token and model detail', () => {
  const source = fixture();
  const invalid = parseCostSummary({ ...source, totals: { ...source.totals, cached_tokens: 0 } }).caching;
  assert.equal(invalid.hitRate, null);
  assert.equal(invalid.changePoints, null);
  assert.equal(invalid.cacheTrend.state, 'unavailable');
  assert.equal(invalid.tokenTrend.state, 'ready');
  assert.equal(invalid.models.length, 2);
  assert.equal(invalid.modelsIncomplete, true);

  const contradictoryEmpty = parseCostSummary({
    ...source, totals: { ...source.totals, requests: 0, input_tokens: 0, output_tokens: 0 },
  }).caching;
  assert.equal(contradictoryEmpty.empty, false);
  assert.equal(contradictoryEmpty.models.length, 2);
  assert.equal(contradictoryEmpty.modelsIncomplete, true);
});

test('Cost Caching cannot mask one model’s impossible read counter with another model’s input', () => {
  const source = fixture();
  const byModel = source.by_model.map((row, index) =>
    index === 0 ? { ...row, cached_tokens: 1200, cache_hit_rate: 1.2 } : row);
  const result = parseCostSummary({
    ...source, by_model: byModel,
    by_day_model: [{ ...byModel[0]!, date: '2026-04-12' }, source.by_day_model[1]!],
    totals: { ...source.totals, cached_tokens: 2100 },
  }).caching;
  assert.equal(result.hitRate, null);
  assert.equal(result.cacheTrend.state, 'unavailable');
  assert.equal(result.tokenTrend.state, 'ready');
});

test('the shipped Cost preview snapshot applies all four date ranges and rejects unrelated payloads from another range', async () => {
  const snapshot = readFileSync(new URL('../public/demo/cost/summary', import.meta.url), 'utf8');
  const signal = new AbortController().signal;
  const repository = createDemoCostRepository(defaultDemoContext, async () => new Response(snapshot));
  for (const [range, since] of [
    ['7d', '2026-04-09'], ['30d', '2026-03-17'], ['90d', '2026-01-16'], ['all', '1970-01-01'],
  ] as const) {
    const summary = await repository.summary(range, signal);
    assert.equal(summary.range, range);
    assert.equal(summary.since, `${since}T00:00:00.000Z`);
    assert.equal(summary.caching.cacheTrend.state, 'ready');
    if (summary.caching.cacheTrend.state === 'ready' && range !== 'all') {
      assert.equal(summary.caching.cacheTrend.days[0]!.date, since);
      assert.equal(summary.caching.cacheTrend.days.at(-1)!.date, '2026-04-15');
    }
  }
  const mismatched = createDemoCostRepository(defaultDemoContext, async () => Response.json(fixture()));
  await assert.rejects(mismatched.summary('7d', signal), /range/i);
});

test('Cost Caching compares exact charges below the numeric cost precision and supports older numeric-only costs', () => {
  const [first, second] = parseCostSummary(fixture()).caching.models;
  assert.ok(compareCachingCosts(first!, second!) > 0);
  const a = { ...first!, exactCost: '0.123456789123456781' };
  const b = { ...first!, exactCost: '0.123456789123456789' };
  assert.ok(compareCachingCosts(a, b) < 0);
  assert.ok(compareCachingCosts({ ...first!, exactCost: null, cost: 1e-8 }, first!) < 0);
});
