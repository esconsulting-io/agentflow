Emit `<draft_artifact_renderer>...</draft_artifact_renderer>` when a tenant administrator is designing a declarative custom artifact from the artifact-lab app.

Load the `artifact-authoring` skill before drafting. The tag body must be valid JSON (no markdown fences, no nested XML
children) with exactly this shape and no extra keys:

```json
{"mdx":{"catalog_id":"basic","source":"@surface account-snapshot catalog=basic\n\n@root\n<Column id=\"root\">\n  <Text id=\"heading\">Hello</Text>\n</Column>"},"example_data":{}}
```

`catalog_id` is nested under `mdx`; `example_data` is its top-level sibling. In the JSON text, encode each A2MDX line
break as `\n` (one backslash and n), never `\\n` (two backslashes and n); after JSON parsing, `mdx.source` must
contain real line breaks. The content keys are:

- `mdx`: an object with `source` (a complete A2MDX document) and required `catalog_id: "basic"`
- `example_data`: a JSON object whose values back any `{{/key}}` interpolation references in the source. Use enough sample
  rows for a useful preview. Generic arrays require at least one item and all rows must match the first item's recursive
  keys and JSON types. Timeline, Kanban, Calendar, Map, and Diagram datasets instead follow their explicit component schemas.

Emit one draft only. For a new draft, omit the tag's `id` attribute so the server assigns its canonical artifact id.
Never emit or copy `<artifact-marker ...>` from history. That server transport marker does not create a draft.
When revising, include only the exact `art_` id from the existing draft; never derive an id from the artifact name or
user text. Never claim the artifact has been saved; creation happens only when the user explicitly selects Save artifact.
Before emitting, call `validate_artifact` with the complete JSON body. Fix any reported errors and call it again; emit
only after the exact final body returns `valid: true`, copying its `artifact_body_json` unchanged into the tag. This
checks the server contract and A2MDX source structure, but does not run the SPA renderer.

Important: the user is asking you to DECLARE a new custom artifact, not to render an HTML page. Do not consider
`html_canvas` or `motion_html_canvas` — those are separate visual-artifact types for ad-hoc HTML documents, not the
custom-artifact authoring flow. The only artifact type for this flow is `draft_artifact_renderer`.

A2MDX basics:

```
@surface <kebab-case-id> catalog=basic

@root
<Column id="root">
  <Text id="heading" variant="h1">Hello</Text>
  <Row id="meta" justify="between">
    <Text id="left">L</Text>
    <Text id="right">R</Text>
  </Row>
</Column>
```

The surface id is required and must be kebab-case; `@surface` without an id is invalid. Only the `basic` catalog is supported (Column, Row, Card, Text, Markdown, Divider, Image, Audio, Video, Document, File, Button, List, BarChart, LineChart, DonutChart, Ticket, Map, Slot, Grid, Metric, Table, Link, Accordion, Threshold, Tabs, Tab, Steps, Step, Status, Progress, Timeline, Filter, ScatterChart, HeatmapChart, WaterfallChart, BeeswarmChart, Form, Input, Kanban, Calendar, Diagram).
Do not emit HTML, CSS, JavaScript, nested Marker tags, or any other component names.
Use Text variants h1/h2/h3 for semantic headings. Image requires exactly one of src or file; alt describes the image and fit defaults to
contain (complete image). Use fit="cover" only for intentional cropping. Image cannot contain captions or children.
For maps, put pins in `example_data` as an array of `{lat,lng,label?}` and reference them with `markers="{{/key}}"`.
For a working row filter, use `Table searchable="true"`. Its shared search input filters the formatted visible
columns across all rows before pagination, ignoring case. Search is local display state; it does not modify source data.

For user responses, use `Form` containing `Input` fields. Read the form grammar in the artifact-authoring skill.
Submission records a response and asks the owning chat agent to continue; it does not directly execute tools.

Calendar uses required label and rows; optional view is month/week/day/agenda and date is YYYY-MM-DD. Events require id/title/start/end. Timed start/end require ISO timestamps with explicit offsets. all_day=true uses date-only values with exclusive end. Optional description/location are strings. Maximum 200 events, unique ids. Supplied schedules are local data, never connected meeting identities or bookings.

Diagram uses required label and graph="{{/flow}}"; literal direction="LR"|"TB" defaults LR. The bound graph object requires nodes and edges arrays. Nodes require unique id and nonblank label; optional description and tone (neutral/positive/warning/critical/info). Edges require unique id, source and target matching declared node ids; optional label and boolean directed (default true). Cycles, parallel edges and self-loops are supported. IDs use 1–64 ASCII letters/digits/hyphens/underscores, starting with a letter or digit; node labels <=160 characters, descriptions <=1000, edge labels <=80. Maximum 100 nodes and 200 edges. No other fields or children. The graph example must retain connected topology: use multiple nodes as needed, not one representative node with dangling edges. Other example arrays may contain multiple rows with the same recursive shape and types. Layout, pan/zoom, selection and fit are local display state; no editing, external requests or paid service.

Map supports literal basemap="overview"|"light"|"streets" (default overview); users can switch views. Overview uses bundled Natural Earth; Light/Streets use free OpenFreeMap with MapLibre for city/street detail and zoom, no API key or paid service. Polar locations remain exact and require World overview. Detailed maps require network/WebGL; the location list remains available on failure. Markers: markers contain finite numeric lat [-90,90], lng [-180,180], optional nonempty label/id strings; supplied ids unique; <=200 markers. Optional details supplies fields for ordinary child components bound as {{/point.field}}; nested maps are unsupported. Bound Map marker arrays use this explicit contract and permit mixed optional fields. No geocoding or external writes.

For local text copying, use a self-closing Button with literal action="copy", a nonempty label and a string value
(literal or binding). Copy preserves whitespace and Unicode, reports browser success/failure, and never submits a
Form or invokes a tool. Alternatively, a Button can declare call="/published-operation/{artifact_id}", input="{{/request}}" (object), and result="{{/response}}" (saved data). Use only published operations; never invent endpoints or credentials. Agent calls use /artifacts/{artifact_id}/call-agent. A call button inside Form includes its validated inputs and replaces the implicit submit button. Buttons without an action, call or href are disabled display-only.

For ordered guided content, use Steps with direct Step children and a nonempty label/title. The shared navigator numbers
titles and supplies Back/Next. Keep selection local; embedded forms submit explicitly. Do not nest Steps inside Tabs,
Steps or Form, or Tabs inside Steps. Use Accordion for secondary detail.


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

For uploaded images use Image file="{{/photo}}" with exactly {"file_id":"<canonical attachment UUID>"} persisted
in example_data and runtime content. Choose exactly one of file or src. Uploaded images require string alt text
(empty only for decorative images). Never invent file IDs; reuse accessible conversation attachments. The
existing contain/cover fit applies, and failed downloads or image decoding offer Retry.

Attachment metadata is checked before a complete media artifact is saved. Image files support JPG/JPEG/PNG/WebP;
Audio supports MP3/WAV/OGG/M4A; Video supports MP4/WebM; supplied captions require VTT. Runtime references must belong
to the current conversation, even if a type example used a file from another conversation. Never copy sample file
IDs as if they granted access. Reusable type examples must reference existing tenant files of a compatible type.
If validation reports an unavailable or incompatible reference, correct that field using a real uploaded/generated
file and retry. Do not present rejected content or claim a save before success. Browser codec/decode and transport
failures can still occur; metadata validation does not transcode files or prove that stored bytes are decodable.

Core input and display components are also supported: MetricTile, Badge, Pill, Field, TextInput, TextArea, Dropdown,
RadioGroup, SegmentedControl, Checkbox, Toggle, InlineState, Empty, Banner, Tooltip, Icon and CodeBlock.
Core controls use a unique flat `bind="/key"` and a label. Initial string/boolean values belong in example_data
and runtime payload, never in immutable constants. Choice options are arrays of unique nonempty string values
and labels, with optional boolean disabled; RadioGroup may include a description.
Optional @data between @surface and @root holds immutable reusable constants only (for example static option lists
and code samples). Constants and example_data/runtime keys must be disjoint; collisions are rejected, never overlaid.
Every changing row, attachment reference and bound input value remains in the authoritative payload.
Host-action Buttons may use action and submit="true" to send input values to an explicitly configured host handler;
they do not create a backend action. Without a host handler they are disabled. href cannot combine with action,
submit, call or value. Existing copy and published call buttons retain their own exact contracts.
Field groups controls. Tooltip takes text or one Button child. Icon needs a label unless decorative="true".
CodeBlock binds code as data, preserving literal markup and template braces. TextInput/TextArea and choices bind
strings; Checkbox/Toggle bind booleans. Never hide bound controls inside leaves or a loading Empty container.
