# Local single-tenant development

The `dev:local` command runs Vite in `single-tenant` mode and supplies a local runtime configuration. The
Cloudflare Worker is not used, and the normal hosted configuration still requires Auth0. Local mode cannot be built
for deployment. Both the browser origin and the upstream API must be HTTP loopback origins.

Core's explicit development principal owns the one `agentflow` installation. The proxy removes bearer, tenant,
user-selection and scope headers. App-owned SDK adapters recognize only the locally registered auth strategy;
an ordinary unauthenticated SDK client does not gain access to those adapters. Every adapter retains its existing
Core identity, permission, and confirmation reads.

The screens currently share a workspace-context interface. Local mode supplies an internal context with no hierarchy
levels or scope path and hides tenant switching, scope selection and sign-out controls. The agent catalog still reads
Core's root effective-config policy to preserve its resource visibility rules. This is distinct from discovering or
selecting an extension-provided scope directory, which local mode does not call.

Acorn AgentFlow 0.87.62 requires bearer sessions in its chat repository. The locked pnpm patch introduces an explicit
`localDevelopment` option, accepted only for an HTTP loopback endpoint. It preserves the settings identity read and
conversation ownership binding. This integration contract belongs upstream in Acorn before public release; it does
not justify synthesizing a token or loosening the hosted session path.

The connected `test:local` check runs against real Core and its configured model provider. It verifies streamed chat,
saved-history reload, absence of credential/selection headers and directory discovery, and cleans up its conversation.
Ordinary unit tests preserve refusal of unregistered unauthenticated clients and invalid local configurations.
