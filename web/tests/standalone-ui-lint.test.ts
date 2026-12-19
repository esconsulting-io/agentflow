import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { ESLint } from 'eslint';
import { compositionContract, resolveRoutedView, routedCompositionContract, routedCompositionTable, tabCompositions } from '../scripts/ui-compositions.mjs';
import { agentSections, agentsPath } from '../src/lib/agents.ts';
import { routedViews } from '../src/lib/routed-views.ts';
import { workspaceAreas } from '../src/lib/workspace-navigation.ts';
import { toolsSections } from '../src/lib/tools-catalog.ts';

const eslint = new ESLint();
const placementRules = new Set(['supporting-copy-has-an-anchor', 'metadata-matches-header-scope', 'navigation-toggle-is-leading']);

async function primaryButtonDiagnostics(template: string) {
  const [result] = await eslint.lintText(`<script setup>
    import { AcornButton as Button, AcornMenu as Menu } from '@esconsulting-io/acorn-ui-vue';
  </script>
  <template>${template}</template>`, { filePath: 'src/components/ActionFixture.vue' });
  assert.equal(result.fatalErrorCount, 0);
  return result.messages.filter(message => message.ruleId === 'standalone-ui/primary-button-is-last')
    .map(message => message.messageId);
}

test('reports a primary button before a peer in the same rendered action group', async () => {
  assert.deepEqual(await primaryButtonDiagnostics(`
    <AcornContentSection>
      <Button slot="actions" :variant="'primary'" />
      <AcornHeading slot="heading"><h2>Actions</h2></AcornHeading>
      <Button slot="actions" v-if="showActivity" variant="secondary" />
    </AcornContentSection>
    <AcornButtonGroup>
      <AcornTooltip><Button /><template #content><span>Save</span></template></AcornTooltip>
      <Menu><Button variant="ghost"><button data-acorn-menu-trigger>More actions</button></Button></Menu>
    </AcornButtonGroup>
    <div>
      <Button v-if="ready" variant="primary" />
      <p v-else>Not ready</p>
      <Button variant="secondary" />
    </div>
  `), ['order', 'order', 'order']);
});

test('accepts a trailing primary, independent regions and alternative branches', async () => {
  assert.deepEqual(await primaryButtonDiagnostics(`
    <AcornStack direction="inline"><Button variant="ghost" /><Button /></AcornStack>
    <footer><Button v-if="ready" /><template v-else><Button variant="secondary" /></template></footer>
    <AcornContentSection><Button slot="actions" /><Button slot="description" variant="secondary" /></AcornContentSection>
    <AcornButtonGroup orientation="vertical"><Button /><Button variant="secondary" /></AcornButtonGroup>
    <div><template v-if="ready"><Button /><h2>Separate region</h2><Button variant="secondary" /></template></div>
    <div>
      <Button />
      <h2 v-if="ready">Ready results</h2>
      <h2 v-else>Pending results</h2>
      <Button variant="secondary" />
    </div>
    <div><Button v-bind="buttonProps" /><Button variant="secondary" /></div>
  `), []);
});

test('ordinary dialog dismissal uses a named icon in the header', async () => {
  const rule = 'standalone-ui/dialog-close-uses-header-icon';
  const close = '<button type="button" data-acorn-dialog-close aria-label="Close"><AppIcon name="action.close" /></button>';
  const dialog = (header: string, footer = '', props = '') => `
    <Dialog ${props}><section data-acorn-dialog-content>
      <header>${header}</header><footer>${footer}</footer>
    </section></Dialog>`;

  const [result] = await eslint.lintText(`
    <script setup>import { AcornDialog as Dialog } from '@esconsulting-io/acorn-ui-vue';</script>
    <template>
      ${dialog('')}
      ${dialog(close)}
      ${dialog('', close)}
      ${dialog('<button data-acorn-dialog-close>Close</button>')}
      ${dialog('', '', 'hide-header-close')}
      ${dialog(close, '', 'hide-header-close')}
      <CreateDialog />
      <AcornConfirmationDialog hide-header-close>
        <footer><button data-acorn-confirmation-dialog-cancel>Cancel</button></footer>
      </AcornConfirmationDialog>
    </template>
  `, { filePath: 'src/components/DialogFixture.vue' });
  assert.equal(result.fatalErrorCount, 0);
  assert.deepEqual(result.messages.filter(message => message.ruleId === rule).map(message => message.messageId),
    ['position', 'icon', 'hidden']);
});

test('ReportCard Chart/Table headers require small actions menu triggers', async () => {
  const ruleId = 'standalone-ui/report-card-menu-uses-small-trigger';
  const menu = (button: string) => `<AcornMenu>${button}</AcornMenu>`;
  const trigger = '<button type="button" data-acorn-menu-trigger aria-label="Chart actions">Actions</button>';
  const button = (attributes = '') => `<AcornButton ${attributes}>${trigger}</AcornButton>`;
  const card = (content: string, mode = 'tabs') =>
    `<AcornReportCard variant="chart" drilldown-mode="${mode}">${content}<div slot="drilldown">Values</div></AcornReportCard>`;
  const actions = (content: string) => `<template #actions>${content}</template>`;

  const cases = [
    [card(actions(menu(button('size="icon-sm"')))), 0],
    [card(`<div slot="actions">${menu(button(':size="\'sm\'"'))}</div>`), 0],
    [card(actions(menu(button('size="icon"')))), 1],
    [card(actions(menu(button()))), 1],
    [card(actions(menu(trigger))), 1],
    [card(menu(button('size="md"'))), 0],
    [card(actions(menu(button('size="md"'))), 'expanded'), 0],
    [card(actions(`<AcornMenu>${button('size="sm"')}<div data-acorn-menu-content>${menu(button('size="md"'))}</div></AcornMenu>`)), 0],
  ] as const;
  for (const [template, expected] of cases) {
    const [result] = await eslint.lintText(`<template>${template}</template>`, { filePath: 'src/DesignRuleFixture.vue' });
    assert.equal(result.fatalErrorCount, 0);
    const findings = result.messages.filter(item => item.ruleId === ruleId);
    assert.deepEqual(findings.map(({ severity, messageId }) => [severity, messageId]),
      Array.from({ length: expected }, () => [2, 'size']), template);
  }
});

test('ReportCard chart types and measures belong in the header actions menu', async () => {
  const ruleId = 'standalone-ui/report-card-chart-controls-in-actions';
  const chartType = '<Menu aria-label="Chart type" />';
  const chartTypeRadios = '<fieldset><legend>Chart type</legend><input type="radio" value="line"></fieldset>';
  const measure = '<Menu aria-label="Trend measure" />';
  const measureRadios = '<fieldset><legend class="sr-only">Trend measure</legend><input type="radio" value="count"></fieldset>';
  const weekFilter = '<AcornFormField label="Conversation creation week"><AcornSelect /></AcornFormField>';
  const markedType = '<Menu data-report-chart-control="type" :label="chartActionsLabel" />';
  const card = (content: string) => `<Card variant="chart"><AcornChart />${content}</Card>`;
  const cases = [
    [card(`<template #actions><AcornStack>${chartType}${measure}</AcornStack></template><div slot="drilldown">${weekFilter}</div>`), []],
    [card('<AcornSelect slot="actions" aria-label="Chart type" />'), ['dropdown']],
    [card(`<template v-if="showActions"><Menu slot="actions" data-report-chart-control="type" /></template>`), []],
    [card(`<AcornStack>${chartType}${measure}</AcornStack>`), ['placement', 'placement']],
    [card(`<template #description>${chartType}</template>`), ['placement']],
    [card(`<template #drilldown>${markedType}${weekFilter}</template>`), ['placement']],
    [card(`<template #actions>${chartTypeRadios}</template>`), ['dropdown']],
    [card(`<template #actions>${measureRadios}</template>`), ['dropdown']],
    [card(`<Card>${chartType}</Card>`), ['placement']],
    [`<div>${chartType}${measure}</div>`, []],
  ] as const;
  for (const [template, expected] of cases) {
    const [result] = await eslint.lintText(`
      <script setup>
        import { AcornReportCard as Card, AcornMenu as Menu } from '@esconsulting-io/acorn-ui-vue';
      </script>
      <template>${template}</template>
    `, { filePath: 'src/DesignRuleFixture.vue' });
    assert.equal(result.fatalErrorCount, 0);
    const findings = result.messages.filter(item => item.ruleId === ruleId);
    assert.deepEqual(findings.map(({ severity, messageId }) => [severity, messageId]),
      expected.map(messageId => [2, messageId]), template);
  }
});

test('collections inside PageContent tabs use the page title and action region', async () => {
  const [result] = await eslint.lintText(`<script setup lang="ts">
    import { computed } from 'vue';
    import { AcornCollection as Collection, AcornPageContent as Page } from '@esconsulting-io/acorn-ui-vue';
    function collection(title: string) { return { title, header: 'hidden' }; }
    const valid = computed(() => collection('Saved question sets'));
    </script>
    <template>
      <Page :tabs="tabs">
        <template #title-actions><AcornButton variant="primary" /></template>
        <template #tab-controls><AcornButton variant="primary" /></template>
        <template #default><AcornStack>
          <Collection :value="{ title: 'Evaluation runs', headingLevel: 2 }" />
          <Collection :value="{ title: 'Saved question sets', header: 'hidden', primaryAction: create }" />
          <Collection :value="valid" />
        </AcornStack></template>
      </Page>
      <Page><Collection :value="{ title: 'Agents' }" /></Page>
      <Collection :value="{ title: 'Experiments' }" />
    </template>`, { filePath: 'src/DesignRuleFixture.vue' });
  assert.equal(result.fatalErrorCount, 0);
  const findings = result.messages.filter(item => item.ruleId === 'standalone-ui/tabbed-collection-uses-page-header');
  assert.deepEqual(findings.map(item => [item.line, item.messageId]), [[10, 'primary'], [12, 'header'], [13, 'primary']]);
});

test('collection filters require matching columns in the full table layout', async () => {
  const [result] = await eslint.lintText(`<script setup lang="ts">
    import { computed } from 'vue';
    import { AcornCollection as Collection, AcornDataTable as Table, AcornFilterSet as Filters } from '@esconsulting-io/acorn-ui-vue';
    import { availabilityFilter as availability, choiceFilter } from './lib/collection-filters';
    const fields = computed(() => {
      return [availability, ...(canFilter ? [choiceFilter('group', 'Group', [])] : [])];
    });
    const available = { id: 'available', label: 'Availability', responsivePriority: 'tertiary' } as const;
    const table = computed(() => ({ columns: [available, { id: 'group', label: 'Group' }] }));
  </script>
  <template>
    <AcornResourceAssignment>
      <template #filters><Filters :fields="fields" /></template>
    </AcornResourceAssignment>
    <AcornResourceAssignment :property-columns="[available, { id: 'group', label: 'Group' }]">
      <Filters slot="filters" :fields="fields" />
    </AcornResourceAssignment>
    <Collection :value="{ filterSet: { fields: fields } }">
      <Table :value="{ columns: [available, { id: 'group', label: 'Group', actions: true }] }" />
    </Collection>
    <Collection :value="{ filterSet: { fields: fields } }"><Table :value="table" /></Collection>
    <Collection>
      <template #filters><Filters :fields="fields" disabled /></template>
      <Table :value="{ columns: [] }" />
    </Collection>
    <Collection :value="{ filterSet: { fields: fields, disabled: true } }">
      <Table :value="{ columns: [] }" />
    </Collection>
    <Collection><Table :value="{ columns: [] }" /></Collection>
    <Collection :value="{ filterSet: { fields: fields } }">
      <Table :value="{ columns: suppliedByCaller }" />
    </Collection>
  </template>`, { filePath: 'src/DesignRuleFixture.vue' });
  assert.equal(result.fatalErrorCount, 0);
  const findings = result.messages.filter(item => item.ruleId === 'standalone-ui/collection-filter-has-column');
  assert.deepEqual(findings.map(item => [item.line, item.message]), [
    [12, 'Show the "Availability" column when all columns are shown for this filtered collection.'],
    [12, 'Show the "Group" column when all columns are shown for this filtered collection.'],
    [19, 'Show the "Group" column when all columns are shown for this filtered collection.'],
  ]);
});

test('Collection filters use the built-in FilterSet and its change event', async () => {
  const [result] = await eslint.lintText(`<script setup lang="ts">
    import { computed } from 'vue';
    import { AcornCollection as Catalog, AcornFilterSet as FilterSet } from '@esconsulting-io/acorn-ui-vue';
    const filtered = computed(() => ready ? { filterSet: { fields, value } } : {});
    const optional = { filterSet: undefined };
  </script>
  <template>
    <Catalog :value="filtered" @collectionFilterChangeRequest="changeFilters">
      <template #filters>
        <AcornText>Some choices are unavailable.</AcornText>
        <AcornButton><button @click="checkSavedState">Check saved state</button></AcornButton>
      </template>
      <AcornDrawer><FilterSet /></AcornDrawer>
    </Catalog>
    <Catalog :value="{ filterSet: { fields, value, disabled: true } }" />
    <Catalog :value="optional" />
    <AcornResourceAssignment><template #filters><FilterSet /></template></AcornResourceAssignment>
    <Catalog :value="filtered" />
    <Catalog>
      <template #filters><AcornSelect /><FilterMenu /><button aria-haspopup="listbox">Status</button><AcornPopover /></template>
      <FilterSet />
      <AcornSelect aria-label="Filter by date" />
      <DateFilter />
      <AcornButton><button type="button" aria-label="Filter by group" /></AcornButton>
    </Catalog>
    <AcornStack>
      <FilterSet />
      <Catalog />
    </AcornStack>
    <acorn-collection><select slot="filters"><option>Core</option></select></acorn-collection>
  </template>`, { filePath: 'src/DesignRuleFixture.vue' });
  assert.equal(result.fatalErrorCount, 0);
  const findings = result.messages.filter(item => item.ruleId === 'standalone-ui/require-collection-filter-set');
  assert.deepEqual(findings.map(item => [item.line, item.messageId]), [
    [18, 'event'], [20, 'custom'], [20, 'custom'], [20, 'custom'], [20, 'custom'], [21, 'custom'],
    [22, 'custom'], [23, 'custom'], [24, 'custom'], [27, 'custom'], [30, 'custom'],
  ]);
});

async function diagnostics(template: string) {
  const [result] = await eslint.lintText(`<template>${template}</template>`, { filePath: 'src/DesignRuleFixture.vue' });
  assert.equal(result.fatalErrorCount, 0);
  return result.messages
    .map(({ ruleId, messageId }) => [ruleId?.split('/').at(-1), messageId])
    .filter(([name]) => name !== undefined && placementRules.has(name));
}

test('the supporting-copy rule flags loose copy before an independent section', async () => {
  assert.deepEqual(await diagnostics(`
    <AcornMainContent><AcornStack><template v-if="ready">
      <AcornText v-if="readOnly"><p>{{ reason }}</p></AcornText>
      <AgentResourcesCollection />
    </template></AcornStack></AcornMainContent>
  `), [['supporting-copy-has-an-anchor', 'unanchored']]);

  assert.deepEqual(await diagnostics(`
    <AcornMainContent><AcornStack>
      <AcornText role="status"><p>Loading agents…</p></AcornText>
      <AcornContentSection>
        <AcornText slot="description"><p>These settings apply to new agents.</p></AcornText>
      </AcornContentSection>
      <AcornCollection />
    </AcornStack></AcornMainContent>
  `), []);
});

test('the metadata rule enforces the nearest header scope at each level', async () => {
  assert.deepEqual(await diagnostics(`
    <AcornNavigation data-header-scope="workspace">
      <AcornSurfaceHeader data-header-scope="object">
        <div slot="actions"><AcornBadge :data-metadata-scope="'workspace'">Active tenant</AcornBadge></div>
      </AcornSurfaceHeader>
    </AcornNavigation>
    <section><AcornBadge data-metadata-scope="section">9</AcornBadge></section>
    <AcornContentSection data-header-scope="section"><AcornBadge data-metadata-scope="section">9</AcornBadge></AcornContentSection>
  `), [
    ['metadata-matches-header-scope', 'scopeMismatch'],
    ['metadata-matches-header-scope', 'scopeMismatch'],
    ['metadata-matches-header-scope', 'scopeMismatch'],
  ]);

  assert.deepEqual(await diagnostics(`
    <header data-header-scope="app"><AcornBadge data-metadata-scope="app">Admin</AcornBadge></header>
    <AcornNavigation data-header-scope="workspace"><AcornBadge data-metadata-scope="workspace">Active tenant</AcornBadge></AcornNavigation>
    <AcornSurfaceHeader data-header-scope="object"><template #breadcrumbs><nav><AcornBadge data-metadata-scope="object">System agent</AcornBadge></nav></template></AcornSurfaceHeader>
    <AcornContentSection data-header-scope="section"><template v-if="ready"><div slot="heading"><AcornBadge data-metadata-scope="section">9</AcornBadge></div></template></AcornContentSection>
  `), []);
});

test('management collections keep the header divider and omit body row dividers', async () => {
  const [result] = await eslint.lintText(`
    <script setup lang="ts">
    import { computed } from 'vue';
    import { AcornCollection as Collection, AcornDataTable, AcornTable } from '@esconsulting-io/acorn-ui-vue';
    import type { AcornDataTableInstance, DataTableValue } from '@esconsulting-io/acorn-ui-vue';
    const RecordsTable = AcornDataTable as new () => AcornDataTableInstance<Record<string, string>>;
    const missing = computed<DataTableValue<Record<string, string>>>(() => ({ label: 'Records' }));
    const corrected = computed(() => ({ ...missing.value, rowDividers: 'header-only' }));
    </script>
    <template>
      <Collection><RecordsTable :value="missing" /></Collection>
      <Collection><RecordsTable :value="{ ...corrected, rowDividers: 'all' }" /></Collection>
      <Collection><RecordsTable :value="corrected" /></Collection>
      <AcornCollection><AcornTable :row-dividers="'all'" /></AcornCollection>
      <AcornCollection><AcornTable /></AcornCollection>
      <AcornTable variant="summary" row-dividers="all" />
    </template>
  `, { filePath: 'src/DesignRuleFixture.vue' });

  assert.equal(result.fatalErrorCount, 0);
  const rule = 'standalone-ui/management-collection-row-dividers';
  assert.deepEqual(result.messages.filter(message => message.ruleId === rule).map(({ line, messageId }) => [line, messageId]), [
    [11, 'dataTable'],
    [12, 'dataTable'],
    [14, 'table'],
  ]);
});

async function viewDiagnostics(template: string, filePath = 'src/components/lab/TopicAnalyticsPage.vue', rule = 'standalone-ui/require-declared-') {
  const [result] = await eslint.lintText(`<template>${template}</template>`, { filePath });
  assert.equal(result.fatalErrorCount, 0);
  return result.messages.filter(item => item.ruleId?.startsWith(rule))
    .map(item => item.messageId);
}

test('SurfaceHeader reserves trailing actions for the current surface', async () => {
  assert.deepEqual(await diagnostics(`
    <AcornSurfaceHeader>
      <template #actions><AcornButton><button type="button" aria-label="Open navigation"><AppIcon name="navigation.menu" /></button></AcornButton></template>
    </AcornSurfaceHeader>
  `), [['navigation-toggle-is-leading', 'trailing']]);
  assert.deepEqual(await diagnostics(`
    <AcornSurfaceHeader>
      <div slot="heading"><AcornButton><button type="button" aria-label="Open navigation"><AppIcon name="navigation.menu" /></button></AcornButton></div>
      <AcornButton slot="actions"><button type="button" aria-label="Experiment actions"><AppIcon name="action.more" /></button></AcornButton>
    </AcornSurfaceHeader>
  `), []);
});

test('declared views detect missing tabs or regions and unexpected headers', async () => {
  assert.deepEqual(await viewDiagnostics('<p>Analytics</p>'), ['owner', 'missing', 'reportRegion']);
  assert.deepEqual(await viewDiagnostics(`
    <AcornPageContent :value="{ title: 'Analytics' }">
      <template #surface-header><AcornSurfaceHeader /></template>
      <AcornStack data-composition-type="report">
        <AcornViewResult :value="viewResult" @view-result-action-request="retry" />
      </AcornStack>
    </AcornPageContent>
  `), ['needTabs', 'noHeader']);
  assert.deepEqual(await viewDiagnostics(`
    <AcornPageContent :value="{ title: 'Usage' }"><p>Usage data</p></AcornPageContent>
  `, 'src/components/usage/UsageWorkspace.vue'), ['missing', 'missing', 'reportRegion', 'needTabs']);
});

test('declared data result bindings include a recovery event', async () => {
  const template = (recovery: string) => `
    <AcornPageContent :value="{ title: 'Analytics' }" :tabs="tabs">
      <AcornStack data-composition-type="report">
        <AcornViewResult :value="viewResult" ${recovery} />
      </AcornStack>
    </AcornPageContent>`;
  assert.deepEqual(await viewDiagnostics(template('')), ['recovery']);
  assert.deepEqual(await viewDiagnostics(template('@view-result-action-request="retry"')), []);
});

test('the Cost Overview report marker belongs to the spending section', async () => {
  const file = 'src/components/cost/CostOverview.vue';
  const spending = '<section aria-label="Recorded spending"';
  assert.deepEqual(await viewDiagnostics(`<AcornStack data-composition-type="report"><AcornForm />${spending}/></AcornStack>`, file), ['reportRegion']);
  assert.deepEqual(await viewDiagnostics(`<AcornStack><AcornForm />${spending} data-composition-type="report" /></AcornStack>`, file), []);
});

test('registered navigation shells supply section links and both SurfaceHeaders by default', async () => {
  const lint = (template: string, file = 'src/components/WorkspaceSectionLayout.vue') =>
    viewDiagnostics(template, file, 'standalone-ui/require-section-navigation-headers');
  const header = '<template #surface-header><AcornSurfaceHeader><AcornHeading slot="heading"><h2><AppIcon name="page.evaluations" data-acorn-heading-icon />Evaluations</h2></AcornHeading></AcornSurfaceHeader></template>';
  const navigationHeader = '<template #navigation-header><AcornSurfaceHeader><AcornHeading slot="heading"><h2>Agent Lab</h2></AcornHeading></AcornSurfaceHeader></template>';
  const view = (surface = header, areaHeader = navigationHeader) =>
    `<AcornMainWorkArea :variant="agentLabShell.type" :data-composition-type="agentLabShell.type">
      ${areaHeader}
      <template #section-navigation><slot name="section-navigation"><WorkspaceSectionLinks /></slot></template>
      ${surface}
      <template #main-content><slot /></template>
    </AcornMainWorkArea>`;

  assert.deepEqual(await lint(view('')), ['view']);
  assert.deepEqual(await lint(view(header.replace('<AcornSurfaceHeader>', '<AcornSurfaceHeader v-if="compact">'))), ['view']);
  assert.deepEqual(await lint(view(header.replace('<AppIcon name="page.evaluations" data-acorn-heading-icon />', ''))), ['view']);
  assert.deepEqual(await lint(view(header.replace('Evaluations</h2>', '</h2>'))), ['view']);
  assert.deepEqual(await lint(view(header, '')), ['area']);
  assert.deepEqual(await lint(view().replace('<WorkspaceSectionLinks />', '')), ['navigation']);
  assert.deepEqual(await lint(view()), []);
  const breadcrumb = '<template #surface-header><AcornSurfaceHeader breadcrumbs><AcornBreadcrumb slot="breadcrumbs" /></AcornSurfaceHeader></template>';
  assert.deepEqual(await lint(view(breadcrumb)), []);
  assert.deepEqual(await lint(view(breadcrumb.replace('<AcornBreadcrumb', '<AcornBreadcrumb v-if="hasParent"'))), ['view']);
  const body = '<template #main-content><slot /></template>';
  const host = `<WorkspaceSectionLayout :shell="shell" :view="view" :active-page="active" :link="link">${body}</WorkspaceSectionLayout>`;
  const files = 'src/components/context/FilesWorkspace.vue';
  assert.deepEqual(await lint(view(), files), ['mount']);
  assert.deepEqual(await lint(host, files), []);
  assert.deepEqual(await lint(host.replace(body, ''), files), ['mount']);
  assert.deepEqual(await lint(host.replace(body, body + header), files), ['mount']);
  assert.deepEqual(await lint(host.replace(body, body + '<template #section-navigation><AcornNavigation /></template>'), files), []);

  const agents = 'src/components/agents/AgentsWorkspace.vue';
  const dynamic = `<component :is="(activeSectionShell ? WorkspaceSectionLayout : AcornMainWorkArea) as Component" v-bind="layoutProps">${body}</component>`;
  assert.deepEqual(await lint(dynamic, agents), []);
  assert.deepEqual(await lint(dynamic.replace('WorkspaceSectionLayout', 'OtherLayout'), agents), ['mount']);
});

test('Lab routing mounts its registered content inside the shared layout', async () => {
  const rule = 'standalone-ui/require-agent-lab-layout';
  const file = 'src/components/agents/AgentsWorkspace.vue';
  const evaluations = '<EvaluationsWorkspace />';
  const body = '<AcornMainContent :data-composition-type="routedViews.experiments.type"><AcornCollection /></AcornMainContent>';
  const experiments = 'src/components/lab/AgentLabWorkspace.vue';
  assert.deepEqual(await viewDiagnostics(evaluations, file, rule), ['mount']);
  assert.deepEqual(await viewDiagnostics('<AgentLabLayout active-page="evaluations"><Other /></AgentLabLayout>' + evaluations, file, rule), ['mount']);
  assert.deepEqual(await viewDiagnostics(`<AgentLabLayout active-page="evaluations">${evaluations}</AgentLabLayout>`, file, rule), []);
  assert.deepEqual(await viewDiagnostics('<AgentLabLayout active-page="experiments"><AcornMainContent /></AgentLabLayout>', experiments, rule), ['collectionOwner']);
  assert.deepEqual(await viewDiagnostics(`<AgentLabLayout active-page="experiments">${body}</AgentLabLayout>`, experiments, rule), []);
});

test('Lab view-header treatments require a reason and a different Lab parent with a standard header', async () => {
  const lint = async (value: string, parentChoice = '') => {
    const [result] = await eslint.lintText(`export const agentLabPages = [
      { id: 'experiments' ${parentChoice} },
      { id: 'evaluations' ${value ? `, viewHeader: ${value}` : ''} },
    ] as const;`, { filePath: 'src/lib/workspace-navigation.ts' });
    assert.equal(result.fatalErrorCount, 0);
    return result.messages.filter(x => x.ruleId === 'standalone-ui/validate-agent-lab-view-header').map(x => x.messageId);
  };
  const choice = "{ kind: 'breadcrumbs', parent: 'experiments', reason: 'The view opens from experiments.' }";
  assert.deepEqual(await lint(''), []);
  assert.deepEqual(await lint(choice), []);
  assert.deepEqual(await lint(choice.replace('breadcrumbs', 'hidden')), ['treatment']);
  assert.deepEqual(await lint(choice.replace('The view opens from experiments.', ' ')), ['reason']);
  assert.deepEqual(await lint(choice.replace("'experiments'", "'tools'")), ['parent']);
  assert.deepEqual(await lint(choice.replace("'experiments'", "'evaluations'")), ['parent']);
  assert.deepEqual(await lint(choice, ", viewHeader: { kind: 'breadcrumbs', parent: 'evaluations', reason: 'Another treatment.' }"), ['parent', 'parent']);
});

test('workspace shells and their active pages resolve to separate Bugspray review targets', () => {
  const describe = (route: string) => JSON.parse(execFileSync(process.execPath, [
    'scripts/describe-ui-review.mjs', '--screen', route, '--mapping-only',
  ], { encoding: 'utf8' }));
  const catalog = describe('/lab/experiments');
  assert.equal(catalog.blueprint.blueprintId, 'bp_3267622a2da043f18898');
  assert.equal(catalog.blueprint.screen.route, '/lab/experiments');
  assert.equal(catalog.composition.type, 'collection');
  assert.equal(catalog.composition.placement, 'workspace');

  const shell = describe('/lab/experiments#agent-lab-shell');
  assert.deepEqual(shell.blueprint, catalog.composition.shell.blueprint);
  assert.equal(shell.blueprint.blueprintId, 'bp_1a29ded51050408ba7a8');
  assert.equal(shell.blueprint.screen.route, '/lab/experiments#agent-lab-shell');
  assert.equal(shell.blueprint.screen.file, 'src/components/lab/AgentLabLayout.vue');
  assert.equal(shell.composition.type, 'shell-navigation');
  assert.equal(shell.composition.placement, 'root');
  const evaluation = describe('/lab/evals');
  assert.equal(evaluation.composition.type, 'tabbed');
  assert.equal(evaluation.composition.shell.type, 'shell-navigation');
  assert.equal(evaluation.composition.shell.file, shell.blueprint.screen.file);
  const tools = describe('/configuration/tools');
  assert.equal(tools.composition.shell.reviewPath, '/configuration/tools#agent-configuration-shell');
  assert.equal(tools.blueprint.screen.file, routedViews.tools.file);
  assert.equal(describe('/configuration/tools#agent-configuration-shell').blueprint.blueprintId, shell.blueprint.blueprintId);
  const wiki = describe('/context/wiki');
  assert.equal(wiki.composition.shell.reviewPath, '/context/wiki#agent-context-shell');
  assert.equal(wiki.composition.shell.file, routedViews.wiki.file);
  assert.equal(describe('/configuration/agents/new').composition.shell.reviewPath, describe('/configuration/agents').composition.shell.reviewPath);
});

test('route registration checks composition types, placement, other reasons and tab declarations', async () => {
  const fields = "path: '/example', file: 'src/components/SignInView.vue', placement: 'root'";
  const runs = "{ label: 'Runs', type: 'collection' }";
  const source = `export const routedViews = {
    missing: { ${fields} },
    unknown: { ${fields}, type: 'invented' },
    wrongPlacement: { ${fields}, type: 'assignment' },
    unexplained: { ${fields}, type: 'other', reason: '  ' },
    allowed: { ${fields}, type: 'other', reason: 'External handoff' },
    mapped: { ${fields}, type: 'collection' },
    invalidTabs: { ${fields}, type: 'collection', tabs: { runs: ${runs} } },
    duplicateTabs: { ${fields}, type: 'tabbed', tabs: { runs: ${runs}, runs: ${runs} } },
    misplacedTab: { ${fields}, type: 'tabbed', tabs: { results: { label: 'Results', type: 'assignment' } } },
    untaggedTab: { ${fields}, type: 'tabbed', tabs: { results: { label: 'Results' } } },
    nestedViews: { ${fields}, type: 'tabbed', tabs: { runs: ${runs}, results: { label: 'Results', type: 'report' } } },
  } as const;`;
  const [result] = await eslint.lintText(source, { filePath: 'src/lib/routed-views.ts' });
  assert.equal(result.fatalErrorCount, 0);
  assert.deepEqual(result.messages.map(message => message.messageId), ['type', 'type', 'type', 'reason', 'tabs', 'tabs', 'tabs', 'tabs']);
});

test('workspace navigation requires a route registration', async () => {
  const [result] = await eslint.lintText(`export const pages = [
    { path: '/configuration/new' },
    { path: routedViews.unregistered.path },
    { path: routedViews.skills.path }
  ];`, { filePath: 'src/lib/workspace-navigation.ts' });
  assert.equal(result.fatalErrorCount, 0);
  assert.deepEqual(result.messages.map(message => message.ruleId), [
    'standalone-ui/require-declared-navigation-path', 'standalone-ui/require-declared-navigation-path',
  ]);
});

test('review resolves the same routed views as workspace navigation and preserves distinct compositions', () => {
  for (const page of workspaceAreas.flatMap(area => area.pages)) {
    const view = resolveRoutedView(page.path)?.[1];
    assert.ok(view && compositionContract(view.type, view.placement), page.path);
  }
  for (const [id, view] of Object.entries(routedViews)) {
    const { path, aliases, reviewPath, file } = view as import('../src/lib/routed-views.ts').RoutedView;
    for (const alias of [reviewPath ?? path, ...(aliases ?? [])]) assert.equal(resolveRoutedView(alias)?.[0], id, alias);
    assert.doesNotThrow(() => readFileSync(new URL(`../${file}`, import.meta.url)), file);
  }
  const agent = `${agentsPath}/10000000-0000-4000-8000-000000000002`;
  for (const { id } of agentSections) {
    const view = id === 'config' ? 'agentConfig' : id === 'instructions' ? 'agentInstructions' : 'agentAssignments';
    assert.equal(resolveRoutedView(`${agent}/${id}`)?.[0], view);
    assert.equal(resolveRoutedView(`${agentsPath}/new/${id}`)?.[0], 'agents');
  }
  assert.equal(resolveRoutedView(`${agent}/unknown`), undefined);
  assert.equal(resolveRoutedView('/lab/experiments/onboarding')?.[0], 'experiment');
  assert.equal(resolveRoutedView('/lab/explorer/c/example')?.[0], 'explorer');
  assert.equal(resolveRoutedView('/lab/explorer/c/%2fexample'), undefined);
  assert.equal(resolveRoutedView('/chat?return_to=%2Fconfiguration%2Ftools')?.[0], 'toolAuthoring');
  assert.equal(resolveRoutedView('/chat?return_to=https%3A%2F%2Fexample.com%2Fconfiguration%2Ftools')?.[0], 'conversations');
});

test('the routed composition table matches the registered inventory and blueprint mappings', () => {
  assert.equal(readFileSync(new URL('../lint/routed-compositions.md', import.meta.url), 'utf8'), routedCompositionTable());
});

test('review mappings keep report tabs separate from their parent compositions', () => {
  assert.deepEqual(tabCompositions(routedViews.tools).map(({ id, label, type, placement }) => ({ id, label, type, placement })),
    toolsSections.map(({ id, label }) => ({ id, label, type: 'collection', placement: 'tab' })));
  assert.deepEqual(tabCompositions(routedViews.evaluations).map(({ id, label, type, placement }) => ({ id, label, type, placement })), [
    { id: 'runs', label: 'Runs', type: 'collection', placement: 'tab' },
    { id: 'sets', label: 'Question sets', type: 'collection', placement: 'tab' },
  ]);
  assert.deepEqual(tabCompositions(routedViews.evaluationRun).map(({ id, label, type, placement }) => ({ id, label, type, placement })), [
    { id: 'overview', label: 'Overview', type: 'report', placement: 'tab' },
    { id: 'questions', label: 'Questions', type: 'collection', placement: 'tab' },
    { id: 'settings', label: 'Settings', type: 'other', placement: 'tab' },
  ]);
  const report = compositionContract('report', 'tab');
  assert.equal(report.blueprint?.name, 'Report');
  for (const view of [routedViews.cost, routedViews.usage, routedViews.analytics]) {
    assert.equal(routedCompositionContract(view).blueprint.id, 'bp_starter-page-with-tabs');
    assert.ok(tabCompositions(view).every(({ type, placement }) => compositionContract(type, placement) === report));
  }
  assert.deepEqual(tabCompositions(routedViews.usage).map(({ id }) => id),
    ['overview', 'latency', 'usage-entities', 'people-agents', 'diagnostics']);
  const [overview, budget, breakdown] = tabCompositions(routedViews.cost);
  assert.match(overview.reviewScope, /Recorded spending/);
  assert.match(budget.reviewScope, /Calendar-month budget/);
  assert.match(breakdown.reviewScope, /Spending breakdowns/);
  assert.equal(routedCompositionContract(routedViews.experiments).surfaceHeader, 'required');
  assert.equal(compositionContract('collection', 'workspace').surfaceHeader, 'required');
});

test('tabbed views emit distinct review screens for their tabs and settings', () => {
  const describe = (route: string) => JSON.parse(execFileSync(process.execPath, [
    'scripts/describe-ui-review.mjs', '--screen', route, '--mapping-only',
  ], { encoding: 'utf8' }));
  const collection = 'bp_d6ce3da0f07e413c93b9';
  const tabs = (mapping: ReturnType<typeof describe>) => mapping.composition.nested.map(
    ({ blueprint, blueprintSuggestion }: {
      blueprint?: { blueprintId: string; screen: { route: string } };
      blueprintSuggestion?: { id: string; screen: { route: string } };
    }) => blueprint
      ? [blueprint.screen.route, blueprint.blueprintId, 'published']
      : [blueprintSuggestion?.screen.route, blueprintSuggestion?.id, 'suggested'],
  );

  const tools = describe('/configuration/tools');
  assert.equal(tools.blueprint.blueprintId, 'bp_starter-page-with-tabs');
  assert.equal(tools.blueprint.screen.route, '/configuration/tools');
  assert.deepEqual(tabs(tools), [
    ['/configuration/tools?section=tools', collection, 'published'],
    ['/configuration/tools?section=mcp-servers', collection, 'published'],
    ['/configuration/tools?section=integrations', collection, 'published'],
  ]);

  const evaluations = describe('/lab/evals');
  assert.equal(evaluations.blueprint.blueprintId, 'bp_starter-page-with-tabs');
  assert.equal(evaluations.blueprint.screen.route, '/lab/evals');
  assert.deepEqual(tabs(evaluations), [
    ['/lab/evals?tab=runs', collection, 'published'],
    ['/lab/evals?tab=sets', collection, 'published'],
  ]);
  const evaluationRun = describe('/lab/evals?run=:runId');
  assert.equal(evaluationRun.blueprint.blueprintId, 'bp_starter-page-with-tabs');
  assert.deepEqual(tabs(evaluationRun).slice(0, 2), [
    ['/lab/evals?run=:runId&runTab=overview', 'bp_46b58cc923e84dd5b492', 'published'],
    ['/lab/evals?run=:runId&runTab=questions', collection, 'published'],
  ]);
  assert.equal(evaluationRun.composition.nested[2].reviewPath, '/lab/evals?run=:runId&runTab=settings');

  const cost = describe('/configuration/cost');
  assert.equal(cost.blueprint.blueprintId, 'bp_starter-page-with-tabs');
  assert.deepEqual(tabs(cost), [
    ['/configuration/cost#overview', 'bp_46b58cc923e84dd5b492', 'published'],
    ['/configuration/cost#budget', 'bp_46b58cc923e84dd5b492', 'published'],
    ['/configuration/cost#breakdown', 'bp_46b58cc923e84dd5b492', 'published'],
    ['/configuration/cost#caching', 'bp_46b58cc923e84dd5b492', 'published'],
  ]);
  const settingsId = 'bp_571eaf817a9541c1ac77';
  const settings = cost.composition.nested.flatMap(
    ({ nested }: { nested?: ReturnType<typeof describe>[] }) => nested ?? [],
  );
  assert.deepEqual(settings.map(({ blueprint }: { blueprint: { screen: { route: string; file: string }; blueprintId: string } }) => [
    blueprint.screen.route, blueprint.screen.file, blueprint.blueprintId,
  ]), [
    ['/configuration/cost#budget-settings-monthly-cap', 'src/components/cost/CostBudget.vue', settingsId],
    ['/configuration/cost#budget-settings-budget-sharing', 'src/components/cost/CostPartition.vue', settingsId],
    ['/configuration/cost#budget-settings-account-default', 'src/components/cost/CostAccountDefault.vue', settingsId],
    ['/configuration/cost#budget-settings-user-monthly-cap', 'src/components/cost/CostUserBudget.vue', settingsId],
  ]);
  const memory = describe('/context/memory');
  assert.deepEqual(memory.composition.nested.map(({ blueprint }: {
    blueprint: { blueprintId: string; screen: { route: string } };
  }) => [blueprint.screen.route, blueprint.blueprintId]), [['/context/memory#settings-use-saved-memory', settingsId]]);
  assert.equal(memory.blueprint, undefined);
});

test('requires shared task footer slots and rejects redundant dismissal while allowing a confirmation choice', async () => {
  const [result] = await eslint.lintText(`
    <template>
      <CreateDialog><form><button type="submit">Save</button></form></CreateDialog>
      <AcornDialog><section data-acorn-dialog-content><header><button data-acorn-dialog-close /></header>
        <div data-acorn-dialog-body><form /></div><footer><button type="button">Cancel</button></footer></section></AcornDialog>
      <CreateDrawer><template #footer><footer><button type="button" data-acorn-drawer-close>Close</button></footer></template></CreateDrawer>
      <CreateDrawer><template #footer-actions><button type="button">Validate</button></template></CreateDrawer>
      <AcornConfirmationDialog><section data-acorn-confirmation-dialog-content><footer><button type="button">Cancel</button></footer></section></AcornConfirmationDialog>
    </template>`, { filePath: 'src/components/ActionFixture.vue' });
  assert.equal(result.fatalErrorCount, 0);
  const checks = result.messages.filter(message => message.ruleId === 'standalone-ui/no-task-footer-dismissal');
  assert.deepEqual(checks.map(message => message.messageId), ['dismiss', 'replaceFooter', 'dismiss']);
});
