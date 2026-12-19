import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { collectedTests, shardOutput, shardTests } from '../scripts/ci/browser-shard.mjs';
import { digest } from '../scripts/browser-timing-reporter.mjs';

const ids = Array.from({ length: 14 }, (_, index) => `test-${index}`);
const jobUrl = 'https://github.test/job/1';
type Report = { result: string; complete: boolean; executedIds: string[]; problems: string[]; failures: { title: string; location: string; error: string }[] };
const passing = (shard: number): Report => ({ result: 'passed', complete: true, problems: [], failures: [],
  executedIds: shardTests(ids, shard, 6) });
const outputs = () => Array.from({ length: 6 }, (_, index) => shardOutput(passing(index + 1), ids, jobUrl));

function gate(shards: (ReturnType<typeof shardOutput> | null)[], result = 'success') {
  const env = Object.fromEntries(shards.map((shard, index) => [`SHARD_${index + 1}`, shard ? JSON.stringify(shard) : '']));
  const { GITHUB_STEP_SUMMARY: _, ...inherited } = process.env;
  const run = spawnSync(process.execPath, ['scripts/ci/browser-gate.mjs', '6'], { encoding: 'utf8', env: { ...inherited, ...env, SHARDS_RESULT: result } });
  return { code: run.status, log: run.stdout + run.stderr };
}

test('the final job passes when six shards together ran every collected test once', () => {
  const { code, log } = gate(outputs());
  assert.equal(code, 0, log);
  assert.match(log, /All 14 collected browser tests passed/);
});

for (const result of ['failure', 'cancelled', 'skipped']) {
  test(`the final job fails when the shard jobs ended as ${result}, even if every report looks complete`, () => {
    const { code, log } = gate(outputs(), result);
    assert.equal(code, 1);
    assert.match(log, new RegExp(`ended as "${result}"`));
  });
}

test('the final job fails when a shard reported nothing', () => {
  const { code, log } = gate(outputs().with(2, null as never));
  assert.equal(code, 1);
  assert.match(log, /Shard 3 of 6 reported nothing/);
  assert.equal(gate(Array(6).fill(null)).code, 1);
});

test('the final job fails when a shard ran no tests or nothing was collected', () => {
  const { code, log } = gate(outputs().with(5, shardOutput({ ...passing(6), executedIds: [] }, ids, jobUrl)));
  assert.equal(code, 1);
  assert.match(log, /Shard 6 of 6 ran no tests/);
  const empty = gate(Array(6).fill(shardOutput({ ...passing(1), executedIds: [] }, [], jobUrl)));
  assert.equal(empty.code, 1);
  assert.match(empty.log, /No tests were collected/);
});

test('the final job fails when the tests that ran are not the collected ones', () => {
  const lost = gate(outputs().with(0, shardOutput({ ...passing(1), executedIds: passing(1).executedIds.slice(1) }, ids, jobUrl)));
  assert.equal(lost.code, 1);
  assert.match(lost.log, /The tests that ran \(13\) are not the collected tests \(14\)/);
  const swapped = gate(outputs().with(0, shardOutput({ ...passing(1), executedIds: passing(1).executedIds.with(0, 'unknown') }, ids, jobUrl)));
  assert.equal(swapped.code, 1);
  const repeated = gate(outputs().with(0, shardOutput(passing(2), ids, jobUrl)));
  assert.equal(repeated.code, 1);
  assert.match(repeated.log, /ran in more than one shard/);
  const differentLists = gate(outputs().with(0, shardOutput(passing(1), ids.slice(1), jobUrl)));
  assert.equal(differentLists.code, 1);
  assert.match(differentLists.log, /collected different test lists/);
});

test('the final job names each failed test with its error and shard, including after the output size limit', () => {
  const failures = Array.from({ length: 40 }, (_, index) => ({ title: `case ${index}`, location: `tests/browser/x.spec.ts:${index}`, error: 'é'.repeat(4000) }));
  const failed = shardOutput({ ...passing(4), result: 'failed', complete: false, failures }, ids, jobUrl);
  assert.ok(Buffer.byteLength(JSON.stringify(failed)) < 128 * 1024, 'Linux rejects a longer environment variable');
  const { code, log } = gate(outputs().with(3, failed), 'failure');
  assert.equal(code, 1);
  for (const { title, location } of failures) assert.ok(log.includes(`${location} ${title} (shard 4)`));
  assert.match(log, /é{4000}/);
  assert.match(log, /40 failed tests\. https:\/\/github\.test\/job\/1/);
});

test('collection keeps nested titles, and refuses a list with load errors', () => {
  const list = { errors: [], suites: [{ title: 'a.spec.ts', specs: [{ id: '1', title: 'one' }],
    suites: [{ title: 'group', specs: [{ id: '2', title: 'two' }] }] }] };
  assert.deepEqual(collectedTests(list), [{ id: '1', line: 'a.spec.ts › one' }, { id: '2', line: 'a.spec.ts › group › two' }]);
  assert.throws(() => collectedTests({ suites: [], errors: [{ message: 'Cannot load b.spec.ts' }] }), /Cannot load b\.spec\.ts/);
  assert.equal(digest(['b', 'a']), digest(['a', 'b']));
});
