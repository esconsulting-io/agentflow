import { z } from 'zod';

const count = z.number().int().nonnegative();
const day = z.iso.date();
const identifier = z.string().min(1).refine(value => value === value.trim());
const counts = z.object({
  requests: count,
  input_tokens: count,
  output_tokens: count,
  cached_tokens: count,
  cache_write_tokens: count,
  reasoning_tokens: count
});
const model = counts.extend({
  provider: z.string().min(1),
  model: z.string().min(1),
  is_embedding: z.literal(false),
  uncached_input_tokens: count,
  cache_hit_rate: z.number().nonnegative().nullable(),
  cost_usd: z.number(),
  cost_usd_exact: z.string().regex(/^-?\d+(?:\.\d+)?$/)
});
export const scopedCacheReport = z.object({
  tenant_name: z.string().min(1),
  scope: z.object({
    provider: identifier,
    scope_type: identifier,
    scope_id: identifier
  }),
  range: z.enum(["7d", "30d", "90d", "mtd", "all"]),
  covered_since: day,
  since: day,
  coverage_limited: z.boolean(),
  totals: counts.extend({ embedding_requests: z.literal(0) }),
  by_day: z.array(counts.extend({ date: day })),
  by_day_model: z.array(model.extend({ date: day })),
  by_model: z.array(model),
  comparison: z.object({
    previous_since: day,
    previous_until: day,
    cache_hit_rate_change_pp: z.number()
  }).nullable()
});

export const cacheNotRecorded = z.discriminatedUnion('reason', [
  z.strictObject({ status: z.literal('not_recorded'), reason: z.literal('undeclared'), covered_since: z.null() }),
  z.strictObject({ status: z.literal('not_recorded'), reason: z.enum(['future', 'incompatible']), covered_since: day })
]);
