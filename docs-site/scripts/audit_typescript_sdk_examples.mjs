#!/usr/bin/env node
/** Type-check every documented TypeScript fence against the current SDK source. */

import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const docsRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const sdkRoot = path.resolve(process.argv[2] ?? path.join(docsRoot, "..", "agentflow-typescript-sdk"));
const ts = require(path.join(sdkRoot, "node_modules", "typescript"));
const tempRoot = fs.mkdtempSync(path.join(os.tmpdir(), "agentflow-docs-ts-audit-"));

function walk(directory) {
  return fs.readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const target = path.join(directory, entry.name);
    return entry.isDirectory() ? walk(target) : [target];
  });
}

function fences(file) {
  const lines = fs.readFileSync(file, "utf8").split(/\r?\n/);
  const result = [];
  let start = null;
  let body = [];
  for (let index = 0; index < lines.length; index += 1) {
    const line = lines[index];
    if (start === null && line.trimStart().startsWith("```")) {
      const language = line.trimStart().slice(3).trim().toLowerCase().split(/\s+/)[0];
      if (["ts", "typescript"].includes(language)) {
        start = index + 2;
        body = [];
      }
      continue;
    }
    if (start !== null && line.trimStart().startsWith("```")) {
      result.push({ line: start, source: body.join("\n") });
      start = null;
      body = [];
      continue;
    }
    if (start !== null) body.push(line);
  }
  return result;
}

const sourceFiles = [];
const locations = new Map();
let index = 0;
for (const directory of ["sdk", "concepts", "guides"]) {
  for (const page of walk(path.join(docsRoot, directory)).filter((file) => file.endsWith(".mdx"))) {
    for (const fence of fences(page)) {
      index += 1;
      const virtual = path.join(tempRoot, `example-${String(index).padStart(4, "0")}.mts`);
      const declaresClient = /\b(?:const|let|var)\s+client\b/.test(fence.source);
      const prelude = [
        declaresClient
          ? ""
          : 'import type { AgentFlow as AuditAgentFlow } from "@useagentflow/sdk";\ndeclare const client: AuditAgentFlow;',
        "declare const agentId: string;",
        "declare const agent_id: string;",
        "declare const subagentId: string;",
        "declare const subagent_id: string;",
        "declare const approvalId: string;",
        "declare const agent: any;",
        "declare const approval: any;",
        "declare const parent: any;",
        "declare const apiKey: string;",
        "declare const accessToken: string;",
        "declare const source: string;",
        "declare const shouldStop: (value: unknown) => boolean;",
        "declare const render: (value: unknown) => void;",
        "declare const process: { stdout: { write(value: string): void } };",
      ].join("\n");
      fs.writeFileSync(virtual, `${prelude}\n${fence.source}\n`);
      sourceFiles.push(virtual);
      locations.set(virtual, {
        page: path.relative(docsRoot, page),
        line: fence.line,
        preludeLines: prelude.split("\n").length,
      });
    }
  }
}

const options = {
  strict: true,
  noEmit: true,
  target: ts.ScriptTarget.ES2022,
  module: ts.ModuleKind.NodeNext,
  moduleResolution: ts.ModuleResolutionKind.NodeNext,
  lib: ["lib.es2022.d.ts", "lib.dom.d.ts", "lib.dom.iterable.d.ts"],
  baseUrl: sdkRoot,
  paths: { "@useagentflow/sdk": [path.join(sdkRoot, "src", "index.ts")] },
  skipLibCheck: true,
  useUnknownInCatchVariables: false,
};
const host = ts.createCompilerHost(options);
const program = ts.createProgram(sourceFiles, options, host);
const ignoredCodes = new Set([
  2304, // Example-scoped placeholder not defined in this fence.
  2552, // Example-scoped placeholder with a nearby spelling suggestion.
  2591, // Runtime global such as process is supplied by the target environment.
  2451, // Prelude name also declared in an example.
  6133, // Demonstration variable is intentionally not read.
]);
const diagnostics = ts
  .getPreEmitDiagnostics(program)
  .filter((diagnostic) => diagnostic.file && locations.has(diagnostic.file.fileName))
  .filter((diagnostic) => !ignoredCodes.has(diagnostic.code));

console.log(`checked ${sourceFiles.length} documented TypeScript fences`);
for (const diagnostic of diagnostics) {
  const location = locations.get(diagnostic.file.fileName);
  const position = diagnostic.file.getLineAndCharacterOfPosition(diagnostic.start ?? 0);
  const line = location.line + position.line - location.preludeLines;
  const message = ts.flattenDiagnosticMessageText(diagnostic.messageText, " ");
  console.log(`${location.page}:${line}: TS${diagnostic.code}: ${message}`);
}
console.log(`findings: ${diagnostics.length}`);
fs.rmSync(tempRoot, { recursive: true, force: true });
process.exitCode = diagnostics.length > 0 ? 1 : 0;
