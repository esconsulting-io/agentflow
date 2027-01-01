import { existsSync, lstatSync, mkdirSync, readFileSync, readlinkSync, symlinkSync, unlinkSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";

const appRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const packages = ["core", "tokens", "elements", "vue", "react", "lint", "map-geography"];
const mode = process.argv[2] ?? "link";

const configuredRoot = process.env.ACORN_UI_DIR?.trim();
if (!configuredRoot) {
  console.error("Set ACORN_UI_DIR to the Acorn UI repository root.");
  process.exit(2);
}

const acornRoot = resolve(configuredRoot);
if (!existsSync(resolve(acornRoot, "pnpm-workspace.yaml"))) {
  console.error(`ACORN_UI_DIR does not look like an Acorn workspace: ${acornRoot}`);
  process.exit(2);
}

const modulesDir = resolve(appRoot, "node_modules", "@es-agentflow");
if (!existsSync(resolve(appRoot, "node_modules"))) {
  console.error("Install the standalone app dependencies before linking Acorn packages.");
  process.exit(2);
}

function linkPackage(name) {
  const packageDir = resolve(acornRoot, "packages", name);
  const manifestPath = resolve(packageDir, "package.json");
  if (!existsSync(manifestPath)) {
    console.error(`Missing Acorn package: ${manifestPath}`);
    process.exit(2);
  }
  const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  const expectedName = `@esconsulting-io/acorn-ui-${name}`;
  if (manifest.name !== expectedName) {
    console.error(`Expected ${expectedName} at ${manifestPath}; found ${manifest.name ?? "no package name"}.`);
    process.exit(2);
  }
  if (!existsSync(resolve(packageDir, name === "map-geography" ? "manifest.json" : "dist"))) {
    console.error(`Missing built output for ${expectedName}; run pnpm build in Acorn first.`);
    process.exit(2);
  }

  const linkPath = resolve(modulesDir, `acorn-ui-${name}`);
  if (existsSync(linkPath) || (() => { try { lstatSync(linkPath); return true; } catch { return false; } })()) {
    const current = lstatSync(linkPath);
    if (!current.isSymbolicLink()) {
      console.error(`Refusing to replace non-symlink package path: ${linkPath}`);
      process.exit(2);
    }
    const currentTarget = resolve(dirname(linkPath), readlinkSync(linkPath));
    if (currentTarget === packageDir) return;
    unlinkSync(linkPath);
  }

  mkdirSync(modulesDir, { recursive: true });
  symlinkSync(packageDir, linkPath, process.platform === "win32" ? "junction" : "dir");
}

function unlinkPackage(name) {
  const linkPath = resolve(modulesDir, `acorn-ui-${name}`);
  try {
    if (!lstatSync(linkPath).isSymbolicLink()) {
      console.error(`Refusing to remove non-symlink package path: ${linkPath}`);
      process.exit(2);
    }
    unlinkSync(linkPath);
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
}

if (mode === "unlink") {
  for (const name of packages) unlinkPackage(name);
  const result = spawnSync("pnpm", ["install", "--frozen-lockfile"], { cwd: appRoot, stdio: "inherit" });
  if (result.error) throw result.error;
  if (result.status !== 0) process.exit(result.status ?? 1);
  console.log("Restored the Acorn versions declared by the standalone app.");
  process.exit(0);
}

if (mode !== "link") {
  console.error("Usage: pnpm acorn:link | pnpm acorn:unlink");
  process.exit(2);
}

for (const name of packages) {
  linkPackage(name);
}

console.log(`Linked Acorn package outputs from ${acornRoot}; package manifests and lockfiles were left untouched.`);
