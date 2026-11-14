# Waterfall chart

Shows how a starting value becomes a final value through signed steps: one horizontal bar per row, positive steps
in one color and negative steps in another. Create it only when it is assigned to your agent, as one self-closing
tag or with `create_artifact(artifact_type="waterfall_chart", content={...})`.

Bound to a cached dataset by `ref` (the exact `cr_…` cache ID a tool returned in this conversation):

```xml
<waterfall_chart ref="cr_0123456789ab" label_key="step" value_key="change" baseline="1200" baseline_label="Opening balance" total_label="Closing balance" value_format="currency" currency="USD" title="Balance changes" />
```

With inline rows:

```xml
<waterfall_chart rows='[{"step":"New accounts","change":180,"detail":"12 accounts"},{"step":"Upgrades","change":65,"detail":null},{"step":"Cancellations","change":-90,"detail":"7 accounts"}]' label_key="step" value_key="change" detail_key="detail" baseline="1200" baseline_label="Opening balance" baseline_note="1 January" total_label="Closing balance" total_note="31 January" />
```

## Attributes

Use exactly one data source, `rows` or `ref`, with one row per step: 1 to 30 rows. Only these attributes are accepted.

- `label_key` (required): column holding the step name. Nonempty strings, unique across rows.
- `value_key` (required): column holding the signed step size. Finite numbers; null is invalid.
- `detail_key`: column holding short text shown beside the step name. String or null, at most 40 characters.
- `baseline` (required): the starting value, a literal finite number such as `baseline="1200"`.
- `baseline_label` and `total_label` (required): names of the starting and final values, 1 to 40 characters each.
- `baseline_note` and `total_note`: secondary text shown with the starting and final values, at most 40 characters.
- `value_format`: `number`, `percent` (fractions: 0.25 displays as 25%) or `currency` with an ISO 4217 `currency`.
- `title`.

`label_key`, `value_key` and `detail_key` name three different columns. The final value is always `baseline` plus
the sum of `value_key`; it is computed, so there is no `total` attribute. Rows are drawn top to bottom in dataset
order and accumulate from the bottom row upward. There is no `series`, `group_key`, `bands` or `annotations`.

Preserve supplied values and units; never invent steps to make the total match a figure. Use a returned `ref`
directly rather than copying rows. If validation rejects the tag, fix the named attribute or query a dataset with
at most 30 steps.
