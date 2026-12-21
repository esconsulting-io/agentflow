import { expect, test } from '@playwright/test';
import { writeFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import { callbackFixture } from './auth0-fixture';
import { sdkUsageApi } from '../fixtures/sdk-usage-api';
import { hierarchy } from '../fixtures/sdk-scope-directory';
import { scopeSelectionHeaders } from '../../src/lib/scoped-sdk';
import { range as chooseCostRange } from './cost-fixture';
import { chooseUsageRange } from './fixtures/usage';
import { clickSettledClose } from './drawer-actions';

for (const kind of ['Cost', 'Usage'] as const) {
  test(`${kind} compares direct children and opens a read-only child report`, async ({ context, page }, testInfo) => {
    const wire = sdkUsageApi();
    const scopes = hierarchy(wire.directory, 'fabrikam');
    const calls: { scope: string; range: string }[] = [];
    const endpoint = kind === 'Cost' ? '/api/v1/admin/usage/summary' : '/api/v1/admin/usage/metrics';
    let wrongPeriod = true;
    await context.route('**/api/agentflow/api/v1/**', async route => {
      const request = route.request();
      const url = new URL(request.url());
      const path = url.pathname.slice(url.pathname.indexOf('/api/v1/'));
      const headers = request.headers();
      const init = { method: request.method(), headers, body: request.postDataBuffer() as BodyInit | null };
      const id = headers['x-agentflow-scope-id'];
      if (path.startsWith('/api/v1/admin/scopes/')) {
        const response = await wire.directory.fetcher(url, init);
        return route.fulfill({ status: response.status, json: await response.json() });
      }
      if (id && (path === endpoint || path === '/api/v1/admin/budget')) {
        const selected = wire.directory.scopePaths.get(id);
        if (!selected || Object.entries(scopeSelectionHeaders(selected)).some(([key, value]) => headers[key.toLowerCase()] !== value)) {
          return route.fulfill({ status: 403, json: { detail: 'Scope did not match its canonical path' } });
        }
        const range = url.searchParams.get('range') ?? '30d';
        const support = id === scopes.support.ref.scope_id;
        const operations = id === scopes.operations.ref.scope_id;
        const parent = id === scopes.product.ref.scope_id;
        if (path.endsWith('/budget')) {
          const budget = structuredClone(wire.api.records.budget);
          budget.primary_budget.subject = {
            provider: scopes.provider.provider_id, subject_type: 'tenant', subject_id: 'cost-tenant-a', display_name: null,
          };
          return route.fulfill({ json: budget });
        }
        calls.push({ scope: id, range });
        if (kind === 'Cost') {
          const summary = structuredClone(wire.api.records.summary);
          summary.range = range;
          const spend = parent ? 74 : support ? range === '7d' ? 12 : 31 : 0;
          summary.totals.cost_usd = spend;
          summary.totals.cost_usd_exact = String(spend);
          summary.by_day = summary.by_day.slice(0, 1).map(day => ({ ...day, cost_usd: spend, cost_usd_exact: String(spend) }));
          if (operations && wrongPeriod) summary.since = '2025-01-01T00:00:00Z';
          return route.fulfill({ json: summary });
        }
        const metrics = structuredClone(wire.records.metrics[range as keyof typeof wire.records.metrics]);
        metrics.totals.requests = parent ? 150 : support ? range === '7d' ? 12 : 31 : 0;
        metrics.totals.conversations = parent ? 28 : support ? 14 : 0;
        metrics.totals.total_tokens = parent ? 480 : support ? 190 : 0;
        if (operations && wrongPeriod) metrics.since = '2025-01-01T00:00:00Z';
        return route.fulfill({ json: metrics });
      }
      const response = await wire.fetcher(url, init);
      await route.fulfill({ status: response.status, json: await response.json() });
    });

    const auth = await callbackFixture(context);
    const evidence = Boolean(process.env.BUGSPRAY_CHILD_SCOPE_EVIDENCE);
    if (evidence) await page.emulateMedia({ reducedMotion: 'reduce' });
    const root = `/configuration/${kind.toLowerCase()}?provider=fabrikam&scopeType=`;
    await page.goto(root + 'product&scopeId=' + scopes.product.ref.scope_id);
    await page.getByRole('button', { name: 'Sign in', exact: true }).click();
    await auth.tokenRequested;
    auth.release();
    const table = page.getByRole('table', { name: `${kind} by child scope`, exact: true });
    const reportRegion = page.getByRole('region', { name: `${kind} by child scope`, exact: true });
    const support = table.getByRole('row', { name: /Support/ });
    const operations = table.getByRole('row', { name: /Operations/ });
    await expect(support).toContainText(kind === 'Cost' ? '$31.00' : '31');
    await expect(operations).toContainText('Unavailable');
    await expect(table.getByRole('button', { name: 'Tier 1', exact: true })).toHaveCount(0);
    const probePath = process.env.BUGSPRAY_UI_PROBES;
    const helper = probePath ? await import(pathToFileURL(probePath).href) : null;
    const screen = kind === 'Cost' ? '/configuration/cost#overview' : '/configuration/usage?tab=overview';
    const capture = helper?.createUiReviewCapture(page, screen, 'child-scope-report');
    if (capture) {
      await capture.readCopy('failed-child', `${kind} by child scope`, {
        'error-message': reportRegion.getByText('Some child reports are unavailable for this period.', { exact: true }),
      }, { 'recovery-action': reportRegion.getByRole('button', { name: 'Retry child reports' }) });
    }
    wrongPeriod = false;
    await page.getByRole('button', { name: 'Retry child reports', exact: true }).click();
    await expect(operations.getByRole('cell', { name: kind === 'Cost' ? '$0.00' : '0', exact: true }).first()).toBeVisible();
    if (kind === 'Cost') {
      await expect(support).toContainText('Tenant level');
      await expect(operations).toContainText('Tenant level');
    }

    if (evidence) {
      await page.setViewportSize({ width: 1440, height: 900 });
      await table.scrollIntoViewIfNeeded();
      await page.screenshot({ path: testInfo.outputPath('parent-report.png') });
    }
    const opener = support.getByRole('button', { name: 'Support', exact: true });
    await support.getByRole('cell', { name: kind === 'Cost' ? '$31.00' : '31', exact: true }).click();
    const drawer = page.getByRole('dialog', { name: 'Support', exact: true });
    await expect(drawer).toBeVisible();
    await expect(drawer.getByText(kind === 'Cost' ? '$31.00' : '31', { exact: true }).first()).toBeVisible();
    const dismiss = drawer.getByRole('button', { name: 'Close child scope details' });
    await expect(dismiss).toBeInViewport();
    if (evidence) {
      const text = await drawer.innerText();
      await testInfo.attach('child-report-copy', { body: text, contentType: 'text/plain' });
      await page.screenshot({ path: testInfo.outputPath('child-drawer.png'), animations: 'disabled' });
      await page.setViewportSize({ width: 390, height: 844 });
      await expect(drawer.getByText(kind === 'Cost' ? '$31.00' : '31', { exact: true }).first()).toBeVisible();
      await expect(dismiss).toBeInViewport();
      await page.screenshot({ path: testInfo.outputPath('phone-drawer.png'), animations: 'disabled' });
    }
    await page.keyboard.press('Escape');
    await expect(drawer).toHaveCount(0);
    await expect(opener).toBeFocused();
    await opener.press('Enter');
    await expect(drawer).toBeVisible();
    await clickSettledClose(dismiss);
    await expect(drawer).toHaveCount(0);
    if (capture) {
      await capture.readText('report-applied-scope', reportRegion.locator('p').first());
      await capture.readText('report-units-and-coverage', table.getByRole('row').first());
      const probes = helper.createUiReviewProbes(capture, 180);
      await probes.run('dismiss-returns-focus', { launcher: opener, dialog: drawer, dismiss });
      await probes.run('no-horizontal-overflow', { workspace: page.locator(`.${kind.toLowerCase()}-workspace`), width: 390 });
      const errorState = drawer.getByRole('button', { name: 'Retry child report', exact: true });
      await probes.run('failed-load-shows-error', {
        failRequest: (url: URL) => url.pathname.endsWith(endpoint),
        load: async () => {
          await opener.click();
          await errorState.waitFor();
        },
        errorState,
        emptyState: drawer.getByText(kind === 'Cost' ? 'No daily spend available for this range.' : 'No daily requests available for this range.'),
      });
      await clickSettledClose(dismiss);
      await expect(drawer).toHaveCount(0);
      await writeFile(testInfo.outputPath('ui-review.json'), JSON.stringify(await capture.evidence()));
    }
    if (evidence) {
      await table.scrollIntoViewIfNeeded();
      await page.screenshot({ path: testInfo.outputPath('phone-report.png') });
      await page.setViewportSize({ width: 1440, height: 900 });
    }
    await (kind === 'Cost' ? chooseCostRange : chooseUsageRange)(page, 'Last 7 days');
    await expect(support).toContainText(kind === 'Cost' ? '$12.00' : '12');
    expect(calls).toContainEqual({ scope: scopes.support.ref.scope_id, range: '7d' });
    await page.goto(root + 'account&scopeId=' + scopes.tier1.ref.scope_id);
    await expect(page.getByRole('heading', { name: kind, exact: true, level: 1 })).toBeVisible();
    await expect(table).toHaveCount(0);
  });
}

test('Standalone child rows withhold generic tenant-wide Cost and Usage results', async ({ context, page }) => {
  const wire = sdkUsageApi();
  const scopes = hierarchy(wire.directory);
  const reportedScopes: string[] = [];
  await context.route('**/api/agentflow/api/v1/**', async route => {
    const request = route.request();
    const headers = request.headers();
    const init = { method: request.method(), headers, body: request.postDataBuffer() as BodyInit | null };
    const path = new URL(request.url()).pathname;
    if (/\/admin\/usage\/(summary|metrics)$/.test(path)) reportedScopes.push(headers['x-agentflow-scope-id']);
    const fetcher = path.includes('/admin/scopes/') ? wire.directory.fetcher : wire.fetcher;
    const response = await fetcher(request.url(), init);
    await route.fulfill({ status: response.status, json: await response.json() });
  });
  const auth = await callbackFixture(context);
  await page.goto(`/configuration/cost?provider=standalone&scopeType=product&scopeId=${scopes.product.ref.scope_id}`);
  await page.getByRole('button', { name: 'Sign in', exact: true }).click();
  await auth.tokenRequested;
  auth.release();
  for (const kind of ['Cost', 'Usage']) {
    if (kind === 'Usage') await page.getByRole('link', { name: 'Usage', exact: true }).click();
    const table = page.getByRole('table', { name: `${kind} by child scope`, exact: true });
    const support = table.getByRole('row', { name: /Support/ });
    await expect(support).toContainText('Unavailable');
    await support.getByRole('button', { name: 'Support', exact: true }).click();
    const drawer = page.getByRole('dialog', { name: 'Support', exact: true });
    await expect(drawer.getByText('Scoped reporting is unavailable for this child workspace.')).toBeVisible();
    await clickSettledClose(drawer.getByRole('button', { name: 'Close child scope details' }));
  }
  expect(reportedScopes.length).toBeGreaterThan(0);
  expect([...new Set(reportedScopes)]).toEqual([scopes.product.ref.scope_id]);
});
