import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { bodyProblem } from '../scripts/agent-scenes.mjs';

test('scene coverage binds the registered title to its real callback despite an incorrect reported line', t => {
  const directory = mkdtempSync(join(tmpdir(), 'agentflow-scene-location-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const file = join(directory, 'scene.spec.ts');
  writeFileSync(file, 'test("sdk/covered", async () => { await expect(page).toHaveURL("/covered"); });\n' +
    'test("sdk/no-assertion", async () => { await page.click("button"); });\n' +
    'test("sdk/empty", async () => {});\n' +
    'test("sdk/skips", async () => { test.skip(); expect(true).toBe(true); });\n');
  assert.equal(bodyProblem(file, 2, 'sdk/covered'), null);
  assert.equal(bodyProblem(file, 1, 'sdk/no-assertion'), 'no assertion');
  assert.equal(bodyProblem(file, 1, 'sdk/empty'), 'empty');
  assert.equal(bodyProblem(file, 1, 'sdk/skips'), 'skips itself');
});
