# Keep deployment and customer values out of the app

## Decision

- `wrangler.jsonc` describes the generic preview Worker. Hostnames, the Auth0 tenant and API origins come from the
  deployment. For web-dev, `scripts/ci/deploy-config.mjs` adds the `web-dev` GitHub environment's variables to the
  generic build and stops when one is missing.
- `scripts/ci/deploy-config.mjs web-chat` builds a second site the same way from the `web-chat` environment. It refuses
  tenant-admin scopes, and passes on only the selected provider's settings: GitHub gives an unset variable as an empty
  string, and the Worker refuses any `AUTH0_*` setting beside `OIDC_*`, even an empty one.
- A closed web-chat site is checked for Cloudflare Access before the app is published, not only after, so a missing Access
  application never exposes the app. The check is an anonymous request, which needs no Access permission on the
  deployment token but cannot read who the policy admits.
- The site notice (`APP_NOTICE`) and the chat-only workspace (`AGENTFLOW_WORKSPACE=chat`) are generic settings, off by
  default. The notice is plain text. The chat-only workspace gives every user a member's view of Chat, a tenant admin
  included, and skips the tenant-admin check that the admin workspace makes. It hides pages and protects nothing: Core
  decides what a token may do.
- Custom token claims are read only under `AUTH_CLAIM_NAMESPACE`, which matches Core's claim namespace. Without it the
  app reads only the standard `scope` and `permissions` claims, and the `agentflow` claim object, for analytics access
  and shows no tenant label from the token.
- Pooled budgets follow the hierarchy, not a provider name: a provider with an `account` level and an `hq` or
  `hq_pool` level pools account budgets at the HQ. Its account default is the `<provider>-independent-account` budget
  template.
- The app uses the public application theme included in Acorn Elements. The `acorn-neutral-theme` class scopes app layout and light/dark assets.
- `NEUT-1` scans all of `web/`, including `docs/`. Planning documents, delivery records and session logs do not belong in
  this repository: `docs/` holds only what the app, its checks, a contributor or a self-hoster needs.

## Prompt composition

Core puts a new instructions block in the last slot of the agent-instructions part. The app places it first within
that slot, because Core accepts it earlier only when no selected block belongs to an earlier slot. Removing a block
from a prompt changes only the selection: staged text stays until the page is saved or cancelled.
