import assert from 'node:assert/strict';
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { FILES, VENDOR, vendoredProblems } from '../scripts/bugspray-ui-review.mjs';

test('the vendored Bugspray UI review helpers are an unedited release', () => {
  assert.deepEqual(vendoredProblems(), []);
});

test('an edited, extra or missing vendored file fails the check', () => {
  const directory = mkdtempSync(join(tmpdir(), 'bugspray-ui-review-'));
  try {
    cpSync(VENDOR, directory, { recursive: true });
    const { version } = JSON.parse(readFileSync(join(directory, 'release.json'), 'utf8')) as { version: string };
    writeFileSync(join(directory, FILES[2]), 'export {};\n');
    writeFileSync(join(directory, 'probes/local.mjs'), 'export {};\n');
    rmSync(join(directory, FILES[0]));
    assert.deepEqual(vendoredProblems(directory), [
      'probes/local.mjs is not part of @esconsulting-io/bugspray-ui-review. Remove it.',
      `${FILES[0]} is missing. Run pnpm bugspray-ui-review:sync ${version}.`,
      `${FILES[2]} differs from @esconsulting-io/bugspray-ui-review@${version}. Change it in Bugspray and sync a release; never edit it here.`,
    ]);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
});
