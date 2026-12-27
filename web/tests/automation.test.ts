import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { automationState } from '../src/artifacts/automation.ts';

test('a schedule shows only the current active run and rejects a mismatched response', () => {
  const record = { kind: 'recurring', id: 'weekly' } as const;
  const data = {
    automationUuid: record.id,
    name: 'Pipeline',
    agentName: 'Agent',
    instructions: 'Review',
    triggerKind: 'SCHEDULE',
    triggerText: 'Every Monday',
    scheduleTimezone: 'America/New_York',
    nextRunAt: '2026-12-28T14:00:00Z',
    lastRun: null,
    owner: { isMe: true },
    runsAs: { name: 'Owner' },
    autoApproveTools: [],
  };
  for (const status of ['PAUSED', 'ARCHIVED']) {
    const state = automationState(record, { ...data, status });
    assert.equal(state.next, null);
    assert.equal(state.editable, status === 'PAUSED');
  }
  const nextRunAt = '2027-01-04T14:00:00Z';
  const active = { ...data, status: 'ACTIVE', nextRunAt };
  assert.equal(automationState(record, active).next, Date.parse(nextRunAt));
  assert.throws(() => automationState({ ...record, id: 'other' }, active), /identity/);
});

test('cancelled waits lose their countdown and cannot be cancelled again', () => {
  const record = { kind: 'wait', id: 'gcont_123', title: 'Deployment' } as const;
  const data = { id: record.id, summary: 'Check', resume_at: '2026-12-28T14:00:00Z' };
  assert.equal(automationState(record, { ...data, status: 'active' }).next, Date.parse(data.resume_at));
  const cancelled = automationState(record, { ...data, status: 'cancelled' });
  assert.equal(cancelled.next, null);
  assert.equal(cancelled.editable, false);
});
