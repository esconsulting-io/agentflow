import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { assertCleanCandidate, baseRevision, runCommands, staticCommands, summary } from '../scripts/ci/checks.mjs';
import { browserVerdict, mainBrowserState } from '../scripts/ci/main-browser-status.mjs';

const require = createRequire(import.meta.resolve('eslint'));
const { load } = require('js-yaml');
const workflow = (name: string) => load(readFileSync(new URL(`../../.github/workflows/${name}.yml`, import.meta.url), 'utf8'));

test('parallel checks collect every failure while allowing other checks to finish', async () => {
  const results = await runCommands([
    { name: 'lint', argv: [process.execPath, '-e', 'console.error("lint control");process.exit(2)'] },
    { name: 'types', argv: [process.execPath, '-e', 'console.error("type control");process.exit(3)'] },
    { name: 'build', argv: [process.execPath, '-e', 'console.log("build finished")'] },
  ]);
  assert.deepEqual(results.map(({ name, code }) => ({ name, code })), [{ name: 'lint', code: 2 }, { name: 'types', code: 3 }, { name: 'build', code: 0 }]);
  assert.match(summary(results), /❌ \| lint[\s\S]*❌ \| types[\s\S]*✅ \| build/);
});

test('large structured reports remain one intact line across child-process chunks', async () => {
  let output = '';
  const stdout = { write: (chunk: string) => { output += chunk; return true; } };
  const source = 'const line="CI_LARGE_REPORT "+JSON.stringify({payload:"x".repeat(90000)});process.stdout.write(line.slice(0,11000));setTimeout(()=>process.stdout.write(line.slice(11000)+"\\n"),10)';
  const result = await runCommands([{ name: 'chunk control', argv: [process.execPath, '-e', source] }], { stdout, stderr: stdout } as unknown as Parameters<typeof runCommands>[1]);
  assert.equal(result[0].code, 0);
  const line = output.split('\n').find(line => line.startsWith('[chunk control] CI_LARGE_REPORT '));
  assert.ok(line);
  assert.equal(JSON.parse(line.slice('[chunk control] CI_LARGE_REPORT '.length)).payload, 'x'.repeat(90000));
});

test('checkout integrity lists every changed tracked input while allowing throwaway output', t => {
  const directory = mkdtempSync(join(tmpdir(), 'agentflow-checkout-integrity-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const git = (...args: string[]) => execFileSync('git', args, { cwd: directory, stdio: 'pipe' });
  git('init', '-q'); git('config', 'user.name', 'CI control'); git('config', 'user.email', 'ci@example.invalid');
  for (const name of ['first.ts', 'second.ts']) writeFileSync(join(directory, name), 'original');
  git('add', '.'); git('commit', '-qm', 'baseline');
  writeFileSync(join(directory, 'diagnostic.png'), 'throwaway output');
  assert.doesNotThrow(() => assertCleanCandidate(directory));
  for (const name of ['first.ts', 'second.ts']) writeFileSync(join(directory, name), 'changed');
  git('add', 'first.ts');
  assert.throws(() => assertCleanCandidate(directory), error =>
    error instanceof Error && error.message.includes('first.ts') && error.message.includes('second.ts'));
});

test('the comparison base is the PR base or the previous main head, never an empty or zero revision', () => {
  const sha = 'a'.repeat(40);
  assert.equal(baseRevision('pull_request', { pull_request: { base: { sha } } }), sha);
  assert.equal(baseRevision('push', { before: sha }), sha);
  assert.equal(baseRevision('push', { before: '0'.repeat(40) }), '');
  assert.equal(baseRevision('workflow_dispatch', {}), '');
});

test('static checks include secrets, dependencies and a Worker deploy dry run', () => {
  const sha = 'b'.repeat(40);
  const names = staticCommands(sha).map(command => command.name);
  for (const name of ['comment ratchet', 'JavaScript and Vue lint', 'CSS lint', 'Vue types', 'test types', 'Worker build and deploy dry run',
    'scene coverage', 'viewport coverage', 'secret scan', 'dependency audit']) assert.ok(names.includes(name), name);
  const secrets = staticCommands(sha).find(command => command.name === 'secret scan')!;
  assert.deepEqual(secrets.argv.slice(0, 2), ['gitleaks', 'git']);
  assert.ok(secrets.argv.includes(`--log-opts=${sha}..HEAD -- .`));
  assert.equal(staticCommands('').find(command => command.name === 'secret scan')!.argv[1], 'dir');
  assert.deepEqual(staticCommands(sha).find(command => command.name === 'test types')!.argv, ['pnpm', 'exec', 'vue-tsc', '-p', 'tsconfig.tests.json', '--noEmit']);
  assert.match(JSON.parse(readFileSync(new URL('../package.json', import.meta.url), 'utf8')).scripts['lint:js'], /^eslint src tests scripts /);
  const dryRun = staticCommands(sha).find(command => command.name === 'Worker build and deploy dry run')!;
  assert.match(dryRun.argv.join(' '), /wrangler deploy --dry-run/);
});

test('CI reports static, unit and browser suites as separate checks', () => {
  const ci = workflow('web-ci');
  assert.deepEqual(Object.keys(ci.on).sort(), ['pull_request', 'workflow_call', 'workflow_dispatch']);
  assert.deepEqual(Object.keys(ci.jobs), ['changes', 'northwind', 'static', 'unit', 'main-status', 'browser-shards', 'browser']);
  for (const job of Object.values(ci.jobs) as { 'runs-on': string; uses?: string }[]) {
    if (job.uses) continue;
    assert.match(job['runs-on'], /^ubicloud-standard-\d+$/, 'every job runs on an x64 Ubicloud runner');
  }
  assert.ok(ci.jobs.static.steps.some((step: { run?: string }) => step.run === 'node scripts/ci/checks.mjs'));
  assert.ok(ci.jobs.unit.steps.some((step: { run?: string }) => step.run === 'pnpm test'));
  const shardSteps = ci.jobs['browser-shards'].steps as { id?: string; uses?: string; env?: Record<string, string>; with?: Record<string, string> }[];
  assert.equal(shardSteps.find(step => step.id === 'tests')!.env!.CI_VIEWPORT_LANE, 'functional');
  assert.equal(shardSteps.find(step => step.uses === './.github/actions/browser-image')!.with!.image,
    workflow('web-responsive-nightly').jobs.responsive.container.image, 'both suites render with the same browser and fonts');
  assert.equal(ci.jobs.browser.name, 'web browser tests', 'branch protection and main-browser-status.mjs use this name');
});

const runJobs = (gate: string | null, shards: string[]) => [
  ...shards.map((conclusion, index) => ({ name: `ci / web browser shard ${index + 1} of 6`, conclusion })),
  ...(gate ? [{ name: 'ci / web browser tests', conclusion: gate }] : []),
  { name: 'ci / main browser status', conclusion: 'skipped' }, { name: 'deploy', conclusion: 'failure' },
];
const fiveGreen = Array(5).fill('success');

test('main is green only when the final browser job of a finished run passed', () => {
  assert.equal(browserVerdict(runJobs('success', [...fiveGreen, 'success'])), 'green');
  assert.equal(browserVerdict([{ name: 'web browser tests', conclusion: 'success' }]), 'green');
  assert.equal(browserVerdict(runJobs('timed_out', [...fiveGreen, 'success'])), 'red');
  assert.equal(browserVerdict(runJobs('cancelled', [...fiveGreen, 'success'])), null);
  assert.equal(browserVerdict(runJobs('skipped', [])), null);
  assert.equal(browserVerdict(runJobs(null, [...fiveGreen, 'success'])), null, 'green shards without the final job prove nothing');
  assert.equal(browserVerdict([{ name: 'build-worker', conclusion: 'success' }]), null);
});

test('a red or cancelled shard on main makes main red, and re-running only that shard makes it green', () => {
  assert.equal(browserVerdict(runJobs('failure', [...fiveGreen, 'failure'])), 'red');
  assert.equal(browserVerdict(runJobs('failure', [...fiveGreen, 'cancelled'])), 'red');
  assert.equal(browserVerdict(runJobs('success', [...fiveGreen, 'success'])), 'green');
});

test('the newest decisive main run sets the verdict, and no decisive run means PRs run the suite', async () => {
  const jobs: Record<number, { name: string; conclusion: string }[]> = {
    3: [{ name: 'ci / web browser tests', conclusion: 'cancelled' }],
    2: [{ name: 'ci / web browser tests', conclusion: 'failure' }],
    1: [{ name: 'ci / web browser tests', conclusion: 'success' }],
  };
  const state = await mainBrowserState([{ id: 3 }, { id: 2 }, { id: 1 }], async (id: number) => jobs[id]);
  assert.equal(state.verdict, 'red');
  assert.equal(state.run?.id, 2);
  assert.equal((await mainBrowserState([{ id: 3 }], async (id: number) => jobs[id])).verdict, 'unknown');
});

test('PRs skip the browser suite only while main is green, and run it if the status lookup fails', () => {
  const ci = workflow('web-ci');
  assert.match(ci.jobs['main-status'].if, /github\.event_name == 'pull_request'/);
  assert.equal(ci.jobs['main-status'].permissions.actions, 'read');
  const shards = ci.jobs['browser-shards'];
  assert.deepEqual(shards.needs, ['changes', 'main-status']);
  assert.match(shards.if, /github\.event_name != 'pull_request'/);
  assert.match(shards.if, /needs\.main-status\.result != 'success'/);
  assert.match(shards.if, /run-browser == 'true'/);
  assert.deepEqual(ci.jobs.browser.needs, ['changes', 'main-status', 'browser-shards']);
  assert.equal(ci.jobs.browser.if, shards.if.replace('!cancelled()', 'always()'),
    'the final job runs exactly when the shards should have run, also in a cancelled run, where a skipped job would count as passed');
});

test('a PR that cannot affect the web app skips every suite, and an unknown answer runs them', () => {
  const { changes, northwind, ...suites } = workflow('web-ci').jobs;
  assert.equal(northwind.needs, 'changes');
  assert.equal(changes.if, "github.event_name == 'pull_request'");
  for (const job of Object.values(suites) as { needs: string | string[]; if: string }[]) {
    assert.ok([job.needs].flat().includes('changes'));
    assert.match(job.if, /^\$\{\{ (!cancelled|always)\(\) && .*needs\.changes\.outputs\.web != 'false'/);
  }
  const { 'non-code': glob } = changes.steps.find((step: { id?: string }) => step.id === 'diff').with;
  const skipped = (path: string) => spawnSync('bash', ['-c', '[[ "$1" == $2 ]]', '_', path, glob]).status === 0;
  for (const path of ['agentflow_core/app/asgi.py', 'agentflow_core/web/x.py', 'docs/web/x.md', 'packages/sdk-ts/package.json', '.github/workflows/ci.yml',
    'webhooks.py']) assert.ok(skipped(path), path);
  for (const path of ['web/src/App.vue', 'web/package.json', 'web/.npmrc', '.github/workflows/web-ci.yml', '.github/workflows/web-deploy-dev.yml',
    '.github/actions/install-web-dependencies/action.yml', '.github/actions/browser-image/action.yml', '.github/actions/code-changed/action.yml']) assert.ok(!skipped(path), path);
});

test('Northwind runs on web and scope or sign-in PRs independently of the browser shards', () => {
  const { changes, northwind } = workflow('web-ci').jobs;
  assert.equal(northwind.needs, 'changes');
  assert.equal(northwind.uses, './.github/workflows/stack-e2e-full.yml');
  assert.equal(northwind.with.profile, 'northwind');
  assert.equal(northwind.with.commit, '${{ github.sha }}');
  assert.equal(northwind.if, "${{ !cancelled() && github.event_name == 'pull_request' && needs.changes.outputs.northwind != 'false' }}");
  const step = changes.steps.find((step: { id?: string }) => step.id === 'northwind');
  assert.equal(step.uses, './.github/actions/code-changed');
  assert.equal(changes.outputs.northwind, '${{ steps.northwind.outputs.code }}');
  const skipped = (path: string) => spawnSync('bash', ['-c', '[[ "$1" == $2 ]]', '_', path, step.with['non-code']]).status === 0;
  for (const path of ['web/src/App.vue', 'web/tests/stack-smoke/run.sh', 'agentflow_core/plugins/contracts.py',
    'agentflow_core/extensions/runtime_session_service.py', 'agentflow_core/scoping/tenant_mapping_service.py',
    'agentflow_core/app/endpoints/member_access.py', 'agentflow_core/app/endpoints/runtime_auth.py', 'agentflow_core/app/middleware/auth/principals.py',
    'agentflow_core/identity/principal.py', 'agentflow_core/extensions/loader.py', 'agentflow_core/config/auth_issuers.py',
    'examples/northwind_extension/northwind_extension/extension.py', 'tests/fixtures/northwind_oidc.py',
    '.github/workflows/stack-e2e-full.yml']) assert.ok(!skipped(path), path);
  for (const path of ['agentflow_core/billing/scoped_usage_metrics.py', 'agentflow_core/app/endpoints/agent_lab.py', 'docs/releasing.md',
    'docs/web/scopes.md']) assert.ok(skipped(path), path);
});

test('release cuts keep both smoke cases advisory while selected PRs fail on smoke errors', () => {
  const cut = workflow('release-cut').jobs.e2e;
  const stack = workflow('stack-e2e-full');
  assert.equal(cut.uses, './.github/workflows/stack-e2e-full.yml');
  assert.equal(cut.with.commit, '${{ needs.plan.outputs.commit }}');
  assert.equal(cut.with.profile ?? stack.on.workflow_call.inputs.profile.default, 'full');
  for (const name of ['web-smoke-plan', 'web-smoke']) {
    assert.equal(stack.jobs[name]['continue-on-error'], "${{ contains(github.workflow_ref, '/release-cut.yml@') }}");
  }
  assert.equal(stack.jobs['web-smoke'].env.WEB_SMOKE, "${{ inputs.profile || 'full' }}");
});

test('every deploy that calls Web CI grants the permissions its jobs ask for', () => {
  const rank = (value?: string) => ['none', 'read', 'write'].indexOf(value ?? 'none');
  const ci = workflow('web-ci');
  for (const name of ['web-deploy-dev', 'web-deploy-chat']) {
    const deploy = workflow(name);
    const caller = deploy.jobs.ci;
    assert.equal(caller.uses, './.github/workflows/web-ci.yml');
    const granted = caller.permissions ?? deploy.permissions;
    for (const [job, { permissions }] of Object.entries(ci.jobs) as [string, { permissions?: Record<string, string> }][]) {
      for (const [scope, level] of Object.entries(permissions ?? ci.permissions) as [string, string][]) {
        assert.ok(rank(granted[scope]) >= rank(level), `${name} must grant ${scope}: ${level} for ${job}, or GitHub refuses to start the run`);
      }
    }
  }
});
