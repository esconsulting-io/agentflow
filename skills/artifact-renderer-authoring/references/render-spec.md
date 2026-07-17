# Custom artifact render specification

The render specification is a strict data contract interpreted by Syncly's trusted generic artifact component. Do not generate
Vue, HTML, CSS, JavaScript, imports, component names, design tokens, layout classes, or registry entries.

## Structure

```json
{
  "version": 1,
  "sections": [
    {
      "key": "overview",
      "title": "Overview",
      "fields": [
        {
          "key": "renewal_value",
          "label": "Renewal value",
          "kind": "currency",
          "currency": "USD",
          "decimal_places": 0
        },
        {
          "key": "health",
          "label": "Health",
          "kind": "status",
          "options": [
            { "value": "healthy", "label": "Healthy", "tone": "positive" },
            { "value": "at_risk", "label": "At risk", "tone": "warning" }
          ]
        },
        {
          "key": "renewal_date",
          "label": "Renewal date",
          "kind": "date",
          "date_style": "medium"
        }
      ]
    },
    {
      "key": "recommendation",
      "title": "Recommendation",
      "description": "Choose the follow-up that should happen next.",
      "fields": [
        {
          "key": "priority",
          "label": "Renewal priority",
          "kind": "select",
          "helper_text": "Choose the priority that best reflects the follow-up urgency.",
          "required": true,
          "options": [
            { "value": "high", "label": "High priority" },
            { "value": "medium", "label": "Medium priority" },
            { "value": "low", "label": "Low priority" }
          ]
        },
        {
          "key": "next_step",
          "label": "Recommended next step",
          "kind": "text"
        }
      ]
    }
  ]
}
```

The root requires exactly:

- `version`: `1`.
- `sections`: one to six ordered sections.

Each section requires `key`, `title`, and `fields`; `description` is optional. Section and field keys use lowercase
snake case and must be unique in their respective scopes. Keep the total field count between 1 and 12; prefer 3-6.
The application owns responsive layout and component composition. Sections express information hierarchy, not CSS.

## Semantic field kinds

Every field requires `key`, `label`, and `kind`.

- `text`: a non-empty string for names, summaries, explanations, or next steps.
- `number`: a finite JSON number. Optional `decimal_places` is an integer from 0-4 and defaults to 2.
- `currency`: a finite JSON number plus a recognized ISO 4217 `currency` code. Optional `decimal_places` defaults
  to 2.
- `percentage`: a finite JSON number from 0 through 100. Optional `decimal_places` defaults to 0.
- `date`: a real calendar date encoded as `YYYY-MM-DD`. Optional `date_style` is `short`, `medium`, or `long`.
- `status`: a stable option value rendered with its declared label and semantic tone. Declare 2-12 options. Each
  option has a unique snake-case `value`, a user-facing `label`, and a `tone` of `neutral`, `positive`, `warning`,
  `critical`, or `info`.
- `list`: a non-empty array of non-empty strings.
- `select`: an interactive single choice. Declare 2-20 options with unique snake-case `value` and user-facing
  `label`. Optional `helper_text` explains the decision. `required` defaults to `true`; when it is `false`, the
  content value may be `null`.

Use a `status` when the value communicates a state but users do not change it. Use a `select` only when the user is
meant to make or revise a choice. Do not simulate a selector with separate label, selected-option, options-list, and
helper-text fields.

## Example content

The example object must contain exactly one value for every field key across every section:

```json
{
  "renewal_value": 240000,
  "health": "at_risk",
  "renewal_date": "2026-10-15",
  "priority": "high",
  "next_step": "Schedule a renewal review."
}
```

- Use stable option `value` strings in content; the renderer supplies their labels and status tones.
- Use JSON numbers for `number`, `currency`, and `percentage`; do not pre-format them as strings.
- Use `null` only for a `select` whose `required` value is explicitly `false`.
- Do not add keys that are absent from the sections, omit keys, or use null placeholders for other field kinds.
