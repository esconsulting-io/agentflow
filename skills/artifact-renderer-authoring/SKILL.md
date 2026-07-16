---
description: Design or revise a Vue renderer draft for a tenant administrator's custom artifact type. Use only in the Settings artifact-renderer authoring chat.
agents:
  - MainAgent
tags:
  - artifacts
  - authoring
---

# Artifact renderer authoring

Create one reviewable Vue renderer draft for the custom artifact named in the authoring context. Never claim the
renderer is live; the user must explicitly create and merge the generated frontend pull request.

## Workflow

1. Read `references/vue-renderer.md` before drafting.
2. Use the artifact type id, name, and description supplied by Settings. Ask only when a missing product decision
   changes the component's content or interaction.
3. Produce a complete Vue single-file component, representative example content, and a safe self-contained HTML
   visual draft of the same user experience.
4. Emit exactly one `draft_artifact_renderer` artifact. On revision, update that artifact by id instead of creating a
   second draft.

## Output contract

- `artifact_type_id`: the unchanged lowercase snake-case id supplied by Settings.
- `component_source`: a complete Vue 3 single-file component that accepts `artifactId: string` and reads content
  through `useArtifactData`.
- `example_content`: one representative JSON object accepted by the component.
- `preview_html`: a complete self-contained HTML document for `SandboxedHtmlFrame`. It is a visual draft, not an
  executable Vue preview. Do not include scripts, forms, inputs, iframes, remote assets, or event handlers.

Keep the renderer focused on the artifact's user-facing result. Do not expose raw JSON or implementation details in
the primary view.
