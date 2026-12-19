import { execFileSync, spawn } from 'node:child_process';
import { appendFileSync, readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export async function runCommands(commands, outputs = { stdout: process.stdout, stderr: process.stderr }) {
  const children = new Set();
  const stop = signal => { for (const child of children) { try { process.kill(-child.pid, signal); } catch (error) { if (error.code !== 'ESRCH') throw error; } } };
  const interrupt = () => stop('SIGINT'), terminate = () => stop('SIGTERM');
  process.once('SIGINT', interrupt); process.once('SIGTERM', terminate);
  try {
    return await Promise.all(commands.map(({ name, argv, env }) => new Promise(resolve => {
      const started = performance.now();
      const child = spawn(argv[0], argv.slice(1), { detached: true, stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env, ...env } });
      children.add(child);
      for (const [stream, output] of [[child.stdout, outputs.stdout], [child.stderr, outputs.stderr]]) {
        let pending = '';
        stream.setEncoding('utf8');
        stream.on('data', data => {
          pending += data;
          const lines = pending.split('\n'); pending = lines.pop();
          for (const line of lines) output.write(`[${name}] ${line}\n`);
        });
        stream.on('end', () => { if (pending) output.write(`[${name}] ${pending}\n`); });
      }
      child.on('error', error => console.error(`[${name}] ${error.message}`));
      child.once('close', (code, signal) => {
        children.delete(child);
        resolve({ name, code: code ?? 1, signal, durationMs: Math.round(performance.now() - started) });
      });
    })));
  } finally { process.removeListener('SIGINT', interrupt); process.removeListener('SIGTERM', terminate); }
}

export function assertCleanCandidate(cwd = process.cwd()) {
  const changed = execFileSync('git', ['diff', '--name-only', '--no-renames', '-z', 'HEAD'], { cwd, encoding: 'utf8' }).split('\0').filter(Boolean);
  if (changed.length) throw Error(`Validation modified tracked inputs: ${JSON.stringify(changed)}. Write diagnostic output outside the tested checkout.`);
}

const zero = /^0+$/;

export function baseRevision(eventName, event) {
  const base = eventName === 'pull_request' ? event.pull_request?.base.sha : eventName === 'push' ? event.before : null;
  return base && !zero.test(base) ? base : '';
}

export function staticCommands(base) {
  const secrets = ['gitleaks', base ? 'git' : 'dir', '--no-banner', '--redact', '--config', '.gitleaks.toml',
    ...(base ? ['--log-opts=' + base + '..HEAD -- .'] : []), '.'];
  return [
    { name: 'comment ratchet', argv: ['pnpm', 'lint:comments', '--base=' + base] },
    { name: 'lint rule contracts', argv: ['pnpm', 'lint:rules:test'] },
    { name: 'JavaScript and Vue lint', argv: ['pnpm', 'lint:js'] },
    { name: 'CSS lint', argv: ['pnpm', 'lint:css'] },
    { name: 'Vue types', argv: ['pnpm', 'exec', 'vue-tsc', '-p', 'tsconfig.json', '--noEmit'] },
    { name: 'test types', argv: ['pnpm', 'exec', 'vue-tsc', '-p', 'tsconfig.tests.json', '--noEmit'] },
    { name: 'Worker build and deploy dry run', argv: ['sh', '-c', 'vite build && wrangler deploy --dry-run --config dist/worker/wrangler.json'],
      env: { CLOUDFLARE_ENV: 'web-dev', WRANGLER_SEND_METRICS: 'false', PATH: 'node_modules/.bin:' + process.env.PATH } },
    { name: 'scene coverage', argv: ['pnpm', 'scenes:coverage'] },
    { name: 'viewport coverage', argv: [process.execPath, 'scripts/ci/viewport-coverage.mjs'] },
    { name: 'secret scan', argv: secrets },
    { name: 'dependency audit', argv: ['pnpm', 'audit', '--prod', '--audit-level=high'] },
  ];
}

export function summary(results) {
  const rows = results.map(({ name, code, durationMs }) => `| ${code === 0 ? '✅' : '❌'} | ${name} | ${(durationMs / 1000).toFixed(1)}s |`);
  return ['| | Check | Time |', '|---|---|---|', ...rows].join('\n') + '\n';
}

async function main() {
  const event = JSON.parse(readFileSync(process.env.GITHUB_EVENT_PATH, 'utf8'));
  const results = await runCommands(staticCommands(baseRevision(process.env.GITHUB_EVENT_NAME, event)));
  results.push(...await runCommands([{ name: 'installed Acorn unchanged', argv: [process.execPath, 'scripts/ci/acorn-installed.mjs'] }]));
  try { assertCleanCandidate(); results.push({ name: 'checkout unchanged', code: 0, durationMs: 0 }); }
  catch (error) { console.error(error.message); results.push({ name: 'checkout unchanged', code: 1, durationMs: 0 }); }
  if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, summary(results));
  const failures = results.filter(result => result.code !== 0);
  for (const failure of failures) console.log(`::error title=${failure.name} failed::See the [${failure.name}] lines in this log.`);
  if (failures.length) process.exitCode = 1;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main();
