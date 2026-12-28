# Sparkline

Use only when assigned. Emit a complete JSON object inside `<sparkline>...</sparkline>`. Choose one presentation for each trend.

- **Standalone** (default): use a separate line for a trend the reader should inspect on its own. Omit `variant` or use `"variant":"standalone"`. The normal artifact placement controls still apply.

<sparkline>{"title":"Orders shipped","values":[840,890,870,912]}</sparkline>

- **Inline** draws only a small line in the sentence. Write the words and any formatted values yourself. Place the tag after any name, phrase or number you want to illustrate, with a space before it. Keep punctuation outside. Use a descriptive accessible `title` for screen readers. The title is not printed. There is no hover preview. Keep important context in the prose. Avoid wrapping the tag in a link, code, layout or sidebar.

Daily revenue <sparkline>{"variant":"inline","title":"Revenue rose overall from $24,000 to $28,800","values":[24000,25800,25100,28800]}</sparkline> grew 20% over four days.

Orders reached 84 <sparkline>{"variant":"inline","title":"Daily orders rose from 60 to 84","values":[60,65,62,72,68,75,84]}</sparkline>.

## Complete authoring contract

Both variants require `values`, a nonempty ordered array of finite numbers, oldest first. The optional `theme` is one of `success|warning|error|processing|modern`. A standalone `title` is optional.

Inline requires at least two readings. Use only supported facts and preserve dates and units. Never invent readings, zeros or comparisons. These are saved snapshots, with no live lookups. Use plain prose for a single value without a trend. Do not supply raw HTML, CSV, data references, axes or chart options.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
