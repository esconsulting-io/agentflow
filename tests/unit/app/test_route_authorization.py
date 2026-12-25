"""Every mutating route declares an authorization policy from the central registry (rulebook SEC-2, roadmap C26).

Routes not yet migrated sit in ``verification/route_policy_allowlist.txt``. The allowlist may only shrink: a listed
route that now declares a policy, or that no longer exists, fails this test until its line is removed.
"""

from pathlib import Path

from fastapi.routing import APIRoute

from agentflow_core.app.authorization import (
    RESOURCE_ACCESS,
    TENANT_ADMIN,
    AuthorizationPolicy,
    authorize,
    declared_policies,
    is_registered,
    machine_scope,
)

MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ALLOWLIST = Path(__file__).resolve().parents[3] / "verification" / "route_policy_allowlist.txt"


def _allowlisted() -> set[tuple[str, str]]:
    entries: set[tuple[str, str]] = set()
    for raw in ALLOWLIST.read_text().splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            method, path = line.split(maxsplit=1)
            entries.add((method, path))
    return entries


def _verifies_principal(dependant) -> bool:
    from agentflow_core.app.middleware.auth import get_current_principal, get_current_user

    return dependant.call in (get_current_principal, get_current_user) or any(
        _verifies_principal(child) for child in dependant.dependencies
    )


def _route_policies():
    from agentflow_core.app.asgi import app

    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        # Routes without a principal own an alternate trust boundary; test_public_routes lists each one.
        if not _verifies_principal(route.dependant):
            continue
        for method in sorted((route.methods or set()) & MUTATING):
            yield method, route.path, declared_policies(route.dependant)


def test_every_mutating_route_declares_a_registry_policy():
    unpoliced = {(method, path) for method, path, policies in _route_policies() if not policies}
    allowlisted = _allowlisted()
    new = sorted(unpoliced - allowlisted)
    stale = sorted(allowlisted - unpoliced)
    assert not new, (
        "These mutating routes declare no authorization policy. Add `authorize(<policy>)` from app.authorization "
        "as a route or router dependency (SEC-2):\n" + "\n".join(f"  {m} {p}" for m, p in new)
    )
    assert not stale, (
        "These allowlisted routes now declare a policy or no longer exist; remove them from "
        f"{ALLOWLIST.name}:\n" + "\n".join(f"  {m} {p}" for m, p in stale)
    )


def test_declared_policies_are_registered():
    unregistered = sorted(
        (method, path, policy.id)
        for method, path, policies in _route_policies()
        for policy in policies
        if not is_registered(policy)
    )
    assert not unregistered


def test_authorize_refuses_an_unregistered_policy():
    rogue = AuthorizationPolicy(id="anyone", summary="", default_detail="", check=lambda _: True)
    try:
        authorize(rogue)
    except ValueError:
        return
    raise AssertionError("authorize accepted a policy outside the registry")


def test_authorize_marks_the_policy_and_keeps_the_route_auth_dependency():
    from fastapi import Depends, FastAPI

    from agentflow_core.app.middleware.auth import get_current_principal

    app = FastAPI()

    @app.post("/admin", dependencies=[authorize(TENANT_ADMIN, principal=Depends(get_current_principal))])
    async def admin_route() -> None: ...

    @app.delete("/thing/{thing_id}")
    async def delete_thing(thing_id: str, principal=authorize(RESOURCE_ACCESS)) -> None: ...

    @app.post("/machine", dependencies=[authorize(machine_scope("agentflow:x"))])
    async def machine_route() -> None: ...

    by_path = {route.path: route for route in app.routes if isinstance(route, APIRoute)}
    assert [p.id for p in declared_policies(by_path["/admin"].dependant)] == ["tenant_admin"]
    assert _verifies_principal(by_path["/admin"].dependant)
    assert [p.id for p in declared_policies(by_path["/thing/{thing_id}"].dependant)] == ["resource_access"]
    assert [p.id for p in declared_policies(by_path["/machine"].dependant)] == ["machine_scope:agentflow:x"]


def test_gate_policy_refuses_with_a_coded_403_and_passes_the_principal_through():
    from types import SimpleNamespace

    from fastapi import Depends, FastAPI, Header
    from fastapi.testclient import TestClient

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.authorization import HUMAN_USER

    def principal(x_kind: str = Header()):
        return SimpleNamespace(principal_kind=x_kind)

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)

    @app.post("/human")
    async def human_only(current=authorize(HUMAN_USER, detail="Users only.", principal=Depends(principal))) -> str:
        return current.principal_kind

    client = TestClient(app)
    assert client.post("/human", headers={"x-kind": "human"}).json() == "human"
    refused = client.post("/human", headers={"x-kind": "service"})
    assert refused.status_code == 403
    assert (refused.json()["code"], refused.json()["message"]) == ("permission_denied", "Users only.")


def test_scope_families_accept_exactly_their_principals():
    from agentflow_core.app.authorization import HUMAN_MEMBER, machine_only_scope, machine_scope, resource_writer
    from agentflow_core.identity.principal import AuthenticatedPrincipal
    from agentflow_core.utils.principal_ref import PrincipalRef

    def principal(kind, scopes=(), token_use=None):
        identity = PrincipalRef(kind=kind, provider="auth0", issuer="https://issuer/", subject="s")
        return AuthenticatedPrincipal(
            identity=identity, tenant_name="t", token_scopes=tuple(scopes), token_use=token_use
        )

    service = principal("service", ["agentflow:x"])
    assert machine_scope("agentflow:x").check(service)
    assert machine_only_scope("agentflow:x").check(service)
    assert not machine_only_scope("agentflow:x").check(principal("human", ["agentflow:x"]))
    assert HUMAN_MEMBER.check(principal("human"))
    assert not HUMAN_MEMBER.check(principal("human", token_use="runtime_session"))

    writer = resource_writer("tools:write", "tools:admin", "tools:*")
    assert writer.check(principal("human", ["agentflow:admin"]))
    assert writer.check(principal("service", ["agentflow:admin", "tools:*"]))
    assert not writer.check(principal("service", ["agentflow:admin"]))
    assert not writer.check(principal("human", ["agentflow:admin"], token_use="runtime_session"))
