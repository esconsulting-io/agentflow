# Unified map artifact contract

The existing `map` artifact ID remains unchanged. Legacy `locations` payloads retain their exact schema and behavior. A second, explicit `schema_version: 2` payload uses named complete datasets and typed layers; the two forms cannot be mixed.

Authoring datasets contain exactly `rows` or `ref`. The shared authored-content pipeline materializes each named dataset once into the existing immutable VisualDataset snapshot. Presentation edits retain snapshots by dataset name, independently of layer order; replacing data requires rows/ref. Administrative geometry is never authored: `boundary` identifies an immutable canonical frontend dataset and version, validated against its generated region index. No runtime network lookup, name matching, geocoding, or invented border is permitted.

## Wire example (supplied measurements using canonical Natural Earth identities)

```json
{
  "schema_version": 2,
  "title": "Reported sales and supplied office locations",
  "datasets": {
    "sales": {"rows": [{"region":"ne:admin0:USA","sales":0},{"region":"ne:admin0:CAN","sales":null}]},
    "offices": {"rows": [{"id":"office-1","name":"Supplied office","lat":40.7,"lng":-74.0}]}
  },
  "layers": [
    {"kind":"regions","id":"sales","label":"Reported sales","dataset":"sales","boundary":{"dataset_id":"natural-earth-admin0-10m","version":"5.1.1","level":"country"},"region_key":"region","value_key":"sales","measure":{"label":"Sales","unit":"USD"},"color":{"kind":"sequential"}},
    {"kind":"points","id":"offices","label":"Offices","dataset":"offices","id_key":"id","label_key":"name","lat_key":"lat","lng_key":"lng","color":{"kind":"constant"}}
  ]
}
```

Layers: points use supplied coordinate columns; regions use exact region IDs; lines use a supplied `path_key` whose values are arrays of at least two lat/lng objects; density uses supplied coordinates plus nonnegative `weight_key`. Every layer has stable id, label, dataset name. Numeric value mappings accept finite numbers or explicit null (missing), never bool/string or missing-key-to-zero conversion. Region IDs and feature IDs must be unique per frame. Zero remains measured zero.

Optional `sources` carry id/label, http(s) URL and supplied canonical date. Layers reference `source_ids`. Optional `frames` carry id/label/start_date/end_date; layer `frame_key` points to exact frame IDs; `initial_frame_id` must exist. Shared color domains span all frames. Optional measure has label/unit (nullable unknown unit). Color kinds constant/sequential/diverging/categorical map to the app palette; no arbitrary CSS/style URLs. Numeric colors require value mappings, categorical requires category mapping. Diverging midpoint must fit explicit domain when supplied.

Lookup-only `map-geography` skill is the map artifact's normal required dependency. Generated manifest/support files have separately recorded immutable SPA commit/hash provenance, dataset/version, actual coverage and exact region IDs/names/parent IDs. Search reuses existing bounded 20-match support-file action. No per-region JSON schema enum or full geography injection into prompt. Built-in administrative granularity is limited to actual canonical registry coverage. Authorized supplied custom geometry follows the separate snapshot contract.

Frontend backward-compatible rendering lands before activating Core v2 spec. Verification owns schema rejection, null-versus-zero, exact boundary indexes, and real create → cache deletion → layer reorder/presentation edit → reload with unchanged artifact ID and snapshots. User-disabled map/resource settings remain unchanged through bootstrap.

## Accepted interaction and supplied-geometry extension

Per-layer `filters:[{key,label,kind:"categorical"|"numeric"}]` describe real dataset columns. Existing artifact view controls own selected layer IDs, frame ID, exact selected feature IDs and typed filter values; these are presentation state and never rewrite snapshots or geometry. The shared v2 control state uses camera/basemap, visible_layer_ids, frame_id, selections, typed filters, and exact dataset/version/region drilldown references.

A regions boundary may instead be `{kind:"custom",dataset:"geometry",feature_id_key:"id",geometry_key:"geometry"}`. The geometry dataset must have server-owned authorized ref provenance; authored geometry rows and arbitrary URLs are refused. Its geometry cells are GeoJSON Polygon/MultiPolygon with supplied longitude/latitude pairs, exact ring closure and complete coordinates. Structural validation is implemented; topology is the data author’s responsibility, with explicit renderer errors and no geometry repair. Geometry remains inside the same immutable persisted dataset snapshots.

Color domain is computed across all frames of the same layer when absent. Explicit identical domains support cross-layer comparisons without implicit mixed-unit scaling. Explicit domains clamp visual colors only; actual values/tooltips remain unchanged and legends disclose the domain. Size/width/weights reject negative values; negative color measures remain valid. Overview zoom spans -2 through 6, matching the existing renderer; detailed basemaps permit 18.

Saved built-in boundaries declare dataset_id/version/level and optional parent {dataset_id,version,id}. Their complete extent includes missing-data regions even with no measured rows. The server-owned geography_snapshot binds exact region-index and geometry-assets SHA256 plus sorted referenced dataset/version pairs. Presentation edits cannot replace these hashes or data snapshots. A2MDX embeds a same-conversation saved proper map with `<Map id="map" artifact_id="{{/map_artifact_id}}" />`; the referenced artifact owns renderer state, controls and data.
