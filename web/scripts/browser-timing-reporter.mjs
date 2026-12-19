import { createHash } from 'node:crypto';
import { relative } from 'node:path';
import { readFileSync } from 'node:fs';

const digest = ids => createHash('sha256').update([...ids].sort().join('\n')).digest('hex');

export default class BrowserTimingReporter {
  output = console;
  expected = new Map();
  completed = new Map();
  problems = [];
  config = null;

  onBegin(config, suite) {
    try {
      this.config = config;
      if (config.projects.some(project => project.retries !== 0)) this.problems.push('Test retries must remain disabled.');
      for (const test of suite.allTests()) {
        if (this.expected.has(test.id)) this.problems.push(`Duplicate collected test: ${test.id}`);
        this.expected.set(test.id, relative(process.cwd(), test.location.file).replaceAll('\\', '/'));
        if (test.expectedStatus !== 'passed') this.problems.push(`Non-passing test annotation: ${test.id}`);
      }
      if (!this.expected.size) this.problems.push('No tests were collected.');
      if (process.env.CI_EXPECTED_TEST_IDS) {
        const planned = JSON.parse(readFileSync(process.env.CI_EXPECTED_TEST_IDS, 'utf8')).expected;
        if (!Array.isArray(planned) || digest(planned) !== digest(this.expected.keys()) || planned.length !== this.expected.size) {
          this.problems.push('Actual discovery does not match the immutable shard plan.');
        }
      }
    } catch (error) { this.problems.push(`Unable to record discovery: ${error.message}`); }
  }

  onTestEnd(test, result) {
    try {
      if (!this.expected.has(test.id)) this.problems.push(`Unexpected test execution: ${test.id}`);
      if (this.completed.has(test.id)) this.problems.push(`Repeated test execution: ${test.id}`);
      if (result.retry !== 0) this.problems.push(`Retried test: ${test.id}`);
      if (!Number.isFinite(result.duration) || result.duration < 0) this.problems.push(`Invalid test duration: ${test.id}`);
      if (result.status !== 'passed') this.problems.push(`Non-passing test result (${result.status}): ${test.id}`);
      this.completed.set(test.id, { durationMs: result.duration, status: result.status });
    } catch (error) { this.problems.push(`Unable to record execution: ${error.message}`); }
  }

  async onEnd(result) {
    try {
      if (!this.config) this.problems.push('Discovery was not recorded.');
      const files = new Map();
      for (const [id, file] of this.expected) {
        const row = files.get(file) ?? { file, expected: 0, completed: 0, passed: 0, durationMs: 0 };
        row.expected++;
        const completed = this.completed.get(id);
        if (!completed) this.problems.push(`Collected test did not finish: ${id}`);
        else {
          row.completed++;
          row.passed += Number(completed.status === 'passed');
          row.durationMs += completed.durationMs;
        }
        files.set(file, row);
      }
      const report = {
        version: 1, revision: process.env.GITHUB_SHA ?? null, runId: process.env.GITHUB_RUN_ID ?? null,
        event: process.env.GITHUB_EVENT_NAME ?? 'local', shard: this.config?.shard ?? process.env.BROWSER_SHARD ?? null,
        result: result.status, complete: this.problems.length === 0 && result.status === 'passed',
        expected: this.expected.size, completed: this.completed.size,
        expectedHash: digest(this.expected.keys()), executedHash: digest(this.completed.keys()),
        executedIds: [...this.completed.keys()].sort(),
        cases: [...this.completed].map(([id, timing]) => ({ id, file: this.expected.get(id), durationMs: timing.durationMs })),
        files: [...files.values()].sort((a, b) => a.file.localeCompare(b.file)), problems: this.problems,
      };
      this.output.log(`CI_BROWSER_FILE_TIMES ${JSON.stringify(report)}`);
      if (this.problems.length) {
        this.output.error(`Browser execution accounting failed:\n${this.problems.join('\n')}`);
        return { status: 'failed' };
      }
    } catch (error) {
      this.output.error(`Browser execution accounting could not finish: ${error.message}`);
      return { status: 'failed' };
    }
  }
}
