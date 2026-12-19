import { createHash } from 'node:crypto';
import { relative } from 'node:path';
import { readFileSync, writeFileSync } from 'node:fs';
import { stripVTControlCharacters } from 'node:util';

export const digest = ids => createHash('sha256').update([...ids].sort().join('\n')).digest('hex');

const testFile = test => relative(process.cwd(), test.location.file).replaceAll('\\', '/');

const failure = (test, result) => ({
  title: test.titlePath().slice(3).join(' › '), location: `${testFile(test)}:${test.location.line}`,
  error: stripVTControlCharacters(result.errors.map(error => [error.message, error.snippet].filter(Boolean).join('\n')).join('\n\n')).slice(0, 4000),
});

export default class BrowserTimingReporter {
  output = console;
  expected = new Map();
  completed = new Map();
  problems = [];
  failures = [];
  config = null;

  onBegin(config, suite) {
    try {
      this.config = config;
      if (config.projects.some(project => project.retries !== 0)) this.problems.push('Test retries must remain disabled.');
      for (const test of suite.allTests()) {
        if (this.expected.has(test.id)) this.problems.push(`Duplicate collected test: ${test.id}`);
        this.expected.set(test.id, testFile(test));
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
      if (result.status !== 'passed') this.failures.push(failure(test, result));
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
      if (process.env.CI_BROWSER_REPORT) writeFileSync(process.env.CI_BROWSER_REPORT, JSON.stringify({ ...report, failures: this.failures }));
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
