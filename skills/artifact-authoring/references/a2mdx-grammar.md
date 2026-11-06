# Custom artifact authoring — A2MDX grammar

The artifact body is one complete A2MDX document. AgentFlow streams the artifact as one finalized payload; the renderer
parses it once. Do not emit incremental surface updates, sub-document fragments, or revision markers.

## Document shape

```
@surface <surfaceId> [catalog=<catalogId>]

@data
<JSON object>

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

## `@data`

Optional JSON object whose values are referenced from inside the component tree. Use it for values that change between
artifact revisions (ticket codes, prices, refresh dates, etc.). Components may interpolate flat keys using the
`{{/key}}` syntax inside text props:

```
@data
{
  "ticket_code": "NV-ECHO-8821",
  "ticket_price": "$186.00"
}

@root
<Column id="root">
  <Text id="code">{{/ticket_code}}</Text>
  <Text id="price">{{/ticket_price}}</Text>
</Column>
```

`example_data` (the second top-level field of the artifact body) carries a representative seed for the same paths so
the saved catalog row can rebuild a working example.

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
- `Text` — single paragraph. `variant="h1"|"h2"|"h3"|"caption"|"body"|"eyebrow"|"monospace"` (default `body`),
  `tone="neutral"|"positive"|"warning"|"critical"|"info"`. Inline content goes inside the tag.
- `Markdown` — sanitized Markdown rendered as a formatted content block.
- `Divider` — horizontal rule.
- `Image` — `src`, `alt`.
- `Button` — `label`, `variant="primary"|"secondary"|"ghost"`.
- `List` — `items=["a", "b"]`, `ordered?`.
- `BarChart` — `title?`, `rows='[{"label":"Jan","value":42}]'`.
- `Ticket` — `code`, `eyebrow?`, `artist`, `venue`, `date`, `time`, `section`, `row`, `seat`, `price`.
- `Map` — a map-style location list rendered from `markers="{{/key}}"`. The path must resolve
  to an array of `{lat,lng,label?}` objects (`lat` = latitude, `lng` = longitude, `label` = display text).
  Put that array in `@data` and mirror it in `example_data`. Do not nest `<Marker>` children or
  paste a full JSON array into the `markers` attribute.
- `MetricTile` — label/value summary.
- `Badge` — short status label with tone.
- `Pill` — compact label with tone.
- `Table` — columns and rows supplied through data references.
- `Slot` — placeholder for ids referenced by parent but not yet emitted.

### Core component adapters

| Tag | Core component | Allowed attributes in addition to `id` |
| --- | --- | --- |
| `Field` | `AFField` | `orientation`, `disabled`, `invalid` |
| `TextInput` | `AFTextInput` | `bind`, `label`, `description`, `error`, `disabled`, `readOnly`, `placeholder`, `inputSize`, `type` |
| `TextArea` | `AFTextArea` | `bind`, `label`, `description`, `error`, `disabled`, `readOnly`, `placeholder`, `inputSize`, `rows` |
| `Dropdown` | `AFDropdown` | `bind`, `label`, `description`, `disabled`, `options`, `placeholder`, `size` |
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
Provide an initial string for TextInput/TextArea/Dropdown/RadioGroup/SegmentedControl, or a boolean for
Checkbox/Toggle. Missing or incorrectly typed defaults are invalid. There is no automatic numeric conversion.
Choice options resolve to arrays of `{label: string, value: string, disabled?: boolean}`. Radio options may
include `description: string`. Values are unique nonempty strings. `""` represents no selection; other selected
values must match an option. Empty option lists are valid and disable the choice control.

Keep static option arrays in `@data`. Do not copy a complete static list into `example_data`, whose arrays contain
one representative item. Dynamic lists can instead have one representative example option and a full runtime list.
Required paths are collected from component attributes, text, and bind declarations, never from data string contents.

```text
@surface membership catalog=basic
@data
{"duration":"vacation","timing":"end_of_cycle","durations":[{"label":"Vacation","value":"vacation"},{"label":"Medical","value":"medical"}],"timings":[{"label":"Immediately","value":"immediately"},{"label":"End of billing cycle","value":"end_of_cycle"}]}
@root
<Column id="root">
  <Dropdown id="duration" label="Freeze duration" bind="/duration" options="{{/durations}}" />
  <RadioGroup id="timing" label="Cancellation timing" bind="/timing" options="{{/timings}}" />
  <Button id="confirm" label="Confirm freeze" action="confirm_freeze" submit="true" />
</Column>
```

Input edits stay local to the mounted surface. A submit button calls a host-supplied handler with the action name
and a snapshot of all bound values; it does not create a server action or save values automatically. Without an
explicit handler, submission is disabled. The host performs business validation and operations. Source changes and
unmounting discard local edits. Document/presentation embeds are read-only. Existing buttons without `submit`
retain their ordinary callback behavior. Button also supports a safe `href`, mutually exclusive with action/submit.

Field composes supported child tags and propagates disabled/invalid state; controls keep their own labels.
Empty composes an optional title/description and supported child tags. Other new display/input leaves reject
children. Tooltip accepts content and either a text trigger or exactly one Button child. Icon requires a nonempty
label unless decorative="true". Use component-supported tone/size enums, not invented aliases.
CodeBlock displays code from a string attribute: put markup/template code in data and reference it through
`code="{{/source_code}}"`. Resolved code is never re-interpolated or executed.

Do not invent new component names. Do not embed HTML, CSS, JavaScript, imports, or styling.

### Map example

```
@data
{
  "places": [
    { "lat": 37.8, "lng": -122.4, "label": "San Francisco" },
    { "lat": 40.7, "lng": -74.0, "label": "New York" }
  ]
}

@root
<Column id="root" gap="md">
  <Text id="heading" variant="h2">Tour stops</Text>
  <Map id="map" markers="{{/places}}" />
</Column>
```

Corresponding `example_data`:

```json
{
  "places": [
    { "lat": 37.8, "lng": -122.4, "label": "San Francisco" }
  ]
}
```

## Example

```json
{
  "mdx": {
    "catalog_id": "basic",
    "source": "@surface concert-ticket catalog=basic\n\n@data\n{\"ticket_code\":\"NV-ECHO-8821\",\"ticket_price\":\"$186.00\"}\n\n@root\n<Column id=\"root\" gap=\"md\">\n  <Text id=\"heading\" variant=\"h1\">Your tickets are ready</Text>\n  <Text id=\"blurb\" variant=\"caption\">Iterative MDX rendered this surface one component id at a time.</Text>\n  <Ticket id=\"ticket\" code=\"{{/ticket_code}}\" artist=\"Nova & The Echoes\" venue=\"Red Rocks Amphitheatre · Morrison, CO\" date=\"Sat, Aug 22 2026\" time=\"Doors 6:30 · Show 8:00 PM\" section=\"3\" row=\"G\" seat=\"14-15\" price=\"{{/ticket_price}}\" />\n</Column>\n"
  },
  "example_data": {
    "ticket_code": "NV-ECHO-8821",
    "ticket_price": "$186.00"
  }
}
```
