import test from 'node:test';
import assert from 'node:assert/strict';
import { validateRelease } from '../scripts/ci/release-candidate.mjs';

const revision = 'a'.repeat(40);
const candidate = () => ({ eventName: 'push', event: { ref: 'refs/heads/main', before: 'b'.repeat(40), after: revision },
  revision, sha: revision, ref: 'refs/heads/main',
  needs: { 'build-worker': { result: 'success' }, ci: { result: 'success' } } });

test('only the fully validated exact main revision is eligible for deployment', () => {
  assert.equal(validateRelease(candidate()), revision);
  for (const change of [{ revision: 'c'.repeat(40) }, { sha: 'c'.repeat(40) }, { eventName: 'pull_request' },
    { eventName: 'workflow_dispatch' }, { ref: 'refs/heads/feature' },
    { event: { ref: 'refs/heads/main', after: 'c'.repeat(40) } },
    { event: { ref: 'refs/heads/main', after: revision, deleted: true } }]) {
    assert.throws(() => validateRelease({ ...candidate(), ...change }));
  }
});

test('a failed, skipped, cancelled, incomplete or missing CI run cannot authorize deployment', () => {
  for (const name of ['build-worker', 'ci'] as const) {
    for (const result of ['failure', 'skipped', 'cancelled', 'neutral', 'timed_out', null]) {
      const input = candidate();input.needs[name] = { result } as never;
      assert.throws(() => validateRelease(input), /successful CI run/);
    }
    const input = candidate();delete (input.needs as Record<string, unknown>)[name];
    assert.throws(() => validateRelease(input), /successful CI run/);
  }
  assert.throws(() => validateRelease({ ...candidate(), needs: null }), /successful CI run/);
});
