// Scene manifests and test coverage for the agent create/edit scope.
//
//   node scripts/agent-scenes.mjs coverage [--scene pNN] [--report]   exits 1 on any gap unless --report
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";
import { fileURLToPath } from "node:url";
import ts from 'typescript';

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const scenesDir = join(root, "docs/workflows/scenes");
const specDir = "tests/browser/agent-create-edit";
export const expectedCounts = { P01: 10, P02: 25, P03: 36, P05: 16, P06: 4, P07: 9, P08: 18, P09: 24, P10: 35, P11: 20, P12: 54, P13: 12, P14: 20, P15: 12, P16: 7, P17: 8 };
export const expectedTotal = 310;

export function readManifests() {
  const manifests = Object.keys(expectedCounts).map(scene => JSON.parse(readFileSync(join(scenesDir, `${scene.toLowerCase()}.json`), "utf8")));
  const seen = new Set();
  for (const manifest of manifests) {
    const expected = expectedCounts[manifest.scene];
    if (manifest.count !== expected || manifest.behaviors.length !== expected) throw new Error(`${manifest.scene} has ${manifest.behaviors.length} behaviors; expected ${expected}.`);
    for (const { id } of manifest.behaviors) {
      if (seen.has(id)) throw new Error(`Behavior ${id} is mapped more than once.`);
      seen.add(id);
    }
  }
  if (seen.size !== expectedTotal) throw new Error(`Expected ${expectedTotal} behaviors; found ${seen.size}.`);
  return manifests;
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
  const result = analyzeCoverage(readManifests(), tests, { only, sameFileDuplicates });
  for (const scene of result.scenes) {
    const flags = [["duplicate", "duplicated"], ["misplaced", "in another scene's spec"], ["unusable", "skipped or empty"], ["foreign", "from another scene"], ["unregistered", "unregistered"]].filter(([key]) => scene[key].length).map(([key, label]) => `${scene[key].length} ${label}`);
    console.log(`${scene.scene}  ${scene.count - scene.missing.length}/${scene.count} covered${flags.length ? `, ${flags.join(", ")}` : ""}`);
    for (const id of scene.missing) console.log(`  missing       ${id}`);
    for (const [key, label] of [["unusable", "not counted "], ["duplicate", "duplicate   "], ["misplaced", "misplaced   "], ["foreign", "foreign     "], ["unregistered", "unregistered"]]) for (const entry of scene[key]) console.log(`  ${label}  ${entry}`);
  }
  for (const entry of result.stray) console.log(`unregistered  ${entry}`);
  const { totals } = result;
  console.log(`Missing ${totals.missing}, duplicated ${totals.duplicate}, misplaced ${totals.misplaced}, skipped or empty ${totals.unusable}, foreign ${totals.foreign}, unregistered ${totals.unregistered}.`);
  console.log("Local synthetic-boundary tests are not connected verification.");
  if (strict && !result.ok) process.exitCode = 1;
}

if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const [command, ...args] = process.argv.slice(2);
  const option = name => { const index = args.indexOf(name);return index < 0 ? null : args[index + 1]; };
  // Coverage fails on any gap unless --report asks for the listing only.
  if (command === "coverage") coverageCommand(option("--scene"), !args.includes("--report"));
  else { console.error("Usage: node scripts/agent-scenes.mjs coverage [--scene pNN] [--report]");process.exitCode = 2; }
}
