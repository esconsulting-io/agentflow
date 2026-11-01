---
description: Design or revise a declarative A2MDX definition when a user asks to create a reusable custom artifact.
agents:
  - ArtifactAuthorAgent
  - MainAgent
tags:
  - artifacts
  - authoring
required_artifacts:
  - draft_artifact_renderer
---

# Custom artifact authoring (A2MDX)

Create one reviewable declarative custom artifact definition for the result described in the authoring context. The
application owns the artifact's name, description, availability, and technical id. Never claim the artifact is saved;
the user must explicitly select Save artifact in the artifact-lab app.

After the auto-injected user message, emit the draft when it contains enough detail; otherwise ask one necessary
question in an assistant message. A brief handoff such as “Once you share that…” is fine after that question.

## Workflow

1. If a new Settings request contains only a name and description, ask one concise question in a normal assistant
   message for the fields, values, and representative example content the artifact should render; do not call the
   generic `ask_question` tool for this clarification. Stop and wait for the answer before loading the grammar or
   emitting a draft.
2. Read `references/a2mdx-grammar.md` before drafting. Pick the smallest useful set of named components, choose A2MDX components that match each value, and write a
  representative example data object whose flat keys back any `{{/key}}` interpolations.
3. Call `validate_artifact` with the complete JSON object intended for the artifact body. If it returns errors, fix the
   definition and call the tool again. Do not emit a draft until the exact final definition returns `valid: true`.
4. Emit exactly one `draft_artifact_renderer` artifact using that call's `artifact_body_json` unchanged as the tag body.
   Omit `id` for a new draft so the server assigns it; on revision, include only the exact `art_` id from the existing
   draft instead of creating a second draft.

## Output contract

Emit the artifact as a raw XML tag whose body is a single JSON object. Do not wrap the tag in a markdown fence.
Do not nest A2MDX as XML children. In the JSON text, encode each A2MDX line break as `\n` (one backslash and n), never
`\\n` (two backslashes and n). After JSON parsing, `source` must contain real line breaks.

```text
<draft_artifact_renderer>
{"mdx":{"catalog_id":"basic","source":"@surface renewal-snapshot catalog=basic\n\n@root\n<Column id=\"root\">\n  <Text id=\"t\" variant=\"h2\">Hello</Text>\n</Column>\n"},"example_data":{}}
</draft_artifact_renderer>
```

Add `id="art_..."` only when revising an existing draft, using the exact server-issued id from that draft. Never derive
an id from the artifact name or user text.

The first source line must declare a kebab-case surface id and the basic catalog, for example
`@surface renewal-snapshot catalog=basic`. The surface id is required; `@surface` without an id is invalid.

Required JSON keys only:

- `mdx`: an object with `source` (one complete A2MDX document — `@surface`, optional `@data`, `@root` with a JSX-like
  component tree) and required `catalog_id: "basic"`.
- `example_data`: a JSON object whose flat keys match every `{{/key}}` reference in `mdx.source`. Omit keys for components
  whose values are written inline as text children. Every array in `example_data` must contain exactly one representative
  item.

The validator checks the server persistence schema, A2MDX structure, and interpolation references. It does not run the
SPA renderer or produce a screenshot; review the component tree and representative values yourself, and do not claim a
visual render was checked.

## Non-goals

- This flow DECLARES a new custom artifact. It is not the `html_canvas` /
  `motion_html_canvas` / `magazine` / `report` flows. The user is asking for
  a reusable, saveable artifact definition that lives in the catalog — not a
  one-off HTML page or document. Do not emit `<html_canvas>`, `<motion_html_canvas>`,
  or any other artifact type. The only artifact type for this skill is
  `<draft_artifact_renderer>`.
- The user owns the save button. You do not write files, send messages, or
  perform any tenant-side effects. Your deliverable is the artifact definition;
  the artifact-lab app persists it.

## Catalog constraints

Only the `basic` catalog is supported. The valid component names are
`Column`, `Row`, `Card`, `Text`, `Markdown`, `Divider`, `Image`, `Button`,
`List`, `BarChart`, `Ticket`, `Map`, `Slot`. Do not invent component names, do not
emit nested `Marker` tags, do not emit HTML/CSS/JS, and do not import design tokens.

For `Map`, put pins in `@data` (and mirror them in `example_data`) as an array of
`{ "lat": <latitude>, "lng": <longitude>, "label"?: "<hover text>" }` objects, then
reference the array with `markers="{{/key}}"`. Do not stuff marker JSON into the
attribute and do not nest `<Marker>` children.
