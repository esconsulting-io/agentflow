# Timeline

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<timeline>...</timeline>`, or use `create_artifact(artifact_type="timeline", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<timeline>{"items": [{"title": "Release", "date": "2026-11-06", "status": "completed"}]}</timeline>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required `items`: nonempty ordered array of objects with required nonempty string `title`; optional string `description`, string `date`, `status` exactly `completed|current|upcoming|error`, and `tags` as an array of strings. Optional top-level string `title`. Dates/statuses must come from supplied evidence; an omitted status is not a claim that the event completed. The list preserves its authored order.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
