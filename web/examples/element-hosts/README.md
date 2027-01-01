# Using the AgentFlow workspace and chat elements

One package supplies two native custom elements. They use browser APIs, Acorn Elements and the framework-independent Workspace conversation library. Vanilla JavaScript needs no UI framework. React and Vue hosts supply their own framework for the selected adapter. Each full entry exports `createWorkspaceRuntime` and both components. Each chat entry leaves out the workspace shell.

| Host | Package subpath | Chat only | Examples |
| --- | --- | --- | --- |
| Vanilla JavaScript | `/vanilla` | `/vanilla/chat` | [Workspace](vanilla-review.js) and [chat](vanilla-advisor.js) |
| React 19 | `/react` | `/react/chat` | [Workspace](react-review.tsx) and [chat](react-advisor.tsx) |
| Vue 3 | `/vue` | `/vue/chat` | [Workspace](review.ts) and [chat](advisor.ts) |

All three use the same [navigation](config.ts) and [chat repository](repository.ts). To try them in a configured Vite host, point the script in [index.html](index.html) at [vanilla-main.js](vanilla-main.js), [react-main.ts](react-main.ts) or [main.ts](main.ts) for Vue. Open `/records/17` for the workspace and `/advisor` for chat alone.

## Verify the package

After publication, install `@es-agentflow/workspace` from public npm. No GitHub token is required. Pin the package and its shared dependencies together. For local verification before release, use the tarball and peer versions from `dist/elements/package.json`.

```sh
pnpm view @es-agentflow/workspace@0.1.0-rc.4 peerDependencies
```

```sh
pnpm add --save-exact @es-agentflow/workspace@0.1.0-rc.4 \
  @es-agentflow/sdk@3.0.0-rc.4165 \
  @es-agentflow/acorn-ui-core@1.0.2 @es-agentflow/acorn-ui-elements@1.0.2 \
  @es-agentflow/acorn-ui-tokens@1.0.2
```

For chat-only embeds, import `/vanilla/chat`, `/react/chat` or `/vue/chat` and load `@es-agentflow/workspace/styles.css` once.

### Migrating conversations

Use `@es-agentflow/workspace/conversation` for shared contracts and SDK repositories. To render the component directly, import `AgentFlowConversation` from `@es-agentflow/workspace/vue/conversation` or `@es-agentflow/workspace/react/conversation`. Install the matching Acorn Vue or React binding at the same version as Elements and supply the framework. The host owns authentication, routing and persistence. Existing custom-element embeds can keep their current entry points.

Standalone conversation hosts that already load Acorn Elements styles can load `@es-agentflow/workspace/conversation/styles.css` for the conversation alone. The full Workspace stylesheet includes both. Map artifacts that use boundary datasets need `@es-agentflow/acorn-ui-map-geography` at the Elements version. Load `agentFlowConversationAssets` from `@es-agentflow/workspace/vite` in Vite hosts.

Use the package subpaths above for your framework. The default application manifest stays private.

For local verification, run these commands from `web/` using the pinned Node and pnpm versions. The library version comes from `workspace-package.json`.

```sh
pnpm install --frozen-lockfile
pnpm test:elements
pnpm test:elements:browser
pnpm test:elements:panels
```

The checks require Playwright Chromium and the same registry read access as the web app. They use local services and do not authenticate against a live tenant.

| Command | Coverage |
| --- | --- |
| `pnpm test:elements` | Packs `dist/elements` and makes a fresh install for each host. Checks module isolation, navigation, chat and artifacts. Opens all 22 admin destinations in vanilla, saves a prompt block and sends a message with a selected model and file. |
| `pnpm test:elements:browser` | Runs Standalone's selected browser scenarios with the built vanilla entry, including sign-in, tenant boundaries, admin writes, uploads, streaming, approvals, question sets and retry handling. |
| `pnpm test:elements:panels` | Compiles native screens with the local panel fixtures to check focus, resizing, transitions and reduced motion. |

To compare the same selection across Standalone and each built host, run the following from `web/` after `pnpm build:elements`. The selection includes pointer interaction with the Wiki creation form and row hover and keyboard focus.

```sh
for host in "" 1 react vue; do
  AGENTFLOW_TEST_ELEMENTS="$host" AGENTFLOW_LOCAL_TEST_PORT=5196 \
    pnpm test:browser --test-list scripts/element-browser-tests.txt --workers=2 || break
done
```

The distribution uses a plain JavaScript renderer for shared screens compiled from the AgentFlow source. Vue and React are optional host adapters. The library build rejects a Vue runtime in native chunks. The host checks verify that vanilla and React work without Vue installed and that vanilla and Vue work without React installed.

## Host setup

- Use a Core build that removes scope bindings when deleting an agent. The workspace sends one agent deletion request and confirms the result through catalog reads. Core owns binding cleanup across all scopes.
- Use a browser ES module bundler. Supply the exact Acorn and SDK peer versions in `dist/elements/package.json`. Use a single copy of each per host. Keep one workspace on the page. Independent chats can share a repository.
- React hosts supply `react` and `react-dom` 19. Vue hosts supply `vue` 3.5.45. Use the matching types in TypeScript projects. Import the elements on the client in apps that render on the server.
- Use `@es-agentflow/workspace/conversation` for SDK repository factories, error classes and types. This keeps the repository and the chat UI on the same copy of the conversation library. Two copies can break retry handling because the error classes have different identities.
- Import `@es-agentflow/workspace/styles.css` once. Put `class="acorn-neutral-theme"` on the document element, set a theme and give the workspace parent a height. The elements use light DOM and the Acorn theme. See [index.html](index.html).
- With Vite, add `agentFlowConversationAssets()` from `@es-agentflow/workspace/vite` to the plugins array for the Acorn icon, PDF and map assets.
- The full workspace uses the existing same-origin `/api/runtime-config`, identity callbacks, API proxy and SPA fallback. A preview deployment also supplies the existing demo assets. The library contains no Worker or private API. Chat on its own needs only the repository you provide and the associated assets.

## What runs inside the host

The workspace owns sign-in, tenant and scope selection, browser history, navigation, the mobile menu and the host content outlet. Configure the same runtime, identity callbacks and API routes used by Standalone. Leave `repository` unset for the workspace to manage chat with its session. If the host supplies a repository, it must bind it to the current user and tenant, replace the runtime on context changes and retire the old repository. The active repository is available as `content.repository`.

Administration runs inside `agentflow-workspace`. Remove the earlier candidate's `standaloneOrigin` option. Serve the SPA on deep links under `/configuration`, `/context`, `/lab` and `/chat`. With all areas enabled, users can open Agent Configuration, Agent Context, Agent Lab and Chat according to their permissions. Extension settings appear when the active session has settings sections. The browser does not need a second application origin.

Chat uses the same screen as Standalone. The repository determines available features such as uploads and previews, model and reasoning choices, mentions, saved history, message actions and queueing. Standalone-specific artifact types require a host renderer. For a separate chat, pass `wikiHref` to resolve wiki destinations, `openAgentLab` for the experiment handoff, `questionSets` for evaluation authoring and `showConversationInfo` for authorized diagnostics. Validate tenant permissions and application-specific workflows before migrating a host.

## Vanilla JavaScript

```js
import { registerWorkspace, createWorkspaceRuntime } from "@es-agentflow/workspace/vanilla";
import "@es-agentflow/workspace/styles.css";

registerWorkspace();
const workspace = document.createElement("agentflow-workspace");
workspace.runtime = createWorkspaceRuntime({
  name: "Review",
  navigation: [{
    label: "Work",
    pages: [{ id: "records", path: "/records", label: "Records", descendants: true }],
  }],
  areas: ["configuration", "chat"],
  onContent(content) {
    if (!content) return;
    const heading = document.createElement("h1");
    heading.tabIndex = -1;
    heading.textContent = content.page.label;
    content.target.replaceChildren(heading);
  },
});
document.querySelector("#root").append(workspace);
```

The workspace owns browser history. Use `content.navigate(path, replace?)` from the current page and `content.openMenu(button)` from its mobile menu trigger. The content target stays mounted across host routes. Use `content.url` to update the view. The callback receives `null` when the workspace returns to a built-in page or unmounts. Dispose host listeners and resources then. Only the latest navigation callbacks are valid.

Navigation links appear in group order. A hidden page remains reachable by URL. Descendants match complete path segments. Register the root page explicitly if the app owns `/`. The most specific match wins. Area IDs are `configuration`, `context`, `lab` and `chat`. Omitting `areas` enables all available areas. Registered pages cannot take over built-in areas, API paths or auth callbacks. Visibility and area selection control the UI. The server still authorizes all operations.

Supply `beforeLeave` as a synchronous predicate. Return false while an edit must stay open. This also applies to Back and Forward. Keep the runtime stable across page updates. Assigning a new runtime remounts the workspace. Use `workspace.runtime = undefined` or remove the element to unmount it.

The host may supply an existing `signInClient` implementing the exported `SignInClient` interface. Its redirect URI and issuer must agree with the host configuration. The same client handles sign-in, callback completion, session restore and logout. Pass clients and renderer functions as JavaScript properties. Keep tokens out of markup. The `artifactRenderers` map is application code keyed by trusted artifact types.

Listen directly on the element for `agentflow-content` (the same value as `onContent`), `agentflow-ready` (startup has settled) and `agentflow-error` (startup or sign-in error). Readiness includes logged-out screens. It is not an authorization signal.

### Chat without the workspace

```js
import { registerChat } from "@es-agentflow/workspace/vanilla/chat";

export function openThread(parent, repository, id) {
  registerChat();
  const chat = document.createElement("agentflow-chat");
  chat.options = { repository, mode: "conversation", conversationId: id };
  parent.append(chat);
  return chat;
}
```

Use `workspace`, `conversation`, `focused` or `inbox` mode. Pass a restricted repository for an agent-specific experience. Changing the repository resets the surface. The owner retires the repository after its last consumer disconnects. Hiding a panel keeps its draft. Removing it unmounts the surface. Use `requestWorkspaceLeave(proceed)` before closing a guarded conversation. Listen for `agentflow-ready` and `conversation-change` with a conversation ID or null in `event.detail`.

For DOM artifacts, import `domArtifactRenderer` from the same entry point. Pass `artifactRenderers: { inspection: domArtifactRenderer((target, context) => { target.textContent = context.artifact.title; }) }`. The callback can return a cleanup function. It runs before an update or removal.

## React

```jsx
import { AgentFlowWorkspace, AgentFlowChat, createWorkspaceRuntime } from "@es-agentflow/workspace/react";
import { config } from "./config";
import { repository } from "./repository";

const runtime = createWorkspaceRuntime(config);
const options = { repository, mode: "focused", conversationId: "saved" };

export function Review() {
  return (
    <AgentFlowWorkspace runtime={runtime}>
      {({ page }) => <>
        <h1>{page.label}</h1>
        <AgentFlowChat options={options} />
      </>}
    </AgentFlowWorkspace>
  );
}
```

The workspace renders its function child through a portal, preserving React context. Both components accept `ref` for direct access to the custom element and `onReady`. The workspace also accepts `onError`. Chat forwards the ID or null to `onConversationChange`. For React artifacts, pass a stable map of component types through the `artifactRenderers` prop on either component. Each component receives the artifact context as props and runs in the host React tree. Keep the workspace runtime and renderer map stable to preserve the current session.

## Vue

```vue
<script setup>
import { AgentFlowWorkspace, AgentFlowChat, createWorkspaceRuntime } from "@es-agentflow/workspace/vue";
import { config } from "./config";
import { repository } from "./repository";

const runtime = createWorkspaceRuntime(config);
const options = { repository, mode: "focused", conversationId: "saved" };
</script>

<template>
  <AgentFlowWorkspace :runtime="runtime">
    <template #content="{ page }">
      <h1>{{ page.label }}</h1>
      <AgentFlowChat :options="options" />
    </template>
  </AgentFlowWorkspace>
</template>
```

The `#content` slot uses Vue Teleport to preserve dependencies provided by the host. Listen for `@ready` on both components, `@error` on the workspace and `@conversation-change` on chat. Supply Vue artifact render functions in the runtime or chat options. The original `/workspace`, `/chat`, `/runtime` and `/chat-binding` imports remain available.
