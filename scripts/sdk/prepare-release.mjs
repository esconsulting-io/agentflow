// Run only in a disposable release checkout. npm ci must run before stamping versions.
import { execFileSync } from "node:child_process";
import { readFileSync, writeFileSync, mkdirSync, appendFileSync } from "node:fs";
import { createHash } from "node:crypto";

const git = (...args) => execFileSync("git", args, { encoding: "utf8" }).trim();
const json = file => JSON.parse(readFileSync(file, "utf8"));
const output = ".scratch/packages";
mkdirSync(output, { recursive: true });
execFileSync("node_modules/.bin/changeset", ["status", "--output=.scratch/release-plan.json"]);
const plan = json(".scratch/release-plan.json");
const common = ["scripts/sdk/prepare-release.mjs", ".github/workflows/client-packages.yml"];
const npmInputs = ["package-lock.json", ".changeset/config.json", ...common];
const before = process.env.RELEASE_BEFORE;
const sha = git("rev-parse", "HEAD");

function revision(files) {
  const commit = git("log", "-1", "--first-parent", "--format=%H", "--", ...files);
  const count = git("rev-list", "--first-parent", "--count", commit);
  const changed = !before || /^0+$/.test(before) || git("diff", "--name-only", before, sha, "--", ...files) !== "";
  return { count, changed };
}
function prepareNpm(dir, files, deps = {}) {
  const file = dir + "/package.json";
  const manifest = json(file);
  const release = plan.releases.find(r => r.name === manifest.name);
  const notes = (release?.changesets ?? []).map(id => ".changeset/" + id + ".md");
  const inputs = [...files, ...notes];
  const { count, changed } = revision(inputs);
  const [major, minor, patch] = manifest.version.split(".").map(Number);
  const target = release?.newVersion ?? [major, minor, patch + 1].join(".");
  manifest.version = target + "-rc." + count;
  Object.assign(manifest.dependencies, deps);
  writeFileSync(file, JSON.stringify(manifest, null, 2) + "\n");
  return { version: manifest.version, changed, inputs };
}
const sdk = prepareNpm("packages/sdk-ts", ["packages/sdk-ts", ...npmInputs]);
const cli = prepareNpm("cli", ["cli", ...sdk.inputs], { "@es-agentflow/sdk": sdk.version });

const pyFile = "packages/sdk-python/pyproject.toml";
const pyProject = readFileSync(pyFile, "utf8");
const pyRevision = revision(["packages/sdk-python", ...common]);
const versionLine = /^version = "(\d+)\.(\d+)\.(\d+)"$/m;
const match = pyProject.match(versionLine);
if (!match) throw new Error("Expected a three-part stable base version in the Python manifest");
const pythonVersion = `${Number(match[1]) + 1}.0.0rc${pyRevision.count}`;
writeFileSync(pyFile, pyProject.replace(versionLine, `version = "${pythonVersion}"`));
const packages = {
  sdk: { version: sdk.version, changed: sdk.changed },
  cli: { version: cli.version, changed: cli.changed },
  python: { version: pythonVersion, changed: pyRevision.changed },
};
const openapiSha256 = createHash("sha256").update(readFileSync("contracts/openapi/agentflow.openapi.json")).digest("hex");
writeFileSync(output + "/release.json", JSON.stringify({ commit: sha, openapiSha256, packages }, null, 2) + "\n");
for (const [name, { version, changed }] of Object.entries(packages)) {
  console.log(name, version, changed ? "(selected for release)" : "(unchanged)");
  if (process.env.GITHUB_OUTPUT) appendFileSync(process.env.GITHUB_OUTPUT, name + "=" + changed + "\n");
}
