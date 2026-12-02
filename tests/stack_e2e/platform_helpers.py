"""Helpers for the platform, chat and settings stack E2E tests.

Everything here is HTTP against the stack started by ``scripts/stack_e2e.sh``.
Under ``DEV_AUTH_BYPASS`` (local development only) the ``snc-tenant`` and
``snc-userid`` headers pick the tenant and user of a request, and every such
principal is a tenant admin. ``X-AgentFlow-Eval-Fixture-Set`` remaps the caller
to the eval actor, which is *not* an admin, on routes that authenticate with
``get_current_user``.
"""

from __future__ import annotations

import atexit
from collections.abc import Callable
import json
import os
import time
from typing import Any
import uuid

import httpx
import jwt

# Same provider/model MainAgent uses on this stack, so scripted steps apply.
OPENAI_MODEL = "openai/gpt-5.4"
NON_ADMIN_SUBJECT = "stack-e2e-non-admin"


def new_user() -> dict[str, str]:
    """Headers for a fresh user of the stack tenant (dev-bypass users are tenant admins)."""
    return {"snc-userid": f"dev|stack-e2e-{uuid.uuid4().hex[:12]}"}


def _auth_service_token(claims: dict[str, Any]) -> dict[str, str]:
    """Bearer headers for ``claims`` signed by the stack's auth service (``fake_internet.py``)."""
    state_dir = os.path.dirname(os.environ["E2E_CA_BUNDLE"])
    with open(os.path.join(state_dir, "auth-service-key.pem"), "rb") as key:
        private_key = key.read()
    now = int(time.time())
    claims = {"iss": "https://example.net", "aud": "agentflow-stack-e2e", "iat": now, "exp": now + 3600, **claims}
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "stack-e2e"})
    return {"Authorization": f"Bearer {token}"}


def signed_user(subject: str, *, permissions: tuple[str, ...] = ()) -> dict[str, str]:
    """Bearer headers for a real user token from the stack's auth service.

    Every dev-bypass caller is a tenant admin, so a regular user needs a verified token; it carries only
    ``permissions`` (no ``agentflow:admin`` unless given).
    """
    return _auth_service_token(
        {
            "sub": subject,
            "token_use": "user_exchange",
            "tenant": os.environ["E2E_TENANT"],
            "email": f"{subject}@example.com",
            "permissions": list(permissions),
        }
    )


def machine(tenant: str, *scopes: str) -> dict[str, str]:
    """Bearer headers for a machine (``client_credentials``) token of ``tenant`` carrying ``scopes``.

    Tenant deprovisioning accepts only a scoped machine principal, never a (dev-bypass) human.
    """
    return _auth_service_token(
        {
            "sub": "stack-e2e-control-plane",
            "token_use": "client_credentials",
            "tenant": tenant,
            "scope": " ".join(scopes),
        }
    )


def non_admin() -> dict[str, str]:
    """A regular (non-admin) user of the stack tenant."""
    return signed_user(NON_ADMIN_SUBJECT)


def script(provider: httpx.Client, *steps: dict[str, Any]) -> str:
    """Register scripted model steps (``fake_llm_scripts.py``); returns the marker to send.

    Steps only answer model requests that offer tools, so send the turn with ``tools=[...]``.
    """
    token = uuid.uuid4().hex[:16]
    response = provider.post("/__e2e/scripts", json={"token": token, "steps": list(steps)})
    assert response.status_code == 200, response.text
    return f"STACK_E2E_SCRIPT {token}"


def provider_requests(provider: httpx.Client, needle: str) -> list[dict]:
    """Requests the scripted provider saw whose user text (or answer) contains ``needle``.

    The log keeps only the tail of the user text, and agent turns now append ``<system_reminders>`` after the
    user message, which can push the marker out of it; an echo turn's answer still carries its token.
    """
    return [
        entry
        for entry in provider.get("/__e2e/requests").json()["requests"]
        if needle in entry["text"] or needle in entry["answer"]
    ]


def stream_chat(
    api: httpx.Client,
    agent_id: str,
    message: str,
    *,
    conversation_id: str | None = None,
    headers: dict[str, str] | None = None,
    tools: list[str] | None = None,
    **extra: Any,
) -> tuple[httpx.Response, list[dict]]:
    """One streamed turn; returns the response and its SSE events without judging them."""
    body = {
        "message": message,
        "message_id": f"up_{uuid.uuid4().hex}",
        "stream": True,
        "selected_tools": tools or [],
        "conversation_id": conversation_id,
        **extra,
    }
    response = api.post(f"/agents/{agent_id}/chat", json=body, headers=headers)
    events = [
        json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    return response, events


def accepted_conversation(events: list[dict]) -> str:
    accepted = [event for event in events if event["type"] == "stream_accepted"]
    assert accepted, [event["type"] for event in events]
    return accepted[0]["content"]["conversation_id"]


def root_end(events: list[dict]) -> dict:
    [end] = [event for event in events if event["type"] == "end" and not event.get("parent_call_id")]
    return end["content"]


def poll(fetch: Callable[[], Any], done: Callable[[Any], bool], *, timeout: float = 60, what: str = "") -> Any:
    """Call ``fetch`` until ``done(value)``; fails with the last value after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = fetch()
        if done(value):
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or 'condition'}; last value: {value!r}")
        time.sleep(0.5)


def report(api: httpx.Client, path: str, **kwargs: Any) -> httpx.Response:
    """GET an admin cost report, waiting out its documented ``503 Retry-After`` refresh.

    Reports read the worker's per-minute usage rollups; right after an hour boundary they answer 503
    until the worker has rolled up the previous hour.
    """
    return poll(lambda: api.get(path, **kwargs), lambda response: response.status_code != 503, timeout=180, what=path)


def tool_id(api: httpx.Client, agent_id: str, name: str) -> str:
    """Id of a tool assigned to ``agent_id``, as sub-agent ``tool_ids`` expect it."""
    response = api.get(f"/agents/{agent_id}/tools")
    assert response.status_code == 200, response.text
    [match] = [tool["id"] for tool in response.json() if tool["name"] == name]
    return match


# --------------------------------------------------------------------------- tenants
# Provisioning and deprovisioning are control-plane routes under ``/internal`` (not ``/api/v1``).
PROVISION_SCOPE = "agentflow:tenants:provision"
DEPROVISION_SCOPE = "agentflow:tenants:deprovision"


def internal_url(api: httpx.Client, path: str) -> str:
    return f"{str(api.base_url).removesuffix('/').removesuffix('/api/v1')}/internal{path}"


def provision_tenant(api: httpx.Client, tenant: str) -> dict:
    """Provision ``tenant`` through the API as that tenant's control plane (object storage only with S3)."""
    response = api.post(
        internal_url(api, f"/tenants/{tenant}/provision"),
        json={
            "run_migrations": True,
            "seed_data": True,
            "provision_s3_bucket": bool(os.environ.get("E2E_S3_ENDPOINT_URL")),
        },
        headers=machine(tenant, PROVISION_SCOPE),
        timeout=600,
    )
    assert response.status_code == 200, response.text
    return response.json()


def deprovision_tenant(api: httpx.Client, tenant: str, *, confirm: str | None = None) -> httpx.Response:
    return api.request(
        "DELETE",
        internal_url(api, f"/tenants/{tenant}"),
        json={"confirm_tenant": tenant if confirm is None else confirm, "force": True},
        headers=machine(tenant, DEPROVISION_SCOPE),
        timeout=120,
    )


_second_tenant: str | None = None


def second_tenant(api: httpx.Client) -> str:
    """A provisioned tenant other than ``E2E_TENANT``, shared by this process and dropped at exit."""
    global _second_tenant
    if _second_tenant is None:
        tenant = f"{os.environ['E2E_TENANT']}_b"
        result = provision_tenant(api, tenant)
        assert result["database_created"] and result["errors"] == [], result
        _second_tenant = tenant
        base_url = str(api.base_url)

        def drop() -> None:
            with httpx.Client(base_url=base_url, timeout=120) as client:
                deprovision_tenant(client, tenant)

        atexit.register(drop)
    return _second_tenant
