import { expect, test } from 'vitest';
import { isTenantAdminScope } from '../src/lib/agents/grant.js';

test('recognizes tenant admin grants and the wildcards that cover them', () => {
  for (const grant of ['agentflow:admin', 'agentflow:admin:*', 'read agentflow:*', '*']) {
    expect(isTenantAdminScope([grant])).toBe(true);
  }
  for (const grant of ['agentflow:admin:read', 'other:*', 'agentflow:administrator']) {
    expect(isTenantAdminScope([grant])).toBe(false);
  }
  expect(isTenantAdminScope(null)).toBe(false);
});
