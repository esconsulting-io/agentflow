# Custom artifact authoring — A2MDX grammar

`mdx.source` contains one complete A2MDX document. AgentFlow streams the artifact as one finalized payload; the renderer
parses it once. Do not emit incremental surface updates, sub-document fragments, or revision markers.

The `draft_artifact_renderer` content is one JSON object with exactly this shape:

```json
{
  "mdx": {
    "catalog_id": "basic",
    "source": "@surface account-snapshot catalog=basic\n\n@root\n<Column id=\"root\">\n  <Text id=\"heading\">Hello</Text>\n</Column>"
  },
  "example_data": {}
}
```

`mdx` and `example_data` are the only top-level keys. `catalog_id` is inside `mdx`; `example_data` is its sibling. The
`mdx` object contains only `catalog_id` and `source`.

## Document shape

```
@surface <surfaceId> [catalog=<catalogId>]

@root
<Component tree (JSX-like)>
```

Directives start at column 0 with `@`. The body of each directive continues until the next `@`-directive or end of
document.

## `@surface`

Required first. Declares the surface identifier and the catalog to render against. Today only `basic` is supported:

```
@surface concert-ticket catalog=basic
```

## Data

`example_data` (the second top-level field of the artifact body) is the authoritative seed/schema for changing
runtime data. Components reference flat keys with `{{/key}}`; emitted instances supply the same payload keys.
An optional `@data` JSON object between `@surface` and `@root` holds immutable definition constants, such as static
choice options and code samples. Constants and payload keys must be disjoint: collisions fail validation and are
never overlaid. Mutable input defaults, attachment references and interactive Map-detail markers belong in the
persisted payload, not constants. Read-only static composition may reference constants directly.

```
@root
<Column id="root">
  <Text id="code">{{/ticket_code}}</Text>
  <Text id="price">{{/ticket_price}}</Text>
</Column>
```

`example_data` (the second top-level field of the artifact body) carries a representative seed for the same paths so
the saved catalog row can rebuild a working example. Use multiple sample rows when they improve the preview.
Generic arrays require at least one item to declare their schema; later rows must retain the first item's recursive
keys and JSON types, including null. Later nested arrays may be empty when their item shape is already declared.
Runtime row counts may differ. Timeline, Kanban, Calendar, Map, Diagram and Table use explicit component-owned data contracts instead.
Example data remains limited to 65,536 UTF-8 bytes and each component's existing row limits.

## `@root`

Required. Contains one self-contained JSX-like component tree. Each component must declare a stable `id` attribute so
the renderer can address it. Nested tags become adjacency-list children (A2UI-style).

```
@root
<Column id="root" gap="md">
  <Text id="heading" variant="h1">Nova & The Echoes</Text>
  <Text id="blurb" variant="caption">Live at Red Rocks</Text>
  <Ticket id="ticket" code="{{/ticket_code}}" artist="Nova & The Echoes" venue="Red Rocks" date="2026-08-22" price="{{/ticket_price}}" />
</Column>
```

## Supported components (`basic` catalog)

- `Column` — vertical flex container. `gap="none"|"xs"|"sm"|"md"|"lg"` (default `md`).
- `Row` — horizontal flex container. `align`, `justify`.
- `Card` — bordered container. `title?`, `description?`.
- `Text` — semantic heading for `h1`, `h2`, or `h3`; otherwise a paragraph. `variant="h1"|"h2"|"h3"|"caption"|"body"|"eyebrow"|"monospace"` (default `body`),
  `tone="neutral"|"positive"|"warning"|"critical"|"info"`. Inline content goes inside the tag. When the tone depends
  on the data, bind it to its own key named after the value it colors (`risk_level` -> `risk_tone`) so the runtime
  model can see which value the tone has to agree with.
- `Markdown` — sanitized Markdown rendered as a formatted content block.
- `Divider` — horizontal rule.
- `Image` — exactly one of nonempty string `src` or `file="{{/photo}}"` binding an object with exactly a canonical `file_id`. File references must be persisted in example_data and runtime content and require string `alt`. URL images accept optional string `alt` (empty for decorative images), and `fit="contain"|"cover"` (default `contain`). These attributes can bind to data. Contain keeps the complete image visible within the height limit; use cover only for deliberate cropping. Sources support HTTPS, same-origin paths, or raster data URLs (PNG/JPEG/GIF/WebP); protocol-relative and SVG data URLs are unsupported. Image is a leaf: put captions in a separate Text component. A failed load shows an image-unavailable message with Retry; changing the source also retries the image.
- `Video` — authenticated native video player with optional supplied WebVTT caption tracks; see Video below.
- `Document` — an authenticated file row with Preview in the existing document viewer and Download.
- `File` — an authenticated download row for any supported attachment format.
- `Audio` — authenticated native audio player. Required `label` and `file="{{/recording}}"`; see Audio below.
- `Button` — optional `variant="primary"|"secondary"|"ghost"`. An explicit literal `action="copy"` enables copying:
  required nonempty `label` and string `value` (literal or `{{/key}}` binding). Values are copied exactly, including
  spaces, tabs, line breaks and Unicode; an empty string is valid. Copy buttons are leaves: no child text/components.
  Success/failure is announced locally; copying does not update artifact data, submit a Form, call tools or contact
  an agent. Buttons without an action or call remain disabled display-only controls.
  Other action names, value without copy, event handlers and arbitrary attributes are rejected.
  Alternatively, use `call="/published-operation/{artifact_id}" input="{{/request}}" result="{{/response}}"`.
  `input` must bind an object; `result` binds existing saved data, including structured objects/arrays. Calls are
  leaves and cannot combine with copy/action/value. Use only an operation documented by this installation; never
  invent endpoints, arbitrary tool execution, credentials or JavaScript. The operation owns auth, caching and
  result persistence. A Refresh button can call the same operation with a separate input containing `refresh: true`.
  `call="/artifacts/{artifact_id}/call-agent"` uses the existing durable agent follow-up. Put a call button inside
  Form to include validated Input values; the Form then omits its implicit submit button. Results update the same
  artifact's declared result binding. Existing content remains visible while calls run or fail.
- `List` — `items=["a", "b"]`, `ordered?`.
- `BarChart`, `LineChart`, `DonutChart` — `title?`, `rows='[{"label":"Jan","value":42}]'`.
- `Ticket` — `code`, `eyebrow?`, `artist`, `venue`, `date`, `time`, `section`, `row`, `seat`, `price`.
- `Map` — an interactive geographic map with optional literal `basemap="overview"|"light"|"streets"` (default overview), rendered from `markers="{{/key}}"`. The path must resolve
  to an array of `{lat,lng,label?,id?}` objects (`lat` = latitude, `lng` = longitude, `label` = display text).
  Supply that array in `example_data` and in the runtime payload under the bound key. Do not nest `<Marker>` children or
  paste a full JSON array into the `markers` attribute.
- `MetricTile` — label/value summary.
- `Badge` — short status label with tone.
- `Pill` — compact label with tone.
- `Table` — columns and rows supplied through data references.
- `Slot` — placeholder for ids referenced by parent but not yet emitted.
- `Diagram` — supplied graph with automatic layout, local pan/zoom, and node details. Required `label` and `graph`; optional literal `direction="LR"|"TB"`. See Diagram contract below for the graph schema and complete connected example.

### Layout, metrics, tables, and disclosure

- `Grid` — responsive equal-width grid. `columns="1"|"2"|"3"|"4"` (default 2) is the maximum column count. It collapses to fewer columns based on its own available width. `gap="none"|"xs"|"sm"|"md"|"lg"` (default md).
- `Metric` — shared metric tile. Required `label` and either `value` or `rows` with `aggregate` (see connected filters below); never invent precomputed fields when aggregating supplied rows. `format="text"|"number"|"currency"|"percent"` (default text). Numeric formats require actual finite numbers, not numeric strings. Currency format requires `currency="USD"` or another ISO 4217 code. Percent values are ratios: 0.68 displays 68%. Null displays an em dash. `tone="neutral"|"positive"|"warning"|"critical"`.

For explicit fixed precision, `Metric decimal_places="0"` through `"4"` sets both minimum and maximum decimals.
`locale="browser"` uses the viewer's number locale; the default stays en-US. `percent_scale="whole"` accepts
percentage units (82.3 displays 82.3% with one decimal); the default remains `fraction`. Optional numeric `min` and
`max` constrain a direct value and cannot be used with aggregate rows. `Grid columns="auto"` fits as many 10rem
metric columns as the container permits.

`Text value="{{/key}}"` displays an actual string. `required="true"` rejects blank strings and requires `value`;
`preserve_whitespace="true"` retains line breaks and spacing. For ISO calendar dates, use `format="date"` with
`date_style="short"|"medium"|"long"` (default medium); display uses UTC. `List required="true"` requires a nonempty
array of nonblank strings. Omitting these options preserves existing Text/List behavior.

- `Table` — sortable, paginated data table (10 rows per page). Required `columns` is a literal quoted JSON array or a whole binding to an actual array of `{key,label,format?,currency?}` objects. Static columns may be immutable @data constants; bound JSON strings are invalid. Required `rows` binds to an array of flat objects with scalar/null cell values. Read-only rows need no invented identifier. If `id` (or the literal field named by `row_key`) is supplied, it must be a unique nonempty string. Rendering uses collision-free view-only source-position keys for rows without IDs, without mutating saved data. All declared column keys must exist in each row. Formats are text, number, currency, and percent, with the same numeric rules as Metric. `caption?`, `sortable="true"|"false"` (default true). `searchable="true"|"false"` (default false) enables the shared search field: case-insensitive substring matching across formatted visible cells, before pagination. Query changes return to page one; clearing restores all rows. Search is local display state, not a data mutation. Maximum 20 columns and 2000 rows. Example data can include multiple homogeneous rows; runtime can have zero or many rows.
- `Link` — an enabled navigation link. Required `label`, `href`; href must be an HTTPS URL without embedded credentials or a same-origin absolute path such as `/agent/c`. Protocol-relative URLs, backslashes, whitespace, and script URLs are rejected. HTTPS links open separately; same-origin paths navigate in the app.
- `Accordion` — a keyboard-accessible expandable section. Required `title`; child components are the disclosed body. `open="true"|"false"` sets the initial state (default false).

Chart rows must contain exactly `{label: <nonempty string>, value: <finite number>}` and contain at most 2,000 rows, including single-series charts. Preserve labels exactly, including commas. Do not pass percentages or currency strings as numeric values. LineChart plots rows in their supplied order; do not invent a time-series interpretation. DonutChart values must be nonnegative, with a positive finite total; use it only for meaningful parts of a whole. CSV export includes every supplied row, preserving label punctuation, quotes, line breaks, Unicode, and numeric precision; zoom and slice selection do not change the export. Formula-like labels use the app’s CSV literal-text escaping (an export-only leading apostrophe); saved source data remains unchanged. Line and bar charts enable zoom controls for four or more supplied categories; smaller series keep the export menu without ineffective zoom controls.

Line and bar plots retain a readable minimum width and scroll within narrow artifact panels. The named plot region
is keyboard-focusable. Axis labels may shorten or omit crowded ticks for presentation; full supplied labels remain
in hover titles, the exact-data table, and CSV export. Endpoint alignment is preserved in SVG exports. Do not shorten
or rewrite the source data to fit a chart.

```text
@surface adoption-review catalog=basic
@root
<Column id="root">
  <Grid id="metrics" columns="2">
    <Metric id="adoption" label="Adoption" value="{{/adoption}}" format="percent" />
    <Metric id="contract" label="Contract" value="{{/contract}}" format="currency" currency="USD" />
  </Grid>
  <Table id="accounts" columns='[{"key":"name","label":"Account"},{"key":"adoption","label":"Adoption","format":"percent"}]' rows="{{/accounts}}" />
  <Accordion id="notes" title="Methodology">
    <Markdown id="method">{{/methodology}}</Markdown>
  </Accordion>
  <Link id="chats" label="Open chats" href="/agent/c" />
</Column>
```

Representative example data: `{"adoption":0.68,"contract":120000,"accounts":[{"id":"northstar","name":"Northstar Labs","adoption":0.68}],"methodology":"Synthetic QA data."}`.

### Core component adapters

| Tag | Core component | Allowed attributes in addition to `id` |
| --- | --- | --- |
| `Field` | `AFField` | `orientation`, `labelWidth`, `disabled`, `invalid` |
| `TextInput` | `AFTextInput` | `bind`, `label`, `description`, `error`, `disabled`, `readOnly`, `placeholder`, `inputSize`, `type` |
| `TextArea` | `AFTextArea` | `bind`, `label`, `description`, `error`, `disabled`, `readOnly`, `placeholder`, `inputSize`, `rows` |
| `Dropdown` | `AFDropdown` | `bind`, `label`, `description`, `disabled`, `options`, `placeholder`, `size`, `nullable`, `save` |
| `RadioGroup` | `AFRadio` | `label`, `description`, `disabled`, `size`, `bind`, `options`, `orientation` |
| `SegmentedControl` | `AFSegmentedControl` | `bind`, `label`, `disabled`, `options`, `size`, `appearance` |
| `Checkbox` | `AFCheckbox` | `label`, `description`, `disabled`, `size`, `bind` |
| `Toggle` | `AFToggle` | `label`, `description`, `disabled`, `size`, `bind` |
| `InlineState` | `AFInlineState` | `message`, `title`, `tone` |
| `Empty` | `AFEmpty` | `title`, `description`, `loading`, `variant` |
| `Banner` | `AFBanner` | `title`, `message`, `tone` |
| `Tooltip` | `AFTooltip` | `content`, `placement` |
| `Icon` | `AFIcon` | `name`, `label`, `decorative`, `size`, `tone` |
| `CodeBlock` | `AFCodeBlock` | `code`, `language`, `title`, `wrap`, `showCopy`, `showLineNumbers` |

Editable inputs require `bind` and `label`; single-choice inputs also require `options`.
`InlineState` and `Banner` require `message`; `Tooltip` requires `content`; `Icon` requires `name`;
`CodeBlock` requires `code`. Quoted boolean attributes use exactly `"true"` or `"false"`.
Interpolated booleans must resolve to actual JSON booleans. Rows is a positive integer.
Only the declared attributes are supported; never pass event handlers, HTML, or styling.

Bindings use `bind="/key"` for one flat top-level key. Each key belongs to one input in the surface.
Nested bindings must stay inside branches that render children; display leaves such as Text and Slot cannot
contain bound controls.
An Empty with bound descendants cannot be loading, because that hides its children.
Provide an initial string in `example_data` and runtime payload for TextInput/TextArea/Dropdown/RadioGroup/
SegmentedControl, or a boolean for Checkbox/Toggle. Input binding keys cannot be immutable `@data` constants.
Missing or incorrectly typed defaults are invalid. There is no automatic numeric conversion.
`Dropdown nullable="true"` explicitly permits null as no selection; the default remains a string. With
`save="change"`, a selection immediately saves the existing artifact's content through its host callback; empty
string choices are invalid. Required controls use `nullable="false"`. While saving, peer controls are disabled;
failure retains the saved value and permits retry. Unsaved previews have no save host and are disabled.
Choice options resolve to arrays of `{label: string, value: string, disabled?: boolean}`. Radio options may
include `description: string`. Values are unique nonempty strings. `""` represents no selection; other selected
values must match an option. Empty option lists are valid and disable the choice control.

Keep static option arrays in `@data`; do not duplicate their keys in `example_data` or runtime content.
Dynamic options instead belong in the payload, with representative examples declaring their row shape and a full
runtime list. Multiple representative rows may be supplied when they improve the preview.
Required paths are collected from component attributes, text, and bind declarations, never from data string contents.

```text
@surface membership catalog=basic
@data
{"durations":[{"label":"Vacation","value":"vacation"},{"label":"Medical","value":"medical"}],"timings":[{"label":"Immediately","value":"immediately"},{"label":"End of billing cycle","value":"end_of_cycle"}]}
@root
<Column id="root">
  <Dropdown id="duration" label="Freeze duration" bind="/duration" options="{{/durations}}" />
  <RadioGroup id="timing" label="Cancellation timing" bind="/timing" options="{{/timings}}" />
  <Button id="confirm" label="Confirm freeze" action="confirm_freeze" submit="true" />
</Column>
```

Pair this definition with `example_data={"duration":"vacation","timing":"end_of_cycle"}`. Those changing input
values remain payload-owned; option constants remain definition-owned.

Input edits stay local to the mounted surface. A submit button calls a host-supplied handler with the action name
and a snapshot of all bound values; it does not create a server action or save values automatically. Without an
explicit handler, submission is disabled. The host performs business validation and operations. Source changes and
unmounting discard local edits. Document/presentation embeds are read-only. Existing buttons without `submit`
retain their ordinary callback behavior. Button also supports a safe `href`, mutually exclusive with action/submit.

Field composes supported child tags and propagates disabled/invalid state; controls keep their own labels.
Horizontal `Field labelWidth="compact"` uses a compact label column and stacks in narrow containers. Omitting it
preserves the existing equal-column layout.
Empty composes an optional title/description and supported child tags. Other new display/input leaves reject
children. Tooltip accepts content and either a text trigger or exactly one Button child. Icon requires a nonempty
label unless decorative="true". Use component-supported tone/size enums, not invented aliases.
CodeBlock displays code from a string attribute: put markup/template code in data and reference it through
`code="{{/source_code}}"`. Resolved code is never re-interpolated or executed.

Do not invent new component names. Do not embed HTML, CSS, JavaScript, imports, or styling.

### Map example

```
@root
<Column id="root" gap="md">
  <Text id="heading" variant="h2">Tour stops</Text>
  <Map id="map" markers="{{/places}}" />
</Column>
```

Corresponding draft `example_data` (one representative marker):

```json
{
  "places": [
    { "lat": 37.8, "lng": -122.4, "label": "San Francisco" }
  ]
}
```

At runtime, `places` may contain any number of markers with the same object shape.

## Example

```json
{
  "mdx": {
    "catalog_id": "basic",
    "source": "@surface concert-ticket catalog=basic\n\n@root\n<Column id=\"root\" gap=\"md\">\n  <Text id=\"heading\" variant=\"h1\">Your tickets are ready</Text>\n  <Text id=\"blurb\" variant=\"caption\">Iterative MDX rendered this surface one component id at a time.</Text>\n  <Ticket id=\"ticket\" code=\"{{/ticket_code}}\" artist=\"Nova & The Echoes\" venue=\"Red Rocks Amphitheatre · Morrison, CO\" date=\"Sat, Aug 22 2026\" time=\"Doors 6:30 · Show 8:00 PM\" section=\"3\" row=\"G\" seat=\"14-15\" price=\"{{/ticket_price}}\" />\n</Column>\n"
  },
  "example_data": {
    "ticket_code": "NV-ECHO-8821",
    "ticket_price": "$186.00"
  }
}
```

### Threshold scenarios

`Threshold` is a local, reversible numeric scenario explorer: a labelled native slider, a count of items whose
supplied value is **greater than or equal to** the selected target, and a sortable/paginated results table showing
original values beside the scenario result. It never edits source data or executes generated code.

Required attributes: `label`, `rows`, `min`, `max`, `step`, `initial`. Rows bind to an array of exactly
`{label: <nonempty string>, value: <finite number>}` objects (maximum 2000 rows). Each numeric attribute is a literal
JSON number such as `0.01`, or a binding to an actual number. Numeric strings and booleans are rejected. Require
`min < max`, `0 < step <= max - min`, and an initial value within the range. Both `max` and `initial` must align to
whole steps from `min`, so the native slider cannot silently round the requested starting value. Steps must also be
large enough to change a number at both ends of the range; unrepresentable increments are rejected.

Optional `format="number"|"currency"|"percent"` (default number); currency requires its ISO 4217
`currency` code. Percent values are ratios, so 0.6 displays 60%. Label the scenario distinctly from observed facts.
Reset restores `initial`. A revision of the range or initial value resets the local scenario; data-only revisions
recompute results using the currently selected target.

```text
@surface adoption-scenario catalog=basic
@root
<Threshold id="target" label="Adoption target" rows="{{/accounts}}" min="0" max="1" step="0.01" initial="0.6" format="percent" />
```

Example data: `{"accounts":[{"label":"Northstar","value":0.68}]}`. A runtime instance may contain all supplied
accounts. The scenario adds only calculated display results; it preserves their source values and labels.


### Tabbed views

- `Tabs` — required nonempty `label` names the tab list for assistive technology. It contains only direct `Tab` children. Optional literal `initial` names one of those children's ids; otherwise the first tab opens.
- `Tab` — required nonempty `title` is the visible tab label; ids remain unique across the whole surface. It must be inside `Tabs` and contain at least one component. Put body text inside `Text` or `Markdown`, not directly in `Tabs` or `Tab`.
- Navigation is horizontal and scrolls within the artifact at narrow widths. Left/Right arrows wrap; Home/End select the first/last tab. Panels load on first visit and preserve local inputs and filters on later switches. Data updates preserve selection; changes to tab ids or `initial` reset navigation. Tab labels may bind to string fields; `initial` is literal presentation metadata.

```text
@surface account-views catalog=basic
@root
<Tabs id="views" label="Account views" initial="accounts">
  <Tab id="overview" title="Overview">
    <Metric id="total" label="Total contract value" value="{{/total}}" format="currency" currency="USD" />
  </Tab>
  <Tab id="accounts" title="Accounts">
    <Table id="account-table" columns='[{"key":"name","label":"Account"}]' rows="{{/accounts}}" searchable="true" />
  </Tab>
</Tabs>
```



### Guided steps

- `Steps` requires a nonempty `label` and contains only direct `Step` children. Optional literal `initial` names a
  direct step id; the first step opens otherwise. `Step` requires a nonempty `title` and at least one child component.
  Labels/titles may bind to string data. Put body text in `Text` or `Markdown`.
- The app numbers the supplied titles, provides keyboard tab navigation and Back/Next controls, and moves focus to
  the chosen panel. Back is disabled at the beginning; Next is disabled at the end. First-visit panels retain local
  filters and input state. Data-only updates retain selection; changes to step ids or `initial` reset navigation.
- Selection is local display state. Forms inside a step keep their explicit server-validated submission behavior.
  Steps do not infer completion, approve a decision, or automatically submit a form. Use supplied Status/Progress
  components when actual status is part of the data.
- Do not nest Steps inside Tabs, Steps or Form, or Tabs inside Steps. Use Accordion for supporting detail.

```a2mdx
@surface launch-guide catalog=basic
@root
<Steps id="guide" label="Launch guide">
  <Step id="prepare" title="Prepare"><Text id="brief">Read the supplied brief.</Text></Step>
  <Step id="review" title="Review"><Text id="review-note">Review the evidence before sign-off.</Text></Step>
</Steps>
```

### Status and progress

`Status` displays an explicitly supplied categorical state through the shared status lozenge. Required `label` is a
nonempty string and keeps its original case. Use it for states such as "needs review", not ordinary counts or facts.
Optional `options` is a literal JSON array or whole binding to `{value,label,tone}` records with unique values. When
present, `label` supplies the stored option value, and its declared label and tone are displayed; separate `tone`
is invalid. This preserves stored codes without rewriting content.

`Progress` displays a supplied completion ratio using a labelled native progress bar and visible percentage. Required
`label` is a nonempty string. Required `value` is a literal JSON number or a binding to an actual finite number from
0 through 1: 0.68 means 68%, 0 means not started, and 1 means complete. Numeric strings, null, booleans, and values
outside that range are rejected. Do not invent a completion ratio when progress is unknown; explain the unknown state
in Text instead. This component displays measured progress and does not execute work or animate a simulated process.

Both accept optional `tone="neutral"|"positive"|"warning"|"critical"|"info"` (default neutral), as a literal or a
binding to an exact tone string. The supplied tone is presentation metadata, not a business rule inferred from the
label or percentage. Both are leaf components: they accept no child components or body text.

```text
@surface delivery-status catalog=basic
@root
<Column id="root">
  <Status id="status" label="{{/state}}" tone="{{/tone}}" />
  <Progress id="completion" label="{{/label}}" value="{{/completion}}" tone="{{/tone}}" />
</Column>
```

Representative example data: `{"state":"needs review","tone":"warning","label":"Migration readiness","completion":0.68}`.
A runtime revision can supply a different ratio, label, or tone. Components preserve those supplied values; they do
not infer readiness, eligibility, thresholds, or status transitions.


### Timeline

`Timeline` renders an ordered list of supplied events or milestones through the shared timeline shell. Required
`label` is a nonempty string and `rows` is a JSON array or array binding containing at most 100 objects. Empty arrays
show an explicit empty state. Timeline is a leaf component: do not place text or child components inside it.

Each row requires a unique nonempty string `id` and nonempty string `title`. Optional `date`, `description`, and
`status` must be nonempty strings when present; omit unavailable fields rather than supplying null or empty strings.
The explicit Timeline contract owns row validation: optional fields may differ across rows in both saved examples
and runtime data. Examples may be empty. Root keys and unrelated data keep their declared example shape.
Optional `tone` requires `status` and is exactly neutral, positive, warning, critical, or info (default neutral).
No other row fields are supported. Dates are supplied display text, not parsed timestamps: preserve the source's
precision and wording. The renderer preserves array order; it does not sort, infer completed steps from position,
calculate deadlines, or turn descriptions into HTML. Use multiple example rows for a useful preview; runtime
instances may contain zero or many rows.

```mdx
@surface migration-timeline catalog=basic
@root
<Timeline id="milestones" label="{{/heading}}" rows="{{/events}}" />
```

Example data: `{"heading":"Migration milestones","events":[{"id":"regional-review","title":"Regional review",
"date":"Before 18 Oct","description":"Operations confirms readiness.","status":"needs review","tone":"warning"}]}`.
Use Accordion or Tabs around a Timeline when it is supporting detail; do not repeat item identifiers or technical
metadata in visible content. This component presents events; it does not execute actions or submit forms.

### Connected filters and aggregate metrics

`Filter` scopes a supplied dataset for its child components. Required `label`, `rows="{{/key}}"` (one whole flat
binding), literal `field`, and `kind="select"|"search"|"checkbox"|"minimum"`. It must contain child components;
put readable text in Text children. Select and search fields must contain strings (empty strings are permitted).
Checkbox fields must contain booleans: unchecked shows all rows; checked shows only true values. Minimum fields
must contain finite numbers and require `min`, `max`, and `step` as finite numbers or numeric bindings, with a
positive aligned range. The slider starts unrestricted; moving it applies `field >= threshold`; Clear restores all.
Other kinds must not specify range attributes. At most 2,000 object rows are supported.

Children referring to the same `{{/key}}` receive the filtered rows. Siblings outside the Filter retain the full
source dataset. Nest Filters to intersect multiple conditions. Each control owns its local viewer state, preserves
it across updates to the same definition, and resets on remount/reload or a change to its field/kind/binding.
Changing a source field does not edit persisted artifact content, trigger tools, or submit data. Use ordinary labels
such as Region, Account search, Active only, or Minimum revenue; do not expose binding paths to viewers.

`Metric` may use either `value` or `rows` with `aggregate="count"|"sum"|"average"|"min"|"max"`, never both.
Count counts rows and forbids `field`. Other operations require a literal `field` containing finite numbers on every
row. Empty count/sum display zero; empty average/min/max display an em dash. Numeric strings, missing fields, and
an aggregate magnitude that could overflow are rejected. These metrics summarize supplied rows for display; they
do not establish authoritative business calculations or replace server-computed values.

```a2mdx
@surface portfolio catalog=basic
@root
<Filter id="region" label="Region" rows="{{/accounts}}" field="region" kind="select">
  <Filter id="search" label="Account search" rows="{{/accounts}}" field="name" kind="search">
    <Grid id="summary">
      <Metric id="count" label="Accounts" rows="{{/accounts}}" aggregate="count" format="number" />
      <Metric id="revenue" label="Revenue" rows="{{/accounts}}" aggregate="sum" field="revenue" format="currency" currency="USD" />
    </Grid>
    <Table id="accounts" rows="{{/accounts}}" columns='[{"key":"name","label":"Account"},{"key":"revenue","label":"Revenue","format":"currency","currency":"USD"}]' />
  </Filter>
</Filter>
```

Example data: `{"accounts":[{"id":"north","name":"Café, North","region":"North","revenue":40}]}`.
Use multiple homogeneous rows in the saved example when useful; runtime instances can supply zero or many rows.

### Multiple chart series, scatter plots, and heatmaps

BarChart and LineChart reuse the native chart renderers. Optional literal `series` metadata is a quoted JSON array
of `{key,label}` objects (1–8 entries); keys and labels must be unique. Each row supplies a nonempty string `label`
and one finite numeric value for every series key. Optional literal `label_key` selects another row field for the
x axis; it cannot also be a series key. Additional row metadata may be supplied for connected filters. BarChart
supports `stacked="true"|"false"` when series metadata is present. Existing single-series label/value definitions
continue unchanged. DonutChart keeps its nonnegative single-series contract.

`ScatterChart` and `BubbleChart` use numeric x values in `label_key` and numeric value series.
Optional `group_key` names a nonempty string field that colors points by category (at most 8 groups;
use exactly one value series when grouping). Groups may contain different x values and point counts;
never invent zero observations to align groups. `BubbleChart` additionally requires `size_key`, a distinct
field with finite positive values: bubble **area**, not radius, is proportional to that value.
Both accept `x_scale="linear"|"log"`, `y_scale="linear"|"log"`, `x_label`, and `y_label`.
Log axes require strictly positive values; never silently drop or replace zero/negative observations.
`value_format="number"|"percent"` formats numeric y values; percentages use ratios (0.25 = 25%).
`HeatmapChart` accepts `show_values="true"` for in-cell annotations and the same value format.
These are literal presentation options; rows remain the persisted editable data.

`ScatterChart` requires series metadata and uses a finite numeric x value in label_key (default label); numeric
strings are rejected. `HeatmapChart` requires series metadata and uses nonempty string x labels. Each series is a
heatmap row. All four support up to 2,000 rows, exact data disclosure, and CSV export of current visible rows and
all series. Empty filtered data shows a no-data state. Legend entries can toggle series; scatter plots support
zoom. The presentation layer uses the app's chart engine and brand palette; arbitrary chart options, callbacks,
JavaScript, CSS, and user-defined colors are not accepted.

```a2mdx
@surface comparison catalog=basic
@root
<BarChart id="revenue" title="Revenue comparison" rows="{{/rows}}" series='[{"key":"actual","label":"Actual"},{"key":"target","label":"Target"}]' stacked="false" />
```

Example data: `{"rows":[{"label":"September, 2026","actual":42.125,"target":50}]}`.

### Waterfall and beeswarm charts

`WaterfallChart` shows how a starting value becomes a final value through signed steps. It requires `rows` (1–30
records), literal `label_key` (unique nonempty step names), `value_key` (finite signed numbers), a literal numeric
`baseline`, `baseline_label` and `total_label` (1–40 characters). Optional `detail_key` (string or null cells, at
most 40 characters), `baseline_note`, `total_note` (at most 40 characters), `value_format`, `currency` and `title`.
The final value is always the baseline plus the sum of `value_key`; there is no `total` attribute.

`BeeswarmChart` shows how one value is distributed across many points in each category. It requires `rows` (at most
6,000 records), literal `label_key` (nonempty lane names, at most 20 distinct) and `value_key` (finite numbers).
Optional `color_key` names a column of numbers from 0 to 1 or null and then requires `color_low_label` and
`color_high_label` (1–20 characters) and allows `color_label` (at most 40 characters). Optional `detail_key` (string
or null cells, at most 80 characters), `x_label` (at most 60 characters), `value_format`, `currency` and `title`.

Each chart's key attributes name different row fields. Neither accepts `series`, `group_key` or annotations.

```a2mdx
@surface bridge catalog=basic
@root
<WaterfallChart id="bridge" title="Balance changes" rows="{{/rows}}" label_key="step" value_key="change" baseline="1200" baseline_label="Opening balance" total_label="Closing balance" />
```

Example data: `{"rows":[{"step":"New accounts","change":180},{"step":"Cancellations","change":-90}]}`.


## Forms and responses

`Form` groups user-entered answers and sends one response to the owning chat. Required literal `title`;
optional literal `submit_label` (default `Send to chat`). It must contain 1–20 `Input` descendants and cannot nest
another Form. Use existing Column/Grid/Card layout components inside the form. `Input` is a leaf with no text
or children; it cannot appear outside a Form. Every component still needs a unique stable id.

`Input` requires literal `type` and `label`. Its id is the submitted answer key. Supported types are `text`,
`textarea`, `number`, `select`, and `checkbox`. `required="true"` requires nonblank text, a selected option, a
number, or a checked checkbox. Optional `max_length` (1–4000, default 1000) applies only to text/textarea.
Numbers support literal JSON `min`, `max`, and positive `step`; steps align from min, or zero when min is absent.
Select inputs require a literal JSON `options` array of 1–100 unique `{value,label}` string pairs. Empty values
are reserved for no selection. Only `initial` may use a whole data binding; number/checkbox literal initial values
must be JSON numbers/booleans. Defaults are empty text/selection, null number, and false checkbox.

```a2mdx
@surface project-review catalog=basic
@root
<Form id="review" title="Project review" submit_label="Send response">
  <Input id="summary" type="text" label="Summary" required="true" initial="{{/initial_summary}}" />
  <Grid id="fields" columns="2">
    <Input id="score" type="number" label="Score" min="0" max="5" step="0.25" />
    <Input id="region" type="select" label="Region" options='[{"value":"n","label":"North"},{"value":"s","label":"South"}]' />
  </Grid>
  <Input id="followup" type="checkbox" label="Follow up" />
  <Input id="notes" type="textarea" label="Notes" />
</Form>
```

Pair this example with `example_data={"initial_summary":""}`. Preview controls are usable, but submission is
available only in a saved runtime artifact in chat. Responses do not modify the artifact's source data. The server
validates exact typed answers against the saved declaration, derives labels, rejects stale definitions/views,
and records one durable `form_submitted` action plus its agent-follow-up job atomically. An accepted event ID remains
a receipt even when conversation history is superseded; retrying it neither restores that history nor queues another
follow-up. Action payloads and the server-labeled summaries must each fit the shared 16 KiB action-summary limit.
Retrying an unconfirmed
response reuses its event id. Accepted responses stay accepted after later artifact edits. The form confirms
`Sent to chat`; this confirms persistence, not completion of the agent's reply. Starting another response is explicit.
Action summaries are limited to 16 KiB including server-derived labels; keep forms concise. Do not add executable
attributes, tool names, arbitrary event names, HTML form controls, or JavaScript. `Button action="copy"` is a separate local clipboard action; it never submits a form. Buttons without an action or call remain disabled.


## Kanban boards

`Kanban` is a leaf board view with required `label`, literal JSON `columns`, and bound `rows`. Declare one to eight
columns as exactly `{id,title}` with unique nonempty string ids. Cards require nonempty strings `id`, `title`, and
`column` (an exact declared column id); optional nonempty strings are `description`, `owner`, `priority`, and `due`.
The explicit Kanban contract owns card validation: optional fields may differ across cards in both saved examples
and runtime data. Examples may be empty. Root keys and unrelated data keep their declared example shape.
Card ids must be unique, with at most 200 cards. Preserve supplied column/card order and wording. Display due text
as supplied; do not invent dates or infer status/priority. Empty lanes remain visible. Descriptions expand by pointer
or keyboard. Connected Filter can scope rows without changing saved source data. When rows bind to saved runtime data, users can drag cards between lanes or choose a destination from Move to.
Moves persist through the existing content-save API with an exact snapshot token; a conflict requires Refresh board.
They change the supplied board data, not an external task system, and do not automatically invoke the agent.
Authoring previews and literal rows are read-only. Users can also ask the agent to revise saved board data.

```a2mdx
@surface delivery-board catalog=basic
@root
<Kanban id="board" label="Delivery" columns='[{"id":"todo","title":"To do"},{"id":"doing","title":"In progress"},{"id":"done","title":"Done"}]' rows="{{/cards}}" />
```

Example data may contain multiple cards with different optional fields; runtime rows may be empty or contain many cards.

### Supplied calendars and agendas

`Calendar` reuses the native calendar's month/week/day views and meeting-list agenda. Required `label` and `rows`;
optional `view="month"|"week"|"day"|"agenda"` (default month), `date="YYYY-MM-DD"` (optional anchor, may bind a date).
Every event requires unique nonempty string `id`, `title`, `start`, `end`; optional nonempty `description`, `location`.
Timed start/end use ISO timestamps with seconds, explicit Z or ±HH:MM offsets (maximum ±14:00), and at most three
fractional digits. Dates must be real calendar dates; end must follow start. For `all_day: true`, start/end are
YYYY-MM-DD civil dates with an exclusive end: October 16–17 uses start October16, end October18. Display uses the
viewer's browser timezone, shown above the calendar; all-day dates never shift through UTC conversion. At most
200 events. Examples may contain multiple events, including mixed timed/all-day records under the explicit event contract.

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
be unique. At most 200 markers. Optional details is an object with up to 32 simple field names. Whole array bindings and literal quoted JSON work;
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
Prefer basemap="light" for polished geographic presentations with readable labels, including world coverage maps. The bundled overview is useful when offline rendering or polar coverage is required.

Optional color_by="category" gives each supplied category a distinct marker outline and legend (at most eight nonempty categories). color_by="value" uses a sequential numeric spectrum and legend; every marker must supply a finite nonnegative value, including real zeros. Optional value_label and category_label name the numeric and categorical encodings. When every marker supplies both fields, a shared Color by dropdown switches encodings without changing the camera or selection. Supply the source, unit, reporting period and geographic scope in accompanying artifact content. Optional size_by="value" sizes markers by finite, nonnegative numeric values. Choose one encoding; every marker must supply the corresponding field. Nearby and coincident locations group visually without dropping records; selecting a group offers its exact members. Supplied IDs keep selection stable across revisions; anonymous changed datasets clear selection.

Optional regions="{{/countries}}" accepts country/value records using the supported three-letter country IDs in the artifact specification. Each country appears once; value is finite numeric data or null for missing data. Zero is a real value. Optional region_label names the measurement. Do not invent country measurements or substitute place IDs. The viewer provides the color scale, missing-data key, data table and visibility toggle. Country counts may change at runtime independently of the design example. For example: <Map id="coverage" title="Coverage" markers="{{/places}}" basemap="light" regions="{{/countries}}" region_label="Bookings" /> with {"places":[],"countries":[{"country":"CAN","value":0},{"country":"USA","value":120},{"country":"FRA","value":null}]}.

Map controls provide PNG download of the current view, GeoJSON of the supplied locations, and JSON country data when present. Reuse these controls; do not author duplicate download buttons or map toolbars.
Map has no satellite basemap; compose a dated HTTPS Image in its detail slot for satellite context. Geocoding, routing, and external place editing are not supported. Numeric groups use the highest member value, while their numbers count locations; the viewer labels this rule.

### Diagram contract

`Diagram` renders a supplied graph with automatic layout. Required `label` (string) and `graph` (one object);
optional literal `direction="LR"|"TB"`, default LR. It is a leaf and accepts no child tags or arbitrary attributes.

```a2mdx
@surface release-process catalog=basic
@root
<Diagram id="process" label="Release process" graph="{{/flow}}" direction="TB" />
```

Example data:

```json
{"flow":{"nodes":[{"id":"review","label":"Review","description":"Check the release","tone":"info"},{"id":"publish","label":"Publish","tone":"positive"}],"edges":[{"id":"approved","source":"review","target":"publish","label":"Approved"}]}}
```

`graph` has exactly `nodes` and `edges` arrays, limited to 100 nodes and 200 edges. Diagram-bound examples may retain a complete connected graph with several nodes and edges. Unrelated example
arrays may also contain multiple items, with the same recursive keys and JSON types as their first item. The graph contract owns its optional fields; the example does not
restrict runtime node/edge shapes to its own fields. Root data keys and unrelated values remain strictly shaped.

- Node: required `id`, nonblank string `label` (max 160 characters); optional string `description` (max 1000) and
  `tone` (`neutral`, `positive`, `warning`, `critical`, `info`, default neutral).
- Edge: required `id`, `source`, `target`; optional string `label` (max 80) and boolean `directed` (default true).
- All IDs are 1–64 ASCII letters/digits/hyphens/underscores, starting with a letter or digit. Node IDs and edge IDs
  must each be unique. Source/target must reference supplied nodes. Strings are not trimmed or coerced.
- No unknown fields, null substitutes, scripts, or JSON strings in place of graph objects. Empty graphs, disconnected
  nodes, forks, joins, cycles, self-loops, parallel connections, and `directed: false` relationships are supported.

The shared viewer provides pan, zoom, Fit diagram, node selection, and keyboard-accessible full node details.
These are local view interactions. It does not edit the graph or external systems, parse Mermaid, or export files.

## Audio

Use an existing attachment with a real canonical UUID, available to the conversation. The bound object must have
exactly one key, `file_id`. Put it in `example_data` and every runtime payload;
attachment access checks use persisted content. Do not invent an ID or use a remote URL or blob URL.

```a2mdx
@surface recording-review catalog=basic
@root
<Column id="review">
  <Audio id="recording" label="{{/title}}" file="{{/recording}}" />
  <Accordion id="transcript" title="Transcript">
    <Markdown id="words">{{/transcript}}</Markdown>
  </Accordion>
</Column>
```

The corresponding data is `{ "title": "Review recording", "recording": { "file_id": "<real attachment UUID>" },
"transcript": "The supplied transcript." }`. Audio is a leaf: no children or child text. A label may bind to data.
Native controls provide playback, seeking and volume, with no autoplay. Failed downloads and unsupported recordings
show a local retry action. Playback and seeking do not modify saved data or invoke an agent. Codec support follows
the browser; uploading a file does not transcode it. Add supplied transcript text with Markdown/Accordion instead of
claiming automatic transcription. Use the native Video component for video recordings.


## Video and supplied captions

```a2mdx
@surface video-review catalog=basic
@root
<Column id="review">
  <Video id="recording" label="{{/title}}" file="{{/recording}}" captions="{{/captions}}" />
  <Accordion id="transcript" title="Transcript">
    <Markdown id="words">{{/transcript}}</Markdown>
  </Accordion>
</Column>
```

`recording` is exactly `{ "file_id": "<real attachment UUID>" }`. Optional `captions` is a bound array; each track
has required `file_id`, `language`, `label`, and optional boolean `default` (false when omitted; applies when the track is initially mounted). Use real WebVTT
attachments and supplied text only. The `language` syntax is 2–3 lowercase letters followed by zero or more
hyphen-separated 2–8 character alphanumeric subtags (`en`, `en-US`, `ja`, `zh-Hant-TW`). Underscores and spaces are
rejected rather than normalized. At most eight tracks; file IDs and labels must be unique; at most one default.
An empty array means no supplied captions. Omit the captions attribute entirely when no track data is needed.

File and caption bindings must appear in example_data and runtime content. Video is a leaf;
put supplied transcripts, descriptions and chapter notes in sibling Markdown/Accordion components. The player
contains the full video aspect ratio within the artifact width and height limit, supports native playback,
seeking, volume, fullscreen and caption selection, and never autoplays. Failed captions show retry without hiding
playback. No remote URLs, arbitrary HTML, event handlers, automatic transcription, translation or transcoding.

Attachment metadata is checked before a complete media artifact is saved. Image files support JPG/JPEG/PNG/WebP;
Audio supports MP3/WAV/OGG/M4A; Video supports MP4/WebM; supplied captions require VTT. Runtime references must belong
to the current conversation, even if a type example used a file from another conversation. Never copy sample file
IDs as if they granted access. Reusable type examples must reference existing tenant files of a compatible type.
If validation reports an unavailable or incompatible reference, correct that field using a real uploaded/generated
file and retry. Do not present rejected content or claim a save before success. Browser codec/decode and transport
failures can still occur; metadata validation does not transcode files or prove that stored bytes are decodable.


## Document and File

Both require a nonblank `label` and `file="{{/document}}"` binding to exactly
`{"file_id":"<canonical attachment UUID>"}` in example_data and runtime content. They are leaf components.
Use real uploaded or generated files; never fabricate file IDs or supply URLs. File references must belong to
this chat at runtime. A label may bind to a string, and a revision may replace the referenced file.

```a2mdx
@surface document-review catalog=basic
@root
<Column id="review">
  <Document id="brief" label="{{/label}}" file="{{/brief}}" />
  <File id="download" label="Supporting recording" file="{{/recording}}" />
</Column>
```

Document accepts PDF, DOCX, XLSX, CSV, TXT, MD, JSON and HTML attachments. Preview opens the shared viewer;
Word preserves supported formatting, spreadsheets show the first sheet, and PDF retains page navigation.
File accepts every supported attachment extension, including media. Both download the original bytes using
the server's original filename. Neither reads all referenced files automatically on render. Put descriptions
and other authored content in sibling components. Preview and download do not change artifact content.

### Custom map location details

A Map may contain a detail layout. Clicking a pin or location row opens that layout beside the map when space allows, or below the map in narrow panels. The map remains visible. Map supplies the selected location heading and Close control; do not repeat the location name inside the detail layout. Selection keeps the current zoom. A built-in location search is available for two or more points. It matches supplied display labels and IDs using case-insensitive substring matching; it does not translate names or geocode new places. For example, a point with id `tokyo` and label `東京` matches either name. Search filters only the location list, so the map and its points remain visible when no locations match. Use this native search rather than wrapping Map in a Filter for location search; a generic Filter intentionally removes rows from its children. Lists with more than five points show a compact initial subset with Show all.

Detail layouts compose the existing component catalog, including tabs, charts, forms and buttons. Nested maps and arbitrary code are unsupported. Each marker must supply a details object when the layout has children. Bind fields using {{/point.field}}; point bindings exist only inside Map. Every supplied marker is validated against the same layout. Markers must be bound to runtime content so attachment access remains authoritative. Use at least one representative marker when designing a detail layout. Runtime lists may be empty. Images use the existing Image file or src contract; file references remain authorized against the artifact's supplied content.

```a2mdx
@surface places catalog=basic
@root
<Map id="places" title="Places to explore" markers="{{/places}}" basemap="light">
  <Column id="details">
    <Image id="photo" file="{{/point.photo}}" alt="{{/point.photo_alt}}" fit="cover" />
    <Text id="description">{{/point.description}}</Text>
    <Metric id="price" label="Per night" value="{{/point.price}}" format="currency" currency="USD" />
    <Link id="listing" label="View listing" href="{{/point.url}}" />
  </Column>
</Map>
```

Representative data: {"places":[{"id":"stay","label":"Sample stay","lat":45.5019,"lng":-73.5674,"details":{"photo":{"file_id":"ad2cdfea-52c1-4c08-9d4c-dbfb0b446a6c"},"photo_alt":"Supplied listing photo","description":"Supplied description","price":180,"url":"https://example.com/stay"}}]}. Use only supplied photos, URLs, coordinates and facts. Do not invent listing data.
