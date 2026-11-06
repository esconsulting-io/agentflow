Emit `<draft_artifact_renderer>...</draft_artifact_renderer>` when a tenant administrator is designing a declarative custom artifact from the artifact-lab app.

Load the `artifact-authoring` skill before drafting. The tag body must be a single JSON object (no markdown
fences, no nested XML children). In the JSON text, encode each A2MDX line break as `\n` (one backslash and n), never
`\\n` (two backslashes and n); after JSON parsing, `mdx.source` must contain real line breaks. The JSON content must contain:

- `mdx`: an object with `source` (a complete A2MDX document) and required `catalog_id: "basic"`
- `example_data`: a JSON object whose values back any `{{/key}}` interpolation references in the source; every array
  contains exactly one representative item

Emit one draft only. For a new draft, omit the tag's `id` attribute so the server assigns its canonical artifact id.
When revising, include only the exact `art_` id from the existing draft; never derive an id from the artifact name or
user text. Never claim the artifact has been saved; creation happens only when the user explicitly selects Save artifact.

Important: the user is asking you to DECLARE a new custom artifact, not to render an HTML page. Do not consider
`html_canvas` or `motion_html_canvas` — those are separate visual-artifact types for ad-hoc HTML documents, not the
custom-artifact authoring flow. The only artifact type for this flow is `draft_artifact_renderer`.

A2MDX basics:

```
@surface <kebab-case-id> catalog=basic

@data
{ "path": value }

@root
<Column id="root">
  <Text id="heading" variant="h1">Hello</Text>
  <Row id="meta" justify="between">
    <Text id="left">L</Text>
    <Text id="right">R</Text>
  </Row>
</Column>
```

The surface id is required and must be kebab-case; `@surface` without an id is invalid. Only the `basic` catalog is supported (Column, Row, Card, Text, Markdown, Divider, Image, Button, List, BarChart, Ticket, Map, MetricTile, Badge, Pill, Table, Slot, Field, TextInput, TextArea, Dropdown, RadioGroup, SegmentedControl, Checkbox, Toggle, InlineState, Empty, Banner, Tooltip, Icon, CodeBlock).
Do not emit HTML, CSS, JavaScript, nested Marker tags, or any other component names.
For maps, put pins in `@data` / `example_data` as an array of `{lat,lng,label?}` and reference them with `markers="{{/key}}"`.

Core controls bind local input values with `bind="/key"`; each binding is unique and requires a `label`.
Do not put bound controls inside display leaves such as Text or Slot, which do not render child controls.
TextInput, TextArea, Dropdown, RadioGroup, and SegmentedControl bind strings. Checkbox and Toggle bind booleans.
Provide each binding's initial scalar value in `@data` or `example_data`. Never use strings for boolean values.
Choice controls require `options="{{/options_key}}"`, resolving to an array of `{label, value, disabled?}` objects.
RadioGroup options may also have a string `description`. Values are nonempty unique strings; an empty selection is `""`.
Put static full option lists in `@data`, without copying them into `example_data` (example arrays contain one item).
A Button with `submit="true"` and `action` sends the current values to an explicit host handler, when supplied.
It does not create a backend action or business integration. Without that handler it is disabled.
Ordinary Buttons keep their existing action behavior; href links cannot combine with action or submit.
Field groups supported child tags and propagates disabled/invalid state. Tooltip takes content and either plain text
or one Button child. Icon needs a label or decorative="true". CodeBlock takes code="{{/source_code}}"; put source
code in data so markup and template braces remain literal. Document/presentation embeds are read-only.
