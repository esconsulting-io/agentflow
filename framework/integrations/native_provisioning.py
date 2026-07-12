"""Native first-party integration provisioning.

Native integrations are code-defined AgentFlow capabilities backed by a
provider-specific credential rail. Installing one converges manifest bindings
for existing system agents/tools; it must not import duplicate tools or
overwrite explicit admin disables.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text

from framework.database.connection import get_database
from framework.integrations.manifests import IntegrationManifest, get_integration_manifest
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.execution_guard import acquire_locks, agent_lock_key, tool_lock_key
from framework.services.snowflake_service import SnowflakeTenantClient
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE

logger = get_logger()

NativeAvailabilitySource = Literal["managed_secret", "none"]
NativeAvailabilityState = Literal["available", "not_configured"]
NativeProvisioningStateValue = Literal["not_installed", "enabled", "disabled", "partial"]


@dataclass(frozen=True, slots=True)
class NativeIntegrationAvailability:
    configured: bool
    state: NativeAvailabilityState
    source: NativeAvailabilitySource
    message: str | None = None


@dataclass(frozen=True, slots=True)
class NativeToolBindingState:
    tool_name: str
    agent_name: str | None
    capability: str | None
    tool_exists: bool
    tool_enabled: bool
    assignment_exists: bool
    assignment_enabled: bool

    @property
    def installed(self) -> bool:
        return self.tool_exists and (self.agent_name is None or self.assignment_exists)

    @property
    def enabled(self) -> bool:
        return self.tool_enabled and (self.agent_name is None or self.assignment_enabled)


@dataclass(frozen=True, slots=True)
class NativeAgentBindingState:
    agent_name: str
    binding_type: str
    parent_agent_name: str | None
    agent_exists: bool
    relationship_exists: bool
    relationship_enabled: bool

    @property
    def installed(self) -> bool:
        return self.agent_exists and (self.parent_agent_name is None or self.relationship_exists)

    @property
    def enabled(self) -> bool:
        return self.agent_exists and (self.parent_agent_name is None or self.relationship_enabled)


@dataclass(frozen=True, slots=True)
class NativeProvisioningState:
    provider_id: str
    state: NativeProvisioningStateValue
    installed: bool
    enabled: bool
    disabled: bool
    tool_bindings: tuple[NativeToolBindingState, ...]
    agent_bindings: tuple[NativeAgentBindingState, ...]

    @property
    def enabled_tool_names(self) -> tuple[str, ...]:
        return tuple(binding.tool_name for binding in self.tool_bindings if binding.installed and binding.enabled)

    @property
    def disabled_tool_names(self) -> tuple[str, ...]:
        return tuple(binding.tool_name for binding in self.tool_bindings if binding.installed and not binding.enabled)

    @property
    def missing_tool_names(self) -> tuple[str, ...]:
        return tuple(binding.tool_name for binding in self.tool_bindings if not binding.installed)

    @property
    def enabled_agent_names(self) -> tuple[str, ...]:
        return tuple(binding.agent_name for binding in self.agent_bindings if binding.installed and binding.enabled)

    @property
    def disabled_agent_names(self) -> tuple[str, ...]:
        return tuple(binding.agent_name for binding in self.agent_bindings if binding.installed and not binding.enabled)

    @property
    def missing_agent_names(self) -> tuple[str, ...]:
        return tuple(binding.agent_name for binding in self.agent_bindings if not binding.installed)


@dataclass(frozen=True, slots=True)
class NativeIntegrationState:
    provider_id: str
    availability: NativeIntegrationAvailability
    provisioning: NativeProvisioningState


@dataclass(frozen=True, slots=True)
class NativeIntegrationInstallResult:
    provider_id: str
    state: NativeIntegrationState
    provisioned_tool_names: tuple[str, ...]
    provisioned_agent_names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NativeIntegrationTestResult:
    ok: bool
    error: str | None = None


def _require_native_manifest(provider_id: str) -> IntegrationManifest:
    manifest = get_integration_manifest(provider_id)
    if manifest.uses_external_api_keys:
        raise ValueError(f"Integration {provider_id!r} is not a native manifest-backed provider.")
    if manifest.provider_id != "snowflake":
        raise ValueError(f"Native integration {provider_id!r} is not supported by this provisioning service.")
    return manifest


def _provisioning_state(
    provider_id: str,
    tool_bindings: tuple[NativeToolBindingState, ...],
    agent_bindings: tuple[NativeAgentBindingState, ...],
) -> NativeProvisioningState:
    all_bindings = (*tool_bindings, *agent_bindings)
    installed = bool(all_bindings) and all(binding.installed for binding in all_bindings)
    enabled = installed and all(binding.enabled for binding in all_bindings)
    disabled = installed and not enabled
    if enabled:
        state: NativeProvisioningStateValue = "enabled"
    elif disabled:
        state = "disabled"
    elif any(binding.installed for binding in all_bindings):
        state = "partial"
    else:
        state = "not_installed"
    return NativeProvisioningState(
        provider_id=provider_id,
        state=state,
        installed=installed,
        enabled=enabled,
        disabled=disabled,
        tool_bindings=tool_bindings,
        agent_bindings=agent_bindings,
    )


class NativeIntegrationProvisioningService:
    """Converges native manifest bindings for the active tenant."""

    async def get_state(self, provider_id: str, tenant_id: str) -> NativeIntegrationState:
        manifest = _require_native_manifest(provider_id)
        availability = await self._snowflake_availability(tenant_id)
        provisioning = await self._get_provisioning_state(manifest)
        return NativeIntegrationState(
            provider_id=manifest.provider_id,
            availability=availability,
            provisioning=provisioning,
        )

    async def install(self, provider_id: str, tenant_id: str) -> NativeIntegrationInstallResult:
        manifest = _require_native_manifest(provider_id)
        database = await get_database()
        async with database.async_session_factory() as session, session.begin():
            agent_names = {
                binding.agent_name
                for binding in (*manifest.tool_bindings, *manifest.agent_bindings)
                if binding.agent_name is not None
            }
            agent_names.update(
                binding.parent_agent_name
                for binding in manifest.agent_bindings
                if binding.parent_agent_name is not None
            )
            agent_rows = await session.execute(
                text("SELECT id FROM agents WHERE name = ANY(:agent_names)"),
                {"agent_names": sorted(agent_names)},
            )
            await acquire_locks(
                session,
                [
                    *(agent_lock_key(str(row.id)) for row in agent_rows.fetchall()),
                    *(tool_lock_key(binding.tool_name) for binding in manifest.tool_bindings),
                ],
            )
            provisioned_tool_names = await self._insert_missing_tool_assignments(session, manifest)
            provisioned_agent_names = await self._insert_missing_agent_relationships(session, manifest)
        state = await self.get_state(provider_id, tenant_id)
        logger.info(
            f"Native integration installed for {tenant_id}/{manifest.provider_id} "
            f"with state '{state.provisioning.state}'",
            event="native_integration.install_succeeded",
            data={
                "provider_id": manifest.provider_id,
                "tenant_id": tenant_id,
                "provisioning_state": state.provisioning.state,
                "provisioned_tool_count": len(provisioned_tool_names),
                "provisioned_agent_count": len(provisioned_agent_names),
            },
        )
        return NativeIntegrationInstallResult(
            provider_id=manifest.provider_id,
            state=state,
            provisioned_tool_names=tuple(provisioned_tool_names),
            provisioned_agent_names=tuple(provisioned_agent_names),
        )

    async def test_connection(self, provider_id: str, tenant_id: str) -> NativeIntegrationTestResult:
        _require_native_manifest(provider_id)
        # Do not preflight availability here; the guarded connection probe already resolves the managed secret.
        try:
            status = await SnowflakeTenantClient.get_instance().test_read_only_connection(tenant_id)
        except Exception as exc:  # noqa: BLE001 - connection tests return safe status instead of raw 500s
            error = redact_text(str(exc), max_chars=500) or "Snowflake connection test failed."
            logger.warning(
                f"Snowflake native integration test failed for tenant '{tenant_id}': {error}",
                event="native_integration.snowflake_test_failed",
                data={"provider_id": provider_id, "error_type": type(exc).__name__},
            )
            return NativeIntegrationTestResult(ok=False, error=error)
        return NativeIntegrationTestResult(ok=status.configured, error=status.error)

    async def _snowflake_availability(self, tenant_id: str) -> NativeIntegrationAvailability:
        status = await SnowflakeTenantClient.get_instance().check_read_only_secret(tenant_id)
        if status.configured:
            return NativeIntegrationAvailability(configured=True, state="available", source="managed_secret")
        return NativeIntegrationAvailability(
            configured=False,
            state="not_configured",
            source="none",
            message=status.error or "Snowflake read-only agent credential is not configured.",
        )

    async def _get_provisioning_state(self, manifest: IntegrationManifest) -> NativeProvisioningState:
        database = await get_database()
        async with database.async_session_factory() as session:
            tool_states: list[NativeToolBindingState] = []
            for binding in manifest.tool_bindings:
                row = (
                    await session.execute(
                        text("""
                            SELECT
                                t.name AS tool_name,
                                t.is_active AS tool_enabled,
                                at.tool_id IS NOT NULL AS assignment_exists,
                                COALESCE(at.is_active, false) AS assignment_enabled
                            FROM (SELECT :tool_name AS name) requested
                            LEFT JOIN tools t
                                ON t.name = requested.name
                                AND t.is_system_tool = true
                            LEFT JOIN agents a
                                ON a.name = :agent_name
                                AND a.is_system_agent = true
                            LEFT JOIN agent_tools at
                                ON at.agent_id = a.id
                                AND at.tool_id = t.id
                        """),
                        {"tool_name": binding.tool_name, "agent_name": binding.agent_name},
                    )
                ).first()
                tool_states.append(
                    NativeToolBindingState(
                        tool_name=binding.tool_name,
                        agent_name=binding.agent_name,
                        capability=binding.capability,
                        tool_exists=bool(row and row.tool_name),
                        tool_enabled=bool(row and row.tool_enabled),
                        assignment_exists=bool(row and row.assignment_exists),
                        assignment_enabled=bool(row and row.assignment_enabled),
                    )
                )

            agent_states: list[NativeAgentBindingState] = []
            for binding in manifest.agent_bindings:
                row = (
                    await session.execute(
                        text("""
                            SELECT
                                child.id IS NOT NULL AS agent_exists,
                                rel.child_id IS NOT NULL AS relationship_exists,
                                COALESCE(rel.is_active, false) AS relationship_enabled
                            FROM (SELECT :agent_name AS agent_name) requested
                            LEFT JOIN agents child
                                ON child.name = requested.agent_name
                                AND child.is_system_agent = true
                            LEFT JOIN agents parent
                                ON parent.name = :parent_agent_name
                                AND parent.is_system_agent = true
                            LEFT JOIN agent_subagents rel
                                ON rel.parent_id = parent.id
                                AND rel.child_id = child.id
                        """),
                        {"agent_name": binding.agent_name, "parent_agent_name": binding.parent_agent_name},
                    )
                ).first()
                agent_states.append(
                    NativeAgentBindingState(
                        agent_name=binding.agent_name,
                        binding_type=binding.binding_type,
                        parent_agent_name=binding.parent_agent_name,
                        agent_exists=bool(row and row.agent_exists),
                        relationship_exists=bool(row and row.relationship_exists),
                        relationship_enabled=bool(row and row.relationship_enabled),
                    )
                )

        return _provisioning_state(manifest.provider_id, tuple(tool_states), tuple(agent_states))

    async def _insert_missing_tool_assignments(self, session, manifest: IntegrationManifest) -> list[str]:
        bindings = [binding for binding in manifest.tool_bindings if binding.agent_name is not None]
        if not bindings:
            return []

        values_sql = ", ".join(f"(:tool_name_{idx}, :agent_name_{idx})" for idx, _ in enumerate(bindings))
        params: dict[str, str] = {}
        for idx, binding in enumerate(bindings):
            assert binding.agent_name is not None
            params[f"tool_name_{idx}"] = binding.tool_name
            params[f"agent_name_{idx}"] = binding.agent_name

        result = await session.execute(
            text(f"""
                WITH requested(tool_name, agent_name) AS (
                    VALUES {values_sql}
                )
                , inserted AS (
                    INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                    SELECT a.id, t.id, '{{}}'::jsonb, true, :assignment_source
                    FROM requested
                    JOIN agents a
                        ON a.name = requested.agent_name
                        AND a.is_system_agent = true
                        AND a.is_active = true
                    JOIN tools t
                        ON t.name = requested.tool_name
                        AND t.is_system_tool = true
                        AND t.is_active = true
                    ON CONFLICT (agent_id, tool_id) DO NOTHING
                    RETURNING agent_tools.tool_id
                )
                SELECT tools.name AS tool_name
                FROM inserted
                JOIN tools ON tools.id = inserted.tool_id
            """),
            {**params, "assignment_source": SYSTEM_DEFAULT_ASSIGNMENT_SOURCE},
        )
        return [row.tool_name for row in result]

    async def _insert_missing_agent_relationships(self, session, manifest: IntegrationManifest) -> list[str]:
        provisioned: list[str] = []
        for binding in manifest.agent_bindings:
            if binding.parent_agent_name is None:
                continue
            result = await session.execute(
                text("""
                    INSERT INTO agent_subagents (parent_id, child_id, is_active)
                    SELECT parent.id, child.id, true
                    FROM agents parent
                    JOIN agents child
                        ON child.name = :agent_name
                        AND child.is_system_agent = true
                        AND child.is_active = true
                    WHERE parent.name = :parent_agent_name
                      AND parent.is_system_agent = true
                      AND parent.is_active = true
                    ON CONFLICT (parent_id, child_id) DO NOTHING
                """),
                {"agent_name": binding.agent_name, "parent_agent_name": binding.parent_agent_name},
            )
            if result.rowcount:
                provisioned.append(binding.agent_name)

        for binding in manifest.agent_bindings:
            if binding.parent_agent_name is None:
                continue
            await session.execute(
                text(
                    "UPDATE agents SET sub_agent_count = ("
                    "SELECT COUNT(*) FROM agent_subagents "
                    "WHERE parent_id = agents.id AND is_active = true"
                    ") WHERE name = :parent_agent_name AND is_system_agent = true"
                ),
                {"parent_agent_name": binding.parent_agent_name},
            )
        return provisioned


_native_integration_provisioning_service = NativeIntegrationProvisioningService()


def get_native_integration_provisioning_service() -> NativeIntegrationProvisioningService:
    return _native_integration_provisioning_service
