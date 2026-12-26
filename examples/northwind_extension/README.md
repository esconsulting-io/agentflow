# Region and Plant at Northwind

Northwind is a fictional furniture maker. Its [extension](northwind_extension/extension.py)
keeps the directory and grants in memory. Ana sees Europe → Lyon and Sam sees Americas → Austin.
Neither sees Turin. People can choose a Region to list its Plants. They can enter only a Plant.

## Try it

From the Core checkout, run the import and startup checks, then the HTTP scenario with disposable PostgreSQL.

```sh
uv run --locked python -m pytest examples/northwind_extension/tests
uv run python -m agentflow_core.extensions.check_imports examples/northwind_extension/northwind_extension
PYTHONPATH=examples/northwind_extension AGENTFLOW_EXTENSION_MODULES=northwind_extension.extension \
  uv run python -m agentflow_core.bootstrap.check_extensions
make test-changed ARGS=tests/integration/test_northwind_extension.py
```

The [test](../../tests/integration/test_northwind_extension.py) supplies verified identities and replaces
the tenant name with its disposable database name. Only the pytest fixture registers test credentials.
Loading the extension gives nobody a way to sign in.

## Follow Ana's selection

1. `GET /api/v1/scopes` returns Europe. With `?parent_type=region&parent_id=europe` it returns Lyon.
   The directory checks the active tenant and lists only the next segment of Ana's granted path.
2. `POST /api/v1/auth/runtime/exchange` accepts
   `{"scope":{"provider":"northwind","scopeType":"plant","scopeId":"lyon"}}`.
   Core needs the root mapping to verify tenancy. The resolver independently requires the granted
   leaf and checks the complete path when supplied. A guessed ID or a different parent fails.
3. For selected admin conversation reads, `ConversationScopePolicy` limits results to the exact
   Plant partition. `PersonalScopePolicy` checks the person's grant for personal selection and
   the Plant's eligibility for chat memory. Tenant admins also need a grant.

## Adapt it

Keep your host's authentication. Replace the example identity triples with verified provider,
issuer and subject values, and use stable IDs independent of labels. Set
`AGENTFLOW_SCOPE_DIRECTORY_PROVIDER`, `AGENTFLOW_SCOPE_RESOLVER_PROVIDER` and
`AGENTFLOW_TENANT_MAPPING_PROVIDER` to `northwind` and enable `RUNTIME_SCOPE_PARTITIONING_ENABLED`
for separate memory. This example covers scoped requests. Your host still controls who may
receive tenant-wide sessions or admin permissions. See [scope access policy](../../docs/guides/extensions/scopes.mdx#scope-access-policy).
