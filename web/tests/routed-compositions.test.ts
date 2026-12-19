import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { test } from 'node:test';
import { compositionContract, resolveRoutedView, routedCompositionTable } from '../scripts/ui-compositions.mjs';
import { routedViews } from '../src/lib/routed-views.ts';
import { workspaceAreas } from '../src/lib/workspace-navigation.ts';

test('workspace navigation resolves to declared compositions and view owners', () => {
  for (const page of workspaceAreas.flatMap(area => area.pages)) {
    const view = resolveRoutedView(page.path)?.[1];
    assert.ok(view && compositionContract(view.type, view.placement), page.path);
  }
  for (const view of Object.values(routedViews)) {
    assert.ok(existsSync(new URL(`../${view.file}`, import.meta.url)), view.file);
  }
});

test('the routed composition inventory matches the current registrations', () => {
  const file = new URL('../lint/routed-compositions.md', import.meta.url);
  assert.equal(readFileSync(file, 'utf8'), routedCompositionTable());
});

test('About You declares settings-form review surfaces independently of changed components', () => {
  const review = JSON.parse(execFileSync(process.execPath, [
    'scripts/describe-ui-review.mjs', '--screen', '/context/about-you', '--mapping-only',
  ], { encoding: 'utf8' }));
  assert.equal(review.blueprint.blueprintId, 'bp_571eaf817a9541c1ac77');
  assert.deepEqual(review.composition.reviewSurfaces, ['workspace-configuration-form', 'form', 'settings']);
});

test('Report uses the same published blueprint for complete pages and report tabs', () => {
  const page = compositionContract(routedViews.analytics.tabs.topics.type, 'tab');
  assert.equal(page.blueprint.name, 'Report');
  assert.deepEqual(compositionContract(routedViews.evaluationRun.tabs.overview.type, 'tab'), page);
  for (const view of [routedViews.cost, routedViews.usage, routedViews.analytics]) {
    assert.equal(compositionContract(view.type, view.placement).blueprint.name, 'Page with tabs');
    for (const tab of Object.values(view.tabs)) {
      assert.ok(tab.reviewPath.startsWith(view.path));
      assert.deepEqual(compositionContract(tab.type, 'tab'), page);
    }
  }
});
