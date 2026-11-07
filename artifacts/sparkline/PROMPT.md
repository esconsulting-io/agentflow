# Sparkline

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<sparkline>...</sparkline>`, or use `create_artifact(artifact_type="sparkline", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<sparkline>{"values": [3, 5, 4, 7]}</sparkline>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required `values`: nonempty ordered array of finite numbers. Optional string `title` and `theme` exactly `success|warning|error|processing|modern` (default modern presentation). No data-source ref, CSV string, fabricated zeros, axes, labels or arbitrary chart options.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
