import { execFileSync } from "node:child_process";
import { cpSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const web = JSON.parse(readFileSync("package.json", "utf8"));
const git = (...args) => execFileSync("git", args, { encoding: "utf8" }).trim();
if (git("rev-parse", "--is-shallow-repository") !== "false") {
  throw new Error("Fetch the full history before assigning the Admin release candidate version.");
}
const revision = git("rev-parse", "HEAD");
const count = git("rev-list", "--first-parent", "--count", "HEAD");
const manifest = {
  name: "@es-agentflow/admin",
  version: web.version + "-rc." + count,
  description: "AgentFlow Admin web application with the bundled TypeScript SDK and Acorn UI.",
  license: web.license,
  type: "module",
  engines: web.engines,
  repository: { type: "git", url: "git+https://github.com/esconsulting-io/agentflow.git", directory: "web" },
  exports: { ".": { types: "./index.d.ts", import: "./server/admin.mjs" } },
  bin: { "agentflow-admin": "./cli.mjs" },
  files: ["client", "server", "cli.mjs", "index.d.ts", "NOTICE"],
  agentflow: {
    revision,
    sdk: web.dependencies["@es-agentflow/sdk"],
    acorn: web.dependencies["@es-agentflow/acorn-ui-agentflow"],
  },
};
const staging = mkdtempSync(join(tmpdir(), "agentflow-admin-"));
try {
  for (const file of ["client", "server"]) cpSync("dist/node/" + file, join(staging, file), { recursive: true });
  for (const file of ["cli.mjs", "index.d.ts", "README.md"]) cpSync("admin-package/" + file, join(staging, file));
  for (const file of ["LICENSE", "NOTICE"]) cpSync("../" + file, join(staging, file));
  writeFileSync(join(staging, "package.json"), JSON.stringify(manifest, null, 2) + "\n");
  const output = resolve("dist");
  const [archive] = JSON.parse(execFileSync("npm", ["pack", "--ignore-scripts", "--json", "--pack-destination", output], {
    cwd: staging, encoding: "utf8",
  }));
  console.log(join(output, archive.filename));
} finally {
  rmSync(staging, { recursive: true, force: true });
}
