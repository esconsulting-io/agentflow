import { expect, test, type Page } from '@playwright/test';
import { cachingSummary } from '../fixtures/cost-caching-api';
import { costDeferred } from '../fixtures/cost-api';
import { installCost, range } from './cost-fixture';
import { connectCost } from './cost-sdk-fixture';

const caching = (page: Page) => page.getByRole('tabpanel', { name: 'Caching', exact: true });
const hitRate = (page: Page) => caching(page).getByRole('region', { name: 'Cache hit rate', exact: true });

test('Cost Caching opens directly, splits daily tokens and keeps the shared range across keyboard tab changes', async ({ page }) => {
  await page.setViewportSize({ width: 1800, height: 1000 });
  const api = await installCost(page);
  Object.assign(api.records.summary, cachingSummary(api.records.summary));
  await page.goto('/configuration/cost#caching');
  await expect(hitRate(page)).toContainText('17.0%');
  await expect(hitRate(page)).toContainText('+5.0 pp vs. previous period');

  const cache = caching(page).getByRole('region', { name: 'Prompt caching', exact: true });
  const tokens = caching(page).getByRole('region', { name: 'Token breakdown', exact: true });
  await cache.getByRole('tab', { name: 'Table', exact: true }).click();
  await expect(cache.getByRole('row').filter({ hasText: 'Apr 12' }).getByRole('cell')).toHaveText(['100', '100', '800']);
  await tokens.getByRole('tab', { name: 'Table', exact: true }).click();
  await expect(tokens.getByRole('row').filter({ hasText: 'Apr 12' }).getByRole('cell')).toHaveText(['1,000', '40', '60']);

  const table = caching(page).getByRole('table', { name: 'Model efficiency', exact: true });
  await expect(table.getByRole('row').nth(1)).toContainText('0.000019068 USD');
  await expect(table.getByRole('row').nth(2)).toContainText('10.0%');
  await expect(table.getByText('text-embedding-3-small')).toHaveCount(0);
  await table.getByRole('button', { name: 'Model sorting', exact: true }).click();
  await table.getByRole('menuitem', { name: 'Sort ascending', exact: true }).click();
  await expect(table.getByRole('row').nth(1)).toContainText('Claude Sonnet 4.5');

  for (const [label, value] of [['Last 7 days', '7d'], ['Last 90 days', '90d'], ['All time', 'all']] as const) {
    await range(page, label);
    await expect.poll(() => api.calls.filter(call => call.view === 'summary').at(-1)?.url.searchParams.get('range')).toBe(value);
    await expect(caching(page).getByText(/while .* loads/).filter({ visible: true })).toHaveCount(0);
  }
  await expect(hitRate(page)).not.toContainText('vs. previous period');
  const opens = api.calls.filter(call => call.view === 'summary').length;
  const selected = page.getByRole('tab', { name: 'Caching', exact: true });
  await selected.focus();
  await page.keyboard.press('ArrowLeft');
  await page.keyboard.press('Enter');
  await expect(page.getByRole('tab', { name: 'Breakdown', exact: true })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  await selected.click();
  await expect(page.getByRole('combobox', { name: 'Cost period', exact: true })).toContainText('All time');
  expect(api.calls.filter(call => call.view === 'summary')).toHaveLength(opens);
});

test('Cost Caching retains the applied range during refresh and recovers failed and partial summaries', async ({ page }) => {
  const api = await installCost(page);
  Object.assign(api.records.summary, cachingSummary(api.records.summary));
  const firstRead = costDeferred();
  api.beforeRead = async view => { if (view === 'summary') await firstRead.promise; };
  await page.goto('/configuration/cost#caching');
  await expect(caching(page).getByRole('heading', { name: 'Prompt cache efficiency' })).toBeVisible();
  await expect(caching(page).getByText('Loading caching data…', { exact: true }).filter({ visible: true }).first()).toBeVisible();
  firstRead.resolve();
  await expect(hitRate(page)).toContainText('17.0%');

  const earlier = costDeferred();
  api.beforeRead = async (view, url) => {
    if (view === 'summary' && url.searchParams.get('range') === '7d') await earlier.promise;
  };
  await range(page, 'Last 7 days');
  await expect(caching(page)).toContainText('Showing Last 30 days while Last 7 days loads.');
  api.records.summary.by_day_model = [];
  await range(page, 'Last 90 days');
  await expect(caching(page)).toContainText('Daily prompt cache data is unavailable.');
  await expect(caching(page).getByRole('table', { name: 'Model efficiency', exact: true })).toBeVisible();
  earlier.resolve();
  await expect(caching(page)).toContainText('Daily prompt cache data is unavailable.');

  api.failures.set('summary', 500);
  await range(page, 'All time');
  await expect(caching(page).getByText('Couldn’t load caching data', { exact: true })).toBeVisible();
  api.failures.delete('summary');
  api.empty();
  await caching(page).getByRole('button', { name: 'Retry caching data' }).click();
  await expect(caching(page)).toContainText('No LLM usage recorded for this range.');
  await expect(caching(page).locator('acorn-empty-state[variant="panel"] [data-app-icon="concept.analytics"]')).toBeVisible();
});

test('Cost Caching uses the authenticated scope, paginates model results, and clears data after access is lost', async ({ context, page }) => {
  const { wire } = await connectCost(context, page, {
    base: 'XI', hash: '#caching',
    prepare: wire => Object.assign(wire.api.records.summary, cachingSummary(wire.api.records.summary, 21)),
  });
  const table = caching(page).getByRole('table', { name: 'Model efficiency', exact: true });
  await expect(table.getByRole('row')).toHaveCount(21);
  const next = caching(page).getByRole('button', { name: 'Next', exact: true });
  await next.click();
  await expect(table.getByRole('row')).toHaveCount(4);
  await expect(table.getByRole('row').last()).toContainText('Claude Sonnet 4.5');
  const read = wire.calls.find(call => call.path === '/api/v1/admin/usage/summary')!;
  expect(read.headers.get('x-agentflow-scope-id')).toBe(wire.context.path!.scope.scope_id);
  expect(read.headers.get('x-agentflow-scope-provider')).toBe(wire.context.path!.provider_id);
  expect(read.headers.has('authorization')).toBe(true);

  wire.identities.get('local-fixture-access-token')!.admin = false;
  await range(page, 'Last 7 days');
  await expect(page.getByText('Only administrators can view costs here.',{exact:true}).filter({visible:true}).first()).toBeVisible();
  await expect(table).toHaveCount(0);
  await expect(hitRate(page)).toHaveCount(0);
});

test('Cost Caching keeps tenant-wide usage out of a nested Standalone scope', async ({ context, page }) => {
  const { wire } = await connectCost(context, page, {
    base: 'N', hash: '#caching',
    prepare: wire => Object.assign(wire.api.records.summary, cachingSummary(wire.api.records.summary)),
  });
  const overview = page.getByRole('tab', { name: 'Overview', exact: true });
  await overview.click();
  await expect(page.getByRole('heading', { name: 'Selected range totals', exact: true })).toBeVisible();
  await expect.poll(() => wire.calls.some(call => call.path === '/api/v1/admin/usage/summary')).toBe(true);

  await page.getByRole('tab', { name: 'Caching', exact: true }).click();
  await expect(caching(page)).toContainText('Choose Tenant level to view caching');
  await expect(hitRate(page)).toHaveCount(0);
  await expect(caching(page).getByRole('region', { name: 'Prompt caching', exact: true })).toHaveCount(0);
  await expect(caching(page).getByRole('region', { name: 'Token breakdown', exact: true })).toHaveCount(0);
  await expect(caching(page).getByRole('table', { name: 'Model efficiency', exact: true })).toHaveCount(0);
  await expect(page.getByRole('combobox', { name: 'Cost period', exact: true })).toHaveCount(0);
});

test('Cost Caching uses the authenticated summary and This month on older Core', async ({ context, page }) => {
  const { wire } = await connectCost(context, page, {
    base: 'XI', hash: '#caching',
    prepare: fixture => {
      fixture.failures.set('GET /api/v1/admin/usage/cache-reports', 404);
      Object.assign(fixture.api.records.summary, cachingSummary(fixture.api.records.summary));
    },
  });
  await expect(hitRate(page)).toContainText('17.0%');
  wire.api.empty();
  await range(page, 'This month');
  await expect(caching(page)).toContainText('No LLM usage recorded for this range.');
  expect(wire.api.calls.filter(call => call.view === 'summary').at(-1)?.url.searchParams.get('range')).toBe('mtd');
  const read = wire.calls.filter(call => call.path === '/api/v1/admin/usage/summary').at(-1)!;
  expect(read.headers.get('x-agentflow-scope-id')).toBe(wire.context.path!.scope.scope_id);
  expect(read.headers.get('x-agentflow-scope-provider')).toBe(wire.context.path!.provider_id);
  expect(read.headers.has('authorization')).toBe(true);
  expect(wire.calls.some(call => call.path === '/api/v1/standalone/cache-reports')).toBe(false);
});

test('Declared caching coverage uses the scoped Core report, paginates model results, and clears data after access is lost', async ({ context, page }) => {
  const { wire } = await connectCost(context, page, {
    base: 'XI', hash: '#caching',
    prepare: wire => {
      const summary = cachingSummary(wire.api.records.summary, 21);
      const models = summary.by_model.filter(row => !row.is_embedding);
      wire.setTransform((path, query) => path === '/api/v1/admin/usage/cache-reports' ? {
        ...(query as object), tenant_name: wire.host.tenantId, scope: wire.context.path!.scope,
        since: '2026-04-12', covered_since: '2026-04-12', coverage_limited: true, comparison: null,
        totals: { ...summary.totals, requests: models.length, input_tokens: 31000, embedding_requests: 0 },
        by_model: models, by_day_model: summary.by_day_model, by_day: [],
      } : query);
    },
  });
  const table = caching(page).getByRole('table', { name: 'Model efficiency', exact: true });
  await expect(table.getByRole('row')).toHaveCount(21);
  const next = caching(page).getByRole('button', { name: 'Next', exact: true });
  await next.click();
  await expect(table.getByRole('row')).toHaveCount(4);
  await expect(table.getByRole('row').last()).toContainText('Claude Sonnet 4.5');
  await page.getByRole('combobox', { name: 'Cost period', exact: true }).click();
  await expect(page.getByRole('option', { name: 'Last 7 days', exact: true })).toBeVisible();
  await expect(page.getByRole('option', { name: 'This month', exact: true })).toHaveCount(0);
  await page.keyboard.press('Escape');
  expect(wire.calls.some(call => call.path === '/api/v1/admin/usage/summary')).toBe(false);
  const read = wire.calls.find(call => call.path === '/api/v1/admin/usage/cache-reports')!;
  expect(read.headers.get('x-agentflow-scope-id')).toBe(wire.context.path!.scope.scope_id);
  expect(read.headers.get('x-agentflow-scope-provider')).toBe(wire.context.path!.provider_id);
  expect(read.headers.has('authorization')).toBe(true);

  wire.identities.get('local-fixture-access-token')!.admin = false;
  await range(page, 'Last 7 days');
  await expect(page.getByText('Only administrators can view costs here.',{exact:true}).filter({visible:true}).first()).toBeVisible();
  await expect(table).toHaveCount(0);
  await expect(hitRate(page)).toHaveCount(0);
});

test('Standalone division Caching uses its verified report and rejects a differently scoped response', async ({ context, page }) => {
  const path = '/api/v1/standalone/cache-reports';
  let echoedScope = 'cost-division';
  const { wire } = await connectCost(context, page, {
    base: 'N', hash: '#caching',
    prepare: fixture => {
      const scope = fixture.context.path!;
      const product = { provider: 'standalone', scope_type: 'product', scope_id: 'cost-product' };
      Object.assign(scope.scope, { scope_type: 'division', scope_id: 'cost-division' });
      scope.path = [product, scope.scope];
      const segment = scope.segments[0]!;
      scope.segments = scope.path.map((ref, index) => ({
        ...segment, id: ref.scope_id, value: ref.scope_id, ref, level_id: ref.scope_type,
        display_name: index ? 'Division North' : 'Product Atlas',
        parent_level_id: index ? 'product' : null, parent_ref: index ? product : null,
        parent_value: index ? product.scope_id : null,
      }));
      const level = fixture.context.provider.levels[0]!;
      fixture.context.provider.levels = [
        { ...level, id: 'product', label: 'Products', parent_level_id: null },
        { ...level, id: 'division', label: 'Divisions', parent_level_id: 'product' },
      ];
      Object.assign(fixture.api.records.summary, cachingSummary(fixture.api.records.summary));
      const model = { ...cachingSummary(fixture.api.records.summary).by_model[0]!, is_embedding: false };
      fixture.setTransform((url, value) => url === path ? {
        ...(value as object), tenant_name: 'cost-tenant-a',
        scope: { provider: 'standalone', scope_type: 'division', scope_id: echoedScope },
        since: '2026-04-12', covered_since: '2026-04-12', coverage_limited: true, comparison: null,
        totals: { ...model, embedding_requests: 0 },
        by_day: [{ ...model, date: '2026-04-12' }],
        by_day_model: [{ ...model, date: '2026-04-12' }],
        by_model: [model],
      } : value);
    },
  });
  await expect(hitRate(page)).toContainText('80.0%');
  await expect(caching(page).getByRole('heading', { name: 'Prompt cache efficiency for Product Atlas / Division North' })).toBeVisible();
  await expect(hitRate(page)).toContainText('Coverage starts Apr 12, 2026 (UTC)');
  await expect(caching(page).getByText('claude-sonnet-4-5')).toHaveCount(0);
  const read = wire.calls.find(call => call.path === path)!;
  expect(JSON.parse(read.headers.get('x-agentflow-scope-path')!)).toEqual([
    { provider: 'standalone', scopeType: 'product', scopeId: 'cost-product' },
    { provider: 'standalone', scopeType: 'division', scopeId: 'cost-division' },
  ]);

  echoedScope = 'other-division';
  await range(page, 'Last 7 days');
  await expect(caching(page)).toContainText('Couldn’t load caching data');
  await expect(hitRate(page)).toHaveCount(0);
  echoedScope = 'cost-division';
  await caching(page).getByRole('button', { name: 'Retry caching data' }).click();
  await expect(hitRate(page)).toContainText('80.0%');
});

for (const outcome of ['empty', 'error'] as const) {
  test(`Cost Caching keeps keyboard focus in the report when a refreshed range is ${outcome}`, async ({ page }) => {
    const api = await installCost(page);
    Object.assign(api.records.summary, cachingSummary(api.records.summary));
    await page.goto('/configuration/cost#caching');
    await expect(hitRate(page)).toContainText('17.0%', { timeout: 15_000 });

    const delayed = costDeferred();
    if (outcome === 'empty') api.empty();
    else api.failures.set('summary', 400);
    api.beforeRead = async view => { if (view === 'summary') await delayed.promise; };
    await range(page, 'Last 7 days');
    const sort = caching(page).getByRole('button', { name: 'Model sorting', exact: true });
    await sort.focus();
    await expect(sort).toBeFocused();
    delayed.resolve();

    await expect(caching(page)).toContainText(outcome === 'empty'
      ? 'No LLM usage recorded for this range.' : 'Couldn’t load caching data');
    await expect(caching(page).getByRole('heading', { name: 'Prompt cache efficiency', exact: true })).toBeFocused();
  });
}

test('Scoped caching separates refreshing summaries, covered zero and future coverage', async ({ context, page }) => {
  let state = 'refreshing';
  const { wire } = await connectCost(context, page, {
    base: 'XI', hash: '#caching',
    prepare: fixture => fixture.setTransform((url, query) => {
      if (url !== '/api/v1/admin/usage/cache-reports') return query;
      if (state === 'refreshing') return Response.json({ code: 'usage_summary_refreshing' }, { status: 503 });
      if (state === 'future') return { status: 'not_recorded', reason: 'future', covered_since: '2099-01-01' };
      return {
        ...(query as object), tenant_name: fixture.host.tenantId, scope: fixture.context.path!.scope,
        since: '2026-04-12', covered_since: '2026-04-12', coverage_limited: true, comparison: null,
        totals: { requests: 0, input_tokens: 0, output_tokens: 0, cached_tokens: 0, cache_write_tokens: 0, reasoning_tokens: 0, embedding_requests: 0 },
        by_model: [], by_day_model: [], by_day: [],
      };
    }),
  });
  await expect(caching(page)).toContainText('Caching data is refreshing.');
  await expect(hitRate(page)).toHaveCount(0);
  state = 'zero';
  await caching(page).getByRole('button', { name: 'Retry caching data' }).click();
  await expect(caching(page)).toContainText('0 LLM requests from Apr 12, 2026 (UTC).');
  state = 'future';
  await range(page, 'Last 7 days');
  await expect(caching(page)).toContainText('Caching data wasn’t recorded for this scope and date range.');
  await expect(caching(page)).not.toContainText('0 LLM requests');
  expect(wire.calls.some(call => call.path === '/api/v1/standalone/cache-reports')).toBe(false);
});

test('Declared caching coverage requests 30 days after This month on Overview', async ({ context, page }) => {
  const requested: string[] = [];
  await connectCost(context, page, {
    base: 'XI',
    prepare: wire => wire.setTransform((url, query) => {
      if (url !== '/api/v1/admin/usage/cache-reports') return query;
      const { range } = query as { range: string };
      requested.push(range);
      const model = cachingSummary(wire.api.records.summary).by_model[0]!;
      return {
        range, tenant_name: wire.host.tenantId, scope: wire.context.path!.scope,
        since: '2026-04-12', covered_since: '2026-04-12', coverage_limited: true, comparison: null,
        totals: { ...model, embedding_requests: 0 }, by_model: [model],
        by_day: [{ ...model, date: '2026-04-12' }], by_day_model: [{ ...model, date: '2026-04-12' }],
      };
    }),
  });
  const period = page.getByRole('combobox', { name: 'Cost period', exact: true });
  await range(page, 'This month');
  await expect(period).toContainText('This month');
  await page.getByRole('tab', { name: 'Caching', exact: true }).click();
  await expect(hitRate(page)).toContainText('80.0%');
  expect(requested).toEqual(['30d']);
  await expect(period).toContainText('Last 30 days');
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  await expect(period).toContainText('This month');
});

test('Returning to Caching reuses the selected scope’s current summary when coverage is undeclared', async ({ context, page }) => {
  const { wire } = await connectCost(context, page, {
    base: 'XI', hash: '#caching',
    prepare: wire => Object.assign(wire.api.records.summary, cachingSummary(wire.api.records.summary)),
  });
  await expect(hitRate(page)).toContainText('17.0%');
  await page.getByRole('tab', { name: 'Overview', exact: true }).click();
  wire.api.empty();
  await range(page, 'Last 7 days');
  await expect.poll(() => wire.api.calls.filter(call => call.view === 'summary').at(-1)?.url.searchParams.get('range')).toBe('7d');
  await page.getByRole('tab', { name: 'Caching', exact: true }).click();
  await expect(caching(page)).toContainText('No LLM usage recorded for this range.');
  await expect(page.getByRole('combobox', { name: 'Cost period', exact: true })).toContainText('Last 7 days');
  expect(wire.calls.filter(call => call.path === '/api/v1/admin/usage/summary')).toHaveLength(2);
});
