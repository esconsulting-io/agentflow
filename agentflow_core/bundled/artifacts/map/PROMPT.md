# Map

Display a proper saved inline map. Read this specification before the first `<map>` tag. Use `load_skill("map-geography")` and its generated support files to look up available boundary datasets, versions, coverage and exact region IDs. Do not guess a region ID, coordinates, borders, administrative coverage, units, dates or source.

Emit one JSON object inside `<map>...</map>`. To revise a saved map, read it with `read_artifact` and call `update_artifact`. JSON strings must escape `<` and `>` as `\u003c` and `\u003e`; do not nest XML children.

## Geographic payload

Omit both `center` and `zoom` by default, including when asked to fit the data. The viewer fits the saved geography to each screen. Set a fixed camera only when the user requests a specific view. Keep the title short and omit subtitles that repeat the title, layer or legend.

Required: `schema_version:2`, named `datasets`, and a nonempty `layers` array. Optional title/subtitle, basemap (`overview`, `light`, `streets`), center `{lat,lng}`, zoom (overview -2–6, detailed -2–18), sources, frames, initial_frame_id. Authored center and requested viewer-state latitude must be -85–85, matching the existing camera-control contract; source point and geometry latitude remains -90–90. Camera requests outside the supported range are refused, never clamped. The legacy `map.set_view` operation retains its existing detailed zoom range 0–18; `map.set_state` uses the versioned range above.

For `map.set_state`, layers, filters, frame, selections, drilldown and basemap must match the requested declarative state exactly. Latitude, longitude and zoom are native navigation targets. Receipts report the actual observed camera, which can differ because of native viewport constraints or pixel quantization; never substitute requested coordinates or hide differences with a tolerance.

Each named dataset is exactly `{"ref":"cr_..."}` for a dataset issued in this conversation, or `{"rows":[...]}` for supplied inline data. The server materializes complete immutable snapshots. Do not author `columns`, `source`, truncation metadata or saved snapshot objects. When editing a read artifact, retain its unchanged datasets or replace a named dataset with rows/ref; changes validate every referencing layer. Layer order does not bind data. Cache deletion does not delete a saved map.

Every layer requires unique `id`, `label`, and `dataset` (exact dataset name). Optional `source_ids`, `frame_key`, `filters:[{key,label,kind:"categorical"|"numeric"}]` map existing columns. Layer kinds:

- `points`: `id_key`, `label_key`, `lat_key`, `lng_key`, optional description_key/value_key/category_key/measure/color and `size_by_value`.
- `regions`: `boundary:{dataset_id,version,level,parent?}` (level is continent/country/admin1/state/county; parent is exact `{dataset_id,version,id}`), exact `region_key`, optional value_key/category_key/measure and required color. Use only actual registered coverage, including parent IDs where the chosen dataset requires them.
- `lines`: `id_key`, `label_key`, `path_key` mapping supplied arrays of at least two `{lat,lng}` coordinates; optional directed/width_by_value/value_key/category_key/measure/color. Connections are supplied paths, not inferred routes.
- `density`: `id_key`, `lat_key`, `lng_key`, `weight_key` and `measure`; nonnegative weights or explicit null.

Points, regions and lines require `color:{kind:"constant"|"sequential"|"diverging"|"categorical"}`. Numeric schemes require value_key; categorical requires category_key. Optional numeric `domain:[min,max]`; diverging may supply midpoint inside that domain and otherwise uses the center of the resolved domain. Without domain, the renderer uses all frames of that layer. Use identical explicit domains for cross-layer comparison; never silently mix units. Visual colors clamp at domain endpoints; values/tooltips stay unchanged and legends disclose the domain and diverging midpoint. No arbitrary CSS or style URL.

`measure:{label,unit}` requires an explicit string unit or null when unknown. Numeric mappings accept finite numbers or explicit null; null is missing data, **zero is measured zero**. Missing mapped columns, numeric strings and booleans are errors. Size/width/density weights cannot be negative; negative color measures are valid. Feature IDs are unique within each layer/frame, and can recur across independent layers or time frames.

Sources are `{id,label,url?,as_of?}`; URL must be http(s), dates exact real `YYYY-MM-DD`. Frames are `{id,label,start_date,end_date}` with ordered real dates. Frame-key cells must name a declared frame; initial_frame_id is required exactly when any layer uses frame_key, and must exist. Static layers remain visible across frames. Filtering, selected features/layers/frame and drilldown are presentation interactions, not dataset mutations. Administrative drilldown follows registered parent identities, never name guessing.

## Supplied custom geography

A regions boundary may instead be `{kind:"custom",dataset:"geometry",feature_id_key:"id",geometry_key:"geometry"}`. Its geometry dataset must come from an authorized conversation dataset ref, including uploaded data exposed through that boundary; authored border rows and arbitrary geometry URLs are refused. Geometry cells are supplied GeoJSON Polygon/MultiPolygon objects with only type/coordinates, finite longitude/latitude pairs and closed rings of at least four positions. Exact feature IDs must exist in that snapshot. Validation checks structure and coordinate range, not polygon topology; invalid source geometry remains the author's responsibility and renderer errors are explicit. Never repair, simplify or invent a boundary.

## Existing location-card data

The old `locations` payload is read-only saved data, not an authoring format. Every new or repaired map must use `schema_version: 2`, named datasets and geographic layers. A country request needs a regions layer with its exact registered boundary ID in a dataset row, even for a single country. A location card does not fulfill a map request. To repair a saved location card, replace its content with geographic content under the same artifact ID. Use supplied coordinates or registered boundaries; never infer coordinates from an address.

`geography_snapshot` and persisted dataset provenance are server-owned. Never author or copy their hashes. To embed an existing proper map in A2MDX, bind its saved same-conversation ID: `<Map id="embedded-map" artifact_id="{{/map_artifact_id}}" />`. This mode has no inline markers, presentation overrides or child detail components; the saved map owns its data, appearance and view controls.
