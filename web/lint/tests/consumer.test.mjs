import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { ESLint } from 'eslint';
import stylelint from 'stylelint';

const root = fileURLToPath(new URL('../..', import.meta.url));

test('the app enables report title and spacing lint for the Usage report bodies', async () => {
  const eslint = new ESLint({ cwd: root });
  const ruleId = 'standalone-ui/report-titles-and-spacing';
  const files = ['UsageOverview', 'UsageLatency', 'UsageDiagnostics'].map(name => `src/components/usage/${name}.vue`);
  const results = await eslint.lintFiles(files);
  assert.equal(results.length, files.length);
  for (const result of results) {
    assert.equal(result.fatalErrorCount, 0, result.filePath);
    assert.deepEqual(result.messages.filter(message => message.ruleId === ruleId), [], result.filePath);
  }
  for (const file of files) {
    const [invalid] = await eslint.lintText('<template><AcornStack gap="lg" /></template>', { filePath: file });
    assert.deepEqual(invalid.messages.filter(message => message.ruleId === ruleId).map(message => message.messageId), ['gap'], file);
  }
});

test('report lint requires medium group headings and native gaps in marked report stacks', async () => {
  const eslint = new ESLint({ cwd: root });
  const options = { filePath: 'src/LintConsumerProbe.vue' };
  const ruleId = 'standalone-ui/report-titles-and-spacing';
  const script = '<script setup>' +
    'import { AcornStack as Stack, AcornContentSection as Group } from "@es-agentflow/acorn-ui-vue";' +
    'import { AcornHeading as Title } from "./components/AcornTypography";' +
    '</script>';
  const invalid = `<Stack data-composition-type="report" gap="lg">
    <section><Title size="md"><h2>Volume mix</h2></Title><MetricCard /></section>
    <Group layout="split"><Title slot="heading" :size="'sm'"><h2>Token mix</h2></Title><MetricCard /></Group>
  </Stack>`;
  const valid = `<Stack data-composition-type="report">
    <div><MetricCard /></div>
    <AcornViewResult><Stack :gap="'md'">
      <section><Group><template #heading><Title><h2>Volume mix</h2></Title></template><MetricCard /></Group></section>
      <AcornReportCard><Title slot="heading" size="sm"><h3>Nested trend</h3></Title><Stack gap="sm" /></AcornReportCard>
    </Stack></AcornViewResult>
  </Stack>`;
  const messages = async template => {
    const [result] = await eslint.lintText(`${script}<template>${template}</template>`, options);
    assert.equal(result.fatalErrorCount, 0);
    return result.messages.filter(message => message.ruleId === ruleId).map(message => message.messageId);
  };
  assert.deepEqual(await messages(invalid), ['gap', 'headingSlot', 'sectionLayout', 'headingSize']);
  assert.deepEqual(await messages(valid), []);
});

test('report card tables keep their native inset unless the card explicitly opts into flush', async () => {
  const eslint = new ESLint({ cwd: root });
  const options = { filePath: 'src/LintConsumerProbe.vue' };
  const ruleId = 'standalone-ui/report-table-uses-card-inset';
  const script = '<script setup>' +
    'import { AcornReportCard as Report, AcornDataTable as Grid } from "@es-agentflow/acorn-ui-vue";' +
    'import BreakdownCard from "./components/reports/ChartReportCard.vue";' +
    '</script>';
  const messages = async (template, styles = '') => {
    const [result] = await eslint.lintText(`${script}<template>${template}</template>${styles}`, options);
    assert.equal(result.fatalErrorCount, 0);
    return result.messages.filter(message => message.ruleId === ruleId).map(message => message.messageId);
  };

  assert.deepEqual(await messages(
    '<BreakdownCard><template #drilldown><div class="breakdown"><UsageTable /></div></template></BreakdownCard>',
    '<style scoped>.breakdown { margin-inline: calc(-1 * var(--acorn-space-md)); }</style>',
  ), ['override']);
  assert.deepEqual(await messages(
    `<Report :body-inset="compact ? 'flush' : 'padded'">
      <AcornStack :style="{ paddingInlineStart: space }"><Grid /></AcornStack>
    </Report>
    <Report v-bind="options"><Grid slot="drilldown" /></Report>`,
  ), ['inset', 'override', 'inset']);
  assert.deepEqual(await messages(
    '<Report><div class="breakdown"><Grid /></div></Report>',
    '<style scoped>div.breakdown { margin: 0 calc(-1 * var(--acorn-space-md)); }</style>',
  ), ['override']);
  assert.deepEqual(await messages(
    '<Report><div class="breakdown"><Grid /></div></Report><div class="unrelated"><div class="breakdown" /></div>',
    '<style scoped>.unrelated > .breakdown { margin-inline: var(--acorn-space-md); }</style>',
  ), []);
  assert.deepEqual(await messages(
    '<Report><div :class="{ breakdown: details }"><Grid /></div></Report>',
    '<style scoped>.breakdown { margin-inline: calc(-1 * var(--acorn-space-md)); }</style>',
  ), ['override']);

  assert.deepEqual(await messages(
    `<Report><div class="breakdown"><Grid /></div></Report>
    <Report v-bind="options" body-inset="flush"><AcornTable><table /></AcornTable></Report>
    <BreakdownCard :body-inset="'flush'" />
    <Report :body-inset="chartInset"><AcornChart /></Report>
    <AcornContentSection><div class="standalone"><Grid /></div></AcornContentSection>`,
    `<style scoped>
      .breakdown { margin: var(--acorn-space-sm) 0; padding-inline: 0 0; }
      .standalone { margin-inline: var(--acorn-space-md); }
      :not(.breakdown) { padding-inline: var(--acorn-space-md); }
    </style>`,
  ), []);
});

test('numeric table values require the no-wrap marker through the app config', async () => {
  const eslint = new ESLint({ cwd: root });
  const options = { filePath: 'src/LintConsumerProbe.vue' };
  const rule = 'standalone-ui/require-numeric-cell-marker';
  const table = rows => '<AcornTable><table><tbody>' + rows + '</tbody></table></AcornTable>';
  const nativeRows = '<tr><th scope="row">1</th><td><span>{{ row.token_count }}</span></td><td v-text="costReportMoney(row.cost)" /><td>0.000135675 USD</td></tr>';
  const [native] = await eslint.lintText('<template>' + table(nativeRows) + '</template>', options);
  assert.equal(native.fatalErrorCount, 0);
  assert.equal(native.messages.filter(message => message.ruleId === rule).length, 4);

  const script = '<script setup lang="ts">import { AcornDataTable as Grid } from "@es-agentflow/acorn-ui-vue"; const Table = Grid as typeof Grid; const columns = [' +
    '{ id: "description", label: "Description", value: row => row.description },' +
    '{ id: "progress", label: "Progress", alignment: "end", value: row => row.progress },' +
    '{ id: "actions", label: "Run actions", actions: true, alignment: "end", value: () => "" }];' +
    'const table = computed(() => ({ columns }));</script>';
  const slot = marker => '<Table :value="table"><template #cell="{ columnId: id, value: cellValue }">' +
    '<span v-if="id === \'description\'">{{ cellValue }}</span>' +
    '<span v-else-if="id === \'progress\'"' + marker + '>{{ cellValue }}</span>' +
    '</template></Table>';
  const [slotted, unslotted, inertMarker] = await Promise.all(
    [slot(''), '<Table :value="table" />', slot(' :data-acorn-table-numeric="undefined"')].map(async template =>
      (await eslint.lintText(script + '<template>' + template + '</template>', options))[0]),
  );
  for (const result of [slotted, unslotted, inertMarker]) {
    assert.equal(result.fatalErrorCount, 0);
    assert.equal(result.messages.filter(message => message.ruleId === rule && message.severity === 2).length, 1);
  }

  const nativeMarked = table('<tr><th scope="row" data-acorn-table-numeric>1</th>' +
    '<td><span data-acorn-table-numeric>{{ row.token_count }}</span></td>' +
    '<td data-acorn-table-numeric v-text="costReportMoney(row.cost)" />' +
    '<td data-acorn-table-numeric>0.000135675 USD</td><td>{{ row.status === 1 ? "Ready" : "Pending" }}</td></tr>');
  const [valid] = await eslint.lintText(script + '<template><div>' + nativeMarked +
    slot(' data-acorn-table-numeric') + '</div></template>', options);
  assert.equal(valid.fatalErrorCount, 0);
  assert.deepEqual(valid.messages.filter(message => message.ruleId === rule), []);
});

test('the installed shared rules enforce Vue guidance through the app config', async () => {
  const eslint = new ESLint({ cwd: root });
  const options = { filePath: 'src/LintConsumerProbe.vue' };
  const [invalid] = await eslint.lintText('<template><div><button type="button">Open</button><AcornTable><table><thead><tr><th>Actions</th></tr></thead></table></AcornTable></div></template>', options);
  for (const rule of ['acorn/no-raw-controls', 'acorn/no-actions-column-header']) {
    assert.ok(invalid.messages.some(message => message.ruleId === rule && message.severity === 2), `${rule} must reject a violation through the actual app configuration`);
  }
  const [valid] = await eslint.lintText('<script setup lang="ts">const label: string = "Open";</script><template><AcornButton variant="secondary"><button type="button">{{ label }}</button></AcornButton></template>', options);
  assert.deepEqual(valid.messages, []);
});

test('shared CSS guidance and app geometry restrictions both remain active', async () => {
  const options = { configFile: fileURLToPath(new URL('../../stylelint.config.mjs', import.meta.url)), codeFilename: `${root}/src/lint-consumer-probe.css` };
  const invalid = await stylelint.lint({ ...options, code: '.layout { color: #123456; gap: 3px; }' });
  for (const rule of ['acorn/no-raw-color', 'acorn/spacing-named-scale', 'property-disallowed-list']) {
    assert.ok(invalid.results[0].warnings.some(warning => warning.rule === rule && warning.severity === 'error'), `${rule} must reject a violation through the actual app configuration`);
  }
  const removed = await stylelint.lint({ ...options, code: '.layout { gap: var(--acorn-space-sm); }' });
  assert.ok(removed.results[0].warnings.some(warning => warning.rule === 'acorn/known-tokens' && warning.severity === 'error'));
  const valid = await stylelint.lint({ ...options, code: '.layout { display: flex; gap: var(--acorn-space-2); }' });
  assert.deepEqual(valid.results[0].warnings, []);
});

test('the shared placement rules reject loose copy and metadata in the wrong header', async () => {
  const eslint = new ESLint({ cwd: root });
  const options = { filePath: 'src/LintConsumerProbe.vue' };
  const cases = [
    ['acorn/supporting-copy-has-an-anchor', '<AcornMainContent><AcornStack><AcornText><p>Ask an admin to edit.</p></AcornText><AcornCollection /></AcornStack></AcornMainContent>'],
    ['acorn/metadata-matches-header-scope', '<AcornSurfaceHeader data-header-scope="object"><AcornBadge data-metadata-scope="workspace">Active tenant</AcornBadge></AcornSurfaceHeader>'],
  ];
  for (const [rule, template] of cases) {
    const [invalid] = await eslint.lintText(`<template>${template}</template>`, options);
    assert.ok(invalid.messages.some(message => message.ruleId === rule && message.severity === 2), `${rule} must reject a violation through the actual app configuration`);
  }
  const [valid] = await eslint.lintText('<template><AcornMainContent><AcornContentSection><AcornText slot="description"><p>Applies to new agents.</p></AcornText></AcornContentSection></AcornMainContent><AcornNavigation data-header-scope="workspace"><nav aria-label="Product areas"><div data-acorn-navigation-custom><AcornBadge data-metadata-scope="workspace">Active tenant</AcornBadge></div></nav></AcornNavigation></template>', options);
  assert.deepEqual(valid.messages, []);
});

test('the app rejects loading, save and error feedback in UI descriptions', async () => {
  const eslint = new ESLint({ cwd: root });
  const ruleId = 'standalone-ui/no-state-in-descriptions';
  const options = { filePath: 'src/LintConsumerProbe.vue' };
  const cases = [
    `<AcornContentSection><AcornText slot="description"><p>Loading tools…</p></AcornText></AcornContentSection>`,
    `<AcornCollection :value="{ title: 'Tools', description: 'Choose the tools agents can use.', ...(pending && { description: 'Loading tools' }) }" />`,
    `<acorn-surface-header><template #description><div><p>Saved. Removed Get Cached Result.</p></div></template></acorn-surface-header>`,
    `<SettingsSection description="These settings couldn’t be loaded for editing." />`,
    `<AcornPanel><AcornText slot="header-description"><p>{{ saveStatus }}</p></AcornText></AcornPanel>`,
    `<AcornDialog><section><p data-acorn-dialog-description>Save failed.</p></section></AcornDialog>`,
    `<AcornDisclosure><template #description><AcornBadge>{{ errorCount }} problems</AcornBadge></template></AcornDisclosure>`,
    `<AcornContentSection><div slot="description"><div role="alert">{{ message }}</div></div></AcornContentSection>`,
    `<AcornPageContent :value="{ title: 'Tools', description: ready ? '' : 'Loading tools…' }" />`,
    `<AcornConfigurationForm :configuration="{ groups: [{ label: 'Behavior', description: 'Couldn’t load settings.' }], fields: [] }" />`,
  ];
  for (const template of cases) {
    const [result] = await eslint.lintText(`<template>${template}</template>`, options);
    assert.equal(result.fatalErrorCount, 0, template);
    assert.deepEqual(result.messages.filter(message => message.ruleId === ruleId).map(message => message.severity), [2], template);
  }

  const [computed] = await eslint.lintText(`
    <script setup lang="ts">
      import { computed, ref } from 'vue';
      import { AcornCollection as Collection } from '@es-agentflow/acorn-ui-vue';
      const notices = computed(() => pending.value ? 'Saving…' : 'Changes saved.');
      const header = computed(() => ({ description: notices.value }));
      const collection = computed(() => ({ title: 'Tools', ...(showNotice.value ? header.value : {}) }));
      const savedNotice = ref('');
    </script>
    <template>
      <Collection :value="collection" />
      <SettingsSection :description="savedNotice" />
    </template>
  `, options);
  assert.equal(computed.fatalErrorCount, 0);
  assert.deepEqual(computed.messages.filter(message => message.ruleId === ruleId).map(message => message.severity), [2, 2]);
});

test('the app permits durable descriptions and feedback in dedicated states', async () => {
  const eslint = new ESLint({ cwd: root });
  const [result] = await eslint.lintText(`<template>
    <AcornContentSection>
      <AcornText v-if="ready" slot="description"><p>Entries are saved when you create the agent.</p></AcornText>
      <AcornText role="status"><p>Saving…</p></AcornText>
    </AcornContentSection>
    <AcornDisclosure><AcornBadge slot="trailing">{{ errorCount }} problems</AcornBadge></AcornDisclosure>
    <AcornCollection :value="{ title: 'Files', result: { state: 'error', description: 'Couldn’t load files.' } }" />
    <AcornEmptyState><template #description><AcornText><p>Saved searches appear here.</p></AcornText></template></AcornEmptyState>
    <AcornViewResult :value="{ state: 'error', description: loadError }" />
    <TableRecordIdentity :description="row.description" />
    <SettingsSection description="Loading large files may take several minutes." />
    <SettingsSection description="Saving these settings updates the defaults for new agents." />
  </template>`, { filePath: 'src/LintConsumerProbe.vue' });
  assert.equal(result.fatalErrorCount, 0);
  assert.deepEqual(result.messages.filter(message => message.ruleId === 'standalone-ui/no-state-in-descriptions'), []);
});

test('required label markers fail the application lint gate', async () => {
  const eslint = new ESLint({ cwd: root });
  const ruleId = 'standalone-ui/no-required-markers-in-field-labels';
  const badTemplates = [
    '<AcornFormField label="Name (required)"><input required></AcornFormField>',
    '<label for="policy">Policy <span>*</span></label><textarea id="policy"></textarea>',
    '<ModelPickerField :label="ready ? \'Model\' : \'Model (REQUIRED)\'" />',
    '<AcornInput><input :aria-label="`Name (${requiredText})`"></AcornInput>',
    '<fieldset><legend>Required</legend><AcornRadio><label><input type="radio">Prompt</label></AcornRadio></fieldset>',
    '<span id="field-label">Description (required)</span><AcornInput><input aria-labelledby="field-label"></AcornInput>',
    '<AcornConfigurationForm :configuration="{ fields: [{ key: \'name\', kind: \'text\', label: \'Name (required)\' }] }" />',
  ];
  for (const template of badTemplates) {
    const source = '<script setup>const requiredText = "required"</script><template>' + template + '</template>';
    const [result] = await eslint.lintText(source, { filePath: 'src/LintConsumerProbe.vue' });
    assert.equal(result.fatalErrorCount, 0, template);
    assert.equal(result.messages.filter(message => message.ruleId === ruleId).length, 1, template);
  }
  const [typed] = await eslint.lintText(
    'export const fields = [{ key: "name", kind: "text" as const, label: "Name" + " *", required: true }];',
    { filePath: 'src/lint-consumer-probe.ts' },
  );
  assert.equal(typed.messages.filter(message => message.ruleId === ruleId).length, 1);

  const [mapped] = await eslint.lintText(
    'export const formFields = config.fields.map(field => ({ ...field, label: `${field.label} (required)` }));',
    { filePath: 'src/lint-consumer-probe.ts' },
  );
  assert.equal(mapped.messages.filter(message => message.ruleId === ruleId).length, 1);

  const [valid] = await eslint.lintText(`<template>
    <AcornFormField label="Name" error-message="Name is required."><input required></AcornFormField>
    <label>Mode<select required><option>Ask when required</option></select></label>
    <AcornBadge aria-label="Required">Required</AcornBadge>
    <AcornConfigurationForm :configuration="{ fields: [{ key: 'approval', kind: 'select', label: 'Approval', options: [{label: 'Ask when required'}] }] }" />
  </template>`, { filePath: 'src/LintConsumerProbe.vue' });
  assert.equal(valid.fatalErrorCount, 0);
  assert.deepEqual(valid.messages.filter(message => message.ruleId === ruleId), []);
});
