# Word cloud

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<word_cloud>...</word_cloud>`, or use `create_artifact(artifact_type="word_cloud", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<word_cloud>{"words": [{"text": "Reliable", "weight": 3}]}</word_cloud>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required `words`: nonempty array of objects with required nonempty string `text`; optional finite positive numeric `weight`, string `color`, string `category`. Optional top-level string `title`, string `description`, boolean `showLegend` (default true), and `colorScheme` exactly `blue|rainbow|sentiment|category` (default blue). Omitted weights use the existing equal-weight presentation; do not infer frequencies from arbitrary prose. Colors/categories are presentation supplied by the author, not evidence of sentiment analysis.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
