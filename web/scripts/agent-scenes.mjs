// Scene manifests and test coverage for the agent create/edit scope.
//
//   node scripts/agent-scenes.mjs manifest [--check]   write (or verify) docs/workflows/scenes/pNN.json
//   node scripts/agent-scenes.mjs coverage [--scene pNN] [--report]   exits 1 on any gap unless --report
//
// Manifests are generated from section 5 of docs/workflows/agent-create-edit-prototype-map.md
// and docs/behaviors.json. Never edit a manifest by hand: change the map, then regenerate.
import { execFileSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, readdirSync, writeFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import ts from 'typescript';

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const mapPath = join(root, "docs/workflows/agent-create-edit-prototype-map.md");
const registryPath = join(root, "docs/behaviors.json");
const scenesDir = join(root, "docs/workflows/scenes");
const specDir = "tests/browser/agent-create-edit";
export const expectedCounts = { P01: 10, P02: 26, P03: 36, P05: 16, P06: 4, P07: 9, P08: 18, P09: 24, P10: 35, P11: 20, P12: 54, P13: 12, P14: 20, P15: 12, P16: 7, P17: 8 };
export const expectedTotal = 311;

export function buildManifests() {
  const lines = readFileSync(mapPath, "utf8").split("\n");
  const registry = new Map(JSON.parse(readFileSync(registryPath, "utf8")).behaviors.map(row => [row.id, row]));
  const scenes = new Map();
  for (const line of lines) {
    const heading = /^### (P\d{2})\. (.+)$/.exec(line);
    if (heading) scenes.set(heading[1], { scene: heading[1], title: heading[2].trim(), behaviors: [] });
  }
  const start = lines.findIndex(line => /^## 5\. /.test(line));
  if (start < 0) throw new Error("Section 5 was not found in the prototype map.");
  const end = lines.findIndex((line, index) => index > start && /^## /.test(line));
  const seen = new Set();
  let workflow = null;
  for (const line of lines.slice(start + 1, end < 0 ? undefined : end)) {
    const heading = /^### \[?(W\d{2})\. ([^\]\n]+?)(?:\]\(([^)]+)\))?$/.exec(line);
    if (heading) { workflow = { id: heading[1], title: heading[2].trim(), anchor: heading[3] ?? null };continue; }
    const row = /^\| `([^`]+)` \| (\w+) \| \[(P\d{2})\.([A-Z])\]\(#p\d{2}\) \|$/.exec(line);
    if (!row) {
      if (/^\| `/.test(line)) throw new Error(`Unparsed behavior row: ${line}`);
      continue;
    }
    const [, id, basis, scene, checkpoint] = row;
    if (!workflow) throw new Error(`Behavior ${id} appears before a workflow heading.`);
    if (!["Reference", "Correction", "Standalone"].includes(basis)) throw new Error(`Unknown basis for ${id}: ${basis}`);
    if (seen.has(id)) throw new Error(`Behavior ${id} is mapped more than once.`);
    const registered = registry.get(id);
    if (!registered) throw new Error(`Behavior ${id} is not registered in docs/behaviors.json.`);
    if (!scenes.has(scene)) throw new Error(`Behavior ${id} maps to unknown scene ${scene}.`);
    seen.add(id);
    scenes.get(scene).behaviors.push({ id, basis, checkpoint: `${scene}.${checkpoint}`, workflow: workflow.id, workflow_title: workflow.title, catalog_anchor: workflow.anchor, e2e_test_id: registered.e2e_test_id, local_test_title: `sdk/${id}` });
  }
  const manifests = [...scenes.values()].sort((a, b) => a.scene.localeCompare(b.scene));
  for (const manifest of manifests) {
    const expected = expectedCounts[manifest.scene];
    if (manifest.behaviors.length !== expected) throw new Error(`${manifest.scene} has ${manifest.behaviors.length} behaviors; expected ${expected}.`);
  }
  if (manifests.length !== 16 || seen.size !== expectedTotal) throw new Error(`Expected 16 scenes and ${expectedTotal} behaviors; found ${manifests.length} and ${seen.size}.`);
  return manifests.map(manifest => ({
    scene: manifest.scene, title: manifest.title,
    source: "docs/workflows/agent-create-edit-prototype-map.md#5-behavior-to-checkpoint-index",
    spec: specFiles()[manifest.scene] ?? null,
    count: manifest.behaviors.length, behaviors: manifest.behaviors,
  }));
}
function specFiles() {
  const dir = join(root, specDir);
  if (!existsSync(dir)) return {};
  return Object.fromEntries(readdirSync(dir).filter(name => /^p\d{2}-.+\.spec\.ts$/.test(name)).map(name => [name.slice(0, 3).toUpperCase(), `${specDir}/${name}`]));
}
const manifestFile = scene => join(scenesDir, `${scene.toLowerCase()}.json`);
const serialize = manifest => `${JSON.stringify(manifest, null, 2)}\n`;

function manifestCommand(check) {
  const manifests = buildManifests();
  mkdirSync(scenesDir, { recursive: true });
  const stale = [];
  for (const manifest of manifests) {
    const file = manifestFile(manifest.scene), next = serialize(manifest);
    if (check) { if (!existsSync(file) || readFileSync(file, "utf8") !== next) stale.push(relative(root, file)); }
    else writeFileSync(file, next);
  }
  for (const manifest of manifests) console.log(`${manifest.scene}  ${String(manifest.count).padStart(3)}  ${manifest.title}`);
  console.log(`Total ${manifests.reduce((sum, manifest) => sum + manifest.count, 0)} behaviors in ${manifests.length} scenes.`);
  if (stale.length) { console.error(`Stale manifests: ${stale.join(", ")}. Run: node scripts/agent-scenes.mjs manifest`);process.exitCode = 1; }
}

// Playwright resolves generated titles (loops, template strings) that a source scan would miss.
function listedTests() {
  let output;
  try {
    output = execFileSync(process.execPath, ["node_modules/@playwright/test/cli.js", "test", "--config", "playwright.local.config.ts", "--list", "--reporter=json", specDir], { cwd: root, encoding: "utf8", maxBuffer: 64 * 1024 * 1024, stdio: ["ignore", "pipe", "pipe"] });
  } catch (error) {
    output = error.stdout;
    if (!output) throw error;
  }
  const report = JSON.parse(output.slice(output.indexOf("{")));
  // Two tests with one title in one file stop Playwright from listing that file. Report them; do not crash.
  const sameFileDuplicates = [], fatal = [];
  for (const error of report.errors ?? []) {
    const text = String(error.message ?? "").replace(/\u001b\[[0-9;]*m/g, "");
    const duplicate = /duplicate test title "([^"]+)", first declared in ([^\s]+)/.exec(text);
    if (duplicate) sameFileDuplicates.push({ title: duplicate[1], first: relative(root, duplicate[2].replace(/:\d+(:\d+)?$/, match => match)), second: error.location ? `${relative(root, error.location.file)}:${error.location.line}` : "" });
    else fatal.push(text);
  }
  if (fatal.length) throw new Error(`Playwright could not list tests: ${fatal.join("; ")}`);
  const tests = [];
  const visit = (suite, file) => {
    for (const spec of suite.specs ?? []) {
      const skipped = (spec.tests ?? []).some(test => test.expectedStatus === "skipped" || (test.annotations ?? []).some(note => note.type === "skip" || note.type === "fixme"));
      const path = spec.file ?? file;
      tests.push({ title: spec.title, file: path, line: spec.line, problem: skipped ? "skipped" : bodyProblem(join(root, specDir, "..", "..", "..", "tests/browser", path), spec.line, spec.title) });
    }
    for (const child of suite.suites ?? []) visit(child, child.file ?? file);
  };
  for (const suite of report.suites ?? []) visit(suite, suite.file);
  return { tests, sameFileDuplicates };
}
/** Why a test body cannot count as coverage: it is empty, skips itself when run, or never asserts. Null when it can. */
export function bodyProblem(file, line, title) {
  if (!existsSync(file)) return 'source not found';
  const source = readFileSync(file, 'utf8'), ast = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true), calls = [];
  const collect = node => {
    if (ts.isCallExpression(node) && node.expression.getText(ast) === 'test') calls.push(node);
    ts.forEachChild(node, collect);
  };
  collect(ast);
  const matchesTitle = candidate => candidate && ts.isStringLiteralLike(candidate) && candidate.text === title;
  const literal = calls.filter(call => {
    const candidate = call.arguments[0];
    return title && (matchesTitle(candidate) || candidate && ts.isConditionalExpression(candidate) &&
      (matchesTitle(candidate.whenTrue) || matchesTitle(candidate.whenFalse)));
  });
  const located = literal.length ? literal : calls.filter(call => ast.getLineAndCharacterOfPosition(call.getStart(ast)).line + 1 === line &&
    (!title || !ts.isStringLiteralLike(call.arguments[0]) || call.arguments[0].text === title));
  if (located.length !== 1) return 'test callback not uniquely located';
  const callback = located[0].arguments.at(-1);
  if (!(ts.isArrowFunction(callback) || ts.isFunctionExpression(callback)) || !ts.isBlock(callback.body)) return 'unrecognized callback';
  if (!callback.body.statements.some(statement => !ts.isEmptyStatement(statement))) return 'empty';
  let asserts = false, skips = false, helper = false;
  const inspect = node => {
    if (ts.isCallExpression(node)) {
      const invoked = node.expression.getText(ast);
      if (/^test\.(?:skip|fixme)$/.test(invoked)) skips = true;
      if (/^(?:expect|assert)\w*(?:$|\.)/.test(invoked)) asserts = true;
    }
    ts.forEachChild(node, inspect);
  };
  inspect(callback.body);
  const scanner = ts.createScanner(ts.ScriptTarget.Latest, false, ts.LanguageVariant.Standard, source.slice(callback.getStart(ast), callback.end));
  for (let kind = scanner.scan(); kind !== ts.SyntaxKind.EndOfFileToken; kind = scanner.scan()) {
    if ((kind === ts.SyntaxKind.SingleLineCommentTrivia || kind === ts.SyntaxKind.MultiLineCommentTrivia) && /asserts in/.test(scanner.getTokenText())) helper = true;
  }
  if (skips) return 'skips itself';
  if (!asserts && !helper) return 'no assertion';
  return null;
}
/**
 * Compares listed tests with the manifests. A Behavior ID is covered by exactly one runnable,
 * non-empty test titled `sdk/<id>` in its own scene's spec. With `only`, the report is limited to
 * that scene but still names other scenes' IDs and unregistered `sdk/` titles found in its spec.
 */
export function analyzeCoverage(manifests, tests, { only = null, sameFileDuplicates = [] } = {}) {
  const owner = new Map(manifests.flatMap(manifest => manifest.behaviors.map(behavior => [behavior.id, manifest.scene])));
  const sdk = tests.filter(test => test.title.startsWith("sdk/")).map(test => ({ ...test, id: test.title.slice(4), scene: (/^p\d{2}(?=-)/.exec(test.file.split("/").pop()) ?? [""])[0].toUpperCase() }));
  const scenes = manifests.filter(manifest => !only || manifest.scene === only.toUpperCase());
  if (!scenes.length) throw new Error(`Unknown scene: ${only}`);
  const where = test => `${test.file}:${test.line}`;
  const report = scenes.map(manifest => {
    const missing = [], duplicate = [], misplaced = [], unusable = [];
    for (const behavior of manifest.behaviors) {
      const found = sdk.filter(test => test.id === behavior.id), usable = found.filter(test => !test.problem);
      for (const test of found) if (test.problem) unusable.push(`${behavior.id} (${test.problem}, ${where(test)})`);
      if (!usable.length) missing.push(behavior.id);
      if (found.length > 1) duplicate.push(`${behavior.id} (${found.map(where).join(", ")})`);
      for (const test of found) if (test.scene !== manifest.scene) misplaced.push(`${behavior.id} (${where(test)})`);
    }
    for (const entry of sameFileDuplicates) if (owner.get(entry.title.slice(4)) === manifest.scene) duplicate.push(`${entry.title.slice(4)} (${[entry.first, entry.second].filter(Boolean).join(", ")}; the file could not be listed)`);
    const inSpec = sdk.filter(test => test.scene === manifest.scene);
    // IDs that belong to another scene, and titles that are not registered at all, in this scene's spec.
    const foreign = inSpec.filter(test => owner.has(test.id) && owner.get(test.id) !== manifest.scene).map(test => `${test.id} belongs to ${owner.get(test.id)} (${where(test)})`);
    const unregistered = inSpec.filter(test => !owner.has(test.id)).map(test => `${test.title} (${where(test)})`);
    return { scene: manifest.scene, count: manifest.count, missing, duplicate, misplaced, unusable, foreign, unregistered };
  });
  const stray = only ? [] : sdk.filter(test => !test.scene && !owner.has(test.id)).map(test => `${test.title} (${where(test)})`);
  const unlisted = sameFileDuplicates.filter(entry => !owner.has(entry.title.slice(4))).map(entry => `${entry.title} (${entry.first})`);
  const totals = { missing: 0, duplicate: 0, misplaced: 0, unusable: 0, foreign: 0, unregistered: stray.length + unlisted.length };
  for (const scene of report) for (const key of Object.keys(totals)) totals[key] += scene[key]?.length ?? 0;
  return { scenes: report, stray: [...stray, ...unlisted], totals, ok: Object.values(totals).every(count => count === 0) };
}
function coverageCommand(only, strict) {
  const { tests, sameFileDuplicates } = listedTests();
  const result = analyzeCoverage(buildManifests(), tests, { only, sameFileDuplicates });
  for (const scene of result.scenes) {
    const flags = [["duplicate", "duplicated"], ["misplaced", "in another scene's spec"], ["unusable", "skipped or empty"], ["foreign", "from another scene"], ["unregistered", "unregistered"]].filter(([key]) => scene[key].length).map(([key, label]) => `${scene[key].length} ${label}`);
    console.log(`${scene.scene}  ${scene.count - scene.missing.length}/${scene.count} covered${flags.length ? `, ${flags.join(", ")}` : ""}`);
    for (const id of scene.missing) console.log(`  missing       ${id}`);
    for (const [key, label] of [["unusable", "not counted "], ["duplicate", "duplicate   "], ["misplaced", "misplaced   "], ["foreign", "foreign     "], ["unregistered", "unregistered"]]) for (const entry of scene[key]) console.log(`  ${label}  ${entry}`);
  }
  for (const entry of result.stray) console.log(`unregistered  ${entry}`);
  const { totals } = result;
  console.log(`Missing ${totals.missing}, duplicated ${totals.duplicate}, misplaced ${totals.misplaced}, skipped or empty ${totals.unusable}, foreign ${totals.foreign}, unregistered ${totals.unregistered}.`);
  console.log("Local synthetic-boundary tests are not connected verification; no behaviors.json status advances from this report.");
  if (strict && !result.ok) process.exitCode = 1;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const [command, ...args] = process.argv.slice(2);
  const option = name => { const index = args.indexOf(name);return index < 0 ? null : args[index + 1]; };
  if (command === "manifest") manifestCommand(args.includes("--check"));
  // Coverage fails on any gap unless --report asks for the listing only.
  else if (command === "coverage") coverageCommand(option("--scene"), !args.includes("--report"));
  else { console.error("Usage: node scripts/agent-scenes.mjs manifest [--check] | coverage [--scene pNN] [--report]");process.exitCode = 2; }
}
