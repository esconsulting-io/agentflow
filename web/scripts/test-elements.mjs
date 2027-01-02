import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { cp, mkdtemp, readFile, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build, preview } from "vite";
import { chromium, expect } from "@playwright/test";
import { checkParity } from "./test-element-parity.mjs";

const web = fileURLToPath(new URL("..", import.meta.url));
const root = await mkdtemp(join(tmpdir(), "workspace-consumer-"));
const dist = join(web, "dist/elements");
let browser, server;
try {
  const pkg = JSON.parse(await readFile(join(dist, "package.json"), "utf8"));
  const app = JSON.parse(await readFile(join(web, "package.json"), "utf8"));
  const archive = process.env.WORKSPACE_ARCHIVE;
  const file = archive ? basename(archive) : execFileSync("npm", ["pack", "--silent", "--pack-destination", root], { cwd: dist, encoding: "utf8" }).trim();
  if (archive) await cp(resolve(archive), join(root, file));
  await cp(join(web, "examples/element-hosts"), root, { recursive: true });
  await cp(join(web, "public/demo"), join(root, "public/demo"), { recursive: true });
  await writeFile(join(root, "admin.js"), `
    import { registerWorkspace, createWorkspaceRuntime } from "@es-agentflow/workspace/vanilla";
    registerWorkspace();
    const workspace = document.createElement("agentflow-workspace");
    workspace.runtime = createWorkspaceRuntime();
    document.getElementById("root").append(workspace);
  `);
  await writeFile(join(root, "test-host.js"), `
    import "@es-agentflow/workspace/styles.css";
    if (["lab", "configuration", "context"].includes(location.pathname.split("/")[1])) void import("./admin.js");
    else void import("./vanilla-main.js");
  `);
  await cp(join(web, ".npmrc"), join(root, ".npmrc"));
  const dependencies = { ...pkg.peerDependencies, [pkg.name]: "file:" + file };
  for (const name of Object.keys(pkg.peerDependenciesMeta)) delete dependencies[name];
  const geography = "@es-agentflow/acorn-ui-map-geography";
  const acorn = app.dependencies["@es-agentflow/acorn-ui-elements"];
  const bindings = ["core", "elements", "tokens", "vue", "react", "map-geography"];
  expect(Object.keys(pkg.peerDependencies).sort()).toEqual([
    "@es-agentflow/sdk", ...bindings.map(binding => "@es-agentflow/acorn-ui-" + binding),
  ].sort());
  expect(pkg.dependencies).not.toHaveProperty("@es-agentflow/acorn-ui-agentflow");
  for (const binding of bindings) {
    const name = "@es-agentflow/acorn-ui-" + binding;
    expect(pkg.peerDependencies[name], name).toBe(acorn);
    expect(pkg.dependencies).not.toHaveProperty(name);
    expect(pkg.peerDependenciesMeta[name]?.optional === true, name).toBe(["vue", "react", "map-geography"].includes(binding));
  }
  expect(pkg.peerDependencies["@es-agentflow/sdk"]).toBe(app.dependencies["@es-agentflow/sdk"]);
  for (const framework of ["react", "react-dom", "vue"]) {
    expect(pkg.peerDependencies).not.toHaveProperty(framework);
    expect(pkg.dependencies).not.toHaveProperty(framework);
  }
  const html = await readFile(join(root, "index.html"), "utf8");
  browser = await chromium.launch();
  async function install() {
    await rm(join(root, "node_modules"), { recursive: true, force: true });
    await rm(join(root, "pnpm-lock.yaml"), { force: true });
    await writeFile(join(root, "package.json"), JSON.stringify({
      private: true, type: "module", packageManager: app.packageManager, dependencies,
    }));
    execFileSync("pnpm", ["install", "--prefer-offline", "--ignore-scripts", "--no-frozen-lockfile"], { cwd: root, stdio: "inherit" });
    const installed = JSON.parse(await readFile(join(root, "node_modules", pkg.name, "package.json"), "utf8"));
    for (const field of ["version", "exports", "dependencies", "peerDependencies", "peerDependenciesMeta"]) {
      expect(installed[field], "Packed Workspace " + field).toEqual(pkg[field]);
    }
  }
  async function run(host, entry) {
    console.log("Testing " + host);
    await writeFile(join(root, "index.html"), html.replace("/main.ts", "/" + entry));
    const bindings = host === "Vanilla" ? "" :
      `export { AgentFlowConversation } from "@es-agentflow/workspace/${host.toLowerCase()}/conversation";`;
    await writeFile(join(root, "conversation.ts"), `
      export { createSdkChatRepository, type ChatRepository } from "@es-agentflow/workspace/conversation";
      ${bindings}
    `);
    execFileSync(join(web, "node_modules/.bin/tsc"), ["--noEmit", "--strict", "--target", "ES2022", "--module", "esnext",
      "--moduleResolution", "bundler", "--jsx", "react-jsx", "--allowJs", "--skipLibCheck",
      "--noUncheckedSideEffectImports", "false", entry, "conversation.ts"], { cwd: root, stdio: "inherit" });
    const plugin = join(root, host + "-assets.mjs");
    await writeFile(plugin, 'export { agentFlowConversationAssets } from "@es-agentflow/workspace/vite";');
    const { agentFlowConversationAssets } = await import(pathToFileURL(plugin).href);
    const view = host === "Vanilla" ? "" : `
      import { AgentFlowConversation } from "@es-agentflow/workspace/${host.toLowerCase()}/conversation";
      assert.ok(AgentFlowConversation);
    `;
    execFileSync(process.execPath, ["--input-type=module", "-e", `
      import assert from "node:assert/strict";
      import { createSdkChatRepository } from "@es-agentflow/workspace/conversation";
      import { createRequire } from "node:module";
      assert.equal(typeof createSdkChatRepository, "function");
      const fromWorkspace = createRequire(import.meta.resolve("@es-agentflow/workspace/package.json"));
      const fromHost = createRequire(import.meta.url);
      for (const peer of ["@es-agentflow/sdk", "@es-agentflow/acorn-ui-core/package.json",
        "@es-agentflow/acorn-ui-elements/package.json", "@es-agentflow/acorn-ui-tokens/package.json"]) {
        assert.equal(fromWorkspace.resolve(peer), fromHost.resolve(peer));
      }
      fromWorkspace.resolve("@es-agentflow/workspace/conversation/styles.css");
      fromWorkspace.resolve("@es-agentflow/workspace/map-geography-manifest.json");
      ${view}
    `], { cwd: root, stdio: "inherit" });
    const config = { root, configFile: false, logLevel: "error", plugins: [agentFlowConversationAssets(), {
      name: "check-host-isolation",
      generateBundle() {
        const modules = [...this.getModuleIds()];
        if (host !== "Vue") expect(modules.filter(id => /\/(?:vue|@vue|acorn-ui-vue)\//.test(id))).toEqual([]);
        if (host !== "React") expect(modules.filter(id => /\/(?:react|react-dom)\//.test(id))).toEqual([]);
      },
    }] };
    await build(config);
    const assets = await readdir(join(root, "dist"));
    expect(assets).toContain("acorn-pdf");
    expect(assets.includes("map-geography")).toBe(Boolean(dependencies[geography]));
    server = await preview({ ...config, preview: { host: "127.0.0.1", port: 0 } });
    if (host === "Vanilla") await checkParity(browser, server.resolvedUrls.local[0]);
    if (!process.argv.includes("--parity-only")) await checkHost(server.resolvedUrls.local[0], host);
    await server.close();
    server = undefined;
  }
  await install();
  const require = createRequire(join(root, "package.json"));
  async function absent(names) {
    const installed = createRequire(await realpath(join(root, "node_modules", pkg.name, "package.json")));
    const packages = await readdir(join(root, "node_modules/.pnpm"));
    for (const name of names) {
      expect(() => require.resolve(name)).toThrow();
      expect(() => installed.resolve(name)).toThrow();
      expect(packages.filter(path => path.startsWith(name.replace("/", "+") + "@"))).toEqual([]);
    }
  }
  await absent(["react", "react-dom", "vue", "@vue/runtime-dom", "@vue/runtime-core", "@es-agentflow/acorn-ui-vue", "@es-agentflow/acorn-ui-react", geography]);
  await run("Vanilla", "test-host.js");
  if (!process.argv.includes("--parity-only")) {
    const react = ["@es-agentflow/acorn-ui-react", "react", "react-dom", "@types/react", "@types/react-dom"];
    for (const name of react) dependencies[name] = app.devDependencies[name];
    await install();
    await absent(["vue", "@vue/runtime-dom", "@vue/runtime-core", "@es-agentflow/acorn-ui-vue"]);
    await run("React", "react-main.ts");
    for (const name of react) delete dependencies[name];
    dependencies["@es-agentflow/acorn-ui-vue"] = app.dependencies["@es-agentflow/acorn-ui-vue"];
    dependencies[geography] = app.dependencies[geography];
    dependencies.vue = app.dependencies.vue;
    await install();
    await absent(["react", "react-dom"]);
    await run("Vue", "main.ts");
  }
} finally {
  await browser?.close();
  await server?.close();
  await rm(root, { recursive: true, force: true });
}

async function checkHost(origin, host) {
  const page = await browser.newPage({ baseURL: origin });
  const errors = [], requests = [];
  page.on("pageerror", error => { errors.push(error.message); console.error(error); });
  page.on("request", request => requests.push(new URL(request.url()).pathname));
  await page.route("**/api/runtime-config", route => route.fulfill({ json: {
    mode: "preview", app: { name: "Workspace", slug: "workspace" },
    auth: { required: true, provider: null, callbackPath: "/auth/callback", logoutPath: "/auth/logout",
      auth0: { domain: null, clientId: null, audience: null } },
    agentflow: { enabled: false, scopes: [], proxyPath: "/api/agentflow" },
  } }));
  await page.route("**/demo/agents.json*", route => route.fulfill({ path: join(web, "public/demo/agents.json") }));
  page.setDefaultTimeout(8000);
  await page.goto("/advisor");
  await page.waitForFunction(() => customElements.get("agentflow-chat") !== undefined);
  expect(await page.evaluate(() => Boolean(customElements.get("agentflow-workspace")))).toBe(false);
  await expect(page.getByText("Inspection complete")).toBeVisible();
  await expect(page).toHaveTitle("Advisor ready");
  await page.locator("agentflow-chat").evaluate(el => { const parent = el.parentNode; el.remove(); parent.append(el); });
  await expect(page.getByText("Inspection complete")).toBeVisible();
  expect(requests.filter(path => /runtime-config|\/demo\/|AgentsWorkspace|LiveAgentsEntry/.test(path))).toEqual([]);
  if (host === "Vanilla") {
    const standalone = page.locator("agentflow-chat");
    const composer = page.getByRole("textbox", { name: "Message", exact: true });
    await composer.fill("Check the inspection");
    await expect.poll(() => standalone.evaluate(el => el.requiresLeaveGuard)).toBe(true);
    await standalone.evaluate(el => el.requestWorkspaceLeave(() => el.remove()));
    await page.getByRole("button", { name: "Keep chatting" }).click();
    await expect(composer).toContainText("Check the inspection");
    await standalone.evaluate(el => {
      const repository = el.options.repository;
      repository.send = async (id, text, options) => {
        const snapshot = await repository.load(id);
        options.onAccepted?.();
        snapshot.entries.push({ id: options.messageId, kind: "user", status: "completed", text },
          { id: "answer", kind: "assistant", status: "completed", text: "Received " + text });
        return snapshot;
      };
    });
    await composer.press("Enter");
    await expect(page.getByText("Received Check the inspection", { exact: true })).toBeVisible();
    await expect.poll(() => standalone.evaluate(el => el.requiresLeaveGuard)).toBe(false);
    await standalone.evaluate(el => { el.options = { repository: el.options.repository, mode: "workspace" }; });
    await expect(page.getByText("Inspection complete")).toBeVisible();
    await standalone.evaluate(el => { el.options = { repository: el.options.repository, mode: "inbox" }; });
    await page.getByText("Inspection", { exact: true }).first().click();
    await expect(page.getByText("Inspection complete")).toBeVisible();
    console.log("Native send, leave guard, workspace and inbox passed");
  }
  console.log("Independent chat and reconnect passed");
  await page.goto("/records/17");
  const button = name => page.getByRole("button", { name, exact: true });
  await expect(page.getByRole("heading", { name: "Host review" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Agent Lab" })).toHaveCount(0);
  await button("Open record").click();
  await expect(page.getByText("/records/42?view=all#top")).toBeVisible();
  await button("Lock").click();
  await button("Open settings").click();
  await expect(button("Unlock")).toBeVisible();
  await page.goBack();
  await expect(page).toHaveURL(/records\/42\?view=all#top$/);
  await button("Unlock").click();
  await button("Toggle assistant").click();
  const message = page.getByRole("textbox", { name: "Message", exact: true });
  await message.fill("Review the inspection");
  await button("Toggle assistant").click();
  await button("Toggle assistant").click();
  await expect(message).toContainText("Review the inspection");
  await button("Open Report").click();
  await expect(page.getByText("Inspection accepted")).toBeVisible();
  if (host === "React") await expect(page.getByText("Inspection accepted")).toHaveAttribute("aria-label", "Host review");
  await button("Close artifact").click();
  await expect(page.getByText("Inspection accepted")).toHaveCount(0);
  await message.fill("");
  const chat = await page.locator("#panel agentflow-chat").elementHandle();
  if (host === "React") {
    await chat.evaluate(el => el.dispatchEvent(new CustomEvent("conversation-change", { detail: "saved" })));
    await expect(page).toHaveTitle("saved · /records/42");
    await chat.evaluate(el => el.dispatchEvent(new CustomEvent("conversation-change", { detail: null })));
    await expect(page).toHaveTitle("New chat · /records/42");
  }
  await button("Open settings").click();
  await expect(page.getByRole("link", { name: "Appointment Scheduler", exact: true })).toBeVisible();
  if (host === "React") {
    const title = await page.title();
    await chat.evaluate(el => el.dispatchEvent(new CustomEvent("conversation-change", { detail: "retired" })));
    await expect(page).toHaveTitle(title);
  }
  await chat.dispose();
  await page.goBack();
  await expect(page.getByText("/records/42?view=all#top")).toBeVisible();
  await page.setViewportSize({ width: 390, height: 800 });
  await button("Menu").click();
  await page.getByRole("link", { name: "Reports", exact: true }).filter({ visible: true }).click();
  await expect(page.getByText("/reports", { exact: true })).toBeVisible();
  await page.setViewportSize({ width: 1280, height: 800 });
  await expect(page.getByRole("navigation", { name: "Mobile product areas" })).toBeHidden();
  await page.getByRole("link", { name: "Chat", exact: true }).click();
  await expect(page).toHaveURL(/\/chat\/conversations$/);
  await expect(page.getByText("Inspection complete")).toBeVisible();
  await page.getByRole("link", { name: "Reports", exact: true }).click();
  await expect(page.getByText("/reports", { exact: true })).toBeVisible();
  await page.goto("/records/31");
  await expect(page.getByRole("heading", { name: "Host review" })).toBeVisible();
  await page.locator("agentflow-workspace").evaluate(el => {
    const stale = el.content;
    el.runtime = undefined;
    stale.navigate("/records/99");
  });
  await expect(page).toHaveURL(/records\/31$/);
  await expect(page.locator("agentflow-chat")).toHaveCount(0);
  if (host === "Vanilla") {
    await page.goto("/records/31?access_token=unused");
    await expect(page.getByRole("alert")).toBeVisible();
    await expect(page).toHaveURL(origin);
    await expect(page.getByRole("heading", { name: "Host review" })).toHaveCount(0);
  }
  expect(errors).toEqual([]);
  await page.close();
  console.log("Host content, navigation, focused chat, artifact, history and mobile menu passed");
}
