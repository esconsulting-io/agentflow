import assert from 'node:assert/strict';
import test from 'node:test';
import { scopedCacheReport } from '../src/lib/scoped-cache-report.ts';

test('Scoped caching accepts exact scope references from any directory without repairing identifiers', () => {
  const schema = scopedCacheReport.shape.scope;
  for (const scope_type of ['region', 'plant']) {
    const scope = { provider: 'places', scope_type, scope_id: 'west' };
    assert.deepEqual(schema.parse(scope), scope);
    for (const key of Object.keys(scope)) {
      for (const invalid of ['', ' west', 'west ', 1, null]) {
        assert.equal(schema.safeParse({ ...scope, [key]: invalid }).success, false);
      }
    }
  }
});
