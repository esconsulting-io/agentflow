---
description: Design or revise a declarative A2MDX definition for a tenant administrator's custom artifact. Use only in the artifact-lab authoring chat.
agents:
  - ArtifactAuthorAgent
tags:
  - artifacts
  - authoring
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
2. Read `references/a2mdx-grammar.md` before drafting. Pick the smallest useful set of named components. Prefer putting
   interpolated values in `example_data` and omitting `@data`; keep each value in the JSON type its component expects.
3. Emit exactly one `draft_artifact_renderer` artifact. Omit `id` for a new draft so the server assigns it; on revision,
  include only the exact `art_` id from the existing draft instead of creating a second draft.

## Output contract

Emit the artifact as a raw XML tag whose body is valid JSON. Do not wrap the tag in a markdown fence or nest A2MDX as
XML children. The JSON object has exactly this shape and no extra keys:

```text
<draft_artifact_renderer>
{"mdx":{"catalog_id":"basic","source":"@surface renewal-snapshot catalog=basic\n\n@root\n<Column id=\"root\">\n  <Text id=\"t\" variant=\"h2\">Hello</Text>\n</Column>\n"},"example_data":{}}
</draft_artifact_renderer>
```

`catalog_id` belongs inside `mdx`. `example_data` is its sibling at the top level. The `id` for a revision belongs on
the opening XML tag, never in the JSON body. In JSON text, encode each A2MDX line break as `\n` (one backslash and n),
never `\\n` (two backslashes and n); after JSON parsing, `source` must contain real line breaks. Escape quotes inside
`source` as `\"` so the body remains valid JSON.

Add `id="art_..."` only when revising an existing draft, using the exact server-issued id from that draft. Never derive
an id from the artifact name or user text.

The first source line must declare a kebab-case surface id and the basic catalog, for example
`@surface renewal-snapshot catalog=basic`. The surface id is required; `@surface` without an id is invalid.

The server rejects missing, misplaced, or extra fields. Required shape:

- Top level: exactly `mdx` and `example_data`.
- `mdx`: exactly `catalog_id: "basic"` and `source`, which is one complete A2MDX document: `@surface`, optional `@data`,
  then `@root` with one component tree.
- `example_data`: a JSON object with flat keys. “Flat” describes interpolation paths, not value types: each runtime
  value is referenced by one top-level key such as `{{/title}}`, but values need not all be strings. Nested paths such
  as `{{/account/name}}` are unsupported. A reference may instead resolve from the optional source-level `@data`
  object when it is a static default. Every array anywhere in `example_data` must contain exactly one representative
  item. Keep values typed when a component expects structured data. If a key appears in both objects, `example_data`
  overrides `@data`.

Before emitting, check that the outer body is valid JSON with the exact key nesting above, `source` decodes to real
line breaks, directives appear in the required order, and each interpolation resolves from `example_data` or `@data`.
The server's "does not match its declared schema" message is generic; do not guess that escaping or a particular field
caused it. Compare the emitted body against this shape and correct the specific mismatch.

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

For runtime `Map` pins, put a typed array of `{ "lat": <latitude>, "lng": <longitude>, "label"?: "<hover text>" }`
objects under a flat key in `example_data`, then reference it with `markers="{{/key}}"`. The draft example array
contains one representative marker; runtime data can contain multiple markers. Static defaults may stay in `@data`.
Do not stringify the array into the attribute or nest `<Marker>` children; `example_data` overrides matching `@data`
keys.
