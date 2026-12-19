import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { bodyProblem, buildManifests, expectedCounts, expectedTotal } from "../scripts/agent-scenes.mjs";

test("scene manifests assign every registered create/edit behavior to exactly one scene", () => {
  const manifests = buildManifests(), ids = manifests.flatMap(manifest => manifest.behaviors.map((behavior: { id: string }) => behavior.id));
  assert.equal(ids.length, expectedTotal);assert.equal(new Set(ids).size, expectedTotal);
  assert.deepEqual(Object.fromEntries(manifests.map(manifest => [manifest.scene, manifest.count])), expectedCounts);
  for (const manifest of manifests) for (const behavior of manifest.behaviors) {
    assert.equal(behavior.checkpoint.slice(0, 3), manifest.scene);assert.match(behavior.workflow, /^W\d{2}$/);assert.equal(behavior.e2e_test_id, `e2e/${behavior.id}`);
  }
});
test("committed scene manifests match the prototype map and each names an existing spec", () => {
  for (const manifest of buildManifests()) {
    const file = new URL(`../docs/workflows/scenes/${manifest.scene.toLowerCase()}.json`, import.meta.url);
    assert.equal(readFileSync(file, "utf8"), `${JSON.stringify(manifest, null, 2)}\n`, `${manifest.scene} is stale: run node scripts/agent-scenes.mjs manifest`);
    assert.ok(manifest.spec && existsSync(new URL(`../${manifest.spec}`, import.meta.url)), `${manifest.scene} has no spec file`);
  }
});

test("conditional scene titles identify one asserted callback even with transpiled line numbers", () => {
  const spec = fileURLToPath(new URL("./browser/agent-create-edit/p15-aggregate-save.spec.ts", import.meta.url));
  for (const [line, name] of [[460, "save-done"], [879, "confirmation-error"], [1080, "partial-retry"]] as const) {
    assert.equal(bodyProblem(spec, line, `sdk/config.agents.edit.${name}`), null);
  }
  assert.equal(bodyProblem(spec, 460, "sdk/config.agents.edit.unknown"), "test callback not uniquely located");
});
