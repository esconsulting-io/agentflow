"""Compose the catalog, storage and system data for a new tenant."""

from agentflow_core.bootstrap import tenant_bootstrap
from agentflow_core.database import connection
from agentflow_core.extensions.loader import load_configured_extensions
from agentflow_core.llm.model_registry import get_default_enabled_model_ids, get_image_generation_model_ids
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.storage import bucket_lifecycle
from agentflow_core.tenant_scope.provisioning import TenantSetup

logger = get_logger()


def model_defaults() -> tuple[tuple[str, ...], str | None]:
    load_configured_extensions()
    enabled = get_default_enabled_model_ids()
    # Preserve image catalog order even when the enabled list has a different order.
    image = next((model for model in get_image_generation_model_ids() if model in enabled), None)
    return enabled, image


async def seed(tenant: str) -> None:
    db = await connection.get_database()
    logger.info(f"Bootstrapping system data for tenant '{tenant}'...")
    result = await tenant_bootstrap.bootstrap_tenant(db)
    logger.info(
        f"Bootstrap result for '{tenant}': {result.agents_upserted} agents, "
        f"{result.relationships_synced} relationships, {result.kbs_synced} KBs"
    )


setup = TenantSetup(
    model_defaults=model_defaults,
    seed=seed,
    provision_s3_bucket=bucket_lifecycle.provision_s3_bucket,
    deprovision_s3_bucket=bucket_lifecycle.deprovision_s3_bucket,
)
