# Beeswarm chart

Shows how one value is distributed across many points in each category: one horizontal lane per category, one
point per row, with an optional low-to-high color scale. Create it only when it is assigned to your agent, as one
self-closing tag or with `create_artifact(artifact_type="beeswarm_chart", content={...})`.

Bound to a cached dataset by `ref` (the exact `cr_…` cache ID a tool returned in this conversation):

```xml
<beeswarm_chart ref="cr_0123456789ab" label_key="region" value_key="order_value" color_key="discount_share" color_low_label="No discount" color_high_label="Full discount" color_label="Discount" x_label="Order value" value_format="currency" currency="USD" title="Order values by region" />
```

With inline rows:

```xml
<beeswarm_chart rows='[{"team":"North","days":4,"note":"Order 118"},{"team":"North","days":9,"note":null},{"team":"South","days":6,"note":"Order 204"}]' label_key="team" value_key="days" detail_key="note" x_label="Days to close" />
```

## Attributes

Use exactly one data source, `rows` or `ref`, with one row per point: at most 6,000 rows. Only these attributes are
accepted.

- `label_key` (required): column holding the lane name. Nonempty strings, at most 20 distinct values.
- `value_key` (required): column holding the point's position on the value axis. Finite numbers; null is invalid.
- `color_key`: column holding a number from 0 to 1, or null, that sets the point's color on a low-to-high scale.
- `color_low_label` and `color_high_label`: names for the two ends of the color scale, 1 to 20 characters each.
  Required with `color_key` and not allowed without it.
- `color_label`: name of the color scale, at most 40 characters. Only with `color_key`.
- `detail_key`: column holding short text shown when a point is hovered. String or null, at most 80 characters.
- `x_label`: value-axis title, at most 60 characters.
- `value_format`: `number`, `percent` (fractions: 0.25 displays as 25%) or `currency` with an ISO 4217 `currency`.
- `title`.

`label_key`, `value_key`, `color_key` and `detail_key` name different columns. Lanes appear top to bottom in order
of first appearance in the dataset. There is no `series`, `group_key`, `bands` or `annotations`.

Preserve supplied values and units; never invent or drop points. Use a returned `ref` directly rather than copying
rows. If validation rejects the tag, fix the named attribute or query a dataset within the row and lane limits.
