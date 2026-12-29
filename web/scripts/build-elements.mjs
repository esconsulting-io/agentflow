import { build } from "vite";
import ts from "typescript";
import { copyFile, readFile, writeFile } from "node:fs/promises";
import { basename, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import compileScreens from "@vitejs/plugin-vue";

const root = fileURLToPath(new URL("..", import.meta.url));
const app = JSON.parse(await readFile(join(root, "package.json"), "utf8"));
const workspace = JSON.parse(await readFile(join(root, "workspace-package.json"), "utf8"));
const outDir = resolve(root, "dist/elements");
const entries = ["workspace", "chat", "conversation", "runtime", "vanilla", "vue", "chat-binding", "react", "react-chat"];
const externals = [...Object.keys(app.dependencies), "react", "react-dom"].filter(name =>
  !["vue", "@es-agentflow/acorn-ui-agentflow", "@es-agentflow/acorn-ui-vue"].includes(name));
const peers = ["@es-agentflow/sdk", "@es-agentflow/acorn-ui-agentflow", "@es-agentflow/acorn-ui-core",
  "@es-agentflow/acorn-ui-elements", "@es-agentflow/acorn-ui-tokens"];
const dependencies = Object.fromEntries(Object.entries(app.dependencies).filter(([name]) => externals.includes(name) && !peers.includes(name)));

await build({
  root, configFile: false, publicDir: false,
  plugins: [compileScreens({ template: { compilerOptions: { hoistStatic: false } } }), {
    name: "isolate-framework-bindings",
    enforce: "pre",
    resolveId(id, importer) {
      if (id !== "vue") return;
      if (importer && /\/src\/elements\/(vue|chat-binding)\.ts$/.test(importer)) return { id, external: true };
      return join(root, "scripts/dom-target/index.mjs");
    },
    generateBundle(_, bundle) {
      for (const chunk of Object.values(bundle)) {
        if (chunk.type !== "chunk" || ["vue.js", "chat-binding.js"].includes(chunk.fileName)) continue;
        for (const id of Object.keys(chunk.modules)) {
          if (/\/node_modules\/(?:vue|@vue)\//.test(id)) this.error("Bundled Vue runtime in " + chunk.fileName);
        }
        for (const source of [...chunk.imports, ...chunk.dynamicImports]) {
          if (/^(vue|@vue\/.*|@es-agentflow\/acorn-ui-vue|@es-agentflow\/acorn-ui-agentflow)$/.test(source)) {
            this.error("Framework import in native element dependency: " + chunk.fileName);
          }
        }
      }
    },
  }],
  build: {
    outDir, emptyOutDir: true, reportCompressedSize: false, target: "es2022",
    lib: {
      entry: Object.fromEntries([...entries, "styles"].map(name => [name, join(root, "src/elements", name + ".ts")])),
      formats: ["es"], fileName: (_, name) => name + ".js", cssFileName: "styles",
    },
    rolldownOptions: {
      external: id => !id.endsWith(".css") && externals.some(name => id === name || id.startsWith(name + "/")),
    },
  },
});

const config = ts.readConfigFile(join(root, "tsconfig.json"), ts.sys.readFile);
const parsed = ts.parseJsonConfigFileContent(config.config, ts.sys, root);
const program = ts.createProgram([
  join(root, "src/env.d.ts"), ...entries.map(name => join(root, "src/elements", name + ".ts")),
], { ...parsed.options, noEmit: false, declaration: true, emitDeclarationOnly: true });
for (const name of entries) {
  const source = program.getSourceFile(join(root, "src/elements", name + ".ts"));
  if (!source) throw new Error("Missing public entry " + name);
  const result = program.emit(source, (path, data) => {
    if (basename(path) !== name + ".d.ts") throw new Error("Unexpected public declaration: " + path);
    ts.sys.writeFile(join(outDir, basename(path)), data.replaceAll('"../lib/sign-in-client"', '"./sign-in-client"').replaceAll('"@vue/runtime-core"', '"vue"').replace(/^import ".*\.css";\n/gm, ""));
  });
  if (result.emitSkipped || result.diagnostics.length) throw new Error(result.diagnostics.map(d => d.messageText).join("\n"));
}
program.emit(program.getSourceFile(join(root, "src/lib/sign-in-client.ts")), (_, data) => {
  ts.sys.writeFile(join(outDir, "sign-in-client.d.ts"), data);
});
for (const name of ["LICENSE", "NOTICE"]) await copyFile(join(root, "..", name), join(outDir, name));
await copyFile(join(root, "examples/element-hosts/README.md"), join(outDir, "README.md"));
await writeFile(join(outDir, "package.json"), JSON.stringify({
  ...workspace, license: app.license, type: "module",
  exports: {
    ...Object.fromEntries(Object.entries({
      ...Object.fromEntries(entries.map(name => [name, name])),
      "vanilla/chat": "chat", "vue/chat": "chat-binding", "react/chat": "react-chat",
    }).map(([path, name]) => ["./" + path, { types: "./" + name + ".d.ts", import: "./" + name + ".js" }])),
    "./styles.css": "./styles.css",
  },
  dependencies,
  peerDependencies: Object.fromEntries(peers.map(name => [name, app.dependencies[name]])),
}, null, 2) + "\n");
