import type { costApi } from './cost-api.ts';

type SummaryFixture = ReturnType<typeof costApi>['records']['summary'];

const firstDay = '2026-04-12';
const secondDay = '2026-04-14';
const makeModel = (model: string, provider: string, input: number, reads: number, cost: string, embedding = false) => ({
  provider, model, is_embedding: embedding, cost_usd: Number(cost), cost_usd_exact: cost,
  requests: 1, input_tokens: input, output_tokens: embedding ? 0 : 100,
  cached_tokens: reads, cache_write_tokens: embedding ? 0 : 100, reasoning_tokens: embedding ? 0 : 40,
  uncached_input_tokens: input - reads - (embedding ? 0 : 100),
  cache_hit_rate: reads / input,
});

export function cachingSummary(summary: SummaryFixture, extraModels = 0) {
  const first = makeModel('gpt-4.1-mini', 'openai', 1000, 800, '0.000019068');
  const second = makeModel('claude-sonnet-4-5', 'anthropic', 9000, 900, '0');
  const embedding = makeModel('text-embedding-3-small', 'openai', 5000, 0, '0.003', true);
  const others = Array.from({ length: extraModels }, (_, index) =>
    makeModel(`Gemini 2.5 Flash · deployment ${index + 1}`, 'google', 1000, 0, '0.000019069'));
  const byModel = [first, second, embedding, ...others];
  const byDayModel = [
    { ...first, date: firstDay },
    { ...second, date: secondDay },
    ...others.map(row => ({ ...row, date: secondDay })),
  ];
  const totals = {
    ...summary.totals, input_tokens: 15000 + extraModels * 1000, output_tokens: 200 + extraModels * 100,
    cached_tokens: 1700, cache_write_tokens: 200 + extraModels * 100, reasoning_tokens: 80 + extraModels * 40,
    requests: byModel.length, embedding_requests: 1,
  };
  return {
    ...summary,
    totals,
    by_model: byModel,
    by_day_model: byDayModel,
    comparison: {
      previous_since: '2026-02-15T00:00:00Z', previous_until: '2026-03-16T00:00:00Z',
      previous_month_since: '2026-03-01T00:00:00Z', previous_month_until: '2026-03-15T00:00:00Z',
      cache_hit_rate_change_pp: 5, cost_percent_change: null, requests_percent_change: null,
      input_tokens_percent_change: null, output_tokens_percent_change: null, monthly_cost_percent_change: null,
    },
  };
}
