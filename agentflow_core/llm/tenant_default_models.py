"""Default-model writes that need credentials: resolved outside the policy lock, committed under it (QRY-3)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from typing import TYPE_CHECKING, Generic, Literal, Protocol, TypeVar
import uuid

import sqlalchemy as sa

from agentflow_core.database.migration_models import LLMConfigurationModel, TenantConfigModel
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentflow_core.database.postgresql import PostgreSQLSessionPool

_TENANT_CONFIG_SINGLETON_ID = "00000000-0000-0000-0000-000000000001"


@dataclass(frozen=True)
class TenantProviderConfigurationSnapshot:
    """Already-read provider rows owned by one tenant catalog request."""

    tenant_id: str
    configurations: tuple[LLMConfigurationModel, ...]


class _PolicyState(Protocol):
    """The tenant's saved key mode and model availability (``_TenantModelPolicyState``)."""

    @property
    def mode(self) -> Literal["platform", "byo"]: ...
    @property
    def disabled_providers(self) -> frozenset[str]: ...
    @property
    def enabled_models(self) -> frozenset[str]: ...
    @property
    def disabled_models(self) -> frozenset[str]: ...
    @property
    def enabled_embedding_models(self) -> frozenset[str]: ...


class _ModelPolicy(Protocol):
    """The effective model policy (``TenantModelPolicy``) a default is checked against."""

    @property
    def mode(self) -> Literal["platform", "byo"]: ...
    def is_model_enabled(self, model: str) -> bool: ...


class _ResolvedCredentials(Protocol):
    @property
    def params(self) -> Mapping[str, object]: ...


StateT_co = TypeVar("StateT_co", bound=_PolicyState, covariant=True)
PolicyT = TypeVar("PolicyT", bound=_ModelPolicy)
StateT = TypeVar("StateT", bound=_PolicyState)


class CredentialedDefaultService(Protocol[StateT_co, PolicyT]):
    """What a credentialed default write needs from ``TenantLLMService``; framework.llm does not import services."""

    def _database_for_tenant(self, tenant_id: str) -> AbstractAsyncContextManager[PostgreSQLSessionPool]: ...
    async def _lock_model_policy_state_in_session(self, session: AsyncSession) -> StateT_co: ...
    def _model_policy_state_from_row(self, row: Sequence[object]) -> StateT_co: ...
    async def _build_model_policy_from_configs(
        self, mode: Literal["platform", "byo"], configs: list[LLMConfigurationModel]
    ) -> PolicyT: ...
    def _with_model_availability(
        self,
        policy: PolicyT,
        *,
        disabled_providers: frozenset[str],
        enabled_models: frozenset[str],
        disabled_models: frozenset[str],
        enabled_embedding_models: frozenset[str] | None = None,
    ) -> PolicyT: ...
    async def resolve_litellm_credentials(
        self,
        tenant_id: str | None,
        model: str,
        *,
        credential_mode: Literal["active", "platform", "byo"] = "active",
        provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
    ) -> _ResolvedCredentials: ...


# How many times a credentialed default re-resolves credentials when provider settings change under it.
CREDENTIALED_DEFAULT_ATTEMPTS = 3


@dataclass(frozen=True)
class _ProviderPolicySnapshot(Generic[StateT, PolicyT]):
    """The tenant policy and active provider rows one default-model write was checked against."""

    state: StateT
    configs: tuple[LLMConfigurationModel, ...]
    policy: PolicyT

    @property
    def fingerprint(self) -> tuple[object, ...]:
        """Everything credential resolution read: equal fingerprints resolve to the same credentials."""
        return (
            self.state,
            tuple(
                sorted(
                    (
                        str(config.uuid),
                        str(config.provider),
                        config.encrypted_api_key,
                        config.key_fingerprint,
                        config.key_source,
                        config.pricing_authorization,
                        json.dumps(config.allowed_models, sort_keys=True),
                        json.dumps(config.model_preferences, sort_keys=True),
                        config.updated_at,
                    )
                    for config in self.configs
                )
            ),
        )


async def provider_policy_snapshot_in_session(
    service: CredentialedDefaultService[StateT, PolicyT],
    session: AsyncSession,
    *,
    lock: bool,
    configs_in_platform_mode: bool,
    owns_session: bool = True,
) -> _ProviderPolicySnapshot[StateT, PolicyT]:
    """The policy and active provider rows; ``lock`` takes the policy lock that serializes LLM config writes.

    ``owns_session`` lets the first write in a tenant commit the new policy row to release its lock; a caller's
    joined session is never committed here.
    """
    state = await service._lock_model_policy_state_in_session(session) if lock else None
    if state is None:
        row = (
            await session.execute(
                sa.text(
                    """
                    SELECT llm_key_mode, llm_disabled_providers, llm_enabled_models, llm_disabled_models,
                           llm_enabled_embedding_models
                    FROM tenant_config
                    WHERE id = CAST(:id AS UUID)
                    """
                ),
                {"id": _TENANT_CONFIG_SINGLETON_ID},
            )
        ).one_or_none()
        if row is None:
            # First write in this tenant: create the policy row, then read it without holding its lock.
            state = await service._lock_model_policy_state_in_session(session)
            if owns_session:
                await session.commit()
        else:
            state = service._model_policy_state_from_row(row)
    result = await session.execute(sa.select(LLMConfigurationModel).where(LLMConfigurationModel.live()))
    configs = tuple(result.scalars().all())
    policy = service._with_model_availability(
        await service._build_model_policy_from_configs(
            state.mode, list(configs) if configs_in_platform_mode or state.mode == "byo" else []
        ),
        disabled_providers=state.disabled_providers,
        enabled_models=state.enabled_models,
        disabled_models=state.disabled_models,
        enabled_embedding_models=state.enabled_embedding_models,
    )
    return _ProviderPolicySnapshot(state=state, configs=configs, policy=policy)


class _ProviderSettingsMoved(Exception):
    """Provider settings changed between the unlocked check and the locked write; roll back and verify again."""


async def set_credentialed_default(
    service: CredentialedDefaultService[StateT, PolicyT],
    tenant_id: str,
    model: str | None,
    *,
    configs_in_platform_mode: bool,
    require_enabled: Callable[[PolicyT, str], None],
    missing_key_message: str,
    column: str,
    updated_by: str,
    session: AsyncSession | None = None,
) -> None:
    """Write a default that needs an enabled, credentialed model, without resolving credentials under a lock.

    Credentials (which may decrypt keys or call a secrets store) are resolved against an unlocked snapshot of
    the policy and provider rows. The write then takes the policy lock, re-checks the model and writes only
    when the policy and provider rows still equal that snapshot; otherwise it verifies again. A joined
    ``session`` is the caller's transaction: the write never commits it, and a changed snapshot is refused
    instead of retried, because rolling back would discard the caller's work.
    """
    for _attempt in range(CREDENTIALED_DEFAULT_ATTEMPTS):
        verified: tuple[object, ...] | None = None
        if model is not None:
            async with service._database_for_tenant(tenant_id) as db, session_scope(db, session) as read_session:
                snapshot = await provider_policy_snapshot_in_session(
                    service,
                    read_session,
                    lock=False,
                    configs_in_platform_mode=configs_in_platform_mode,
                    owns_session=session is None,
                )
            require_enabled(snapshot.policy, model)
            credentials = await service.resolve_litellm_credentials(
                tenant_id,
                model,
                credential_mode=snapshot.policy.mode,
                provider_snapshot=TenantProviderConfigurationSnapshot(tenant_id, snapshot.configs),
            )
            if not credentials.params.get("api_key"):
                raise ValueError(missing_key_message)
            verified = snapshot.fingerprint
        try:
            async with service._database_for_tenant(tenant_id) as db, write_scope(db, session) as write_session:
                if model is None:
                    await service._lock_model_policy_state_in_session(write_session)
                else:
                    locked = await provider_policy_snapshot_in_session(
                        service,
                        write_session,
                        lock=True,
                        configs_in_platform_mode=configs_in_platform_mode,
                        owns_session=session is None,
                    )
                    require_enabled(locked.policy, model)
                    if locked.fingerprint != verified:
                        if session is not None:
                            break
                        # Owned transaction: raising rolls it back and releases the lock before verifying again.
                        raise _ProviderSettingsMoved
                await write_session.execute(
                    sa.update(TenantConfigModel)
                    .where(TenantConfigModel.id == uuid.UUID(_TENANT_CONFIG_SINGLETON_ID))
                    .values({column: model, "updated_by_user_id": updated_by, "updated_at": datetime.now(UTC)})
                )
            return
        except _ProviderSettingsMoved:
            continue
    raise ValueError("LLM provider settings changed while the default was being saved. Try again.")
