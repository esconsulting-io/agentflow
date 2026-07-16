# Custom artifact render specification

The render specification is a strict data contract interpreted by Syncly's trusted generic artifact component. Do not generate
Vue, HTML, CSS, JavaScript, imports, component names, design tokens, or registry entries.

## Structure

```json
{
  "fields": [
    {
      "key": "renewal_value",
      "label": "Renewal value",
      "kind": "metric"
    },
    {
      "key": "health",
      "label": "Health",
      "kind": "status"
    },
    {
      "key": "risks",
      "label": "Key risks",
      "kind": "list"
    },
    {
      "key": "next_step",
      "label": "Recommended next step",
      "kind": "text"
    }
  ]
}
```

Each field requires exactly:

- `key`: lowercase snake-case content key.
- `label`: concise user-facing label.
- `kind`: one of `text`, `metric`, `status`, or `list`.

Use:

- `text` for sentences, explanations, names, dates, and next steps.
- `metric` for one prominent value such as revenue, score, count, or percentage.
- `status` for a short state such as Healthy, At risk, Pending, or Complete.
- `list` only when multiple separate strings are materially clearer than one sentence.

Keep the field count between 1 and 12. Prefer 3-6 fields. Keys must be unique.

## Example content

The example object must contain exactly one value for every field:

- `text`, `metric`, and `status` values are non-empty strings.
- `list` values are non-empty arrays containing only non-empty strings.
- Do not add keys that are absent from `render_spec`.
- Do not omit keys or use null placeholders.
