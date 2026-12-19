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
  assert.equal(dryRun.env?.CLOUDFLARE_ENV, 'web-dev');
  assert.match(dryRun.argv.join(' '), /wrangler deploy --dry-run/);
});

test('CI reports static, unit and browser suites as separate checks', () => {
  const ci = workflow('web-ci');
  assert.deepEqual(Object.keys(ci.on).sort(), ['pull_request', 'workflow_call', 'workflow_dispatch']);
  assert.deepEqual(Object.keys(ci.jobs), ['changes', 'static', 'unit', 'main-status', 'browser']);
  for (const job of Object.values(ci.jobs) as { 'runs-on': string; strategy?: unknown }[]) {
    assert.match(job['runs-on'], /^ubicloud-standard-\d+$/, 'every job runs on an x64 Ubicloud runner');
    assert.equal(job.strategy, undefined, 'no job is split into shards');
  }
  assert.ok(ci.jobs.static.steps.some((step: { run?: string }) => step.run === 'node scripts/ci/checks.mjs'));
  assert.ok(ci.jobs.unit.steps.some((step: { run?: string }) => step.run === 'pnpm test'));
  const browser = ci.jobs.browser.steps.find((step: { run?: string }) => step.run?.startsWith('pnpm test:browser'));
  assert.match(browser.run, /--grep-invert=@responsive-only/);
  assert.match(browser.run, /browser-timing-reporter/);
  assert.equal(ci.jobs.browser.env.CI_VIEWPORT_LANE, 'functional');
});

test('main is green only when every browser job of a finished run passed', () => {
  assert.equal(browserVerdict([{ name: 'ci / web browser tests', conclusion: 'success' },
    { name: 'ci / main browser status', conclusion: 'skipped' }, { name: 'deploy', conclusion: 'failure' }]), 'green');
  assert.equal(browserVerdict([{ name: 'ci / web browser tests', conclusion: 'failure' }]), 'red');
  assert.equal(browserVerdict([{ name: 'ci / web browser tests', conclusion: 'timed_out' }]), 'red');
  assert.equal(browserVerdict([{ name: 'ci / web browser tests (1/8)', conclusion: 'success' },
    { name: 'ci / web browser tests (2/8)', conclusion: 'failure' }]), 'red');
  assert.equal(browserVerdict([{ name: 'ci / web browser tests', conclusion: 'cancelled' }]), null);
  assert.equal(browserVerdict([{ name: 'ci / web browser tests', conclusion: 'skipped' }]), null);
  assert.equal(browserVerdict([{ name: 'build-worker', conclusion: 'success' }]), null);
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
  assert.deepEqual(ci.jobs.browser.needs, ['changes', 'main-status']);
  assert.match(ci.jobs.browser.if, /github\.event_name != 'pull_request'/);
  assert.match(ci.jobs.browser.if, /needs\.main-status\.result != 'success'/);
  assert.match(ci.jobs.browser.if, /run-browser == 'true'/);
});

test('a PR that cannot affect the web app skips every suite, and an unknown answer runs them', () => {
  const { changes, ...suites } = workflow('web-ci').jobs;
  assert.equal(changes.if, "github.event_name == 'pull_request'");
  for (const job of Object.values(suites) as { needs: string | string[]; if: string }[]) {
    assert.ok([job.needs].flat().includes('changes'));
    assert.match(job.if, /^\$\{\{ !cancelled\(\) && .*needs\.changes\.outputs\.web != 'false'/);
  }
  const { 'non-code': glob } = changes.steps.find((step: { id?: string }) => step.id === 'diff').with;
  const skipped = (path: string) => spawnSync('bash', ['-c', '[[ "$1" == $2 ]]', '_', path, glob]).status === 0;
  for (const path of ['app/asgi.py', 'framework/web/x.py', 'docs/web/x.md', 'packages/sdk-ts/package.json', '.github/workflows/ci.yml',
    'webhooks.py']) assert.ok(skipped(path), path);
  for (const path of ['web/src/App.vue', 'web/package.json', 'web/.npmrc', '.github/workflows/web-ci.yml', '.github/workflows/web-deploy-dev.yml',
    '.github/actions/install-web-dependencies/action.yml', '.github/actions/code-changed/action.yml']) assert.ok(!skipped(path), path);
});
