# App-owned artifacts and a fixed hosted tenant

A site can reuse the full standalone UI while its Worker selects one hosted tenant. This is separate from local
no-auth development: Auth0 and backend tenant-admin verification remain required, and the Worker ignores browser
tenant overrides and removes hierarchical selectors. A flat UI context never grants permission. Scoped members
continue to use the normal extension-backed standalone flow.

The shared conversation package owns artifact selection, layout, close actions, existing permission decisions and
lifecycle. A site supplies a trusted Vue render function for exact artifact types and validates model-produced
payloads as data. It owns any resource-specific mutation through the authenticated SDK. Unknown types retain
Acorn's renderer. Closing or changing an artifact unmounts the app body and aborts its lifecycle signal.

The opt-in project-brief example uses the configured tenant identity and refuses to overwrite a different type.
Its synthetic repository exists only in test fixtures; real chat uses the hosted API. Test results must distinguish
fixture rendering, local model generation and authenticated hosted generation.
