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
`mdx` object contains only `catalog_id` and `source`. Keep a revision's server-issued `id` on the opening artifact XML
tag, not in this JSON object.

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

Optional JSON object inside `source`, placed after `@surface` and before `@root`. Most drafts can omit it and put
interpolated values in the sibling `example_data` object. Use `@data` only for static source-level defaults that should
not vary at runtime. Interpolations may resolve from either object; when a key appears in both, `example_data` overrides
`@data`. Do not put `example_data` inside the A2MDX source.

Interpolation paths use a flat top-level key, such as `{{/ticket_code}}`. Nested paths such as `{{/account/name}}` are
unsupported. Put runtime values in `example_data`; a static source default may stay in `@data`. Preserve the JSON value
type expected by the component: text content should resolve to strings, while a component prop that consumes structured
data can receive an array or object.

For example, a simple draft can omit `@data`:

```
@surface concert-ticket catalog=basic

@root
<Column id="root">
  <Text id="code">{{/ticket_code}}</Text>
  <Text id="price">{{/ticket_price}}</Text>
</Column>
```

Its sibling `example_data` is:

```json
{ "ticket_code": "NV-ECHO-8821", "ticket_price": "$186.00" }
```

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
  For runtime pins, put one typed representative marker in the top-level `example_data` array; static defaults may
  remain in `@data`. Runtime arrays may contain any number of markers. Do not nest `<Marker>` children or paste a JSON
  array into the `markers` attribute.
- `Slot` — placeholder for ids referenced by parent but not yet emitted.

Do not invent new component names. Do not embed HTML, CSS, JavaScript, imports, or styling.

### Map example

```
@surface tour-stops catalog=basic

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
