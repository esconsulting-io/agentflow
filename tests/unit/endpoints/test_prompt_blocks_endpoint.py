from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError

from agentflow_core.app.api_errors import ApiError, api_error_handler
import agentflow_core.app.endpoints.prompt_blocks as prompt_blocks_endpoint
from agentflow_core.app.endpoints.prompt_blocks import (
    PromptBlockCreateRequest,
    PromptBlockPreviewRequest,
    PromptBlockPreviewResponse,
    PromptBlockUpdateRequest,
    create_prompt_block,
    delete_prompt_block,
    get_prompt_block,
    list_prompt_blocks,
    preview_prompt_block,
    revert_prompt_block_override,
    update_prompt_block,
)
from agentflow_core.database.base import PromptBlockData
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.prompts.block_registry import prompt_block, static_block
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.prompt_blocks import prompt_block_row

pytestmark = pytest.mark.usefixtures("isolated_prompt_block_registry")


@pytest.mark.parametrize("method,suffix,status", [("DELETE", "", 204), ("POST", "/revert", 409)])
@pytest.mark.parametrize("revision", ["1", "0", "true", "1.5", "01"])
async def test_prompt_block_revision_query_accepts_sdk_integer_text_and_rejects_malformed_values(
    fake_db, monkeypatch, method, suffix, status, revision
):
    fake_db.rows["qa_unused"] = _make_prompt_block(name="qa_unused")
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(prompt_blocks_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[prompt_blocks_endpoint._require_scoped_prompt_block_admin] = _user
    monkeypatch.setattr(prompt_blocks_endpoint, "invalidate_prompt_block_cache", lambda *_args, **_kwargs: 0)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, f"/api/v1/prompt-blocks/qa_unused{suffix}?expected_revision={revision}")
    assert response.status_code == (status if revision == "1" else 422), response.text
    if revision != "1":
        assert "qa_unused" in fake_db.rows


@asynccontextmanager
async def _no_op_transaction():
    """A fake session's ``begin()``: the owned transaction write_scope opens."""
    yield


class _FakePromptBlockDB:
    def __init__(self):
        self.rows: dict[str, PromptBlockData] = {}
        self.missing_agent_names: set[str] = set()
        self.integrity_error_names: set[str] = set()

    @asynccontextmanager
    async def async_session_factory(self):
        # These tests own request validation; PG history tests own transaction behavior.
        yield SimpleNamespace(commit=AsyncMock(), begin=_no_op_transaction)

    async def list_agent_identities(self, *, session=None):
        return [("qa-agent-id", "ChatCreatedAgent"), ("main-id", "MainAgent"), ("council-id", "ModelCouncilAgent")]

    async def list_prompt_blocks(
        self, agent_name: str | None = None, *, include_body: bool = True
    ) -> list[PromptBlockData]:
        rows = [row if include_body else row.model_copy(update={"body": None}) for row in self.rows.values()]
        if agent_name is None:
            return rows
        return [row for row in rows if not row.agents or agent_name in row.agents]

    async def get_prompt_block(
        self, name: str, *, owner_agent_id: str | None = None, session=None, for_update=False
    ) -> PromptBlockData | None:
        row = self.rows.get(name)
        return row if row is not None and row.owner_agent_id == owner_agent_id else None

    async def get_agent_by_name(self, name: str) -> SimpleNamespace | None:
        if name in self.missing_agent_names:
            return None
        return SimpleNamespace(
            id=f"agent-{name}",
            name=name,
            role="agent" if name == "MainAgent" else "sub_agent",
            memory_policy=MemoryPolicy(),
        )

    async def create_prompt_block(self, **kwargs: Any) -> PromptBlockData:
        if kwargs["name"] in self.integrity_error_names:
            raise IntegrityError("INSERT INTO prompt_blocks", {}, Exception("duplicate prompt block"))
        row = _make_prompt_block(
            name=kwargs["name"],
            description=kwargs["description"],
            message=kwargs["message"],
            type=kwargs["block_type"],
            mode=kwargs["mode"],
            scope=kwargs["scope"],
            tags=kwargs["tags"],
            order=kwargs["order"],
            ttl=kwargs["ttl"],
            agents=kwargs["agents"],
            body=kwargs["body"],
            available=kwargs["available"],
            created_by_user_id=kwargs["created_by_user_id"],
        )
        row = row.model_copy(update={"owner_scope": kwargs.get("owner_scope")})
        self.rows[row.name] = row
        return row

    async def update_prompt_block(
        self,
        name: str,
        updates: dict[str, Any],
        **_kwargs: Any,
    ) -> PromptBlockData | None:
        row = self.rows.get(name)
        if row is None:
            return None
        data = row.model_dump()
        data.update(updates)
        data["revision"] = row.revision + 1
        if "block_type" in data:
            data["type"] = data.pop("block_type")
        self.rows[name] = PromptBlockData(**data)
        return self.rows[name]

    async def delete_prompt_block(self, name: str, **_kwargs: Any) -> bool:
        return self.rows.pop(name, None) is not None


def _make_prompt_block(
    *,
    name: str,
    description: str = "",
    message: str = "system",
    type: str = "static",
    mode: str = "cached",
    scope: str = "conversation",
    tags: list[str] | None = None,
    order: int | None = None,
    ttl: int | None = None,
    agents: list[str] | None = None,
    body: str | None = "body",
    available: bool = True,
    created_by_user_id: str | None = "user-1",
) -> PromptBlockData:
    return prompt_block_row(
        name,
        type=type,
        id=f"id-{name}",
        description=description,
        message=message,
        mode=mode,
        scope=scope,
        tags=tags or [],
        order=order,
        ttl=ttl,
        agents=agents or [],
        body=body,
        available=available,
        created_by_user_id=created_by_user_id,
        created_at=datetime(2026, 5, 1),
        updated_at=datetime(2026, 5, 1),
    )


@pytest.fixture
def fake_db(monkeypatch):
    db = _FakePromptBlockDB()

    async def _get_database():
        return db

    monkeypatch.setattr(prompt_blocks_endpoint, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(prompt_blocks_endpoint, "get_database", _get_database)
    monkeypatch.setattr(prompt_blocks_endpoint, "PromptStore", lambda db: db)
    monkeypatch.setattr(prompt_blocks_endpoint, "record_catalog_mutation", AsyncMock())

    async def _noop(**_kwargs):
        return None

    monkeypatch.setattr(prompt_blocks_endpoint, "set_request_tool_context", _noop)
    runtime_agent = SimpleNamespace(resolve_selected_tool_names=lambda *_args, **_kwargs: {"start_goal"})
    monkeypatch.setattr(prompt_blocks_endpoint, "get_agent_by_id", AsyncMock(return_value=runtime_agent))
    monkeypatch.setattr(
        prompt_blocks_endpoint,
        "load_run_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": True}),
    )
    return db


def _user(*, admin: bool = True):
    """Build a stand-in principal with token-owned admin authorization."""
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|prompt-block-user"),
        tenant_name="tenant-a",
        principal_type="user",
        token_scopes=["agentflow:admin"] if admin else [],
    )


async def test_prompt_block_admin_guard_rejects_non_admin_user():
    from agentflow_core.app.middleware.auth import get_current_principal

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(prompt_blocks_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_principal] = lambda: _user(admin=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/v1/prompt-blocks", json={"name": "account_guidance", "body": "x"})

    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "Tenant admin permission required."


async def test_create_static_prompt_block_uses_body(fake_db):
    request = PromptBlockCreateRequest(
        name="account_guidance",
        description="Guidance for accounts.",
        body="Prioritize renewal risk.",
        tags=["crm", "guidance"],
    )

    result = await create_prompt_block(request, current_user=_user())

    assert result.name == "account_guidance"
    assert result.type == "static"
    assert result.body == "Prioritize renewal risk."
    assert fake_db.rows["account_guidance"].body == "Prioritize renewal risk."


async def test_prompt_block_mutation_invalidates_output_cache(fake_db, monkeypatch):
    calls: list[tuple[Any, ...]] = []

    def invalidate_output(block_name: str, *, tenant_id: str | None = None) -> int:
        calls.append(("output", block_name, tenant_id))
        return 0

    monkeypatch.setattr(prompt_blocks_endpoint, "invalidate_prompt_block_cache", invalidate_output)

    result = await create_prompt_block(
        PromptBlockCreateRequest(name="account_guidance", body="Prioritize renewal risk."),
        current_user=_user(),
    )

    assert result.name == "account_guidance"
    assert calls == [("output", "account_guidance", "tenant-a")]


async def test_create_static_prompt_block_duplicate_uses_stable_error_code(fake_db):
    fake_db.rows["account_guidance"] = _make_prompt_block(name="account_guidance")

    with pytest.raises(ApiError) as exc:
        await create_prompt_block(
            PromptBlockCreateRequest(name="account_guidance", body="Replacement."),
            current_user=_user(),
        )

    assert exc.value.status_code == 409
    assert exc.value.code == "prompt_block_already_exists"


async def test_create_static_prompt_block_integrity_error_uses_stable_error_code(fake_db):
    fake_db.integrity_error_names.add("account_guidance")

    with pytest.raises(ApiError) as exc:
        await create_prompt_block(
            PromptBlockCreateRequest(name="account_guidance", body="Replacement."),
            current_user=_user(),
        )

    assert exc.value.status_code == 409
    assert exc.value.code == "prompt_block_already_exists"


async def test_create_code_managed_static_prompt_block_creates_tenant_override(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    request = PromptBlockCreateRequest(
        name="tenant_role",
        description="Tenant role override.",
        body="Tenant-specific role.",
    )

    result = await create_prompt_block(request, current_user=_user())

    assert result.name == "tenant_role"
    assert result.body == "Tenant-specific role."
    assert fake_db.rows["tenant_role"].body == "Tenant-specific role."


async def test_agent_owned_override_of_code_block_reports_its_owner(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = prompt_block_row(
        "tenant_role", owner_agent_id="agent-1", body="Agent role.", description="Agent role"
    )

    detail = await get_prompt_block("tenant_role", current_user=_user(), owner_agent_id="agent-1")

    assert detail.source == "system"
    assert detail.owner_agent_id == "agent-1"
    assert detail.body == "Agent role."


async def test_create_code_managed_static_prompt_block_defaults_to_registry_metadata(fake_db):
    static_block(
        "tenant_role",
        "Code default role.",
        agents=["MainAgent"],
        description="Code role",
        order=20,
    )
    request = PromptBlockCreateRequest(
        name="tenant_role",
        body="Tenant-specific role.",
    )

    result = await create_prompt_block(request, current_user=_user())

    assert result.description == "Code role"
    assert result.agents == ["MainAgent"]
    assert result.order == 20
    assert result.body == "Tenant-specific role."


async def test_list_prompt_blocks_merges_dynamic_metadata_override(fake_db):
    @prompt_block(name="dynamic_context", agents=["MainAgent"])
    async def dynamic_context() -> str:
        return "runtime body"

    fake_db.rows["dynamic_context"] = _make_prompt_block(
        name="dynamic_context",
        type="dynamic",
        body=None,
        available=False,
        order=5,
        tags=["memory"],
    )

    result = await list_prompt_blocks(current_user=_user())
    block = next(item for item in result if item.name == "dynamic_context")

    assert block.type == "dynamic"
    assert block.available is False
    assert block.order == 5
    assert block.tags == ["memory"]
    assert "body" not in block


async def test_update_dynamic_prompt_block_accepts_body_override(fake_db):
    @prompt_block(name="dynamic_context", agents=["MainAgent"])
    async def dynamic_context() -> str:
        return "runtime body"

    result = await update_prompt_block(
        "dynamic_context",
        PromptBlockUpdateRequest(body="Tenant override", expected_revision=1),
        current_user=_user(),
    )

    assert result.type == "dynamic"
    assert result.body == "Tenant override"
    assert fake_db.rows["dynamic_context"].type == "dynamic"
    assert fake_db.rows["dynamic_context"].body == "Tenant override"


async def test_update_dynamic_prompt_block_creates_metadata_override(fake_db):
    @prompt_block(name="dynamic_context", agents=["MainAgent"])
    async def dynamic_context() -> str:
        return "runtime body"

    result = await update_prompt_block(
        "dynamic_context",
        PromptBlockUpdateRequest(available=False, order=15, tags=["entity", "evidence"], expected_revision=1),
        current_user=_user(),
    )

    assert result.available is False
    assert result.order == 15
    assert result.tags == ["entity", "evidence"]
    assert fake_db.rows["dynamic_context"].type == "dynamic"
    assert fake_db.rows["dynamic_context"].body is None


def test_prompt_block_update_rejects_malformed_agent_targets():
    with pytest.raises(ValidationError, match="agent name at index 0 cannot contain leading or trailing whitespace"):
        PromptBlockUpdateRequest(agents=[" MainAgent "])

    with pytest.raises(ValidationError, match="duplicate agent name 'MainAgent'"):
        PromptBlockUpdateRequest(agents=["MainAgent", "MainAgent"])

    with pytest.raises(ValidationError, match="agent alias 'all_agents' is not supported"):
        PromptBlockUpdateRequest(agents=["all_agents"])

    with pytest.raises(ValidationError, match="agent alias 'all_sub_agents' is not supported"):
        PromptBlockUpdateRequest(agents=["all_sub_agents"])

    with pytest.raises(ValidationError, match="agent alias 'root_agent' is not supported"):
        PromptBlockUpdateRequest(agents=["root_agent"])


def test_prompt_block_update_accepts_registered_agent_names():
    request = PromptBlockUpdateRequest(agents=["MainAgent", "ModelCouncilAgent"])

    assert request.agents == ["MainAgent", "ModelCouncilAgent"]


def test_prompt_block_update_accepts_empty_agents_for_all_agent_targeting():
    request = PromptBlockUpdateRequest(agents=[])

    assert request.agents == []


def test_prompt_block_create_omits_agents_for_global_targeting():
    request = PromptBlockCreateRequest(name="tenant_block", body="Tenant block.")

    assert request.agents is None


async def test_create_prompt_block_omitted_agents_persists_global_target(fake_db):
    result = await create_prompt_block(
        PromptBlockCreateRequest(name="global_guidance", body="Global guidance."),
        current_user=_user(),
    )

    main_agent_rows = await fake_db.list_prompt_blocks("MainAgent")

    assert result.agents == []
    assert fake_db.rows["global_guidance"].agents == []
    assert [row.name for row in main_agent_rows] == ["global_guidance"]


def test_prompt_block_create_rejects_explicit_empty_agent_targets():
    with pytest.raises(ValidationError, match="agents=\\[\\]"):
        PromptBlockCreateRequest(name="tenant_block", body="Tenant block.", agents=[])

    with pytest.raises(ValidationError, match="agents cannot be null"):
        PromptBlockCreateRequest(name="tenant_block", body="Tenant block.", agents=None)


def test_prompt_block_tags_validate_exact_input():
    request = PromptBlockUpdateRequest(tags=["evidence", "reminder"])

    assert request.tags == ["evidence", "reminder"]

    with pytest.raises(ValidationError, match="cannot contain leading or trailing whitespace"):
        PromptBlockCreateRequest(name="tenant_block", body="Tenant block.", tags=[" evidence "])

    with pytest.raises(ValidationError, match="cannot be blank"):
        PromptBlockCreateRequest(name="tenant_block", body="Tenant block.", tags=[""])

    with pytest.raises(ValidationError, match="duplicate prompt block tag 'evidence'"):
        PromptBlockUpdateRequest(tags=["evidence", "evidence"])


async def test_update_dynamic_prompt_block_type_only_is_noop(fake_db):
    @prompt_block(name="dynamic_context", agents=["MainAgent"])
    async def dynamic_context() -> str:
        return "runtime body"

    result = await update_prompt_block(
        "dynamic_context",
        PromptBlockUpdateRequest(type="dynamic"),
        current_user=_user(),
    )

    assert result.name == "dynamic_context"
    assert "dynamic_context" not in fake_db.rows


async def test_get_static_db_prompt_block_includes_body(fake_db):
    fake_db.rows["account_guidance"] = _make_prompt_block(
        name="account_guidance",
        body="Prioritize renewal risk.",
    )

    result = await get_prompt_block("account_guidance", current_user=_user())

    assert result.name == "account_guidance"
    assert result.body == "Prioritize renewal risk."


async def test_get_code_managed_static_prompt_block_uses_tenant_override_body(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(
        name="tenant_role",
        body="Tenant-specific role.",
    )

    result = await get_prompt_block("tenant_role", current_user=_user())

    assert result.name == "tenant_role"
    assert result.body == "Tenant-specific role."
    assert result.description == ""


async def test_update_code_managed_static_prompt_block_updates_tenant_override(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(
        name="tenant_role",
        body="Initial tenant role.",
    )

    result = await update_prompt_block(
        "tenant_role",
        PromptBlockUpdateRequest(body="Updated tenant role.", expected_revision=1),
        current_user=_user(),
    )

    assert result.body == "Updated tenant role."
    assert fake_db.rows["tenant_role"].body == "Updated tenant role."


async def test_update_code_managed_static_prompt_block_creates_metadata_override(fake_db):
    static_block("tenant_role", "Code default role.", description="Role", agents=["MainAgent"])

    result = await update_prompt_block(
        "tenant_role",
        PromptBlockUpdateRequest(available=False, expected_revision=1),
        current_user=_user(),
    )

    assert result.available is False
    assert result.body == "Code default role."
    assert fake_db.rows["tenant_role"].type == "static"
    assert fake_db.rows["tenant_role"].body == "Code default role."
    assert fake_db.rows["tenant_role"].agents == ["MainAgent"]


async def test_update_prompt_block_scope_defaults_message_and_mode_together(fake_db):
    fake_db.rows["tenant_block"] = _make_prompt_block(
        name="tenant_block",
        message="system",
        mode="cached",
        scope="conversation",
    )

    result = await update_prompt_block(
        "tenant_block",
        PromptBlockUpdateRequest(scope="turn", expected_revision=1),
        current_user=_user(),
    )

    assert result.scope == "turn"
    assert result.message == "user"
    assert result.mode == "real_time"
    assert fake_db.rows["tenant_block"].scope == "turn"
    assert fake_db.rows["tenant_block"].message == "user"
    assert fake_db.rows["tenant_block"].mode == "real_time"


async def test_update_prompt_block_invalid_resolved_metadata_returns_400(fake_db):
    fake_db.rows["tenant_block"] = _make_prompt_block(
        name="tenant_block",
        message="user",
        mode="real_time",
        scope="turn",
    )

    with pytest.raises(ApiError) as exc:
        await update_prompt_block(
            "tenant_block",
            PromptBlockUpdateRequest(message="system", expected_revision=1),
            current_user=_user(),
        )

    assert exc.value.status_code == 422
    assert "prompt block message must be 'user' when scope is 'turn' for block 'tenant_block'" in exc.value.message


async def test_delete_code_managed_static_prompt_block_deletes_tenant_override(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(
        name="tenant_role",
        body="Tenant-specific role.",
    )

    result = await delete_prompt_block("tenant_role", expected_revision=1, current_user=_user())

    assert result.status_code == 204
    assert "tenant_role" not in fake_db.rows


async def test_revert_prompt_block_override_restores_valid_snapshot(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(
        name="tenant_role",
        body="Current tenant role.",
    ).model_copy(
        update={
            "previous": {
                "description": "Previous role",
                "message": "system",
                "type": "static",
                "mode": "cached",
                "scope": "conversation",
                "tags": ["core"],
                "order": 20,
                "ttl": None,
                "agents": ["MainAgent"],
                "body": "Previous tenant role.",
                "available": True,
            }
        }
    )

    result = await revert_prompt_block_override("tenant_role", expected_revision=1, current_user=_user())

    assert result.description == "Previous role"
    assert result.body == "Previous tenant role."
    assert fake_db.rows["tenant_role"].agents == ["MainAgent"]


async def test_revert_prompt_block_override_restores_all_agent_snapshot(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(
        name="tenant_role",
        body="Current tenant role.",
        agents=["MainAgent"],
    ).model_copy(
        update={
            "previous": {
                "description": "Previous role",
                "message": "system",
                "type": "static",
                "mode": "cached",
                "scope": "conversation",
                "tags": ["core"],
                "order": 20,
                "ttl": None,
                "agents": [],
                "body": "Previous tenant role.",
                "available": True,
            }
        }
    )

    result = await revert_prompt_block_override("tenant_role", expected_revision=1, current_user=_user())

    assert result.agents == []
    assert fake_db.rows["tenant_role"].agents == []


async def test_revert_prompt_block_override_rejects_malformed_snapshot(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(
        name="tenant_role",
        body="Current tenant role.",
    ).model_copy(
        update={
            "previous": {
                "description": "Previous role",
                "message": "system",
                "type": "static",
                "mode": "cached",
                "scope": "conversation",
                "tags": ["core"],
                "order": 20,
                "ttl": None,
                "agents": [" MainAgent "],
                "body": "Previous tenant role.",
                "available": True,
            }
        }
    )

    with pytest.raises(ApiError) as exc:
        await revert_prompt_block_override("tenant_role", expected_revision=1, current_user=_user())

    assert exc.value.status_code == 409
    assert exc.value.code == "prompt_block_snapshot_malformed"


async def test_revert_prompt_block_override_rejects_non_object_snapshot(fake_db):
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(
        name="tenant_role",
        body="Current tenant role.",
    ).model_copy(update={"previous": "old_body"})

    with pytest.raises(ApiError) as exc:
        await revert_prompt_block_override("tenant_role", expected_revision=1, current_user=_user())

    assert exc.value.status_code == 409
    assert exc.value.code == "prompt_block_snapshot_missing"


async def test_preview_dynamic_prompt_block_uses_override_without_treating_it_as_static(fake_db, monkeypatch):
    monkeypatch.setattr("agentflow_core.app.endpoints.prompt_blocks.AgentDefinitionStore", lambda db: db)

    @prompt_block(name="dynamic_context", agents=["MainAgent"])
    async def dynamic_context() -> str:
        return "runtime body"

    fake_db.rows["dynamic_context"] = _make_prompt_block(
        name="dynamic_context",
        type="dynamic",
        body=None,
        available=True,
    )

    result = await preview_prompt_block(
        "dynamic_context",
        PromptBlockPreviewRequest(agent_name="MainAgent"),
        current_user=_user(),
        credentials=None,
    )

    assert result.status == "ok"
    assert result.wrapped == "<dynamic_context>\nruntime body\n</dynamic_context>"


async def test_preview_static_prompt_block_does_not_expose_validation_exception(fake_db, monkeypatch):
    monkeypatch.setattr("agentflow_core.app.endpoints.prompt_blocks.AgentDefinitionStore", lambda db: db)
    static_block("tenant_role", "Code default role.", description="Role")
    fake_db.rows["tenant_role"] = _make_prompt_block(name="tenant_role", body="Tenant role.")
    secret = "password=caller-controlled-diagnostic"
    monkeypatch.setattr(prompt_blocks_endpoint, "wrap_prompt_block", Mock(side_effect=ValueError(secret)))

    result = await preview_prompt_block(
        "tenant_role",
        PromptBlockPreviewRequest(agent_name="MainAgent"),
        current_user=_user(),
        credentials=None,
    )

    assert result == PromptBlockPreviewResponse(
        id="tenant_role", status="error", error="Prompt block content is invalid", wrapped=""
    )
    assert secret not in result.error


def test_preview_prompt_block_request_rejects_blank_agent_name():
    with pytest.raises(ValidationError, match="agent_name cannot be blank"):
        PromptBlockPreviewRequest(agent_name=" ")


def test_preview_prompt_block_request_rejects_whitespace_repair():
    with pytest.raises(ValidationError, match="agent_name cannot contain leading or trailing whitespace"):
        PromptBlockPreviewRequest(agent_name=" MainAgent ")


async def test_preview_prompt_block_rejects_unknown_agent(fake_db, monkeypatch):
    monkeypatch.setattr("agentflow_core.app.endpoints.prompt_blocks.AgentDefinitionStore", lambda db: db)
    fake_db.missing_agent_names.add("MissingAgent")

    with pytest.raises(ApiError) as exc:
        await preview_prompt_block(
            "dynamic_context",
            PromptBlockPreviewRequest(agent_name="MissingAgent"),
            current_user=_user(),
            credentials=None,
        )

    assert exc.value.status_code == 404
    assert exc.value.code == "agent_not_found"


async def test_preview_dynamic_prompt_block_binds_agent_context(fake_db, monkeypatch):
    monkeypatch.setattr("agentflow_core.app.endpoints.prompt_blocks.AgentDefinitionStore", lambda db: db)
    from agentflow_core.context.tool_context import clear_context
    from agentflow_core.observability.usage_context import get_agent_id, get_agent_name

    @prompt_block(name="dynamic_context", agents=["MainAgent"])
    async def dynamic_context() -> str:
        return f"agent_id={get_agent_id()} agent_name={get_agent_name()}"

    clear_context()
    try:
        result = await preview_prompt_block(
            "dynamic_context",
            PromptBlockPreviewRequest(agent_name="MainAgent"),
            current_user=_user(),
            credentials=None,
        )
    finally:
        clear_context()

    assert result.status == "ok"
    assert result.wrapped == "<dynamic_context>\nagent_id=agent-MainAgent agent_name=MainAgent\n</dynamic_context>"


async def test_delete_dynamic_prompt_block_removes_metadata_override(fake_db):
    @prompt_block(name="dynamic_context", agents=["MainAgent"])
    async def dynamic_context() -> str:
        return "runtime body"

    fake_db.rows["dynamic_context"] = _make_prompt_block(
        name="dynamic_context",
        type="dynamic",
        body=None,
    )

    result = await delete_prompt_block("dynamic_context", expected_revision=1, current_user=_user())

    assert result.status_code == 204
    assert "dynamic_context" not in fake_db.rows


async def test_update_static_prompt_block_rejects_null_body(fake_db):
    fake_db.rows["account_guidance"] = _make_prompt_block(name="account_guidance")

    with pytest.raises(ApiError) as exc:
        await update_prompt_block(
            "account_guidance",
            PromptBlockUpdateRequest(body=None, expected_revision=1),
            current_user=_user(),
        )

    assert exc.value.status_code == 422
    assert "require body content" in exc.value.message


async def test_update_orphaned_dynamic_prompt_block_rejected(fake_db):
    fake_db.rows["old_dynamic_context"] = _make_prompt_block(
        name="old_dynamic_context",
        type="dynamic",
        body=None,
    )

    with pytest.raises(ApiError) as exc:
        await update_prompt_block(
            "old_dynamic_context",
            PromptBlockUpdateRequest(available=False, expected_revision=1),
            current_user=_user(),
        )

    assert exc.value.status_code == 422
    assert "local code registration" in exc.value.message


async def test_scoped_library_denies_sibling_reads_and_inherited_writes(fake_db):
    owner = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
    row = _make_prompt_block(name="scoped_custom").model_copy(update={"owner_scope": owner})
    fake_db.rows[row.name] = row
    account = _user().model_copy(
        update={
            "runtime_provider": "test",
            "runtime_scope_path": (
                {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                {"provider": "test", "scopeType": "hq", "scopeId": "hq-a"},
                {"provider": "test", "scopeType": "account", "scopeId": "account-a"},
            ),
        }
    )
    sibling = _user().model_copy(
        update={
            "runtime_provider": "test",
            "runtime_scope_path": (
                {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                {"provider": "test", "scopeType": "hq", "scopeId": "hq-b"},
            ),
        }
    )
    assert (await get_prompt_block(row.name, current_user=account)).body == "body"
    with pytest.raises(ApiError) as hidden:
        await get_prompt_block(row.name, current_user=sibling)
    assert hidden.value.status_code == 404
    names = {block.name for block in await list_prompt_blocks(current_user=sibling)}
    assert row.name not in names
    with pytest.raises(ApiError) as forbidden:
        await update_prompt_block(
            row.name, PromptBlockUpdateRequest(body="changed", expected_revision=1), current_user=account
        )
    assert forbidden.value.status_code == 403
    with pytest.raises(ApiError) as forbidden_delete:
        await delete_prompt_block(row.name, expected_revision=1, current_user=account)
    assert forbidden_delete.value.status_code == 403
    assert fake_db.rows[row.name].body == "body"


async def test_creation_uses_authenticated_selected_scope(fake_db):
    owner = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
    user = _user().model_copy(
        update={
            "runtime_provider": "test",
            "runtime_scope_path": (
                {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                {"provider": "test", "scopeType": "hq", "scopeId": "hq-a"},
            ),
        }
    )
    result = await create_prompt_block(PromptBlockCreateRequest(name="hq_custom", body="HQ rules"), current_user=user)
    assert result.owner_scope == owner
    assert fake_db.rows["hq_custom"].owner_scope == owner


async def test_prompt_targets_accept_tenant_created_agent_and_reject_unknown(fake_db):
    created = await create_prompt_block(
        PromptBlockCreateRequest(name="chat_created_target", body="Original.", agents=["ChatCreatedAgent"]),
        current_user=_user(),
    )
    assert created.agents == ["ChatCreatedAgent"]
    updated = await update_prompt_block(
        "chat_created_target",
        PromptBlockUpdateRequest(body="Edited.", agents=["ChatCreatedAgent"], expected_revision=created.revision),
        current_user=_user(),
    )
    assert updated.body == "Edited."
    assert updated.agents == ["ChatCreatedAgent"]
    with pytest.raises(ApiError, match="unknown agent name"):
        await create_prompt_block(
            PromptBlockCreateRequest(name="invalid_target", body="Never saved.", agents=["UnknownAgent"]),
            current_user=_user(),
        )
    assert "invalid_target" not in fake_db.rows


async def test_list_prompt_blocks_returns_at_most_limit_in_prompt_order_and_rejects_limit_over_the_cap(fake_db):
    for order, name in enumerate(("qa_first", "qa_second", "qa_third"), start=1):
        fake_db.rows[name] = _make_prompt_block(name=name, order=order)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(prompt_blocks_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[prompt_blocks_endpoint._require_scoped_prompt_block_admin] = _user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        everything = await client.get("/api/v1/prompt-blocks")
        page = await client.get("/api/v1/prompt-blocks?limit=2")
        over_cap = await client.get(f"/api/v1/prompt-blocks?limit={prompt_blocks_endpoint.PROMPT_BLOCK_LIST_LIMIT + 1}")

    assert everything.status_code == 200, everything.text
    assert len(everything.json()) >= 3
    assert page.status_code == 200, page.text
    assert [block["name"] for block in page.json()] == [block["name"] for block in everything.json()[:2]]
    assert over_cap.status_code == 422
