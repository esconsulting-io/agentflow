---
description: Design or revise a declarative definition for a tenant administrator's custom artifact. Use only in the Settings artifact authoring chat.
agents:
  - MainAgent
tags:
  - artifacts
  - authoring
---

# Custom artifact authoring

Create one reviewable structured custom artifact definition for the result described in the authoring context. The
application owns the artifact's name, description, availability, and technical id. Never claim the artifact is saved;
the user must explicitly select Save artifact.

## Workflow

1. Read `references/render-spec.md` before drafting.
2. Group the result into the smallest useful set of named sections, choose semantic field kinds for each value, and
   produce representative example content.
3. Emit exactly one `draft_artifact_renderer` artifact. On revision, update that artifact by id instead of creating a
   second draft.

## Output contract

- `render_spec`: an explicit version plus ordered sections using only the supported semantic field kinds and options.
- `example_content`: one representative object whose keys and value types exactly match `render_spec`.

Keep the definition focused on the artifact's user-facing result. Do not add implementation metadata or fields that
do not materially help the user.
