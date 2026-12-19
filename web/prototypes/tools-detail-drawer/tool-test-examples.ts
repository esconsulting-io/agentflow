import type { ToolInfo } from '../../src/lib/tool-settings';
import type { PreviewTool } from './tool-edit-settings';

type AssignedAgent = NonNullable<ToolInfo['agents']>[number];

type ToolTestExample = (args: Record<string, unknown>) => unknown;

export interface ToolTestTarget {
  agent: AssignedAgent;
  schema: Record<string, unknown>;
  requiresApproval: boolean;
  execute: (args: Record<string, unknown>, approved?: boolean) => unknown;
}

const accounts = [
  { id: 'acc_northstar_health', name: 'Northstar Health', domain: 'northstarhealth.example', status: 'active', segment: 'Enterprise', renewal_date: '2027-03-31' },
  { id: 'acc_northstar_labs', name: 'Northstar Labs', domain: 'northstarlabs.example', status: 'at_risk', segment: 'Growth', renewal_date: '2027-01-15' },
  { id: 'acc_cedar_ridge', name: 'Cedar Ridge', domain: 'cedarridge.example', status: 'active', segment: 'Growth', renewal_date: '2027-04-30' },
];

function searchAccounts(args: Record<string, unknown>) {
  const query = String(args.query).trim().toLowerCase();
  const filters = args.filters as { status?: string; renewal_before?: string; segments?: string[] } | undefined;
  const sort = args.sort as { field?: unknown; descending?: unknown }[] | undefined;
  const results = accounts.filter(account =>
    (account.name.toLowerCase().includes(query) || account.domain.includes(query))
    && (!filters?.status || account.status === filters.status)
    && (!filters?.renewal_before || account.renewal_date < filters.renewal_before)
    && (!Array.isArray(filters?.segments) || filters.segments.includes(account.segment)),
  );
  for (const item of sort ?? []) {
    if (!item || (item.field !== 'name' && item.field !== 'renewal_date')) {
      throw new Error('Search accounts couldn’t run with that sort field. Change Sort to use name or renewal_date, then run the tool again.');
    }
  }
  if (sort?.length) {
    results.sort((a, b) => {
      for (const item of sort) {
        const field = item.field === 'name' ? 'name' : 'renewal_date';
        const order = a[field].localeCompare(b[field]);
        if (order) return item.descending === true ? -order : order;
      }
      return 0;
    });
  }
  return { accounts: results.slice(0, typeof args.limit === 'number' ? args.limit : 25) };
}

const toolTestExamples: Partial<Record<string, ToolTestExample>> = {
  'search-accounts': searchAccounts,
  'get-workspace-time': () => new Intl.DateTimeFormat('en-US', { timeZone: 'America/New_York', dateStyle: 'medium', timeStyle: 'long' }).format(new Date()),
  'draft-renewal-reminder': args => ({ account_id: args.account_id, channel: args.channel, cc_account_owner: args.cc_account_owner, status: 'drafted' }),
  'build-account-brief': args => {
    const account = accounts.find(item => item.id === args.account_id);
    if (!account) throw new Error('Account not found. Enter a sample account ID from Search accounts and run the tool again.');
    return {
      account_id: account.id,
      brief: `${account.name} is an ${account.status} ${account.segment} account. Renewal is ${account.renewal_date}.`,
    };
  },
};

export function prepareToolTest(tool: PreviewTool): { target: ToolTestTarget | null; reason?: string } {
  if (tool.enabled === 'Disabled') return { target: null, reason: 'This tool is disabled.' };
  const info = tool.toolInfo;
  const assignedAgents = info?.agents ?? [];
  const agent = assignedAgents.find(assignment => assignment.name === 'MainAgent') ?? assignedAgents[0];
  if (!agent) return { target: null, reason: 'This tool is not assigned to an agent.' };
  if (!info?.inputSchema) return { target: null, reason: 'The input schema is unavailable.' };
  const example = toolTestExamples[tool.id];
  if (!example) return { target: null, reason: 'A sample runner is unavailable for this tool.' };
  const requiresApproval = tool.requiresApproval ?? false;
  const fixedArguments = Object.fromEntries((tool.lockableArguments ?? []).flatMap(argument => {
    const saved = tool.lockedArguments?.[argument.name];
    const value = saved ?? argument.defaultValue;
    return value === null ? [] : [[argument.name, value]];
  }));

  return {
    target: {
      agent,
      schema: info.inputSchema,
      requiresApproval,
      execute(args, approved = false) {
        if (tool.enabled === 'Disabled' || !info.agents?.some(assignment => assignment.id === agent.id)) {
          throw new Error('This tool is no longer available to the test agent.');
        }
        if (requiresApproval && !approved) throw new Error('This agent requires approval for the test.');
        return example({ ...args, ...fixedArguments });
      },
    },
  };
}
