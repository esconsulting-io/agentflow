import type { RendererJson } from '@esconsulting-io/acorn-ui-core';
import type { ChatArtifactSelection } from './live-chat';

const regions = [
  { region: 'East', renewals: 18, accounts: 22, revenue: 420_000 },
  { region: 'Central', renewals: 12, accounts: 16, revenue: 310_000 },
  { region: 'West', renewals: 15, accounts: 19, revenue: 365_000 },
];

const dataset = {
  columns: [
    { name: 'region' },
    ...['renewals', 'accounts', 'revenue'].map(name => ({ name, type_family: 'numeric' })),
  ],
  rows: regions,
  total_rows: regions.length,
  truncated: false,
};

const regionalChart = { dataset, label_key: 'region', series: [{ key: 'renewals', label: 'Renewals' }] };
const numericChart = { ...regionalChart, label_key: 'accounts' };

const samples: Readonly<Record<string, { title: string; content: RendererJson }>> = {
  records_table: {
    title: 'Upcoming account renewals',
    content: {
      object_type: 'accounts',
      preview_columns: [
        { key: 'name', label: 'Account' },
        { key: 'renewal', label: 'Renewal' },
        { key: 'status', label: 'Status' },
      ],
      preview_records: [
        { name: 'Juniper Labs', renewal: 'April 15', status: 'Confirmed' },
        { name: 'Harbor Supply', renewal: 'April 23', status: 'In review' },
        { name: 'Redwood Transit', renewal: 'May 6', status: 'Follow-up due' },
      ],
    },
  },
  report: {
    title: 'Quarterly renewal review',
    content: { content: '## Renewal outlook\n\nForty-five accounts are due to renew this quarter. The East region has the largest renewal pipeline.\n\n## Follow-up\n\nConfirm renewal dates and assign an owner to each account still in review.' },
  },
  table: { title: 'Renewals by region', content: { dataset } },
  metric: { title: 'Total renewals', content: { dataset, label: 'Renewals', aggregate: 'sum', field: 'renewals' } },
  line_chart: { title: 'Renewal trends', content: regionalChart },
  bar_chart: { title: 'Renewals by region', content: regionalChart },
  donut_chart: { title: 'Share of renewals by region', content: regionalChart },
  heatmap_chart: { title: 'Regional renewal activity', content: regionalChart },
  scatter_chart: { title: 'Renewals and account counts', content: numericChart },
  bubble_chart: { title: 'Regional renewals and revenue', content: { ...numericChart, size_key: 'revenue' } },
  waterfall_chart: {
    title: 'Quarterly revenue contributions',
    content: {
      dataset, label_key: 'region', value_key: 'revenue',
      baseline: 0, baseline_label: 'Opening revenue', total_label: 'Total revenue',
    },
  },
  beeswarm_chart: { title: 'Distribution of regional revenue', content: { dataset, label_key: 'region', value_key: 'revenue' } },
  chart: {
    title: 'Renewals by quarter',
    content: {
      categories: ['Q1', 'Q2', 'Q3', 'Q4'],
      series: [{ name: 'Renewals', type: 'bar', data: [24, 32, 41, 45] }],
    },
  },
  sparkline: { title: 'Weekly renewal activity', content: { values: [4, 7, 5, 8, 10, 12] } },
  timeline: {
    title: 'Renewal review timeline',
    content: { items: [
      { title: 'Review account list', status: 'completed' },
      { title: 'Confirm the renewal dates', status: 'current' },
      { title: 'Share the renewal outlook', status: 'upcoming' },
    ] },
  },
  quiz: {
    title: 'Renewal review quiz',
    content: { questions: [{
      question: 'What should you confirm before sharing the outlook?',
      options: ['Renewal dates', 'Office locations'], correct: 0,
      explanation: 'The outlook uses confirmed renewal dates.',
    }] },
  },
  kpi_card: {
    title: 'Renewal progress',
    content: { kpis: [{ title: 'Confirmed renewals', value: 45, target: 50, change: 12, trend: 'up' }] },
  },
  word_cloud: {
    title: 'Common renewal topics',
    content: { words: [{ text: 'Onboarding', weight: 20 }, { text: 'Support', weight: 14 }, { text: 'Adoption', weight: 9 }] },
  },
  meetings: {
    title: 'Renewal meetings',
    content: { meetings: [{ name: 'Quarterly renewal review', startDateTime: '2027-04-07T14:00:00Z', timezone: 'America/New_York' }] },
  },
  draft_plan: {
    title: 'Renewal review plan',
    content: { steps: [
      { id: 'accounts', content: 'Review the account list', status: 'completed' },
      { id: 'dates', content: 'Confirm the renewal dates', status: 'in_progress' },
      { id: 'outlook', content: 'Share the renewal outlook', status: 'pending' },
    ] },
  },
  automation: {
    title: 'Weekly renewal digest',
    content: {
      name: 'Weekly renewal digest', status: 'active', triggerText: 'Every Monday',
      steps: [{ label: 'Find upcoming renewals' }, { label: 'Prepare the renewal digest' }],
    },
  },
  tasks_table: {
    title: 'Renewal follow-up tasks',
    content: { tasks: [
      { uuid: 'dates', name: 'Confirm the renewal dates', priority: 'high' },
      { uuid: 'outlook', name: 'Share the renewal outlook', priority: 'normal' },
    ] },
  },
};

export function artifactTypeSample(typeName: string, typeId: string): ChatArtifactSelection | undefined {
  const type = typeName === 'draft_agent_automation' ? 'automation' : typeName;
  if (!Object.hasOwn(samples, type)) return;
  const { title, content } = samples[type]!;
  const id = 'artifact-preview-' + typeId;
  return {
    ref: { id, type, title, state: 'ready' }, status: 'ready',
    value: { id, type, title, content, generating: false },
  };
}
