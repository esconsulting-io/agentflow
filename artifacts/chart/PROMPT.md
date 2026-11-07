# Combined chart

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<chart>...</chart>`, or use `create_artifact(artifact_type="chart", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<chart>{"title": "Revenue and target", "categories": ["Jan", "Feb"], "series": [{"name": "Revenue", "type": "bar", "data": [10, 12]}, {"name": "Target", "type": "line", "data": [11, 11]}]}</chart>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required string `title` (1–120 characters), `categories` (1–100 unique nonempty string labels, each ≤120 characters), and `series` (1–6 objects with unique `name` strings ≤120 characters, `type` exactly `bar|line|area`, and `data` arrays of finite numbers or nulls). Every series has exactly one value per category. Optional `unit` string ≤24 characters and boolean `stacked` (default false). Stacking requires all-bar, complete, nonnegative data. All series share one axis/unit. Categories are equally spaced: aggregate irregular observations into regular periods first. Maximum complete payload 64 KiB; no arbitrary chart-library options. Unlike the dataset views, this chart accepts authored categories/series, not ref/rows.

Mixed-chart percentages use 0–100 values (unlike dataset chart ratio formatting). All series share one axis and unit; use separate charts for incompatible measures. Check the plotted numeric values against actual observations, never invent, silently drop or fill missing values. Prefer 2–4 series even though the strict maximum is six.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
