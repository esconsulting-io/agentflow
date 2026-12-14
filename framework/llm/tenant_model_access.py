"""Combine provider probes with tenant and Bedrock discovery."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal

from framework.llm.model_registry import get_model_provider
from framework.llm.provider_model_access import PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS, ProviderModelAccess
from framework.llm.providers.bedrock_access import BedrockModelDiscoveryError
from framework.llm.tenant_default_models import TenantProviderConfigurationSnapshot
from framework.logging.enhanced_logger import get_logger
from framework.provider_catalog.provider_ids import BEDROCK_PROVIDER_ID
from framework.services import tenant_llm_service

if TYPE_CHECKING:
    from framework.services.tenant_llm_service import TenantLLMService


async def resolve_scope_provider_access(
    service: TenantLLMService,
    *,
    tenant_id: str,
    model_ids: list[str],
    credential_mode: Literal["platform", "byo"],
    provider_snapshot: TenantProviderConfigurationSnapshot | None = None,
) -> dict[str, ProviderModelAccess]:
    """Resolve credential-scoped inventory, including exact Bedrock inference targets.

    Provider model-list probes and Bedrock target discovery are independent
    network reads under the same picker deadline, so they run concurrently and
    a cold request waits for the slower of the two rather than their sum.
    """

    provider_access = tenant_llm_service.resolve_provider_model_access(
        tenant_id=tenant_id,
        model_ids=model_ids,
        credential_mode=credential_mode,
        provider_snapshot=provider_snapshot,
        deadline_s=PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
    )
    bedrock_model_ids = [
        model_id for model_id in model_ids if get_model_provider(model_id, default="") == BEDROCK_PROVIDER_ID
    ]
    if not bedrock_model_ids:
        return await provider_access

    async def bedrock_accessible_ids() -> frozenset[str] | None:
        """Return the exact accessible Bedrock targets, or ``None`` when discovery cannot verify them."""
        try:
            return await service.get_bedrock_accessible_model_ids(
                tenant_id,
                model_ids=bedrock_model_ids,
                credential_mode=credential_mode,
                provider_snapshot=provider_snapshot,
                deadline_s=PROVIDER_MODEL_ACCESS_PICKER_DEADLINE_SECONDS,
            )
        except (BedrockModelDiscoveryError, RuntimeError, ValueError) as exc:
            get_logger().warning(
                "Bedrock access could not be verified for this credential scope",
                event="model_access.bedrock_unverified",
                data={"tenant_id": tenant_id, "credential_mode": credential_mode, "error": str(exc)},
            )
            return None

    access, accessible_ids = await asyncio.gather(provider_access, bedrock_accessible_ids())
    if accessible_ids is None:
        access.update(
            {
                model_id: ProviderModelAccess(
                    accessible=None,
                    reason="Bedrock access could not be verified for this exact inference target.",
                )
                for model_id in bedrock_model_ids
            }
        )
        return access
    access.update(
        {
            model_id: ProviderModelAccess(
                accessible=model_id in accessible_ids,
                reason=(
                    None
                    if model_id in accessible_ids
                    else "Bedrock did not list this exact inference target for the resolved credentials and region."
                ),
            )
            for model_id in bedrock_model_ids
        }
    )
    return access
