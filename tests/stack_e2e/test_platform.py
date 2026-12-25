"""Platform, tenancy and admin workflows against the disposable stack (WF:platform/*).

Every model call is answered by ``fake_llm_provider.py``; see ``conftest.py`` for how to run.
"""

from __future__ import annotations

from collections import Counter
import csv
from decimal import Decimal
import io
import os
import socket
import subprocess
import uuid

import httpx
import pytest

from tests.stack_e2e.platform_helpers import (
    DEPROVISION_SCOPE,
    OPENAI_MODEL,
    PROVISION_SCOPE,
    accepted_conversation,
    deprovision_tenant,
    internal_url,
    machine,
    new_user,
    non_admin,
    poll,
    provider_requests,
    provision_tenant,
    report,
    second_tenant,
    stream_chat,
)
from tests.stack_e2e.stack_client import MAIN_AGENT_ID, chat, echo_token

pytestmark = [pytest.mark.stack, pytest.mark.live]


AGENT_TURN_APIS = {"responses", "messages"}  # helpers (title generation) use chat.completions


def _owner_id(api: httpx.Client, conversation_id: str, headers: dict[str, str]) -> str:
    response = api.get(f"/conversations/{conversation_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["owner_user_id"]


# --------------------------------------------------------------------------- WF:platform/health-and-api-contract
def test_health_readiness_and_openapi_contract(core_url: str) -> None:
    """Fails if /health or /ready is wrong on a migrated stack, or the OpenAPI document is incomplete or ambiguous."""
    health = httpx.get(f"{core_url}/health")
    assert health.status_code == 200 and health.json() == {"status": "healthy"}
    ready = httpx.get(f"{core_url}/ready")
    assert ready.status_code == 200, ready.text
    assert ready.json()["ready"] is True

    # The first request builds the document: about 5s of CPU before any contention, which is httpx's default timeout.
    # test_openapi_document.py proves the API keeps serving meanwhile.
    spec = httpx.get(f"{core_url}/openapi.json", timeout=60).json()
    assert "/health" in spec["paths"] and "/ready" in spec["paths"]
    api_paths = [path for path in spec["paths"] if path.startswith("/api/v1/")]
    for expected in ("/api/v1/agents/{agent_id}/chat", "/api/v1/conversations", "/api/v1/settings", "/api/v1/models"):
        assert expected in api_paths, expected
    operation_ids = Counter(
        operation["operationId"]
        for item in spec["paths"].values()
        for method, operation in item.items()
        if method in {"get", "put", "post", "patch", "delete"} and "operationId" in operation
    )
    assert operation_ids, "no operationIds"
    assert [name for name, count in operation_ids.items() if count > 1] == []


def test_readiness_reports_503_when_the_database_is_unreachable() -> None:
    """Fails if an API process whose database server is down is reported ready (or crashes /ready).

    Boots a second, throwaway API process from the stack's checkout whose DATABASE_URL points at a
    closed port; the shared stack's database stays up for the other tests. It keeps a live Redis: the API
    refuses to start at all without its budget Redis, before ``/ready`` could report anything.
    """
    redis_url = os.environ.get("E2E_REDIS_URL", "redis://127.0.0.1:6379/0").rsplit("/", 1)[0] + "/3"
    # Both stay bound: the API takes over ``serving``, and nothing ever listens on ``dead``, so it refuses connections.
    serving, dead = socket.socket(), socket.socket()
    for reserved in (serving, dead):
        reserved.bind(("127.0.0.1", 0))
    port, dead_port = serving.getsockname()[1], dead.getsockname()[1]
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ.get("HOME", "/tmp"),
        "ENVIRONMENT": "development",
        "LOCAL_DEVELOPMENT": "true",
        "WORKER_MODE": "web",
        "DATABASE_URL": f"postgresql+asyncpg://agentflow:agentflow@127.0.0.1:{dead_port}/unreachable",
        "REDIS_URL": redis_url,
        "ENCRYPTION_KEY": "0123456789abcdef" * 4,  # pragma: allowlist secret
        "OPENAI_API_KEY": "e2e-fake-openai",
        "AWS_EC2_METADATA_DISABLED": "true",
        "PYTHON_DOTENV_DISABLED": "1",
    }
    process = subprocess.Popen(
        ["uv", "run", "--no-sync", "uvicorn", "agentflow_core.main:app", "--fd", str(serving.fileno())],
        pass_fds=[serving.fileno()],
        cwd=os.environ["E2E_APP_DIR"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    serving.close()
    try:
        url = f"http://127.0.0.1:{port}"

        def health() -> int:
            try:
                return httpx.get(f"{url}/health", timeout=2).status_code
            except httpx.TransportError:
                assert process.poll() is None, "the throwaway API exited during boot"
                return 0

        poll(health, lambda status: status == 200, timeout=120, what="throwaway API /health")
        ready = httpx.get(f"{url}/ready", timeout=30)
        assert ready.status_code == 503, ready.text
        assert ready.json() == {"ready": False, "reason": "database unavailable"}
    finally:
        dead.close()
        process.terminate()
        process.wait(timeout=30)


# --------------------------------------------------------------------------- WF:platform/tenant-provisioning
def test_tenant_is_provisioned_served_and_deprovisioned(api: httpx.Client) -> None:
    """Fails if a new tenant can't be provisioned, isn't reported ready, can't serve requests, or can't be deleted."""
    tenant = f"{os.environ['E2E_TENANT']}_p{uuid.uuid4().hex[:6]}"
    as_tenant = {"snc-tenant": tenant}
    status = api.get(f"/tenants/{tenant}/provisioning-status", headers=as_tenant)
    assert status.status_code == 200, status.text
    assert status.json() == {"tenant": tenant, "database_exists": False, "provisioned": False}

    # Provisioning is a control-plane call: a token may only provision its own tenant, and a user can't.
    target = internal_url(api, f"/tenants/{tenant}/provision")
    other = api.post(target, json={}, headers=machine(f"{tenant}x", PROVISION_SCOPE))
    assert other.status_code == 403, other.text
    unscoped = api.post(target, json={}, headers=machine(tenant, DEPROVISION_SCOPE))
    assert unscoped.status_code == 403, unscoped.text
    assert api.post(target, json={}, headers=non_admin()).status_code == 403

    try:
        result = provision_tenant(api, tenant)
        assert result["database_created"] and result["migrations_run"] and result["data_seeded"], result
        assert result["errors"] == [], result

        status = poll(
            lambda: api.get(f"/tenants/{tenant}/provisioning-status", headers=as_tenant).json(),
            lambda body: body["provisioned"],
            what="provisioned tenant",
        )
        assert status == {"tenant": tenant, "database_exists": True, "provisioned": True}

        settings = api.get("/settings", headers=as_tenant)
        assert settings.status_code == 200, settings.text
        assert settings.json()["tenant_name"] == tenant
        agents = api.get("/agents", headers=as_tenant)
        assert agents.status_code == 200, agents.text
        assert MAIN_AGENT_ID in agents.text, "the new tenant was not seeded with the system agents"

        wrong = deprovision_tenant(api, tenant, confirm="nope")
        assert wrong.status_code == 400, wrong.text
        # Deprovisioning needs a machine principal; even a (dev-bypass) tenant admin is refused.
        human = api.request(
            "DELETE", internal_url(api, f"/tenants/{tenant}"), json={"confirm_tenant": tenant}, headers=as_tenant
        )
        assert human.status_code == 403, human.text
    finally:
        deleted = deprovision_tenant(api, tenant)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["database_dropped"] is True
    status = api.get(f"/tenants/{tenant}/provisioning-status", headers=as_tenant)
    assert status.json() == {"tenant": tenant, "database_exists": False, "provisioned": False}


# --------------------------------------------------------------------------- WF:platform/tenant-isolation
def test_tenant_and_user_resources_are_isolated(api: httpx.Client, conversations: list[str]) -> None:
    """Fails if another tenant or another user of the same tenant can see, delete or change a user's data."""
    owner = new_user()
    other_tenant = {"snc-tenant": second_tenant(api)}
    other_user = new_user()

    conversation_id, _ = chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {echo_token()}")
    # chat() runs as the default dev user; make a conversation owned by ``owner`` too.
    response, events = stream_chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {echo_token()}", headers=owner)
    assert response.status_code == 200, response.text
    owned_conversation = accepted_conversation(events)
    conversations.extend([conversation_id, owned_conversation])
    memory = api.post("/memories", json={"kind": "core", "content": "Isolation canary prefers tea"}, headers=owner)
    assert memory.status_code == 201, memory.text
    memory_id = memory.json()["id"]
    patched = api.patch("/settings", json={"settings": {"general": {"followUpEnabled": False}}}, headers=owner)
    assert patched.status_code == 200, patched.text
    upload = api.post(
        "/attachments", files={"file": ("isolation.txt", b"Isolation canary attachment\n", "text/plain")}, headers=owner
    )
    assert upload.status_code == 200, upload.text
    file_id = upload.json()["file_id"]
    try:
        # Another tenant: by id, in lists, and destructive calls.
        assert api.get(f"/conversations/{owned_conversation}", headers=other_tenant).status_code == 404
        assert api.delete(f"/conversations/{owned_conversation}", headers=other_tenant).status_code == 404
        assert api.get(f"/memories/{memory_id}", headers={**other_tenant, **owner}).status_code == 404
        assert api.delete(f"/memories/{memory_id}", headers={**other_tenant, **owner}).status_code == 404
        listed = api.get("/conversations", params={"scope": "tenant"}, headers=other_tenant)
        assert listed.status_code == 200, listed.text
        assert {conversation_id, owned_conversation}.isdisjoint(row["id"] for row in listed.json()["conversations"])
        listed = api.get("/memories", headers={**other_tenant, **owner})
        assert memory_id not in [row["id"] for row in listed.json()["memories"]]
        for path in (f"/attachments/{file_id}", f"/attachments/{file_id}/download"):
            assert api.get(path, headers={**other_tenant, **owner}).status_code == 404, path
        assert api.delete(f"/attachments/{file_id}", headers={**other_tenant, **owner}).status_code == 404
        assert file_id not in api.get("/attachments", headers={**other_tenant, **owner}).text
        # Same user id in the other tenant starts from defaults, and resetting there leaves this tenant alone.
        theirs = api.get("/settings", headers={**other_tenant, **owner}).json()
        assert theirs["tenant_name"] == other_tenant["snc-tenant"]
        assert theirs["settings"]["general"]["followUpEnabled"] is True
        assert api.post("/settings/reset", headers={**other_tenant, **owner}).status_code == 200

        # Another user of the same tenant.
        assert api.get(f"/conversations/{owned_conversation}", headers=other_user).status_code == 404
        assert api.get(f"/conversations/{owned_conversation}/timeline", headers=other_user).status_code == 404
        assert api.get(f"/memories/{memory_id}", headers=other_user).status_code == 404
        mine = [row["id"] for row in api.get("/conversations", headers=other_user).json()["conversations"]]
        assert owned_conversation not in mine
        assert memory_id not in [row["id"] for row in api.get("/memories", headers=other_user).json()["memories"]]
        # Tenant admins may open any attachment of their tenant, so the second user here is a regular user.
        assert api.get(f"/attachments/{file_id}", headers=non_admin()).status_code == 404
        assert api.delete(f"/attachments/{file_id}", headers=non_admin()).status_code == 404
        assert file_id not in api.get("/attachments", headers=non_admin()).text

        # The owner still sees everything unchanged.
        assert api.get(f"/conversations/{owned_conversation}", headers=owner).status_code == 200
        assert api.get(f"/memories/{memory_id}", headers=owner).json()["content"] == "Isolation canary prefers tea"
        assert api.get("/settings", headers=owner).json()["settings"]["general"]["followUpEnabled"] is False
        download = api.get(f"/attachments/{file_id}/download", headers=owner)
        assert download.status_code == 200 and download.content == b"Isolation canary attachment\n"
    finally:
        api.delete(f"/attachments/{file_id}", headers=owner)
        api.delete(f"/memories/{memory_id}", headers=owner)
        api.post("/settings/reset", headers=owner)
        api.delete(f"/conversations/{owned_conversation}", headers=owner)


# --------------------------------------------------------------------------- WF:platform/usage-reporting
def test_admin_usage_reports_match_recorded_chat_usage(api: httpx.Client, provider: httpx.Client) -> None:
    """Fails if admin usage reports disagree with a user's recorded chat usage, or a non-admin can read them."""
    user = new_user()
    tokens = [echo_token(), echo_token()]
    conversation_id = None
    for token in tokens:
        response, events = stream_chat(
            api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {token}", headers=user, conversation_id=conversation_id
        )
        assert response.status_code == 200, response.text
        conversation_id = accepted_conversation(events)
    user_id = _owner_id(api, conversation_id, user)
    try:
        agent_turns = [entry for token in tokens for entry in provider_requests(provider, token)]
        # One agent-model call per turn, whichever provider API MainAgent's default model speaks.
        assert len([entry for entry in agent_turns if entry["api"] in AGENT_TURN_APIS]) == 2, agent_turns

        def user_events() -> list[dict]:
            response = report(api, "/admin/usage/events", params={"range": "7d", "user_id": user_id, "limit": 100})
            assert response.status_code == 200, response.text
            return response.json()["events"]

        # Title generation runs after the first turn on a helper model and records its own row; wait for the
        # helper call, then for exactly one usage row per model call this user's turns made.
        helper_calls = poll(
            lambda: [
                entry
                for token in tokens
                for entry in provider_requests(provider, token)
                if entry["api"] == "chat.completions"
            ],
            bool,
            what="title helper call",
        )
        expected = 2 + len(helper_calls)
        events = poll(user_events, lambda rows: len(rows) >= expected, what="recorded usage events")
        assert len(events) == expected, events
        assert all(row["conversation_id"] == conversation_id for row in events), events
        # The two agent turns (helpers such as title generation record their own rows on a helper model).
        agent_rows = [row for row in events if row["call_id"].startswith("agent_")]
        main_model = api.get(f"/agents/{MAIN_AGENT_ID}").json()["resolved_llm_config"]["model"]
        assert len(agent_rows) == 2 and {row["model_name"] for row in agent_rows} == {main_model}, events

        breakdown = report(api, "/admin/usage/user-breakdown", params={"range": "7d", "user_id": user_id})
        assert breakdown.status_code == 200, breakdown.text
        totals = breakdown.json()["totals"]
        assert totals["requests"] == len(events), breakdown.json()
        assert totals["input_tokens"] == sum(row["input_tokens"] for row in events)
        assert totals["output_tokens"] == sum(row["output_tokens"] for row in events)
        assert Decimal(totals["cost_usd_exact"]) == sum(Decimal(row["total_cost_usd_exact"]) for row in events)

        exported = report(api, "/admin/usage/events.csv", params={"range": "7d", "user_id": user_id, "limit": 100})
        assert exported.status_code == 200, exported.text
        assert exported.headers["content-type"].startswith("text/csv")
        rows = list(csv.DictReader(io.StringIO(exported.text)))
        assert sorted(row["usage_event_key"] for row in rows) == sorted(row["usage_event_key"] for row in events)

        summary = report(api, "/admin/usage/summary", params={"range": "7d"})
        metrics = report(api, "/admin/usage/metrics", params={"range": "7d"})
        stages = report(api, "/admin/usage/latency-stages", params={"range": "7d"})
        for response in (summary, metrics, stages):
            assert response.status_code == 200, response.text
        # Tenant-wide totals include this user's turns, and summary and metrics count the same requests.
        assert summary.json()["totals"]["requests"] >= len(events)
        assert metrics.json()["totals"]["requests"] >= len(events)
        assert abs(summary.json()["totals"]["requests"] - metrics.json()["totals"]["requests"]) <= 2
        assert any(stage["samples"] >= 2 for stage in stages.json()["stages"]), stages.json()
    finally:
        api.delete(f"/conversations/{conversation_id}", headers=user)

    for path in ("summary", "metrics", "user-breakdown", "latency-stages", "events.csv"):
        params = {"range": "7d", "user_id": user_id}
        denied = api.get(f"/admin/usage/{path}", params=params, headers=non_admin())
        assert denied.status_code == 403, (path, denied.text)


# --------------------------------------------------------------------------- WF:platform/budget-caps
def test_budget_caps_persist_and_refuse_a_capped_user_before_the_model(
    api: httpx.Client, provider: httpx.Client
) -> None:
    """Fails if budget caps don't persist with optimistic versioning, or a capped user's chat reaches the model."""
    user = new_user()
    response, events = stream_chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {echo_token()}", headers=user)
    assert response.status_code == 200, response.text
    warmup = accepted_conversation(events)
    user_id = _owner_id(api, warmup, user)
    api.delete(f"/conversations/{warmup}", headers=user)

    before = report(api, "/admin/budget")
    assert before.status_code == 200, before.text
    policy = before.json()
    original_cap = policy["tenant_cap_usd"]
    try:
        raised = api.put(
            "/admin/budget",
            json={
                "tenant_cap_usd": original_cap + 150,
                "expected_lock_version": policy["policy_lock_version"],
                "reason": "stack e2e",
            },
        )
        assert raised.status_code == 200, raised.text
        assert raised.json()["tenant_cap_usd"] == original_cap + 150
        assert raised.json()["policy_lock_version"] == policy["policy_lock_version"] + 1
        stale = api.put(
            "/admin/budget",
            json={"tenant_cap_usd": 1, "expected_lock_version": policy["policy_lock_version"], "reason": "stale"},
        )
        assert stale.status_code == 409, stale.text
        assert api.get("/admin/budget").json()["tenant_cap_usd"] == original_cap + 150

        capped = api.put("/admin/budget/users", json={"user_id": user_id, "user_cap_usd": 0.01, "reason": "stack e2e"})
        assert capped.status_code == 200, capped.text
        listed = api.get("/admin/budget/users", params={"user_id": user_id})
        assert listed.status_code == 200, listed.text
        [row] = listed.json()["users"]
        assert row["user_cap_usd"] == 0.01 and row["tenant_cap_usd"] == original_cap + 150
        usage = report(api, "/admin/budget/usage")
        assert usage.status_code == 200, usage.text
        primary = usage.json()["primary_budget"]
        assert primary["effective_cap_usd"] == original_cap + 150
        assert primary["recorded_monthly_cost_usd"] <= primary["effective_cap_usd"]

        token = echo_token()
        # On gpt-5.4 one turn's reservation exceeds the $0.01 cap (the default MainAgent model is far cheaper).
        response, events = stream_chat(api, MAIN_AGENT_ID, f"STACK_E2E_ECHO {token}", headers=user, model=OPENAI_MODEL)
        assert response.status_code == 200, response.text
        errors = [event["content"] for event in events if event["type"] == "error"]
        assert [error["error_type"] for error in errors] == ["UserBudgetLimitReached"], events
        assert errors[0]["retryable"] is False
        # No agent-model call for the refused turn (the title helper is a separate, tenant-funded call).
        assert [entry for entry in provider_requests(provider, token) if entry["api"] == "responses"] == []
        refused = accepted_conversation(events)
        api.delete(f"/conversations/{refused}", headers=user)
    finally:
        api.put("/admin/budget/users", json={"user_id": user_id, "user_cap_usd": None, "reason": "stack e2e restore"})
        current = api.get("/admin/budget").json()
        restored = api.put(
            "/admin/budget",
            json={
                "tenant_cap_usd": original_cap,
                "expected_lock_version": current["policy_lock_version"],
                "reason": "stack e2e restore",
            },
        )
        assert restored.status_code == 200, restored.text

    assert api.get("/admin/budget", headers=non_admin()).status_code == 403
    denied = api.put("/admin/budget/users", json={"user_id": user_id, "user_cap_usd": 5}, headers=non_admin())
    assert denied.status_code == 403, denied.text
