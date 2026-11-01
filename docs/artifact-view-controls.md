# Artifact view controls

Agents can manipulate an already open artifact without editing its saved content. The MVP supports A2MDX Map components with stable IDs:

- `map.set_view`: latitude, longitude, zoom, optional basemap (`light`, `streets`, `overview`).
- `map.fit_locations`: fit supplied locations using the map's existing controls.
- `map.select_point`: select an existing stable point ID and open its existing details view.

## Agent workflow

Read the existing artifact with `read_artifact` in the current turn. Its `view_components` identifies the open components, their supported operation names and captured current view. `view_operations` supplies argument schemas once per component kind. Use the normal paged content reader to inspect marker data when selecting a point. Call `interact_artifact` with the artifact ID, component ID, operation and arguments. Claim success only after `applied` and describe the visible result. Unavailable controls do not imply permission to reopen the artifact.

Saved-content changes continue to use the existing revision-checked editing tools. View controls do not update artifact content or its saved revision.

## Ownership and lifecycle

The shared artifact canvas registers mounted views. At message submission, the originating tab registers a short-lived viewer scope with component incarnation, saved revision, definition digest and user-interaction revision. Only the opaque viewer ID reaches execution context; the receipt credential stays in that tab. Inline artifact copies and configuration previews cannot receive commands.

The backend checks conversation editor access, runtime-assigned artifact types, current saved definition and revision, then validates operations through the component controller. Existing tool progress streaming carries the command without persisting a replayable command. Redis coordinates one bounded receipt wait across workers; no polling or new database schema is required.

The originating viewer routes to the exact artifact/component instance, rejects stale or repeated delivery, invokes the existing geographic-map engine and returns observed state. Another tab cannot acknowledge the command. User interaction supersedes pending or not-yet-delivered commands from that turn. Closing/replacing the component, cancellation and a new turn invalidate pending work. Receipts are single-use and requests expire after 25 seconds.

The generic transport owns routing and acknowledgments; map schemas and observed-state validation live in `map_controls.py`, while the existing SGeoMap owns camera, fitting and selection. A future component adds its controller and frontend adapter without another tool or delivery protocol. Only Map is implemented in this MVP.

## Acceptance and regression coverage

The authenticated local app, using the actual agent and a synthetic two-map artifact, exercises moving Offices to Washington DC, selecting Tokyo with populated details, fitting Offices while preserving selection and Customers, missing-point rejection, unsupported overview zoom, and a closed originating panel with another viewer open. Verify that saved content and saved revision stay unchanged throughout.

High-signal automated coverage protects two-map routing, observed receipt completion, user supersession before and during delivery, duplicate/out-of-order delivery, failed map loading, native tool dispatch, HTTP validation, single-use receipts and cross-user/tenant/viewer isolation. Negative mutations removing viewer binding and collapsing map identity to artifact identity must fail the corresponding regressions.

No migration, new mapping provider, geocoding, routing, street imagery or paid dependency is introduced. View controls currently require editor access, consistent with the existing conversation mutation boundary.
