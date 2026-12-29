# Building the shared screens for native hosts

The web app and the package have different build entries. Standalone compiles the screen sources with Vue. The package uses the same templates, composables and Acorn bindings, resolves the generated helper calls to this directory and emits JavaScript modules. A consumer should install the package and import its public entries. Importing the web app's source directly bypasses that build boundary.

## Ownership

- `signals.mjs` tracks dependencies, scopes and cleanup. A flush runs watchers before rendering, updates parents before children and runs post-render work last. A synchronous child render consumes its queued update. This lets a parent remove an editor before a slot reads a discarded draft.
- `template.mjs` constructs the render tree and preserves the owner of slot content. The owner supplies template refs and scoped styles. Recursive fields resolve within that scope.
- `index.mjs` manages mounts, keyed reconciliation, portals, async views, refs and lifecycle hooks. An asynchronous root delegates exposed properties and methods to its resolved screen. The chat leave guard uses this to protect question-set edits. Removing a subtree preserves its internal DOM structure while disconnecting Acorn controls. Split panels finish their exit before the host drops the pane.
- `attributes.mjs` applies DOM attributes, properties, events and the form directives used by these screens. Acorn retains ownership of its internal controls and DOM.
- The library exposes the same conversation module used by its screens at `/conversation`. Import repository factories and typed errors from that path. Separate module instances can misclassify rejected or in-flight sends.

## Changing a screen

1. Reproduce the behavior with a browser test. Include it in `scripts/element-browser-tests.txt` if it can run against the built vanilla entry. Whole files and exact Playwright test names are accepted. Keep source-only probes in the local test server.
2. Modify the shared screen and its repository or composable. Keep app-specific renderers and host routes behind the existing options.
3. If the compiler emits a new helper, add coverage for its observable behavior and implement the required semantics here. This target supports the specific bindings used by these screens. It does not implement arbitrary Vue plugins or accept consumer single-file components.
4. Run the three element checks in the [host guide](../../examples/element-hosts/README.md), then run the corresponding normal Standalone tests. For compiler and Acorn upgrades, check the generated module graph and native behavior together. A clean dependency graph by itself cannot verify rendering or interaction behavior.

## Release boundary

The local suites exercise Chromium and fixture-backed services. They do not verify a particular deployment's identity provider, tenant data, proxy configuration, host-specific renderers or production assets. Verify those integrations separately before migrating a consumer.
