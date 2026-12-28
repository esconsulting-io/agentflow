# Sparkline

Use only when assigned. Emit a complete JSON object inside `<sparkline>...</sparkline>`. Choose one presentation for each trend.

- **Standalone** (default): use a separate line for a trend the reader should inspect on its own. Omit `variant` or use `"variant":"standalone"`. The normal artifact placement controls still apply.

<sparkline>{"title":"Orders shipped","values":[840,890,870,912]}</sparkline>

- **Inline**: put the tag exactly where the formatted value belongs in a sentence, with no surrounding blank lines. The reader sees the label and a small trend. Leave punctuation outside. Do not repeat the value in the prose, wrap the tag in a link or code, group it in a layout, or request a sidebar.

Revenue reached <sparkline>{"variant":"inline","title":"Daily revenue","values":[24000,25800,25100,28800],"label":"$28,800","change":"+20%","period":"Dec 1–4","source":"Sales report"}</sparkline> on the final day.

## Complete authoring contract

Both variants require `values`, a nonempty ordered array of finite numbers, oldest first. The optional `theme` is one of `success|warning|error|processing|modern`. A standalone `title` is optional.

For inline, supply at least two readings, a descriptive `title` and a short `label` (up to 32 characters) formatting the last reading with its units. The preview can also show `change` (include the comparison basis when needed), `period` and `source` as plain text, up to 120 characters each. Omit unknown fields. Use only supported facts and preserve dates and units. Never invent readings, zeros or comparisons. These are saved snapshots, with no live lookups. Use plain prose for a single value without a trend. Do not supply raw HTML, CSV, data references, axes or chart options.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
