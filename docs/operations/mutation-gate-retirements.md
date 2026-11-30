# Retired mutation probes

## M53-budget-tenant-scope-readiness

Retired on 2026-11-30 because the mutation no longer changes behavior for a valid
funding context. It removed the saved `cap_scope_provider` condition from
`scoped_owner` in `framework/budget/initialization_status.py`.

`BudgetContext` requires `allowance_override_usd` and `allowance_override_scope`
together, and requires that scope to belong to the context's provider and override
path. `enroll_funder()` stores a tenant pool's cap owner from that explicit scope;
an unscoped tenant enrollment has no cap owner. Readiness resolves the explicit
scope before consulting `scoped_owner`. Consequently, the removed condition cannot
alter the selected owner for either valid tenant enrollment. Constructing an
invalid context or a mismatched stored owner merely to kill this mutation would
test an unrelated state.

The authoritative PostgreSQL regression remains
`tests/integration/test_budget_initialization_status.py::test_tenant_funder_accepts_product_context_for_unscoped_or_scoped_enrollment`:

- `[False]` enrolls an unscoped tenant pool reached through a product path and
  verifies live readiness.
- `[True]` enrolls the exact product-owned cap, verifies live readiness, then
  changes the requested product owner and requires `context_mismatch`.

`test_ready_requires_compatible_durable_and_live_authority[scope]` separately
requires refusal when the persisted owner differs. These controls remain; only
the disconnected mutation definition was removed. Production admission,
enrollment, readiness and funding behavior are unchanged.
