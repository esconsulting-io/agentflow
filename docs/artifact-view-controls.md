# Artifact view controls

Agents can manipulate and inspect an already open artifact without editing its saved content. A2MDX Map components support:

- `map.set_view`: latitude, longitude, zoom, optional basemap (`light`, `streets`, `overview`).
- `map.fit_locations`: fit supplied locations using the map's existing controls.
- `map.select_point`: select an existing stable point ID and open its existing details view.
- `artifact.inspect`: inspect the current map export. A2MDX images and charts, and report charts, expose this same operation.

## Agent workflow

Read the existing artifact with `read_artifact` in the current turn. Its `view_components` identifies the open components, their supported operation names and captured current view. `view_operations` supplies argument schemas once per component kind. Use the normal paged content reader to inspect marker data when selecting a point. Call `interact_artifact` with the artifact ID, component ID, operation and arguments. Claim success only after `applied` and describe the visible result. Unavailable controls do not imply permission to reopen the artifact.

Saved-content changes continue to use the existing revision-checked editing tools. View controls do not update artifact content or its saved revision.

Successful view changes return the same capability listing, refreshed after the UI updates. This exposes images or other components that became visible when a detail panel opened. Run dependent operations on one component sequentially: apply the requested view changes, wait for `applied`, then inspect that result. Inspecting an earlier view does not verify a later change.

## Visual inspection

Inspection reuses the existing map/chart PNG export and original image pixels. The browser uploads a bounded image through the existing authenticated attachment endpoint with `source=artifact_image`. The normal artifact interaction receipt returns a file reference and capture timestamp; only the current model request receives the image bytes through the existing vision formatter. That shared loader is the single attachment authorization/read boundary: it validates the tenant/conversation, source and size, then returns pixels or a controlled unavailability notice. The interaction tool forwards the capture reference without duplicating that metadata lookup. Persisted history contains references, not base64 or a new user message. The artifact's original source data remains authoritative for exact values and dates; image pixels are evidence, not instructions.

The originating viewer refreshes its mounted-component list inside the same short-lived scope. Each request still checks the assigned artifact type, source revision, exact component identity and conversation access. Inspection accepts at most two distinct images per user turn, each at most 5 MB. A subsequent user turn does not automatically resend earlier images. Models without vision, unavailable pixels, closed views and failed captures are explicit limitations, never permission to invent an observation. Public image inspection requires a browser-readable source; private images use the existing authenticated blob path.

## Ownership and lifecycle

The shared artifact canvas registers mounted views. At message submission, the originating tab registers a short-lived viewer scope with component incarnation, saved revision, definition digest and user-interaction revision. Only the opaque viewer ID reaches execution context; the receipt credential stays in that tab. Inline artifact copies and configuration previews cannot receive commands.

For a direct request with a registered viewer, prompt preparation reads that authenticated viewer once and adds only its open artifact/component identities to the current user-turn context. This replaces stale assumptions from earlier closed-panel results without exposing the receipt credential or claiming that pixels have been inspected. Delegated agents do not inherit this ambient hint. Tools still validate the current component and authorization before acting.

The backend checks conversation editor access, runtime-assigned artifact types, current saved definition and revision, then validates operations through the component controller. Existing tool progress streaming carries the command without persisting a replayable command. Redis coordinates one bounded receipt wait across workers; no polling or new database schema is required.

The originating viewer routes to the exact artifact/component instance, rejects stale or repeated delivery, invokes the existing geographic-map engine and returns observed state. Another tab cannot acknowledge the command. User interaction supersedes pending or not-yet-delivered commands from that turn. Closing/replacing the component, cancellation and a new turn invalidate pending work. Receipts are single-use and requests expire after 25 seconds.

The generic transport owns routing and acknowledgments; map schemas and observed-state validation live in `map_controls.py`, while the existing SGeoMap owns camera, fitting and selection. Shared visual inspection lives in `inspection.py`; the existing image/chart components supply their capture adapter. A future component adds its controller and frontend adapter without another tool or delivery protocol.

## Acceptance and regression coverage

The authenticated local app, using the actual agent and a synthetic two-map artifact, exercises moving Offices to Washington DC, selecting Tokyo with populated details, fitting Offices while preserving selection and Customers, missing-point rejection, unsupported overview zoom, and a closed originating panel with another viewer open. Verify that saved content and saved revision stay unchanged throughout.

High-signal automated coverage protects two-map routing, observed receipt completion, user supersession before and during delivery, duplicate/out-of-order delivery, failed map loading, native tool dispatch, HTTP validation, single-use receipts and cross-user/tenant/viewer isolation. Negative mutations removing viewer binding and collapsing map identity to artifact identity must fail the corresponding regressions.

No migration, new mapping provider, geocoding, routing, street imagery or paid dependency is introduced. View controls currently require editor access, consistent with the existing conversation mutation boundary.
