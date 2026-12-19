import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import Reporter from '../scripts/browser-timing-reporter.mjs';

const entry = (id: string) => ({ id, expectedStatus: 'passed', location: { file: join(process.cwd(), 'tests/browser/example.spec.ts'), line: 1 },
  titlePath: () => ['', '', 'example.spec.ts', id] });
const config = { projects: [{ retries: 0 }], shard: { current: 1, total: 8 } };
const passed = { status: 'passed', retry: 0, duration: 10, errors: [] };
const reporterControl = () => { const reporter = new Reporter(); reporter.output = { log() {}, error() {} } as unknown as Console; return reporter; };

test('a selected shard must execute exactly the cases planned before browser setup', async t => {
  const directory = mkdtempSync(join(tmpdir(), 'agentflow-shard-ledger-'));
  const previous = process.env.CI_EXPECTED_TEST_IDS;
  t.after(() => { if (previous === undefined) delete process.env.CI_EXPECTED_TEST_IDS; else process.env.CI_EXPECTED_TEST_IDS = previous; rmSync(directory, { recursive: true, force: true }); });
  process.env.CI_EXPECTED_TEST_IDS = join(directory, 'plan.json');
  writeFileSync(process.env.CI_EXPECTED_TEST_IDS, JSON.stringify({ expected: ['first', 'second'] }));
  const reporter = reporterControl(); reporter.onBegin(config, { allTests: () => [entry('first'), entry('second')] });
  reporter.onTestEnd(entry('first'), passed); reporter.onTestEnd(entry('second'), passed);
  assert.equal(await reporter.onEnd({ status: 'passed' }), undefined);
  const missing = reporterControl(); missing.onBegin(config, { allTests: () => [entry('first')] });
  missing.onTestEnd(entry('first'), passed);
  assert.deepEqual(await missing.onEnd({ status: 'passed' }), { status: 'failed' });
});

test('skipped, retried and duplicated execution cannot become a green shard', async () => {
  for (const result of [{ ...passed, status: 'skipped' }, { ...passed, retry: 1 }, passed]) {
    const reporter = reporterControl(); reporter.onBegin(config, { allTests: () => [entry('case')] });
    reporter.onTestEnd(entry('case'), result);
    if (result === passed) reporter.onTestEnd(entry('case'), result);
    assert.deepEqual(await reporter.onEnd({ status: 'passed' }), { status: 'failed' });
  }
});
