import { execFileSync } from 'node:child_process';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export function assertViewportCoverage(all, functional, responsive) {
  const original = new Set(all), union = new Set([...functional, ...responsive]);
  if (all.length !== original.size || functional.length !== new Set(functional).size || responsive.length !== new Set(responsive).size) throw Error('Duplicate viewport case.');
  const missing = all.filter(id => !union.has(id)), unexpected = [...union].filter(id => !original.has(id));
  if (missing.length || unexpected.length) throw Error(`Viewport lanes lost ${missing.length} cases and invented ${unexpected.length}: ${JSON.stringify({ missing, unexpected })}`);
  return { all: all.length, functional: functional.length, responsive: responsive.length,
    shared: functional.filter(id => new Set(responsive).has(id)).length, missing: 0 };
}

function inventory(lane, args) {
  const report = JSON.parse(execFileSync(process.execPath, ['node_modules/@playwright/test/cli.js', 'test', '--config', 'playwright.local.config.ts',
    ...args, '--list', '--reporter=json'], { env: { ...process.env, CI_VIEWPORT_LANE: lane }, encoding: 'utf8', maxBuffer: 32 * 1024 * 1024 }));
  if (report.errors?.length) throw Error(report.errors.map(error => error.message).join('\n'));
  const ids = [];
  const visit = suite => {
    for (const spec of suite.specs ?? []) for (const test of spec.tests) {
      if (test.projectName !== '') throw Error('New browser projects require explicit viewport accounting.');
      ids.push(spec.id);
    }
    for (const child of suite.suites ?? []) visit(child);
  };
  for (const suite of report.suites) visit(suite);
  if (!ids.length) throw Error(`The ${lane} lane has no cases.`);
  return ids;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  console.log('CI_VIEWPORT_COVERAGE ' + JSON.stringify(assertViewportCoverage(inventory('all', []),
    inventory('functional', ['--grep-invert', '@responsive-only']), inventory('responsive', ['--grep', '@responsive-only|@viewport-matrix']))));
}
