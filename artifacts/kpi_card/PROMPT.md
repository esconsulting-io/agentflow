# KPI cards

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<kpi_card>...</kpi_card>`, or use `create_artifact(artifact_type="kpi_card", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<kpi_card>{"kpis": [{"title": "Orders", "value": 42, "unit": "orders"}]}</kpi_card>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required `kpis`: nonempty array of objects with required nonempty string `title` and finite numeric `value`. Optional string `unit`, numeric `change`, `trend` exactly `up|down|stable`, string `period`, string `description`, numeric `target`, and `type` exactly `revenue|users|performance|time|achievement|default`. Zero values and zero changes are real observations. Omitted change/target remains absent; never substitute zero. This card presents supplied values; use the metric artifact for a dataset aggregate.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
