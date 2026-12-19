import type { PreviewTool } from './tool-edit-settings';

export const sampleTools: PreviewTool[] = [
  {
    id: 'search-accounts',
    name: 'Search accounts',
    description: 'Resolves company names and domains to customer account IDs.',
    enabled: 'Enabled',
    group: 'Customer records',
    toolInfo: {
      name: 'search_accounts',
      source: 'toolkit',
      agentId: null,
      agents: [{ id: 'customer-operations', name: 'Customer Operations' }, { id: 'main', name: 'MainAgent' }],
      revision: 3,
      inputSchema: {
        type: 'object',
        required: ['query'],
        properties: {
          query: { type: 'string', description: 'Matches full or partial names and domains, ignoring case.' },
          filters: {
            type: 'object',
            description: 'Combines all criteria with AND.',
            properties: {
              status: { type: 'string', enum: ['active', 'at_risk', 'churned'], description: 'Lifecycle stage, one of active, at_risk, or churned.' },
              renewal_before: { type: 'string', description: 'Exclusive renewal cutoff date in YYYY-MM-DD format.' },
              segments: { type: 'array', items: { type: 'string' } },
            },
          },
          sort: {
            type: 'array',
            description: 'Sort results by one or more fields, in priority order.',
            items: {
              type: 'object',
              required: ['field'],
              properties: {
                field: { type: 'string' },
                descending: { type: 'boolean', description: 'Sort largest or latest values first.' },
              },
            },
          },
          limit: { type: 'integer', minimum: 1, maximum: 100, default: 25, description: 'Maximum number of accounts to return. Defaults to 25.' },
        },
      },
    },
  },
  {
    id: 'get-workspace-time',
    name: 'Get workspace time',
    description: 'Return the current date and time in the workspace time zone.',
    enabled: 'Enabled',
    group: 'Workspace',
    toolInfo: {
      name: 'get_workspace_time',
      source: 'system',
      agentId: null,
      agents: [{ id: 'main', name: 'MainAgent' }],
      revision: 1,
      inputSchema: { type: 'object', properties: {} },
    },
  },
  {
    id: 'lookup-ticket',
    name: 'Look up a ticket',
    description: 'Find a support ticket by its reference number.',
    enabled: 'Disabled',
    group: 'Support',
    mcpServer: 'Support desk MCP',
    toolInfo: {
      name: 'lookup_ticket',
      source: 'mcp',
      agentId: null,
      revision: 1,
    },
  },
  {
    id: 'draft-renewal-reminder',
    name: 'Draft renewal reminder',
    description: 'Prepare a reminder for an upcoming account renewal.',
    enabled: 'Enabled',
    group: 'Customer records',
    uploadedModule: 'Renewals toolkit',
    tags: ['renewals'],
    requiresApproval: true,
    toolInfo: {
      name: 'draft_renewal_reminder',
      source: 'toolkit',
      agentId: null,
      agents: [{ id: 'customer-operations', name: 'Customer Operations' }, { id: 'renewals', name: 'Renewals' }],
      revision: 1,
      inputSchema: {
        type: 'object',
        required: ['account_id', 'channel'],
        properties: {
          account_id: { type: 'string', title: 'Account ID', description: 'Account ID from Search accounts.' },
          channel: { type: 'string', enum: ['email', 'in_app'], description: 'Where the reminder would appear.' },
          cc_account_owner: { type: 'boolean', description: 'Include the account owner on the draft.' },
        },
      },
    },
  },
  {
    id: 'build-account-brief',
    name: 'Build account brief',
    description: 'Compile account facts into a short brief for a customer meeting.',
    enabled: 'Enabled',
    group: 'Customer records',
    icon: 'page.files',
    tags: ['accounts', 'briefs'],
    toolInfo: {
      name: 'build_account_brief',
      source: 'custom',
      agentId: 'main',
      agents: [{ id: 'main', name: 'MainAgent' }],
      revision: 1,
      inputSchema: {
        type: 'object',
        required: ['account_id'],
        properties: {
          account_id: { type: 'string', title: 'Account ID', description: 'Account ID from Search accounts.' },
        },
      },
    },
  },
];
