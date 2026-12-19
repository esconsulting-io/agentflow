import test from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import { validateRelease } from '../scripts/ci/release-candidate.mjs';
import { supersedingRun } from '../scripts/ci/superseded-deploy.mjs';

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

const require = createRequire(import.meta.resolve('eslint'));
const { load } = require('js-yaml');
const workflow = (name: string) => load(readFileSync(new URL(`../../.github/workflows/${name}.yml`, import.meta.url), 'utf8'));

test('the deployed workflow waits for the exact Worker build and CI and cannot use a manual or PR trigger', () => {
  const release = workflow('web-deploy-dev'), deploy = release.jobs.deploy;
  assert.deepEqual(Object.keys(release.on), ['push']);
  assert.deepEqual(release.on.push.branches, ['main']);
  assert.deepEqual([...(deploy.needs ?? [])].sort(), ['build-worker', 'ci']);
  assert.equal(deploy.if, undefined);
  assert.equal(release.jobs.ci.uses, './.github/workflows/web-ci.yml');
  const build = release.jobs['build-worker'].steps.find((step: { uses?: string }) => step.uses === 'actions/cache/save@v4');
  const restore = deploy.steps.find((step: { uses?: string }) => step.uses === 'actions/cache/restore@v4');
  assert.equal(build.with.path, 'web/dist/client\nweb/dist/worker\n');
  assert.equal(restore.with.path, 'web/dist/client\nweb/dist/worker\n');
  assert.ok(deploy.steps.some((step: { name?: string; run?: string }) =>
    step.name === 'Verify the cached client and Worker builds' && step.run === 'test -d dist/client && test -d dist/worker'));
  assert.equal(deploy.steps[0].with.ref, '${{ github.sha }}');
  const gate = deploy.steps.findIndex((step: { run?: string }) => step.run?.includes('scripts/ci/release-candidate.mjs'));
  const publish = deploy.steps.findIndex((step: { run?: string }) => step.run?.includes('wrangler deploy'));
  assert.ok(gate > 0 && publish > gate);
  assert.equal(deploy.steps[gate].env.CI_RELEASE_NEEDS, '${{ toJSON(needs) }}');
  for (const job of Object.values(release.jobs) as { 'continue-on-error'?: unknown }[]) assert.equal(job['continue-on-error'], undefined);
});

test('each merged revision keeps its own CI run while PR pushes replace theirs', () => {
  const ci = workflow('web-ci');
  assert.ok(ci.concurrency.group.includes('github.sha'));
  assert.equal(ci.concurrency['cancel-in-progress'], "${{ github.event_name == 'pull_request' }}");
});

test('only a newer deployment run supersedes this one, and an unlisted run is an error', () => {
  const run = (run_number: number) => ({ run_number, head_sha: String(run_number).repeat(40), html_url: `https://example.invalid/${run_number}` });
  assert.equal(supersedingRun([run(6), run(5)], 6), null);
  assert.equal(supersedingRun([run(7), run(6)], 6)?.run_number, 7);
  for (const runs of [[], [run(5)]]) assert.throws(() => supersedingRun(runs, 6), /did not list this run/);
});
