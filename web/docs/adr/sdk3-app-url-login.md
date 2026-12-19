# SDK 3 and app-owned CLI login configuration

Status: proposed for the alpha frontend.

Each frontend owns the public Auth0 configuration already selected for its environment. The CLI discovers that configuration and its API endpoint from the app URL. Standalone serves a versioned public well-known document through its Worker; the static Syncly SPA advertises the same document in its app shell. Discovery contains no credential or browser session, uses no authenticated request, and does not follow redirects. The CLI saves the resolved issuer, public client ID, audience and selected tenant with its profile so subsequent refreshes use that installation.

Syncly derives its single tenant from the signed identity. Standalone discovers authorized tenants and forwards the selected tenant through its existing authenticated proxy. A selected tenant is preserved on refresh, while Core remains responsible for authorization. No provider identifier or environment-specific client ID is embedded in CLI source.

The standalone frontend uses SDK 3 against Core a176 and standalone extension 0.3.8. Agent IDs are stable across parent changes. Scalar updates use the agent resource; resource and parent assignments use the individual assignment endpoints. Partial multi-request writes retain an unknown outcome until independent readback. Draft content updates carry the original server timestamp to preserve concurrent-edit protection. Catalog summaries and full resource details remain distinct.

MCP OAuth uses Core-created flow IDs. Core receives the provider callback; the frontend polls status and then independently reads the current user's credential summary. New frontend connections never exchange a provider code. Public server and credential views explicitly select safe fields, and remote discovery runs only when the user requests a connection test.

These source changes require separate review, package release and frontend deployment. Hosted standalone also needs its already prepared Core a176/extension 0.3.8 composition before the SDK 3 frontend can operate. This change does not deploy or publish either side.

Provider popups keep `opener` detached. Closing is best effort because Chromium can refuse script closure after cross-origin history navigation; leaving the workspace still aborts polling and cannot adopt a later credential response.
