# Workspace owns the AgentFlow conversation integration

The SDK repository translates stream events, tool decisions, files and saved history into Acorn presentation contracts. That behavior changes with AgentFlow. Keeping it in Workspace lets Acorn ship browser primitives without loading the SDK or requiring a particular authentication model.

Standalone and the distributed components build the same implementation in `web/integration`. The installation step prepares JavaScript and declarations for Node tests and Vite. Run `pnpm build:integration` after editing that source. No consumer depends on a checkout of Acorn.

The native chat and workspace use the existing DOM renderer. The React and Vue conversation entry points share the controller and repository while providing their own slots and rendering. Hosts supply one copy of the SDK and the Acorn peers. A host that uses a framework conversation installs its matching optional binding. Boundary geometry is a separate optional peer. Its catalog is available without the geometry assets so saved maps can validate the dataset revision.

The host supplies credentials, the authenticated client, routing and session disposal. Core authorizes every request. Decoded claims inform UI availability only. Retiring a session must fence late responses. Drafts survive slot changes and are cleared when the repository changes.

The office reader runs in a separate worker. The build collects third-party licenses from both the worker and the main bundle. The distribution retains attribution for the Apache-licensed integration moved from Acorn.
