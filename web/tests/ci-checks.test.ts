import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { assertCleanCandidate, baseRevision, runCommands, staticCommands, summary } from '../scripts/ci/checks.mjs';
import { browserVerdict, mainBrowserState } from '../scripts/ci/main-browser-status.mjs';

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
  assert.equal(dryRun.env?.CLOUDFLARE_ENV, 'es-dev');
  assert.match(dryRun.argv.join(' '), /wrangler deploy --dry-run/);
});

test('main is green only when every browser job of a finished run passed', () => {
  assert.equal(browserVerdict([{ name: 'ci / browser tests', conclusion: 'success' }, { name: 'deploy', conclusion: 'failure' }]), 'green');
  assert.equal(browserVerdict([{ name: 'ci / browser tests', conclusion: 'failure' }]), 'red');
  assert.equal(browserVerdict([{ name: 'ci / browser tests', conclusion: 'timed_out' }]), 'red');
  assert.equal(browserVerdict([{ name: 'full-browser / frontend checks (1/8)', conclusion: 'success' },
    { name: 'full-browser / frontend checks (2/8)', conclusion: 'failure' }]), 'red');
  assert.equal(browserVerdict([{ name: 'ci / browser tests', conclusion: 'cancelled' }]), null);
  assert.equal(browserVerdict([{ name: 'ci / browser tests', conclusion: 'skipped' }]), null);
  assert.equal(browserVerdict([{ name: 'build-worker', conclusion: 'success' }]), null);
});

test('the newest decisive main run sets the verdict, and no decisive run means PRs run the suite', async () => {
  const jobs: Record<number, { name: string; conclusion: string }[]> = {
    3: [{ name: 'ci / browser tests', conclusion: 'cancelled' }],
    2: [{ name: 'ci / browser tests', conclusion: 'failure' }],
    1: [{ name: 'ci / browser tests', conclusion: 'success' }],
  };
  const state = await mainBrowserState([{ id: 3 }, { id: 2 }, { id: 1 }], async (id: number) => jobs[id]);
  assert.equal(state.verdict, 'red');
  assert.equal(state.run?.id, 2);
  assert.equal((await mainBrowserState([{ id: 3 }], async (id: number) => jobs[id])).verdict, 'unknown');
});
