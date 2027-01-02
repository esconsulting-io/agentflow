// Acorn's recommended design rules plus standalone policies. Shared messages cite the package's
// catalog; app policies cite .agents/skills/acorn-ui-product-design-extension/rules.json.
// General code-quality presets (vue/recommended, typescript-eslint/recommended) are intentionally
// not enabled yet; adding them is a separate decision from the design gate.
import pluginVue from 'eslint-plugin-vue';
import tseslint from 'typescript-eslint';
import vueParser from 'vue-eslint-parser';
import acorn from '@es-agentflow/acorn-ui-lint/eslint';
import standaloneUi from './scripts/eslint/standalone-ui.mjs';
import { agentLabLayoutViews, sectionNavigationHostFiles, sectionNavigationLayoutFile } from './scripts/ui-compositions.mjs';
import { routedViews } from './src/lib/routed-views.ts';

const SKILL = '.agents/skills/acorn-ui-product-design-extension/SKILL.md';

const migratedViews = [
  { file: routedViews.analytics.file, tabs: true, header: 'omitted', recovery: ['viewResult'] },
  { file: routedViews.evaluations.file, tabs: true, header: 'omitted', recovery: ['runFeedback', 'setFeedback', 'resultFeedback'] },
  { file: routedViews.usage.file, tabs: true, header: 'omitted', recovery: ['hostFailure', 'metricsResult'] },
  { file: routedViews.cost.file, tabs: true, header: 'omitted', recovery: ['hostFailure'] },
];

const reportRegions = {
  [routedViews.analytics.file]: 'AcornStack',
  'src/components/lab/evaluations/EvaluationResults.vue': 'section',
  [routedViews.usage.file]: 'AcornStack',
  'src/components/cost/CostOverview.vue': 'section',
  'src/components/cost/CostBreakdown.vue': 'AcornStack',
};

const usageReportBodies = Object.values(routedViews.usage.tabs).flatMap(({ regions }) =>
  Object.values(regions)
    .filter(region => region.kind === 'report' && region.parent === 'usage-shell')
    .map(region => region.files[0]));

export default [
  { ignores: ['dist/**', 'node_modules/**', '.wrangler/**', 'prototypes/**', 'public/**', 'test-results/**', 'playwright-report/**', ] },
  ...acorn.configs.strict,
  { plugins: { vue: pluginVue } },
  // Change-scoped lint also reads typed test fixtures.
  {
    files: ['examples/element-hosts/**/*.{ts,tsx}', 'integration/{src,tests}/**/*.{ts,tsx}', 'tests/**/*.ts', 'scripts/**/*.ts', 'server/**/*.ts', 'playwright*.ts'],
    languageOptions: { parser: tseslint.parser, parserOptions: { sourceType: 'module' } },
  },
  {
    files: ['integration/{src,tests}/**/*.vue'],
    languageOptions: { parser: vueParser, parserOptions: { parser: tseslint.parser, sourceType: 'module', extraFileExtensions: ['.vue'] } },
  },
  {
    files: ['tests/**/*.vue'],
    languageOptions: { parser: vueParser, parserOptions: { parser: tseslint.parser, sourceType: 'module', extraFileExtensions: ['.vue'] } },
    rules: { 'acorn/no-raw-controls': 'off' },
  },
  {
    files: ['src/**/*.vue'],
    processor: pluginVue.processors['.vue'],
    plugins: { 'standalone-ui': standaloneUi },
    languageOptions: {
      parser: vueParser,
      parserOptions: { parser: tseslint.parser, ecmaVersion: 'latest', sourceType: 'module', extraFileExtensions: ['.vue'] },
    },
    linterOptions: { reportUnusedDisableDirectives: 'error' },
    rules: {
      'vue/comment-directive': ['error', { reportUnusedDisableDirectives: true }],
      'standalone-ui/primary-button-is-last': 'error',
      'standalone-ui/dialog-close-uses-header-icon': 'error',
      'standalone-ui/no-task-footer-dismissal': 'error',
      'standalone-ui/no-state-in-descriptions': 'error',
      'standalone-ui/collection-filter-has-column': 'error',
      'standalone-ui/require-numeric-cell-marker': 'error',
      'standalone-ui/model-chip-inline-in-tables': 'error',
      'standalone-ui/require-collection-filter-set': 'error',
      'standalone-ui/report-card-menu-uses-small-trigger': 'error',
      'standalone-ui/report-card-chart-controls-in-actions': 'error',
      'standalone-ui/report-titles-and-spacing': 'error',
      'standalone-ui/report-table-uses-card-inset': 'error',

      // standalone/icons-through-appicon (built-in rule)
      'vue/no-restricted-html-elements': ['error', {
        element: ['svg'],
        message: `Inline <svg> duplicates icon artwork the app already maps. Render icons with <AppIcon name="…"/> and add a role in src/lib/icons.ts. [standalone/icons-through-appicon · ${SKILL}#icons]`,
      }],
      // standalone/no-inline-presentation-style (built-in rule)
      'vue/no-restricted-static-attribute': ['error', {
        key: 'style',
        message: `A static style="" attribute bypasses the CSS design gate (stylelint never sees it). Move geometry into the component's <style scoped> block; presentation belongs to Acorn. [standalone/no-inline-presentation-style · ${SKILL}#native-acorn-styling]`,
      }],
    },
  },
  // AppIcon is the one place that draws icon artwork (for icons Acorn does not ship), so it is the
  // single exemption from standalone/icons-through-appicon.
  { files: ['src/components/AppIcon.vue'], rules: { 'vue/no-restricted-html-elements': 'off' } },
  {
    files: ['src/**/*.{ts,vue}'],
    plugins: { 'standalone-ui': standaloneUi },
    languageOptions: { parser: vueParser, parserOptions: { parser: tseslint.parser, sourceType: 'module' } },
    rules: {
      'standalone-ui/no-required-markers-in-field-labels': 'error',
      // standalone/icons-through-appicon (built-in rule)
      'no-restricted-imports': ['error', {
        patterns: [{
          group: ['@useagentflow/sdk', '@useagentflow/sdk/*'],
          message: 'Use the public Core SDK for AgentFlow requests.',
        }, {
          group: ['@tabler/*', 'lucide*', '@heroicons/*', '@mdi/*', '@iconify/*', 'vue-feather*', '@fortawesome/*'],
          message: `Views must not import an icon library directly; that creates a second place to change icon selection. Use <AppIcon name="…"/> and map the role in src/lib/icons.ts. [standalone/icons-through-appicon · ${SKILL}#icons]`,
        }],
      }],
    },
  },
  {
    files: ['src/components/lab/**/*.vue', 'src/DesignRuleFixture.vue'],
    plugins: { 'standalone-ui': standaloneUi },
    rules: {
      'standalone-ui/navigation-toggle-is-leading': 'error',
      'standalone-ui/management-collection-row-dividers': 'error',
      'standalone-ui/tabbed-collection-uses-page-header': 'error',
    },
  },
  {
    files: ['src/lib/workspace-navigation.ts'],
    plugins: { 'standalone-ui': standaloneUi },
    rules: {
      'standalone-ui/require-declared-navigation-path': 'error',
      'standalone-ui/validate-agent-lab-view-header': 'error',
    },
  },
  {
    files: [sectionNavigationLayoutFile],
    plugins: { 'standalone-ui': standaloneUi },
    rules: {
      'standalone-ui/require-section-navigation-headers': ['error', 'layout'],
      'standalone-ui/navigation-toggle-is-leading': 'error',
    },
  },
  {
    files: sectionNavigationHostFiles,
    plugins: { 'standalone-ui': standaloneUi },
    rules: { 'standalone-ui/require-section-navigation-headers': ['error', 'host'] },
  },
  ...agentLabLayoutViews.map(({ id, file, layoutHost }) => ({
    files: [layoutHost ?? file],
    plugins: { 'standalone-ui': standaloneUi },
    rules: { 'standalone-ui/require-agent-lab-layout': ['error', id] },
  })),
  ...migratedViews.map(({ file, tabs, header, recovery }) => ({
    files: [file],
    plugins: { 'standalone-ui': standaloneUi },
    rules: {
      'standalone-ui/require-declared-view-regions': ['error', { tabs, header }],
      'standalone-ui/require-declared-data-states': ['error', recovery],
    },
  })),
  ...Object.entries(reportRegions).map(([file, owner]) => ({
    files: [file],
    plugins: { 'standalone-ui': standaloneUi },
    rules: { 'standalone-ui/require-declared-report-region': ['error', owner] },
  })),
  {
    files: usageReportBodies,
    rules: { 'standalone-ui/report-titles-and-spacing': ['error', 'report-body'] },
  },
  {
    files: ['src/lib/routed-views.ts'],
    plugins: { 'standalone-ui': standaloneUi },
    rules: { 'standalone-ui/require-declared-routed-view': 'error' },
  },
];
