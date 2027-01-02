import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { test } from 'node:test';
import { appMap, appMapFile, appMapText } from '../scripts/ui-app-map.mjs';
import { appMapProblem, describeContext } from '../vendor/bugspray-ui-review/scripts/describe-ui-change.mjs';

type Facts = Record<string, unknown>;
type Mode = { id: string; facts: Facts };
type Region = { id: string; name: string; kind: string; view: string; parent?: string; files: string[]; facts: Facts; modes?: Mode[] };
type AppMap = { regions: Region[]; shared?: { id: string; files: string[] }[] };
type Target = { region: string; view: string; kind: string; mode?: Mode; facts: Facts; via?: { shared?: string } };
type Context = { targets?: Target[]; contextGaps?: unknown };
const regionMap = () => appMap() as AppMap;
const describe = (map: AppMap, files: string[], locations: Map<string, { file: string; line: number }[]>) => describeContext(map, files, locations) as Context;

test('the committed Bugspray app map matches the route registry (run pnpm app-map)', () => {
  assert.equal(readFileSync(new URL(`../${appMapFile}`, import.meta.url), 'utf8'), appMapText());
});

test('app map regions and shared definitions point to existing files and known regions', () => {
  const map = regionMap();
  assert.equal(appMapProblem(map), undefined);
  for (const entry of [...map.regions, ...(map.shared ?? [])]) {
    for (const file of entry.files) assert.ok(existsSync(new URL(`../${file}`, import.meta.url)), `${entry.id}: ${file}`);
  }
  for (const region of map.regions) {
    if (region.parent) {
      const parent = map.regions.find(candidate => candidate.id === region.parent);
      const route = new URL(region.view, 'https://app.invalid').pathname;
      assert.ok(parent?.view === region.view || parent?.view === route, `${region.id} and its parent share a route`);
    }
  }
});

test('the Question editor drawer distinguishes individual saves, set drafts and read-only questions', () => {
  const editor = regionMap().regions.find(region => region.id === 'question-editor');
  assert.equal(editor?.kind, 'drawer');
  assert.equal(editor?.view, '/lab/evals?tab=sets&set=:setId');
  assert.deepEqual(editor?.modes?.map(mode => [mode.id, mode.facts.saves]), [
    ['existing-question', 'itself'], ['set-draft', 'parent-draft'], ['packaged', 'new-question-set'], ['read-only', 'none'],
  ]);
});

test('switch rules reach editable dependent settings without including the read-only view or editor dialog', () => {
  const { targets } = describe(regionMap(), [
    'src/components/agents/create/P03ResponseFormat.vue',
    'src/components/lab/evaluations/EvaluationSetup.vue',
  ], new Map());
  const switches = targets?.filter(({ facts }) => facts.dependentControl)
    .map(({ region, facts }) => [region, facts.dependentControl, facts.switchState]);

  assert.deepEqual(switches, [
    ['agent-response-format-setting', 'editor-action', 'off'],
    ['agent-response-format-setting', 'editor-action', 'on'],
    ['evaluation-run-limits', 'inline-field', 'on'],
    ['evaluation-run-limits', 'inline-field', 'off'],
  ]);
  assert.equal(regionMap().regions.find(region => region.id === 'agent-response-format-editor')?.parent, 'agent-response-format-setting');
});

test('tagging model review opens its page and selects editing separately from recovery', () => {
  const { targets } = describe(regionMap(), ['src/components/topics/TaggingModelPage.vue'], new Map());
  assert.deepEqual(targets?.map(({ view, mode, facts }) => [view, mode?.id, facts.placement, facts.task]), [
    ['/configuration/model-access?section=tagging-model', 'edit', 'page-body', 'edit'],
    ['/configuration/model-access?section=tagging-model', 'recovery', 'page-body', 'confirm-save'],
  ]);
});

test('Usage reports share a shell and the metrics contract reaches all five tabs', () => {
  const map = regionMap();
  const { targets } = describe(map, ['src/lib/usage.ts'], new Map());
  const views = new Map(targets?.map(target => [target.region, target.view]));
  assert.deepEqual([...views], [
    ['usage-shell', '/configuration/usage'],
    ['usage-diagnostics-report', '/configuration/usage?tab=diagnostics'],
    ['usage-latency-breakdown', '/configuration/usage?tab=latency'],
    ['usage-latency-report', '/configuration/usage?tab=latency'],
    ['usage-latency-request-metrics', '/configuration/usage?tab=latency'],
    ['usage-latency-sub-agent-metrics', '/configuration/usage?tab=latency'],
    ['usage-latency-trend', '/configuration/usage?tab=latency'],
    ['usage-overview-headline-metrics', '/configuration/usage?tab=overview'],
    ['usage-overview-report', '/configuration/usage?tab=overview'],
    ['usage-overview-requests', '/configuration/usage?tab=overview'],
    ['usage-overview-requests-breakdown', '/configuration/usage?tab=overview'],
    ['usage-people-agents-report', '/configuration/usage?tab=people-agents'],
    ['usage-entities-model-chart', '/configuration/usage?tab=usage-entities'],
    ['usage-entities-models', '/configuration/usage?tab=usage-entities'],
    ['usage-entities-report', '/configuration/usage?tab=usage-entities'],
    ['usage-entities-row-details', '/configuration/usage?tab=usage-entities'],
    ['usage-entities-sub-agent-chart', '/configuration/usage?tab=usage-entities'],
    ['usage-entities-sub-agents', '/configuration/usage?tab=usage-entities'],
    ['usage-entities-tool-chart', '/configuration/usage?tab=usage-entities'],
    ['usage-entities-tools', '/configuration/usage?tab=usage-entities'],
  ]);
  assert.equal(targets?.[0].facts.rangeScope, 'all-report-tabs');
  assert.ok(targets?.every(target => target.via?.shared === 'usage-metrics'));
});

test('Topics and Feedback share the framed Analytics result and Feedback cards declare independent states', () => {
  const map = regionMap();
  const { targets } = describe(map, ['src/components/lab/AnalyticsEmptyResult.vue'], new Map());
  assert.deepEqual(new Set(targets?.map(target => target.region)), new Set(['topic-report', 'analytics-feedback-report', 'analytics-feedback-quality']));
  const feedback = map.regions.find(region => region.id === 'analytics-feedback-report');
  assert.equal(feedback?.facts?.emptyStateScope, 'report-when-no-ratings');
  assert.deepEqual(feedback?.modes?.map(mode => mode.id), ['rated', 'empty', 'unavailable', 'loading', 'refreshing', 'error']);
  const cards = map.regions.filter(region => region.parent === feedback?.id);
  assert.deepEqual(cards.map(card => [card.id, card.facts?.resultStates]), [
    ['analytics-feedback-quality', 'card-owned'],
    ['analytics-feedback-by-topic', 'card-owned'],
  ]);
});

test('Usage Overview has shared metrics and declares chart and breakdown variants', () => {
  const map = regionMap();
  const { targets } = describe(map, ['src/components/usage/UsageOverview.vue'], new Map());
  const modes = (region: string, fact: string) => targets
    ?.filter(target => target.region === region)
    .map(target => [target.mode?.id, target.facts[fact]]);
  assert.deepEqual(modes('usage-overview-headline-metrics', 'metricSet'), [
    [undefined, 'requests-users-tokens-success'],
  ]);
  assert.deepEqual(modes('usage-overview-requests', 'chartType'), [['package', 'line'], ['scoped', 'bar']]);
  assert.deepEqual(modes('usage-overview-requests-breakdown', 'placement'), [
    ['disclosure', 'disclosure'], ['expanded', 'expanded'], ['tabs', 'tabs'],
  ]);
  assert.equal(map.regions.find(region => region.id === 'usage-overview-requests-breakdown')?.parent, 'usage-overview-requests');
});

test('shared chart changes target the chart and table regions in Overview, Latency, and Usage entities', () => {
  const map = regionMap();
  const card = describe(map, ['src/components/reports/ChartReportCard.vue'], new Map());
  const regions = (context: typeof card) => [...new Set(context.targets?.map(target => target.region))];
  assert.deepEqual(regions(card), [
    'usage-latency-breakdown',
    'usage-latency-trend',
    'usage-overview-requests',
    'usage-overview-requests-breakdown',
    'usage-entities-model-chart',
    'usage-entities-models',
    'usage-entities-sub-agent-chart',
    'usage-entities-sub-agents',
    'usage-entities-tool-chart',
    'usage-entities-tools',
  ]);
  assert.ok(card.targets?.every(target => target.via?.shared === 'usage-chart-report-card'));

  const file = 'src/components/reports/ChartDrilldown.vue';
  const drilldown = describe(map, [file], new Map([['Table', [{ file, line: 31 }]]]));
  assert.deepEqual(regions(drilldown), [
    'usage-latency-breakdown',
    'usage-overview-requests-breakdown',
  ]);
  assert.ok(drilldown.targets?.every(target => target.via?.shared === 'usage-chart-drilldown'));
  assert.equal(drilldown.contextGaps, undefined);
});

test('a shared Usage breakdown table change reaches the entity tables and People & agents report', () => {
  const file = 'src/components/usage/UsageTable.vue';
  const map = regionMap();
  const context = describe(map, [file], new Map([['DataTable', [{ file, line: 20 }]]]));
  assert.deepEqual([...new Set(context.targets?.map(target => target.region))], [
    'usage-people-agents-report',
    'usage-entities-models',
    'usage-entities-row-details',
    'usage-entities-sub-agents',
    'usage-entities-tools',
  ]);
  assert.ok(context.targets?.filter(target => target.kind !== 'dialog').every(target => target.via?.shared === 'usage-breakdown-tables'));
  const charts = map.regions.filter(region => region.parent === 'usage-entities-report' && region.kind === 'chart-report');
  const tables = map.regions.filter(region => region.kind === 'report-table' && charts.some(chart => chart.id === region.parent));
  assert.deepEqual(tables.map(table => [table.name, table.parent, table.facts.rowAction]), [
    ['By model', 'usage-entities-model-chart', 'open-details'],
    ['Sub-agent calls', 'usage-entities-sub-agent-chart', 'open-details'],
    ['Tool calls', 'usage-entities-tool-chart', 'open-details'],
  ]);
  for (const table of tables) {
    assert.equal(table.facts.placement, 'disclosure');
    assert.deepEqual(table.modes?.map(mode => [mode.id, mode.facts.pagination]), [
      ['scoped', 'over-20-rows'],
      ['package', 'none'],
    ]);
  }
  const details = map.regions.find(region => region.id === 'usage-entities-row-details');
  assert.equal(details?.parent, 'usage-entities-report');
  assert.deepEqual(details?.modes?.map(mode => mode.facts.source), tables.map(table => table.id));
  assert.equal(context.contextGaps, undefined);
});

test('a Usage latency calculation change reaches only the Latency report and its dependent regions', () => {
  const map = regionMap();
  const { targets } = describe(map, ['src/lib/usage-latency.ts'], new Map());
  assert.deepEqual([...new Set(targets?.map(target => target.region))], [
    'usage-latency-breakdown',
    'usage-latency-report',
    'usage-latency-request-metrics',
    'usage-latency-sub-agent-metrics',
    'usage-latency-trend',
  ]);
  assert.ok(targets?.filter(target => target.region !== 'usage-latency-report').every(
    target => target.via?.shared === 'usage-latency-measurements',
  ));
  const metricModes = targets?.filter(target => target.kind === 'metric-group')
    .map(target => [target.region, target.mode?.id, target.facts.metricSet]);
  assert.deepEqual(metricModes, [
    ['usage-latency-request-metrics', 'package', 'request-avg-p50-p95-tool-p95'],
    ['usage-latency-request-metrics', 'scoped', 'request-avg-p50-p95'],
    ['usage-latency-sub-agent-metrics', 'package', 'sub-agent-timings'],
    ['usage-latency-sub-agent-metrics', 'scoped', 'sub-agent-timings-and-tools-per-call'],
  ]);
  assert.equal(map.regions.find(region => region.id === 'usage-latency-breakdown')?.parent, 'usage-latency-trend');
});

test('shared resource changes reach the catalog and assigned detail, including the extra knowledge base tab', () => {
  const map = regionMap();
  const sharedViews = [
    ['src/components/skills/SkillDetailsPanel.vue', 'assigned-skill-detail', 'skill-detail'],
    ['src/components/artifacts/ArtifactTypeDetails.vue', 'assigned-artifact-detail', 'artifact-type-detail'],
    ['src/components/guardrails/GuardrailDetailsPanel.vue', 'assigned-guardrail-detail', 'guardrail-detail'],
    ['src/components/tools/ToolDetailsDrawer.vue', 'assigned-tool-detail', 'tool-detail-drawer'],
    ['src/components/knowledge-bases/KnowledgeBaseDetailsDrawer.vue', 'assigned-knowledge-base-tabs', 'knowledge-base-details-drawer'],
  ];
  for (const [file, assigned, catalog] of sharedViews) {
    const { targets } = describe(map, [file], new Map());
    assert.ok(targets?.some(target => target.region === assigned && target.facts.writes === 'none'), assigned);
    assert.ok(targets?.some(target => target.region === catalog), catalog);
  }
  const assignedTabs = map.regions.find(region => region.id === 'assigned-knowledge-base-tabs');
  const catalogTabs = map.regions.find(region => region.id === 'knowledge-base-detail-tabs');
  assert.deepEqual(catalogTabs?.modes?.map(mode => mode.id), ['overview', 'files', 'content']);
  assert.deepEqual(assignedTabs?.modes?.map(mode => mode.id), ['overview', 'files', 'content', 'search']);
});
