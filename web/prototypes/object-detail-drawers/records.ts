import { parseArtifactTypeSummary } from '../../src/lib/responses/artifacts.ts';
import demoArtifacts from '../../public/demo/artifacts.json';

export type Fact = { label: string; value: string };
export type DetailRow = Fact & { key: string; maxLines?: number; controlId?: string };
export type Settings = { email: boolean; phone: boolean };
export type DetailRecord = {
  id: string;
  name: string;
  description: string;
  facts: readonly Fact[];
  settings?: Settings;
  tags?: string;
  files?: Readonly<Record<string, string>>;
  preview?: ReturnType<typeof parseArtifactTypeSummary>;
};
export type Catalog = {
  key: 'single' | 'skill' | 'artifact';
  title: string;
  name: string;
  objectName: string;
  icon: 'page.guardrails' | 'page.skills' | 'page.artifacts';
  records: readonly DetailRecord[];
};

const source = (value: string): Fact => ({ label: 'Source', value });
const scope = (value: string): Fact => ({ label: 'Scope', value });
const status: Fact = { label: 'Status', value: 'Available' };

function artifact(id: string, name: string, description: string, summary: string, nextStep: string) {
  return parseArtifactTypeSummary({
    ...demoArtifacts.types[1],
    id, name: id, label: name, description, display_mode: 'panel',
    render_spec: {
      version: 1,
      sections: [{
        key: 'overview', title: 'Overview',
        fields: [
          { key: 'account', label: 'Account', kind: 'text' },
          { key: 'summary', label: 'Summary', kind: 'text' },
          { key: 'next_step', label: 'Next step', kind: 'text' },
        ],
      }],
    },
    example_content: { account: 'Northwind Studio', summary, next_step: nextStep },
  });
}

const accountBrief = artifact('account-brief', 'Account health brief',
  'Summarizes an account’s health, renewal risks, and next steps for the account team.',
  'Adoption is steady across the account. The renewal conversation is waiting on confirmation from the new executive sponsor.',
  'Confirm the sponsor and schedule the renewal review.');
const onboardingBrief = artifact('onboarding-brief', 'Onboarding brief',
  'Summarizes milestones and open decisions for a new customer implementation.',
  'Workspace setup is complete. The customer has chosen two teams for the pilot.',
  'Share the training agenda with the pilot leads.');

export const catalogs: readonly Catalog[] = [
  {
    key: 'single', title: 'Guardrails', objectName: 'guardrail', name: 'Single panel', icon: 'page.guardrails',
    records: [
      {
        id: 'sensitive-data', name: 'Sensitive data check',
        description: 'Checks agent responses for sensitive customer data before they’re sent.',
        facts: [
          { label: 'Applies to', value: 'Response' },
          { label: 'Execution mode', value: 'Blocking' },
          { label: 'Evaluator', value: 'Deterministic' },
          scope('Workspace'),
        ],
        settings: { email: true, phone: false },
      },
      {
        id: 'contact-data', name: 'Contact data check',
        description: 'Checks incoming messages for contact details before the agent processes them.',
        facts: [
          { label: 'Applies to', value: 'Prompt' },
          { label: 'Execution mode', value: 'Blocking' },
          { label: 'Evaluator', value: 'Deterministic' },
          scope('Workspace'),
        ],
        settings: { email: true, phone: true },
      },
    ],
  },
  {
    key: 'skill', title: 'Skills', objectName: 'skill', name: 'Split panel · Skill', icon: 'page.skills',
    records: [
      {
        id: 'account-health', name: 'Account health review',
        description: 'A playbook for assessing customer risk using product activity, support history, and renewal milestones.',
        facts: [status, source('User'), scope('Workspace')],
        tags: 'Customer success',
        files: {
          'SKILL.md': '# Account health review\n\nPrepare a concise assessment for the account owner before a renewal conversation.\n\n## Review the account\n\n1. Compare active users and key actions over the last 30 days.\n2. Summarize open support issues and recent customer feedback.\n3. Identify risks, name their owners, and give each one a next step.\n\n## Deliver the brief\n\nUse the account brief template. Lead with the account’s health and support each conclusion with evidence.',
          'references/health-signals.md': '# Health signals\n\nLook for changes in active usage, adoption of core workflows, and the age of open support issues.',
          'templates/account-brief.md': '# Account brief\n\n- Account owner\n- Current health\n- Renewal risks\n- Next steps',
          'templates/fields.json': '{\n  "fields": ["owner", "health", "risks", "next_steps"]\n}',
        },
      },
      {
        id: 'handoff', name: 'Support handoff',
        description: 'Write a support handoff that gives the next teammate enough context to take ownership.',
        facts: [status, source('User'), scope('Workspace')],
        tags: 'Support',
        files: {
          'SKILL.md': '# Support handoff\n\nList the customer’s goal, the actions already taken, and the next step. Include links to open issues the next teammate should check.',
        },
      },
    ],
  },
  {
    key: 'artifact', title: 'Artifacts', objectName: 'artifact', name: 'Split panel · Artifact', icon: 'page.artifacts',
    records: [accountBrief, onboardingBrief].map(preview => ({
      id: preview.id,
      name: preview.label ?? preview.name,
      description: preview.description ?? '',
      facts: [status, source('User')],
      preview,
    })),
  },
];
