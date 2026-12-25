"""Project one native installation and shared grant lookup onto Slack agent and tool access."""

from __future__ import annotations

from dataclasses import dataclass

from agentflow_core.integrations.dependency_metadata import (
    ToolIntegrationDependency,
    ToolIntegrationDependencyAvailability,
)
from agentflow_core.integrations.shared_grants import SharedIntegrationGrant, resolve_shared_integration_grant
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.availability_types import IntegrationAvailability
from agentflow_core.provider_catalog.integrations import INTEGRATION_SPECS
from agentflow_core.security.redaction import redact_text
from agentflow_core.slack import slack_integration_service
from agentflow_core.slack.slack_integration_service import SLACK_APP_INTEGRATION_ID, SLACK_SHARED_PROVIDER_ID

logger = get_logger()
SLACK_SHARED_BASE_CAPABILITIES = ("channels_read", "users_read", "message_send")


@dataclass(frozen=True, slots=True)
class SlackIntegrationAvailabilitySnapshot:
    """One native/shared Slack availability read projected onto agent and tool gates."""

    native_availability: IntegrationAvailability
    shared_grant: SharedIntegrationGrant | None = None
    lookup_error: str | None = None

    def for_integration(self) -> IntegrationAvailability:
        if self.native_availability.configured:
            return self.native_availability
        if self.lookup_error is not None:
            return IntegrationAvailability(
                integration_id=SLACK_APP_INTEGRATION_ID,
                configured=False,
                source="none",
                status="error",
                reason=self.lookup_error,
            )

        slack_grant = self.shared_grant
        if slack_grant is not None and all(
            slack_grant.capability(capability).available for capability in SLACK_SHARED_BASE_CAPABILITIES
        ):
            return IntegrationAvailability(
                integration_id=SLACK_APP_INTEGRATION_ID,
                configured=True,
                source="shared",
                status="configured",
                reason=f"Slack is available through {slack_grant.owner_platform}.",
            )
        return self.native_availability

    def for_dependency(
        self,
        dependency: ToolIntegrationDependency,
    ) -> ToolIntegrationDependencyAvailability:
        if dependency.provider_id != SLACK_APP_INTEGRATION_ID:
            raise ValueError(f"Slack dependency resolver received {dependency.provider_id!r}.")
        if self.native_availability.configured:
            return _slack_dependency_availability(
                dependency,
                configured=True,
                source=self.native_availability.source,
            )
        if self.lookup_error is not None:
            return _slack_dependency_availability(
                dependency,
                configured=False,
                source="none",
                reason=self.lookup_error,
                reason_code="availability_lookup_failed",
            )
        if not dependency.capability:
            return _slack_dependency_availability(
                dependency,
                configured=False,
                source=self.native_availability.source,
                reason=self.native_availability.reason,
            )

        slack_grant = self.shared_grant
        if slack_grant is None:
            return _slack_dependency_availability(
                dependency,
                configured=False,
                source=self.native_availability.source,
                reason=self.native_availability.reason,
            )
        reason_code = slack_grant.capability(dependency.capability).reason_code
        if reason_code is None:
            return _slack_dependency_availability(
                dependency,
                configured=True,
                source="shared",
                reason=f"Slack is available through {slack_grant.owner_platform}.",
            )
        return _slack_dependency_availability(
            dependency,
            configured=False,
            source="shared",
            reason=(
                f"Slack capability {dependency.capability!r} is unavailable through "
                f"{slack_grant.owner_platform}: {reason_code}."
            ),
            reason_code=reason_code,
        )


def _slack_dependency_availability(
    dependency: ToolIntegrationDependency,
    *,
    configured: bool,
    source: str,
    reason: str | None = None,
    reason_code: str | None = None,
) -> ToolIntegrationDependencyAvailability:
    missing_capabilities = (
        (dependency.capability,) if dependency.required and dependency.capability and not configured else ()
    )
    return ToolIntegrationDependencyAvailability(
        provider_id=dependency.provider_id,
        display_name=INTEGRATION_SPECS[SLACK_APP_INTEGRATION_ID].display_name,
        required=dependency.required,
        capability=dependency.capability,
        visibility=dependency.visibility,
        configured=configured,
        available=configured or not dependency.required,
        source=source if source in ("tenant", "platform", "default", "shared", "mixed") else "none",
        missing_fields=(),
        fields=(),
        missing_capabilities=missing_capabilities,
        reason_code=reason_code,
        reason=reason,
    )


async def _resolve_native_slack_integration_availability(tenant_id: str | None) -> IntegrationAvailability:
    if not tenant_id:
        return IntegrationAvailability(
            integration_id=SLACK_APP_INTEGRATION_ID,
            configured=False,
            source="none",
            status="unconfigured",
            reason="Slack integration requires a tenant context.",
        )

    service = slack_integration_service.get_slack_integration_service()
    app_settings = await service.get_app_settings(tenant_id=tenant_id)
    missing_app_fields = [
        field_name
        for field_name, configured in (
            ("client_id", app_settings.client_id_configured),
            ("client_secret", app_settings.client_secret_configured),
            ("signing_secret", app_settings.signing_secret_configured),
        )
        if not configured
    ]
    if missing_app_fields:
        return IntegrationAvailability(
            integration_id=SLACK_APP_INTEGRATION_ID,
            configured=False,
            source="none",
            status="unconfigured",
            reason="Slack app credentials are not configured.",
        )

    installations = await service.list_installations(tenant_id=tenant_id, include_disabled=False)
    if not installations:
        return IntegrationAvailability(
            integration_id=SLACK_APP_INTEGRATION_ID,
            configured=False,
            source="tenant",
            status="unconfigured",
            reason="Slack app credentials are configured, but no Slack workspace is installed.",
        )

    return IntegrationAvailability(
        integration_id=SLACK_APP_INTEGRATION_ID,
        configured=True,
        source="tenant",
        status="configured",
    )


async def resolve_slack_availability_snapshot(tenant_id: str | None) -> SlackIntegrationAvailabilitySnapshot:
    """Resolve native Slack once, then the requester's shared Slack grant from the turn's batched host answer."""
    native_availability: IntegrationAvailability | None = None
    try:
        native_availability = await _resolve_native_slack_integration_availability(tenant_id)
        if native_availability.configured or not tenant_id:
            return SlackIntegrationAvailabilitySnapshot(native_availability=native_availability)

        return SlackIntegrationAvailabilitySnapshot(
            native_availability=native_availability,
            shared_grant=await resolve_shared_integration_grant(SLACK_SHARED_PROVIDER_ID, tenant_id=tenant_id),
        )
    except Exception as exc:  # noqa: BLE001 - availability gates should fail closed and redact diagnostics.
        reason = redact_text(str(exc), max_chars=500) or "Slack integration availability could not be resolved."
        logger.warning(
            f"Slack availability lookup failed for tenant '{tenant_id}': {reason}",
            event="slack_integration.availability_lookup_failed",
            data={"tenant_id": tenant_id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        return SlackIntegrationAvailabilitySnapshot(
            native_availability=native_availability
            or IntegrationAvailability(
                integration_id=SLACK_APP_INTEGRATION_ID,
                configured=False,
                source="none",
                status="error",
                reason=reason,
            ),
            lookup_error=reason,
        )
