# Route authorization policies

Every route authenticates its caller, and every route that changes state (POST, PUT, PATCH, DELETE) also says who
may call it, by depending on a policy from one registry: `agentflow_core/app/authorization.py`. This is rulebook rule SEC-2.

## Declaring a policy

```python
from agentflow_core.app.authorization import TENANT_ADMIN, RESOURCE_ACCESS, authorize

router = APIRouter(prefix="/icons", dependencies=[authorize(TENANT_ADMIN, detail="Tenant admin permission required.")])


@router.delete("/conversations/{conversation_id}", dependencies=[authorize(RESOURCE_ACCESS)])
async def delete_conversation(conversation_id: str, current_user: CurrentUser) -> None: ...
```

`authorize(policy)` wraps the route's own authentication dependency (`principal=`, default
`Depends(get_current_user)`), so adopting a policy never changes how the caller is authenticated. Pass the same
dependency the handler already uses and FastAPI resolves it once. The dependency returns the principal, so it can
also stand in for the handler's principal parameter.

## The registry

| Policy | Who passes |
|---|---|
| `TENANT_ADMIN` | User or machine principal with the signed `agentflow:admin` scope, or the local-dev bypass user. |
| `AGENT_RESOURCE_ADMIN` | As `TENANT_ADMIN`, but never a runtime-session token. |
| `HUMAN_USER` | Any user principal. Machine and auth-service principals are refused. |
| `HUMAN_MEMBER` | A user principal acting directly: never a runtime-session token. |
| `machine_scope(S)` | A machine token carrying scope `S` (the local-dev bypass user also passes). |
| `machine_only_scope(S)` | A machine token carrying scope `S`; never a user. |
| `resource_writer(S, *admin)` | `AGENT_RESOURCE_ADMIN`; a machine token also needs `S` or one of the resource's admin scopes. |
| `user_or_machine_scope(S)` | Any user, or a machine token carrying `S`. |
| `scope_or_tenant_admin(S)` | A user or machine principal carrying `S` or tenant-admin authority. |
| `RESOURCE_ACCESS` | Delegated: any principal reaches the handler, which checks access to the addressed resource. |
| `CALLER_OWNED` | Delegated: the route touches only records keyed by the caller's own principal. |
| `READ_ONLY` | Delegated: a POST that only carries a query or validation body and changes nothing. |

Gate policies refuse with 403 before the handler runs. The three delegated policies decide nothing at the route.
Declaring one is a reviewable claim that the resource layer makes the decision, and it adds no dependency.

A new kind of rule is a new entry in `agentflow_core/app/authorization.py`, with its semantics, not a per-module helper such as
`_require_admin`.

## Chat-only tenants

In a tenant listed in `AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS`, members reach only the routes in
`agentflow_core/app/chat_only_access.py`. The authentication dependencies check that list before any policy, so it also covers reads,
delegated policies and extension routes, and a new route is refused until it is listed. See
[Chat-only members](chat-only-members.md).

## Enforcement

- `tests/unit/app/test_route_authorization.py` walks the application's routes. It fails if a mutating route
  declares no registry policy, or declares one from outside the registry.
- Routes that predate the registry are listed in `verification/route_policy_allowlist.txt`. The list can only
  shrink: a listed route that gains a policy, or disappears, fails the test until its line is removed.
- Routes with no principal at all (webhooks, OAuth callbacks, probes) are covered by
  `tests/unit/app/test_public_routes.py`, which lists each one with the trust boundary it owns.
- Extension routers are checked by the mounter (`agentflow_core/extensions/api_routes.py`): every route needs a
  principal dependency, or must be listed in `public_routes` with a reason.
