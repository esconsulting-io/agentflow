import { z } from 'zod';

export const waitRef = z.object({ id: z.string().regex(/^gcont_[a-zA-Z0-9]+$/), title: z.string().min(1) });
export const scheduleRef = z.object({ automationUuid: z.string().uuid(), triggerKind: z.literal('SCHEDULE') });
export type AutomationRef = ({ kind: 'wait' } & z.infer<typeof waitRef>) | { kind: 'recurring'; id: string };
const instant = z.string().datetime({ offset: true }).transform(Date.parse);
const wait = z.object({
  id: z.string(),
  summary: z.string(),
  resume_at: instant,
  status: z.enum(['active', 'completed', 'failed', 'cancelled']),
});
const schedule = z.object({
  automationUuid: z.string(),
  name: z.string(),
  agentName: z.string(),
  instructions: z.string(),
  triggerKind: z.literal('SCHEDULE'),
  triggerText: z.string(),
  scheduleTimezone: z.string().min(1),
  status: z.enum(['ACTIVE', 'PAUSED', 'ARCHIVED']),
  nextRunAt: instant.nullable(),
  lastRun: z.object({ at: instant, outcome: z.string() }).nullable(),
  runsAs: z.object({ name: z.string() }),
  owner: z.object({ isMe: z.boolean() }),
  autoApproveTools: z.array(z.object({ tool: z.string() })),
});
export type Action = 'pause' | 'resume' | 'cancel';
export type AutomationTransport = (
  conversationId: string,
  record: AutomationRef,
  signal: AbortSignal,
  action?: Action,
) => Promise<unknown>;

export function automationState(record: AutomationRef, data: unknown) {
  if (record.kind === 'wait') {
    const row = wait.parse(data);
    if (row.id !== record.id) throw Error('Wait identity changed');
    const states = { active: 'Waiting', cancelled: 'Cancelled', completed: 'Timer elapsed', failed: 'Failed' } as const;
    return {
      ...record,
      instructions: row.summary,
      status: states[row.status],
      next: row.status === 'active' ? row.resume_at : null,
      editable: row.status === 'active',
    };
  }
  const row = schedule.parse(data);
  if (row.automationUuid !== record.id) throw Error('Schedule identity changed');
  const states = { ACTIVE: 'Active', PAUSED: 'Paused', ARCHIVED: 'Cancelled' } as const;
  return {
    ...record,
    title: row.name,
    agent: row.agentName,
    instructions: row.instructions,
    owner: row.runsAs.name,
    status: states[row.status],
    editable: row.owner.isMe && row.status !== 'ARCHIVED',
    next: row.status === 'ACTIVE' ? row.nextRunAt : null,
    schedule: row.triggerText,
    zone: row.scheduleTimezone,
    lastRun: row.lastRun,
    approvals: row.autoApproveTools.length ? row.autoApproveTools.map((item) => item.tool).join(', ') : 'None',
  };
}
