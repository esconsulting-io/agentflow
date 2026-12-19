# App-owned artifacts and a fixed hosted tenant

A site can reuse the full standalone UI while its Worker selects one hosted tenant. This is separate from local
no-auth development: Auth0 and backend tenant-admin verification remain required, and the Worker ignores browser
tenant overrides and removes hierarchical selectors. A flat UI context never grants permission. Scoped members
continue to use the normal extension-backed standalone flow.

The admin check uses Core alone, so a fixed site needs no extension. Core answers `GET /api/v1/settings` for the
token's own tenant even when the request names another, so the returned tenant is compared first. Core then lists
scope providers to tenant admins only, so a successful `GET /api/v1/admin/scopes/providers` proves the role. A 403 with
the code `tenant_admin_required` means a member: fixed and token sites then open Chat alone, which makes no admin request
and selects no scope. Any other 403, such as a tenant mismatch, and every other failure stay errors. Repositories repeat the admin check for each operation, so a revoked grant stops the next change. A token site
without a scope hierarchy opens the same flat context for the token's own tenant, after Core confirms that identity.

The shared conversation package owns artifact selection, layout, close actions, existing permission decisions and
lifecycle. A site supplies a trusted Vue render function for exact artifact types and validates model-produced
payloads as data. It owns any resource-specific mutation through the authenticated SDK. Unknown types retain
Acorn's renderer. Closing or changing an artifact unmounts the app body and aborts its lifecycle signal.

The opt-in project-brief example uses the configured tenant identity and refuses to overwrite a different type.
Its synthetic repository exists only in test fixtures; real chat uses the hosted API. Test results must distinguish
fixture rendering, local model generation and authenticated hosted generation.
