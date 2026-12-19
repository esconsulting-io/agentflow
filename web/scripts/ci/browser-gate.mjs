import { appendFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { digest } from '../browser-timing-reporter.mjs';

export function gateProblems(shardsResult, shards) {
  const problems = [];
  if (shardsResult !== 'success') problems.push(`The shard jobs ended as "${shardsResult}", not "success".`);
  const reported = [];
  shards.forEach((shard, index) => {
    const name = `Shard ${index + 1} of ${shards.length}`;
    if (!shard) return problems.push(`${name} reported nothing: it was cancelled, stopped early or never ran.`);
    reported.push(shard);
    if (!shard.executedIds.length) problems.push(`${name} ran no tests.`);
    if (!shard.complete) problems.push(`${name} did not pass (${shard.result}): ${shard.failureCount} failed tests. ${shard.jobUrl}`);
    problems.push(...shard.problems.map(problem => `${name}: ${problem}`));
  });
  if (!reported.length) return problems;
  const collected = new Set(reported.map(shard => JSON.stringify(shard.collected)));
  if (collected.size > 1) problems.push(`The shards collected different test lists: ${[...collected].join(', ')}.`);
  const executed = reported.flatMap(shard => shard.executedIds);
  const repeated = executed.length - new Set(executed).size;
  if (repeated) problems.push(`${repeated} tests ran in more than one shard.`);
  const { count, hash } = reported[0].collected;
  if (!count) problems.push('No tests were collected.');
  if (executed.length !== count || digest(executed) !== hash) {
    problems.push(`The tests that ran (${executed.length}) are not the collected tests (${count}).`);
  }
  return problems;
}

export function failureReport(shards) {
  return shards.flatMap((shard, index) => (shard?.failures ?? []).map(failure =>
    ({ ...failure, shard: index + 1, jobUrl: shard.jobUrl })));
}

function main(total) {
  const env = process.env;
  const shards = Array.from({ length: total }, (_, index) => {
    const value = env[`SHARD_${index + 1}`];
    return value ? JSON.parse(value) : null;
  });
  const problems = gateProblems(env.SHARDS_RESULT, shards);
  const failures = failureReport(shards);
  for (const { title, location, error, shard, jobUrl } of failures) {
    console.log(`::group::FAILED ${location} ${title} (shard ${shard})\n${error}\nPage state: ${jobUrl}\n::endgroup::`);
  }
  const executed = shards.reduce((sum, shard) => sum + (shard?.executedIds.length ?? 0), 0);
  const summary = problems.length
    ? ['## Browser tests failed', ...problems.map(problem => `- ${problem}`),
      ...(failures.length ? ['', '| Failed test | Shard |', '|---|---|',
        ...failures.map(({ title, location, shard, jobUrl }) => `| \`${location}\` ${title.replaceAll('|', '\\|')} | [${shard}](${jobUrl}) |`)] : [])]
    : [`All ${executed} collected browser tests passed, each in exactly one of ${total} shards.`];
  console.log(summary.join('\n'));
  if (env.GITHUB_STEP_SUMMARY) appendFileSync(env.GITHUB_STEP_SUMMARY, summary.join('\n') + '\n');
  if (problems.length) process.exitCode = 1;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) main(Number(process.argv[2]));
