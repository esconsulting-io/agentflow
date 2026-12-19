# Keep deployment and customer values out of the app

## Decision

- `wrangler.jsonc` describes the generic preview Worker. Hostnames, the Auth0 tenant and API origins come from the
  deployment. For web-dev, `scripts/ci/deploy-config.mjs` adds the `web-dev` GitHub environment's variables to the
  generic build and stops when one is missing.
- Custom token claims are read only under `AUTH_CLAIM_NAMESPACE`, which matches Core's claim namespace. Without it the
  app reads only the standard `scope` and `permissions` claims, and the `agentflow` claim object, for analytics access
  and shows no tenant label from the token.
- Pooled budgets follow the hierarchy, not a provider name: a provider with an `account` level and an `hq` or
  `hq_pool` level pools account budgets at the HQ. Its account default is the `<provider>-independent-account` budget
  template.
- The root uses Acorn's neutral theme through the `acorn-neutral-theme` class.
- `NEUT-1` scans all of `web/`, including `docs/`. Planning documents, delivery records and session logs do not belong in
  this repository: `docs/` holds only what the app, its checks, a contributor or a self-hoster needs.

## Prompt composition

Core puts a new instructions block in the last slot of the agent-instructions part. The app places it first within
that slot, because Core accepts it earlier only when no selected block belongs to an earlier slot. Removing a block
from a prompt changes only the selection: staged text stays until the page is saved or cancelled.
