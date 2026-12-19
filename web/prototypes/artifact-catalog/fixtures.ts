import { parseArtifactTypes, type ArtifactTypeRecord } from '../../src/lib/artifacts';
import demo from '../../public/demo/artifacts.json';

const demoTypes = parseArtifactTypes(demo.types);
const base = demoTypes[0];
const inline = 'inline';
const panel = 'panel';
const chartInstructions = [
  'Use Chart when comparing values across categories or showing how a measure changes over time.',
  '',
  '- Give the chart a title that names the measure.',
  '- Include labels and units for the values you show.',
  '- Use a line for a time trend and bars to compare categories.',
].join('\n');

const systemSamples = [
  ['chart', 'Chart', inline, 'Visualize a dataset as a line, bar, donut, scatter, bubble, heatmap, waterfall or beeswarm chart.'],
  ['html_canvas', 'HTML Canvas', inline, 'Render a self-contained HTML document inline with sandboxed HTML and CSS.'],
  ['kpi_card', 'KPI cards', inline, 'Show measured dashboard values with supplied changes or targets.'],
  ['metric', 'Metric', inline, 'Aggregate a field from an authorized dataset into a single metric.'],
  ['draft_plan', 'Plan', panel, 'Review a multi-step plan produced by the planning tool.'],
  ['quiz', 'Quiz', inline, 'Present questions with supplied answers and immediate feedback.'],
  ['report', 'Report', panel, 'Read, edit and download a standalone Markdown document.'],
  ['sparkline', 'Sparkline', inline, 'Show a compact numeric trend from an ordered series.'],
  ['spreadsheet', 'Spreadsheet', panel, 'Work with saved spreadsheets, multiple sheets and calculated formulas.'],
  ['table', 'Table', inline, 'Present structured data in a general-purpose table.'],
  ['timeline', 'Timeline', inline, 'Show dated events or explicit progress states in the conversation.'],
] as const;

export function sampleRecords(): ArtifactTypeRecord[] {
  const custom = demoTypes[1];
  return [
    ...systemSamples.map(([name, label, display_mode, description]) => ({
      ...base, id: 'preview-' + name, name, label, display_mode, description, editable: false,
      body: name === 'chart' ? chartInstructions : description,
    })),
    ...demoTypes.slice(1).map((record) => ({ ...record })),
    {
      ...custom,
      id: 'preview-renewal-summary',
      name: 'renewal_summary',
      label: 'Renewal summary',
      description: 'Highlight the most important renewal risks for an account.',
      body: 'Summarize the renewal risk and next step in the `/summary` field.',
      display_mode: 'panel',
      supports_streaming: false,
      has_custom_renderer: true,
      mdx_source: '@surface summary catalog=basic\n@root\n<Text id="summary">{{ /summary }}</Text>',
      example_data: { '/summary': 'Juniper Labs · Confirm the renewal date with the account owner.' },
    },
    {
      ...custom,
      id: 'preview-renewal-note',
      name: 'renewal_note',
      label: 'Renewal note',
      description: 'Display a short note about an upcoming renewal.',
      body: 'Provide the title of the renewal note.',
      supports_streaming: false,
      has_custom_renderer: true,
      render_spec: {
        version: 1,
        sections: [{ key: 'summary', title: 'Summary', description: null, fields: [{ key: 'title', label: 'Title', kind: 'text' }] }],
      },
      example_content: { title: 'Confirm the renewal date' },
    },
  ];
}
