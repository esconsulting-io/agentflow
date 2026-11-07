# Locations

Create this inline artifact only when it is assigned to your agent. Emit one complete typed JSON object inside `<map>...</map>`, or use `create_artifact(artifact_type="map", content={...})`. Do not emit partial JSON or a raw HTML/Markdown substitute.

```xml
<map>{"locations": [{"name": "Office", "address": "Supplied street address"}]}</map>
```

Preserve supplied facts, units, labels and dates. Do not invent missing values, causal explanations, answers, coordinates or targets. Only the fields listed below are accepted. Rendering does not perform provider lookups.

## Complete authoring contract

Required `locations`: nonempty array of objects with required nonempty string `name`; optional string `address`, `description`, `distance`; `type` exactly `default|office|home|store|school`; optional finite numeric `lat` (−90..90) and `lng` (−180..180), supplied together or both omitted. Optional top-level string `title`, string `subtitle`, and `center` object with required lat/lng in the same ranges. This is the existing location-card presentation, not a geographic tile map, route planner or geocoder. Do not claim coordinates were verified or infer distances.

## JSON body quoting

Inside the XML wrapper, emit a JSON object body and JSON-escape literal angle brackets in string values as `\u003c` and `\u003e`; an embedded closing tag must not terminate the outer artifact. These escapes decode back to the exact original text. Do not HTML-entity-escape a JSON body: `&lt;` would remain those literal characters. HTML entity escaping belongs only to XML attributes. With `create_artifact`/`update_artifact` JSON objects, pass natural strings; there is no XML wrapper to escape.
