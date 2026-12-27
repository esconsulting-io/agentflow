---
description: Design or revise a declarative A2MDX definition when a user asks to create a reusable custom artifact.
agents:
  - ResourceAuthorAgent
tags:
  - artifacts
  - authoring
required_artifacts:
  - draft_artifact_renderer
required_skills:
  - resource-authoring
---

# Custom artifact authoring (A2MDX)

Create one reviewable declarative custom artifact definition for the result described in the authoring context. The
application owns the artifact's name, description, availability, and technical id. For a direct catalog write, map mdx.source
to mdx_source and keep example_data at the definition root.

For a direct catalog write, use `display_mode` only when the schema allows it. Choose `inline` for quick reading or `panel` for focused work. This sets the reusable type’s default.

For an individual new result, omit the attribute to inherit that default. Use <chart display_mode="inline">…</chart> for an answer that belongs in the conversation or <chart display_mode="panel">…</chart> for a clickable summary that opens beside chat. Honor explicit requests. Keep placement out of payloads, edits and saved references.

Design for narrow panels and wide chat views. The host provides view controls. Keep them out of the A2MDX definition and example data.

## Workflow

In a creation editor or on a preview request, draft for review. The draft’s Create action handles registration.
For direct catalog changes outside the editor, use the approval flow in resource-authoring.
Keep preview-only fields out of catalog writes.

1. Draft from the request and conversation, using representative example data when needed. Ask only when an unresolved decision prevents a useful draft; state any meaningful assumptions.
2. Read `references/a2mdx-grammar.md` before drafting. Pick the smallest useful set of named components, choose A2MDX components that match each value, and write a
  representative example data object whose flat keys back any `{{/key}}` interpolations.
3. Emit exactly one `draft_artifact_renderer` artifact whose tag body is the complete JSON object.
   Omit `id` so the server assigns it. To revise an existing draft, read it with `read_artifact` and call
   `update_artifact` with its exact `art_` id and the returned `content_hash` instead of creating a second draft.
4. The server validates the draft when saving it. If it reports errors, revise the existing draft with `read_artifact` and `update_artifact`.

## Output contract

When the user supplies a complete definition or exact example JSON, preserve it verbatim, including source whitespace,
label casing, Unicode, field names, row order, values, and intentional final newlines. Do not apply stylistic rewrites
such as title-casing column labels. If the supplied definition is invalid, explain the required correction before
changing its meaning; do not silently rewrite data to make validation pass.

Emit the artifact as a raw XML tag whose body is a single JSON object. Do not wrap the tag in a markdown fence.
Do not nest A2MDX as XML children. In the JSON text, encode each A2MDX line break as `\n` (one backslash and n), never
`\\n` (two backslashes and n). After JSON parsing, `source` must contain real line breaks.

```text
<draft_artifact_renderer>
{"mdx":{"catalog_id":"basic","source":"@surface renewal-snapshot catalog=basic\n\n@root\n<Column id=\"root\">\n  <Text id=\"t\" variant=\"h2\">Hello</Text>\n</Column>\n"},"example_data":{}}
</draft_artifact_renderer>
```

`catalog_id` belongs inside `mdx`. `example_data` is its sibling at the top level. The `id` for a revision belongs on
the opening XML tag, never in the JSON body. In JSON text, encode each A2MDX line break as `\n` (one backslash and n),
never `\\n` (two backslashes and n); after JSON parsing, `source` must contain real line breaks. Escape quotes inside
`source` as `\"` so the body remains valid JSON.

Revise an existing draft only with `update_artifact`, using the exact server-issued id from that draft. Never derive
an id from the artifact name or user text.

The first source line must declare a kebab-case surface id and the basic catalog, for example
`@surface renewal-snapshot catalog=basic`. The surface id is required; `@surface` without an id is invalid.

The server rejects missing, misplaced, or extra fields. Required shape:

- `mdx`: an object with `source` (one complete A2MDX document — `@surface` then `@root` with a JSX-like component
  tree) and required `catalog_id: "basic"`.
- `example_data`: a JSON object whose flat keys match every `{{/key}}` reference in `mdx.source`. Omit keys for components
  whose values are written inline as text children. Use enough sample rows for a useful
  preview. Generic arrays require at least one item; all rows must match the first item's recursive keys and JSON types.
  Timeline, Kanban, Calendar, Map, and Diagram datasets follow their explicit component schemas, including valid empty datasets.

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
- Catalog mutations use create_resource/update_resource with explicit approval. Draft editors remain available for review.

## Catalog constraints

Stay within the viewer's supported components when supplied. For interactive responses use
`<Form id="review" title="Review" submit_label="Send review"><Input id="reviewer" type="text" label="Reviewer" required="true" /></Form>`.
Each Input id is its answer key. Only `initial` accepts a data binding. Leave it out for blank responses.

Only the `basic` catalog is supported. The valid component names are
`Column`, `Row`, `Card`, `Text`, `Markdown`, `Divider`, `Image`, `Audio`, `Video`, `Document`, `File`, `Button`,
`List`, `BarChart`, `LineChart`, `DonutChart`, `Ticket`, `Map`, `Slot`, `Grid`, `Metric`, `Table`, `Link`, `Accordion`, `Threshold`, `Tabs`, `Tab`, `Steps`, `Step`, `Status`, `Progress`, `Timeline`, `Filter`, `ScatterChart`, `BubbleChart`, `HeatmapChart`, `WaterfallChart`, `BeeswarmChart`, `Form`, `Input`, `Kanban`, `Calendar`, `Diagram`. Do not invent component names, do not
emit nested `Marker` tags, do not emit HTML/CSS/JS, and do not import design tokens.

For `Map`, put pins in `example_data` as an array of
`{ "lat": <latitude>, "lng": <longitude>, "label"?: "<display text>", "id"?: "<stable id>" }` objects, then
reference the array with `markers="{{/key}}"`. Do not stuff marker JSON into the
attribute and do not nest `<Marker>` children.

`Filter` is a container: place filtered views inside its opening and closing tags, never in a `contains` attribute.
The required `rows` binding belongs to both the filter and its data view. For a searchable board:

```a2mdx
@surface delivery-board catalog=basic
@root
<Filter id="find" label="Find card" rows="{{/cards}}" field="title" kind="search">
  <Kanban id="board" label="Delivery" columns='[{"id":"todo","title":"To do"},{"id":"doing","title":"In progress"},{"id":"done","title":"Done"}]' rows="{{/cards}}" />
</Filter>
```

Each card requires `id`, `title`, and `column` strings; optional strings are `description`, `owner`, `priority`, and
`due`. Use several representative cards in `example_data.cards` when useful; optional fields may differ across cards. Empty examples are valid. Preserve declared column ids and supplied card values.

Saved runtime boards support drag and Move to controls when their rows bind to saved artifact data. These controls
persist board data only; they do not update an external task system. Authoring previews remain read-only for moves.

### Images and headings

Use Text variants h1/h2/h3 for a meaningful heading hierarchy. Image defaults to fit="contain" so diagrams and
screenshots remain complete; use fit="cover" only when cropping is intended. Supply descriptive alt text, or an
empty alt for decorative images. Put captions beside the Image, not inside it. See the grammar for source rules.

### Supplied calendars and agendas

`Calendar` reuses the native calendar's month/week/day views and meeting-list agenda. Required `label` and `rows`;
optional `view="month"|"week"|"day"|"agenda"` (default month), `date="YYYY-MM-DD"` (optional anchor, may bind a date).
Every event requires unique nonempty string `id`, `title`, `start`, `end`; optional nonempty `description`, `location`.
Timed start/end use ISO timestamps with seconds, explicit Z or ±HH:MM offsets (maximum ±14:00), and at most three
fractional digits. Dates must be real calendar dates; end must follow start. For `all_day: true`, start/end are
YYYY-MM-DD civil dates with an exclusive end: October 16–17 uses start October16, end October18. Display uses the
viewer's browser timezone, shown above the calendar; all-day dates never shift through UTC conversion. At most
200 events. Examples may include multiple events, mixing timed and all-day records under the explicit event contract.

```a2mdx
@surface launch-schedule catalog=basic
@root
<Calendar id="schedule" label="Launch schedule" rows="{{/events}}" view="month" date="2026-10-15" />
```

Example event: `{"id":"review","title":"Launch review","start":"2026-10-15T09:00:00-04:00","end":"2026-10-15T10:00:00-04:00","description":"Review accessibility","location":"Room A"}`.
Calendar navigation and filtering are local view state. Selecting events opens supplied details; empty slots do not
book meetings. Event ids are artifact-local, never assumed to identify connected calendar meetings. Agents update
saved schedule data through the normal artifact revision path. Use assigned calendar tools for external bookings.

Calendar row shapes are governed by the explicit event contract, so optional fields may differ across events and timed/all-day records may share one array. The representative example does not restrict Calendar events to its own fields. Root data keys and unrelated data remain strictly shaped by example_data.

### Geographic Map contract

Map reuses the shared SGeoMap. Required markers, optional title and literal basemap="overview"|"light"|"streets" (default overview). Each marker requires
finite numeric lat in [-90,90] and lng in [-180,180]. Optional label and id are nonempty strings; supplied ids must
be unique. At most 200 markers. No other fields or child tags. Whole array bindings and literal quoted JSON work;
prefer markers="{{/places}}" with representative markers in example_data. Optional fields may vary between
markers: Map's explicit contract owns its bound rows while root keys/unrelated data remain strictly shaped.

```a2mdx
@surface delivery-locations catalog=basic
@root
<Map id="map" title="Delivery locations" markers="{{/places}}" />
```

Example data: `{"places":[{"id":"montreal","lat":45.5019,"lng":-73.5674,"label":"Café, Québec"}]}`.
The bundled Natural Earth overview and pins render locally. Light and Streets use the free OpenFreeMap service through MapLibre, with country, city and street detail and zoom up to 18; no key, account or paid fallback. Users can switch views without changing saved data. Street detail requires latitude within +/-85.0511287798066; polar datasets remain exact and offer World overview instead of moving or dropping points. Detailed maps depend on network/WebGL; on failure the exact location list and World overview remain available. Provider attribution stays visible. Users pan/zoom, Fit locations, select a pin or
keyboard-accessible list row, and inspect exact coordinates. Labels are plain text. A Filter on label requires
all filtered markers to supply string labels. Viewport wrapping across the date line does not rewrite source data.
Satellite imagery, geocoding, routing, and external place editing are not supported.

### Process and relationship diagrams

Use native `Diagram` for supplied workflows, dependencies, organizational relationships, and connected systems.
Required `label` and `graph`; optional literal `direction="LR"|"TB"` defaults to LR. Bind one complete graph object:

```a2mdx
@surface review-flow catalog=basic
@root
<Diagram id="review" label="Review and release" graph="{{/flow}}" direction="LR" />
```

Example data: `{"flow":{"nodes":[{"id":"review","label":"Review","description":"Check the release","tone":"info"},{"id":"release","label":"Release","tone":"positive"}],"edges":[{"id":"approved","source":"review","target":"release","label":"Approved"}]}}`.

The bound graph's example may contain several connected nodes and edges. Unrelated example arrays may also have
multiple items, but each must retain the first item's recursive keys and JSON types. Every node requires `id` and nonblank `label` (at most 160 characters),
with optional `description` (1000 characters) and `tone` (`neutral`, `positive`, `warning`, `critical`, `info`). Every
edge requires its own `id`, `source`, and `target`; optional `label` is at most 80 characters, and `directed` defaults
to true. IDs are 1–64 ASCII letters, digits, hyphens, or underscores, starting with a letter or digit. Node IDs and
edge IDs must each be unique; all edge endpoints must identify supplied nodes. At most 100 nodes and 200 edges.
Empty graphs, cycles, self-loops, parallel edges, and undirected relationships (`directed: false`) are supported.
No other fields are accepted. Optional node/edge fields may vary within the graph.

The viewer arranges nodes automatically and supports pan, zoom, Fit diagram, and keyboard-accessible node details.
It displays supplied data only; selecting a node does not run a tool or mutate external systems. This contract uses
structured graph data, not Mermaid source, arbitrary HTML, or custom render code. Do not promise diagram export.


`Audio` is a native, authenticated recording player. Required nonempty `label` and `file="{{/recording}}"`;
the bound value must be exactly `{"file_id":"<canonical attachment UUID>"}` in `example_data` and runtime content.
Use a real uploaded/generated recording accessible in the conversation; never invent IDs or paste URLs.
The file reference must be present in `example_data` and runtime content because downloads authorize the persisted reference.
Audio is a leaf. Put transcripts in a sibling Markdown or Accordion. Native controls support play/pause, seeking
and volume. No autoplay, custom controls, arbitrary attributes, child text or child components.


`Video` uses the same required nonempty label and persisted file attachment object as Audio. Optional
`captions="{{/captions}}"` binds a persisted array of at most eight WebVTT tracks. Each track has exactly file_id
(canonical attachment UUID), language (2–3 lowercase letters with optional hyphen-separated 2–8 character
alphanumeric subtags, e.g. en-US or ja), label (nonempty), and optional default (boolean, at most one true).
Track file IDs and labels must be unique. Empty caption arrays are supported. Source-only caption defaults are
invalid: include caption objects in example_data and runtime content for attachment authorization. Do not invent
attachment IDs, captions, or translations. Use real uploaded/generated MP4/WebM and WebVTT attachments that the
conversation can access. Video is a leaf with native controls, inline playback, contained aspect ratio and no
autoplay. Captions can be selected in the native player; failed caption loads offer retry while playback remains
available. Browser codec support applies; this component does not transcode, translate, or transcribe.

For an uploaded image use `<Image id="evidence" file="{{/photo}}" alt="{{/alt}}" />`, with
`photo: {"file_id":"<canonical attachment UUID>"}` in example_data and runtime content. Choose exactly one of file
or src. Uploaded images require a string alt; use an empty
string only for decorative images. Reuse real conversation-accessible image attachments, never invent IDs.
The same contain/cover fit applies. Image downloads and decode failures offer Retry using shared controls.

Attachment metadata is checked before a complete media artifact is saved. Image files support JPG/JPEG/PNG/WebP;
Audio supports MP3/WAV/OGG/M4A; Video supports MP4/WebM; supplied captions require VTT. Runtime references must belong
to the current conversation, even if a type example used a file from another conversation. Never copy sample file
IDs as if they granted access. Reusable type examples must reference existing tenant files of a compatible type.
If validation reports an unavailable or incompatible reference, correct that field using a real uploaded/generated
file and retry. Do not present rejected content or claim a save before success. Browser codec/decode and transport
failures can still occur; metadata validation does not transcode files or prove that stored bytes are decodable.


`Document` and `File` require a nonblank label and a persisted `file="{{/key}}"` binding to exactly
`{"file_id":"<canonical attachment UUID>"}`. Both are leaves. Document previews PDF/DOCX/XLSX/CSV/TXT/MD/JSON/HTML
through the existing viewer and offers the original download. File offers an original download for every
supported attachment extension. Use existing uploaded/generated files from this chat; never invent IDs.
Read the Document and File grammar for the complete contract.
