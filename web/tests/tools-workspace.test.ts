import assert from 'node:assert/strict';
import { test } from 'node:test';
import { parseToolsHost, toolsContextKey } from '../src/lib/tools-workspace.ts';
import { defaultDemoContext } from '../src/lib/demo-scope-directory.ts';

test('Tools readiness rejects malformed capability data rather than granting editing', () => {
  const ready = { state: 'ready', permissions: { manage: false, approval: false, execute: true }, mainAgentId: null };
  const host = parseToolsHost(ready);
  ready.permissions.manage = true;
  assert.equal(host.permissions.manage, false);
  for (const invalid of [null, [], { ...ready, permissions: {} }, { ...ready, permissions: { manage: true } },
    { ...ready, state: 'unknown' }, { ...ready, mainAgentId: '' }]) {
    assert.throws(() => parseToolsHost(invalid), /Invalid Tools workspace/);
  }
});

test('Tools request identity includes provider and full ancestry rather than display labels', () => {
  const same = structuredClone(defaultDemoContext);
  const original = toolsContextKey(same);
  same.path!.segments[0]!.display_name = 'Renamed product';
  assert.equal(toolsContextKey(same), original);
  same.path!.path[0]!.scope_id = 'boreal';
  assert.notEqual(toolsContextKey(same), original);
  const otherProvider = structuredClone(defaultDemoContext);
  otherProvider.provider.provider_id = 'other-provider';
  assert.notEqual(toolsContextKey(otherProvider), original);
});
