import { execFileSync, spawnSync } from 'node:child_process';
import { appendFileSync, existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { digest } from '../browser-timing-reporter.mjs';

const selection = ['exec', 'playwright', 'test', '--config', 'playwright.local.config.ts', '--fully-parallel', '--grep-invert=@responsive-only'];
const longestEnvironmentVariableBytes = 100_000;

export function collectedTests({ suites, errors }) {
  if (errors.length) throw Error(`Test collection failed:\n${errors.map(error => error.message).join('\n')}`);
  const walk = (suite, titles) => [
    ...(suite.specs ?? []).map(spec => ({ id: spec.id, line: [...titles, spec.title].join(' › ') })),
    ...(suite.suites ?? []).flatMap(child => walk(child, [...titles, child.title])),
  ];
  return suites.flatMap(suite => walk(suite, [suite.title]));
}

export const shardTests = (tests, shard, total) => tests.filter((_, index) => index % total === shard - 1);

export function shardOutput(report, collected, jobUrl) {
  const { result, complete, executedIds, failures } = report;
  const problems = report.problems.filter(problem => !problem.startsWith('Non-passing test result'));
  const output = { collected: { count: collected.length, hash: digest(collected) }, result, complete, executedIds, jobUrl,
    problems: problems.slice(0, 20), failureCount: failures.length, failures: [...failures] };
  for (let last = failures.length - 1; last >= 0 && Buffer.byteLength(JSON.stringify(output)) > longestEnvironmentVariableBytes; last--) {
    output.failures[last] = { ...failures[last], error: 'See the shard log for this error.' };
  }
  return output;
}

function main(shard, total) {
  if (!(Number.isInteger(shard) && Number.isInteger(total) && shard >= 1 && shard <= total)) throw Error('Usage: browser-shard.mjs <shard> <total>');
  const env = process.env;
  const directory = mkdtempSync(join(tmpdir(), 'agentflow-browser-shard-'));
  const list = JSON.parse(execFileSync('pnpm', [...selection, '--list', '--reporter=json'],
    { encoding: 'utf8', maxBuffer: 256 * 1024 * 1024, stdio: ['ignore', 'pipe', 'inherit'] }));
  const tests = collectedTests(list);
  const selected = shardTests(tests, shard, total);
  const files = { tests: join(directory, 'tests.txt'), expected: join(directory, 'expected.json'), report: join(directory, 'report.json') };
  writeFileSync(files.tests, selected.map(test => test.line).join('\n') + '\n');
  writeFileSync(files.expected, JSON.stringify({ expected: selected.map(test => test.id) }));
  console.log(`Shard ${shard} of ${total} runs ${selected.length} of ${tests.length} collected tests.`);

  const run = spawnSync('pnpm', [...selection, `--workers=${env.BROWSER_WORKERS ?? '100%'}`, `--test-list=${files.tests}`,
    '--reporter=line,./scripts/browser-timing-reporter.mjs'],
  { stdio: 'inherit', env: { ...env, BROWSER_SHARD: `${shard}/${total}`, CI_EXPECTED_TEST_IDS: files.expected, CI_BROWSER_REPORT: files.report } });
  if (existsSync(files.report) && env.GITHUB_OUTPUT) {
    const output = shardOutput(JSON.parse(readFileSync(files.report, 'utf8')), tests.map(test => test.id), env.JOB_URL);
    appendFileSync(env.GITHUB_OUTPUT, `shard-${shard}=${JSON.stringify(output)}\n`);
  }
  process.exitCode = run.status ?? 1;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main(Number(process.argv[2]), Number(process.argv[3]));
