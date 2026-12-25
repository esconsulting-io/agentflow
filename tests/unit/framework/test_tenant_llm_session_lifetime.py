from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentflow_core.llm.model_registry import get_default_enabled_model_ids
from agentflow_core.llm.providers.bedrock_access import (
    BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
    BEDROCK_AUTH_MODE_KEY,
    BEDROCK_REGION_KEY,
    BedrockCredentialPayload,
    BedrockDiscoveredModel,
    BedrockModelDiscoveryError,
)
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.tenant_models.model_settings import SUPPORTED_EMBEDDING_MODEL_IDS, _TenantModelPolicyState
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from tests.fixtures.tenant_model_policy import helper_assignments, use_platform_provider_keys

_BEDROCK_MODEL_ID = "bedrock/anthropic.claude-sonnet-5-5"
_BEDROCK_PROFILE_ID = "bedrock/us.anthropic.claude-sonnet-4-6"


class _Result:
    def __init__(self, config: SimpleNamespace) -> None:
        self._config = config

    def scalar_one_or_none(self) -> SimpleNamespace:
        return self._config


class _Session:
    def __init__(self, config: SimpleNamespace) -> None:
        self._config = config
        self.closed = False
        self.committed = False

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_args: object) -> None:
        self.closed = True

    async def execute(self, *_args: object, **_kwargs: object) -> _Result:
        return _Result(self._config)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    @contextlib.asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        # An owned write_scope transaction commits only when its block exits cleanly.
        yield
        await self.commit()

    async def refresh(self, _config: SimpleNamespace) -> None:
        return None


class _Database:
    def __init__(self, sessions: list[_Session]) -> None:
        self._sessions = iter(sessions)
        self.sessions_opened = 0

    def async_session_factory(self) -> _Session:
        self.sessions_opened += 1
        return next(self._sessions)


def _bedrock_config() -> SimpleNamespace:
    return SimpleNamespace(
        uuid="0d4d80de-bbe5-4276-8ff3-56e9de19096e",
        provider="bedrock",
        encrypted_api_key="encrypted-bedrock-credentials",
        model_preferences={
            BEDROCK_AUTH_MODE_KEY: BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
            BEDROCK_REGION_KEY: "us-west-2",
        },
        allowed_models=[],
        pricing_authorization="standard_list",
        updated_by_user_id=None,
    )


def _platform_policy_state() -> _TenantModelPolicyState:
    return _TenantModelPolicyState(
        mode="platform",
        disabled_providers=frozenset(),
        enabled_models=frozenset(),
        disabled_models=frozenset(),
    )


def _stub_policy_query(service: TenantLLMService, rows: list[tuple[object, ...]]) -> MagicMock:
    result = MagicMock()
    result.all.return_value = rows
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    return session


def _stub_policy_write(
    service: TenantLLMService,
    *,
    enabled_models: frozenset[str],
) -> MagicMock:
    configurations = MagicMock()
    configurations.scalars.return_value.all.return_value = []
    session = MagicMock()
    session.execute = AsyncMock(return_value=configurations)
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    @contextlib.asynccontextmanager
    async def begin():
        # An owned write_scope transaction commits only when its block exits cleanly.
        yield
        await session.commit()

    session.begin = begin
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._lock_model_policy_state_in_session = AsyncMock(
        return_value=_TenantModelPolicyState(
            mode="platform",
            disabled_providers=frozenset(),
            enabled_models=enabled_models,
            disabled_models=frozenset(),
        )
    )
    return session


async def test_policy_state_lock_uses_singleton_row_for_update() -> None:
    service = TenantLLMService()
    session = SimpleNamespace(execute=AsyncMock())
    locked_result = MagicMock()
    selected_model = "openrouter/example/new-model"
    non_chat_restriction = "openai/text-embedding-3-large"
    locked_result.one.return_value = (
        "byo",
        ["anthropic"],
        [selected_model],
        [non_chat_restriction],
        [SUPPORTED_EMBEDDING_MODEL_IDS[0]],
    )
    session.execute.side_effect = [MagicMock(), locked_result]

    state = await service._lock_model_policy_state_in_session(session)

    assert state == _TenantModelPolicyState(
        mode="byo",
        disabled_providers=frozenset({"anthropic"}),
        enabled_models=frozenset({selected_model}),
        disabled_models=frozenset({non_chat_restriction}),
    )
    insert_sql = str(session.execute.await_args_list[0].args[0])
    lock_sql = str(session.execute.await_args_list[1].args[0])
    assert "ON CONFLICT (id) DO NOTHING" in insert_sql
    assert "FOR UPDATE" in lock_sql


async def test_model_policy_rejects_missing_tenant_config_row() -> None:
    service = TenantLLMService()
    session = _stub_policy_query(service, [])

    with pytest.raises(ValueError, match="Tenant LLM policy row is missing"):
        await service.get_model_policy("tenant-a")

    session.execute.assert_awaited_once()


async def test_model_policy_snapshot_uses_exact_persisted_selection_in_one_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    service = TenantLLMService()
    selected_model = "openrouter/example/new-model"
    non_chat_restriction = "openai/text-embedding-3-large"
    platform_configs = [SimpleNamespace(key_source="platform"), SimpleNamespace(key_source="platform")]
    session = _stub_policy_query(
        service,
        [
            (
                "platform",
                [],
                [selected_model],
                [non_chat_restriction],
                [SUPPORTED_EMBEDDING_MODEL_IDS[0]],
                helper_assignments("openai/gpt-5.4-mini"),
                "openai/gpt-5.4",
                "gemini/gemini-3.1-flash-image",
                ["openai/gpt-5.4", "anthropic/claude-opus-4-6"],
                None,
                config,
            )
            for config in platform_configs
        ],
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.enabled_models == frozenset({selected_model})
    assert policy.disabled_models == frozenset({non_chat_restriction})
    assert policy.default_model == "openai/gpt-5.4"
    assert policy.default_image_generation_model == "gemini/gemini-3.1-flash-image"
    assert policy.default_council_models == ("openai/gpt-5.4", "anthropic/claude-opus-4-6")
    session.execute.assert_awaited_once()


async def test_model_policy_snapshot_rejects_persisted_chat_deny_list() -> None:
    service = TenantLLMService()
    _stub_policy_query(
        service,
        [
            (
                "platform",
                [],
                ["openai/gpt-5.4-mini"],
                ["openai/gpt-5.4"],
                [SUPPORTED_EMBEDDING_MODEL_IDS[0]],
                helper_assignments("openai/gpt-5.4-mini"),
                None,
                None,
                [],
                None,
            )
        ],
    )

    with pytest.raises(ValueError, match="non-chat models only"):
        await service.get_model_policy("tenant-a")


async def test_model_policy_snapshot_rejects_invalid_persisted_key_mode() -> None:
    service = TenantLLMService()
    _stub_policy_query(
        service,
        [
            (
                "unexpected",
                [],
                [],
                [],
                [SUPPORTED_EMBEDDING_MODEL_IDS[0]],
                helper_assignments("openai/gpt-5.4-mini"),
                None,
                None,
                [],
                None,
            )
        ],
    )

    with pytest.raises(ValueError, match="Invalid persisted LLM key mode"):
        await service.get_model_policy("tenant-a")


async def test_platform_availability_write_removes_omitted_unavailable_model() -> None:
    service = TenantLLMService()
    selected_model = "anthropic/claude-haiku-4-5-20251001"
    unavailable_model = "openrouter/provider/retired-model"
    non_chat_restriction = "openai/text-embedding-3-large"
    session = MagicMock()
    agent_result = MagicMock()
    agent_result.all.return_value = []
    # No workspace default council model or default image model is removed by these writes.
    agent_result.one.return_value = ([], None, None)
    session.execute = AsyncMock(return_value=agent_result)
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    @contextlib.asynccontextmanager
    async def begin():
        # An owned write_scope transaction commits only when its block exits cleanly.
        yield
        await session.commit()

    session.begin = begin
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._lock_model_policy_state_in_session = AsyncMock(
        return_value=_TenantModelPolicyState(
            mode="platform",
            disabled_providers=frozenset(),
            enabled_models=frozenset({*get_default_enabled_model_ids(), unavailable_model}),
            disabled_models=frozenset({non_chat_restriction}),
        )
    )
    service.get_model_policy = AsyncMock()

    await service.set_model_availability(
        "tenant-a",
        disabled_providers=[],
        enabled_models=[selected_model],
        updated_by="auth0|user",
    )

    persisted = session.execute.await_args.args[1]
    assert json.loads(persisted["enabled_models"]) == [selected_model]
    assert json.loads(persisted["disabled_models"]) == [non_chat_restriction]


async def test_platform_availability_write_rejects_new_model_unpriced_for_platform_scope() -> None:
    service = TenantLLMService()
    retained_model = "openai/gpt-5.4"
    newly_enabled_model = "anthropic/claude-haiku-4-5-20251001"
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._lock_model_policy_state_in_session = AsyncMock(
        return_value=_TenantModelPolicyState(
            mode="platform",
            disabled_providers=frozenset(),
            enabled_models=frozenset({retained_model}),
            disabled_models=frozenset(),
        )
    )
    service.resolve_model_pricing_availability = AsyncMock(return_value={newly_enabled_model: False})

    with pytest.raises(ValueError, match=f"Unavailable enabled model id: {newly_enabled_model!r}"):
        await service.set_model_availability(
            "tenant-a",
            disabled_providers=[],
            enabled_models=[retained_model, newly_enabled_model],
            updated_by="auth0|user",
        )

    service.resolve_model_pricing_availability.assert_awaited_once_with(
        "tenant-a",
        [newly_enabled_model],
        credential_mode="platform",
    )
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()


async def test_byo_availability_write_uses_byo_pricing_and_allows_removing_retained_unavailable_model() -> None:
    service = TenantLLMService()
    retained_model = "openai/gpt-5.4"
    retained_unavailable_model = "openrouter/provider/retired-model"
    newly_enabled_model = "anthropic/claude-haiku-4-5-20251001"
    session = MagicMock()
    agent_result = MagicMock()
    agent_result.all.return_value = []
    # No workspace default council model or default image model is removed by these writes.
    agent_result.one.return_value = ([], None, None)
    session.execute = AsyncMock(return_value=agent_result)
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)

    @contextlib.asynccontextmanager
    async def begin():
        # An owned write_scope transaction commits only when its block exits cleanly.
        yield
        await session.commit()

    session.begin = begin
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    async def scoped_availability(
        _tenant_id: str,
        model_ids: list[str],
        *,
        credential_mode: str,
    ) -> dict[str, bool]:
        return dict.fromkeys(model_ids, credential_mode == "platform")

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._lock_model_policy_state_in_session = AsyncMock(
        return_value=_TenantModelPolicyState(
            mode="byo",
            disabled_providers=frozenset(),
            enabled_models=frozenset({retained_model, retained_unavailable_model}),
            disabled_models=frozenset(),
        )
    )
    service.resolve_model_pricing_availability = AsyncMock(side_effect=scoped_availability)
    service._validate_byo_policy_ready_in_session = AsyncMock()

    with pytest.raises(ValueError, match=f"Unavailable enabled model id: {newly_enabled_model!r}"):
        await service.set_model_availability(
            "tenant-a",
            disabled_providers=[],
            enabled_models=[retained_model, retained_unavailable_model, newly_enabled_model],
            updated_by="auth0|user",
        )

    service.resolve_model_pricing_availability.assert_awaited_once_with(
        "tenant-a",
        [newly_enabled_model],
        credential_mode="byo",
    )
    session.execute.assert_not_awaited()
    session.commit.assert_not_awaited()

    await service.set_model_availability(
        "tenant-a",
        disabled_providers=[],
        enabled_models=[retained_model],
        updated_by="auth0|user",
    )

    service.resolve_model_pricing_availability.assert_awaited_once()
    persisted = session.execute.await_args.args[1]
    assert json.loads(persisted["enabled_models"]) == [retained_model]
    session.commit.assert_awaited_once()


async def test_helper_assignment_write_persists_the_complete_map(monkeypatch) -> None:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    service = TenantLLMService()
    session = _stub_policy_write(
        service,
        enabled_models=frozenset({"openai/gpt-5.4-mini"}),
    )
    helper_models = helper_assignments("openai/gpt-5.4-mini")
    helper_models["welcome_intro"] = None

    saved = await service.set_helper_models(
        "tenant-a",
        helper_models,
        updated_by="auth0|user",
    )

    assert saved == helper_models
    persisted = session.execute.await_args_list[1].args[1]
    assert json.loads(persisted["helper_models"]) == helper_models
    session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("helper", "model", "enabled_models", "error"),
    [
        (
            "welcome_intro",
            "anthropic/claude-haiku-4-5-20251001",
            frozenset({"openai/gpt-5.4-mini"}),
            "is not available",
        ),
        (
            "follow_up_suggestions",
            "openrouter/poolside/laguna-s-2.1",
            frozenset({"openrouter/poolside/laguna-s-2.1"}),
            "does not support JSON object",
        ),
        (
            "follow_up_suggestions",
            "anthropic/claude-haiku-4-5-20251001",
            frozenset({"anthropic/claude-haiku-4-5-20251001"}),
            "does not support JSON object",
        ),
    ],
)
async def test_invalid_helper_assignment_does_not_write(
    helper: str,
    model: str,
    enabled_models: frozenset[str],
    error: str,
    monkeypatch,
) -> None:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY")
    service = TenantLLMService()
    session = _stub_policy_write(service, enabled_models=enabled_models)
    helper_models: dict[str, str | None] = helper_assignments(None)
    helper_models[helper] = model

    with pytest.raises(ValueError, match=error):
        await service.set_helper_models(
            "tenant-a",
            helper_models,
            updated_by="auth0|user",
        )

    session.execute.assert_awaited_once()
    session.commit.assert_not_awaited()


async def test_bedrock_model_discovery_runs_after_read_session_closes() -> None:
    service = TenantLLMService()
    config = _bedrock_config()
    read_session = _Session(config)
    write_session = _Session(config)
    database = _Database([read_session, write_session])

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    async def discover(*_args: object, **_kwargs: object) -> list[BedrockDiscoveredModel]:
        assert read_session.closed is True
        assert database.sessions_opened == 1
        return [BedrockDiscoveredModel(id=_BEDROCK_MODEL_ID)]

    async def lock_policy_state(session: _Session) -> _TenantModelPolicyState:
        assert session is write_session
        assert read_session.closed is True
        assert database.sessions_opened == 2
        service._bedrock_discovery.discover_cached.assert_awaited_once()
        return _platform_policy_state()

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service.get_llm_key_mode = AsyncMock(side_effect=AssertionError("policy mode must use the write session"))
    service._get_model_availability = AsyncMock(
        side_effect=AssertionError("model availability must use the write session")
    )
    service._lock_model_policy_state_in_session = AsyncMock(side_effect=lock_policy_state)
    service._decode_tenant_bedrock_credentials = MagicMock(
        return_value=BedrockCredentialPayload(
            auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
            aws_region="us-west-2",
            aws_access_key_id="AKIATEST",
            aws_secret_access_key="secret-test",
        )
    )
    service._bedrock_discovery.discover_cached = AsyncMock(side_effect=discover)
    service._validate_active_byo_policy_in_session = AsyncMock()
    service._validate_new_byo_model_pricing_for_scope = AsyncMock()

    updated = await service.update_model_preferences(
        tenant_id="tenant-a",
        provider="bedrock",
        model_preferences={"chat": _BEDROCK_MODEL_ID},
        allowed_models=[_BEDROCK_MODEL_ID],
        user_id="auth0|user",
    )

    assert updated is config
    assert write_session.committed is True
    assert write_session.closed is True
    assert database.sessions_opened == 2
    service._validate_new_byo_model_pricing_for_scope.assert_awaited_once()
    validation_args = service._validate_new_byo_model_pricing_for_scope.await_args.kwargs
    assert validation_args["provider"] == "bedrock"
    assert validation_args["model_ids"] == [_BEDROCK_MODEL_ID]
    assert validation_args["retained_model_ids"] == set()
    assert validation_args["billing_scope_id"]


async def test_bedrock_access_inventory_uses_exact_billing_scope_and_profile_id() -> None:
    from agentflow_core.llm.providers.bedrock_access import BedrockDiscoveryEvidence

    service = TenantLLMService()
    service.resolve_litellm_credentials = AsyncMock(
        return_value=ResolvedLiteLLMCredentials(
            params={
                "aws_region_name": "us-west-2",
                "aws_access_key_id": "AKIATEST",
                "aws_secret_access_key": "secret-test",
            },
            billing_scope_id="platform:bedrock:shared",
            credential_version_id="credential-v1",
        )
    )
    service._bedrock_discovery.discover_evidence = AsyncMock(
        return_value=BedrockDiscoveryEvidence((BedrockDiscoveredModel(id=_BEDROCK_PROFILE_ID),), 100, 400)
    )

    with patch("agentflow_core.tenant_models.tenant_llm_service.remember_target_model_access") as remember_access:
        accessible = await service.get_bedrock_accessible_model_ids(
            "tenant-a",
            model_ids=[_BEDROCK_PROFILE_ID],
            credential_mode="platform",
        )

    assert accessible == frozenset({_BEDROCK_PROFILE_ID})
    service.resolve_litellm_credentials.assert_awaited_once_with(
        "tenant-a",
        "bedrock/probe",
        credential_mode="platform",
        provider_snapshot=None,
    )
    cache_owner, payload = service._bedrock_discovery.discover_evidence.await_args.args
    assert cache_owner == "platform:bedrock:shared:credential-v1"
    assert payload.aws_region == "us-west-2"
    assert payload.aws_access_key_id == "AKIATEST"
    assert service._bedrock_discovery.discover_evidence.await_args.kwargs == {"target_model_ids": [_BEDROCK_PROFILE_ID]}
    remember_access.assert_called_once_with(
        tenant_id="tenant-a",
        provider="bedrock",
        credential_version_id="credential-v1",
        credential_mode="platform",
        checked_model_ids={_BEDROCK_PROFILE_ID},
        available_model_ids={_BEDROCK_PROFILE_ID},
        observed_at=100,
        expires_at=400,
    )


async def test_bedrock_access_inventory_times_out_without_cancelling_cache_warm() -> None:
    from agentflow_core.llm.providers.bedrock_access import BedrockDiscoveryEvidence

    service = TenantLLMService()
    service.resolve_litellm_credentials = AsyncMock(
        return_value=ResolvedLiteLLMCredentials(
            params={
                "aws_region_name": "us-west-2",
                "aws_access_key_id": "AKIATEST",
                "aws_secret_access_key": "secret-test",
            },
            billing_scope_id="platform:bedrock:shared",
        )
    )
    finished = asyncio.Event()

    async def delayed_discovery(*_args: object, **_kwargs: object) -> BedrockDiscoveryEvidence:
        await asyncio.sleep(0.02)
        finished.set()
        return BedrockDiscoveryEvidence((BedrockDiscoveredModel(id=_BEDROCK_PROFILE_ID),), 100, 400)

    service._bedrock_discovery.discover_evidence = AsyncMock(side_effect=delayed_discovery)

    with pytest.raises(BedrockModelDiscoveryError, match="timed out") as exc_info:
        await service.get_bedrock_accessible_model_ids(
            "tenant-a",
            model_ids=[_BEDROCK_PROFILE_ID],
            credential_mode="platform",
            deadline_s=0.001,
        )

    assert exc_info.value.status_code == 504
    await asyncio.wait_for(finished.wait(), timeout=0.1)


async def test_delete_uses_locked_policy_state_and_aborts_invalid_byo_policy() -> None:
    service = TenantLLMService()
    config = SimpleNamespace(provider="openai", key_source="tenant")
    config_result = MagicMock()
    config_result.scalar_one_or_none.return_value = config
    remaining_result = MagicMock()
    remaining_result.scalars.return_value.all.return_value = []
    session = MagicMock()
    agent_result = MagicMock()
    agent_result.all.return_value = []
    # No workspace default council model or default image model is removed by these writes.
    workspace_defaults_result = MagicMock()
    workspace_defaults_result.one.return_value = ([], None, None)
    session.execute = AsyncMock(side_effect=[config_result, agent_result, workspace_defaults_result, remaining_result])
    session.commit = AsyncMock()
    database = SimpleNamespace(async_session_factory=MagicMock())
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=False)
    database.async_session_factory.return_value = session_context

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service.get_llm_key_mode = AsyncMock(side_effect=AssertionError("policy mode must use the write session"))
    service._get_model_availability = AsyncMock(
        side_effect=AssertionError("model availability must use the write session")
    )
    service._lock_model_policy_state_in_session = AsyncMock(
        return_value=_TenantModelPolicyState(
            mode="byo",
            disabled_providers=frozenset(),
            enabled_models=frozenset(),
            disabled_models=frozenset(),
        )
    )

    with pytest.raises(ValueError, match="Save at least one tenant LLM provider key"):
        await service.delete_tenant_key("tenant-a", "config-a", "auth0|user")

    service._lock_model_policy_state_in_session.assert_awaited_once_with(session)
    session.commit.assert_not_awaited()
    assert not hasattr(config, "deleted_at")


async def test_bedrock_discovery_failure_closes_read_session_without_opening_write_session() -> None:
    service = TenantLLMService()
    config = _bedrock_config()
    read_session = _Session(config)
    database = _Database([read_session])

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._lock_model_policy_state_in_session = AsyncMock(return_value=_platform_policy_state())
    service._decode_tenant_bedrock_credentials = MagicMock(
        return_value=BedrockCredentialPayload(
            auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
            aws_region="us-west-2",
            aws_access_key_id="AKIATEST",
            aws_secret_access_key="secret-test",
        )
    )
    service._bedrock_discovery.discover_cached = AsyncMock(side_effect=ValueError("Bedrock discovery failed"))

    with pytest.raises(ValueError, match="Bedrock discovery failed"):
        await service.update_model_preferences(
            tenant_id="tenant-a",
            provider="bedrock",
            model_preferences=None,
            user_id="auth0|user",
        )

    assert read_session.closed is True
    assert read_session.committed is False
    assert database.sessions_opened == 1
    service._lock_model_policy_state_in_session.assert_not_awaited()


async def test_bedrock_credential_change_after_discovery_aborts_write() -> None:
    service = TenantLLMService()
    read_config = _bedrock_config()
    write_config = _bedrock_config()
    write_config.encrypted_api_key = "rotated-bedrock-credentials"
    read_session = _Session(read_config)
    write_session = _Session(write_config)
    database = _Database([read_session, write_session])

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._lock_model_policy_state_in_session = AsyncMock(return_value=_platform_policy_state())
    service._decode_tenant_bedrock_credentials = MagicMock(
        return_value=BedrockCredentialPayload(
            auth_mode=BEDROCK_AUTH_MODE_AWS_CREDENTIALS,
            aws_region="us-west-2",
            aws_access_key_id="AKIATEST",
            aws_secret_access_key="secret-test",
        )
    )
    service._bedrock_discovery.discover_cached = AsyncMock(return_value=[BedrockDiscoveredModel(id=_BEDROCK_MODEL_ID)])

    with pytest.raises(RuntimeError, match="credentials changed during model discovery"):
        await service.update_model_preferences(
            tenant_id="tenant-a",
            provider="bedrock",
            model_preferences=None,
            user_id="auth0|user",
        )

    assert read_session.closed is True
    assert write_session.closed is True
    assert write_session.committed is False
    service._lock_model_policy_state_in_session.assert_awaited_once_with(write_session)
