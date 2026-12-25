"""Tenant bucket lifecycle and the storage entry point used by installed extensions."""

from agentflow_core.database.connection import validate_tenant_name
from agentflow_core.storage.s3_service import S3Service, get_s3_service

__all__ = ["S3Service", "get_s3_service", "provision_s3_bucket", "deprovision_s3_bucket"]


async def provision_s3_bucket(tenant: str) -> tuple[str, bool]:
    """Provision the tenant-scoped bucket during tenant setup."""
    service = get_s3_service(validate_tenant_name(tenant))
    created = await service.ensure_bucket_provisioned()
    return service.bucket_name, created


async def deprovision_s3_bucket(tenant: str) -> tuple[str, bool]:
    """Delete the tenant-scoped bucket and its contents during tenant teardown."""
    service = get_s3_service(validate_tenant_name(tenant))
    deleted = await service.delete_bucket_and_all_objects()
    return service.bucket_name, deleted
