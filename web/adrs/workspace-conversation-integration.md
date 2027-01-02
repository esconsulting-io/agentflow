# Workspace owns the AgentFlow conversation integration

The SDK repository translates stream events, tool decisions, files and saved history into Acorn presentation contracts. That behavior changes with AgentFlow. Keeping it in Workspace lets Acorn ship browser primitives without loading the SDK or requiring a particular authentication model.

Standalone and the distributed components build the same implementation in `web/integration`. The installation step prepares JavaScript and declarations for Node tests and Vite. Run `pnpm build:integration` after editing that source. No consumer depends on a checkout of Acorn.

The native chat and workspace use the existing DOM renderer. The React and Vue conversation entry points share the controller and repository while providing their own slots and rendering. Hosts supply one copy of the SDK and the Acorn peers. A host that uses a framework conversation installs its matching optional binding. Boundary geometry is a separate optional peer. Its catalog is available without the geometry assets so saved maps can validate the dataset revision.

The host supplies credentials, the authenticated client, routing and session disposal. Core authorizes every request. Decoded claims inform UI availability only. Retiring a session must fence late responses. Drafts survive slot changes and are cleared when the repository changes.

The office reader runs in a separate worker. The build collects third-party licenses from both the worker and the main bundle. The distribution retains attribution for the Apache-licensed integration moved from Acorn.

## Chat layout and artifact ownership

AgentFlow chooses the live workspace, list-first inbox, focused chat, pinned conversation or read-only transcript in `integration/src/components/chat/chat-composition.ts`. All hosts use this boundary. Keep search, badges, selection, loading and retry policy here. Acorn Elements 1.0.5 still supplies the retained DOM mounts for history and individual conversations. They preserve draft editors, focus, responsive navigation and external split layouts. Their internal helpers are private. Keep calls to these mounts inside the shared adapter.

The conversation projector in `integration/src/lib/chat-artifact-selection.ts` handles host renderers and nested reports. Nested readers use read-only access and a path scoped to the parent. Validate both identity and type before exposing a result. `chat-reader.ts` selects public Acorn readers and workflows for AgentFlow results. Keep prepared mounts stable while the selection and permissions are unchanged. Use the native presentation contract for datasets, media, maps, code execution, message history and email threads that need Acorn's expansion, header or thread support.

Sent files use Acorn's built-in thumbnail and caption styles. Draft previews retain their app-specific grid. The remove action on email attachments stays visible for touch, mouse and keyboard. Keep the host examples, the published manifest and Standalone on one exact set of peers.
