"""Load archived customer toolkit module source."""

from __future__ import annotations

from framework.database.connection import get_current_tenant
from framework.services.s3_service import get_s3_service

_MODULE_SOURCE_CACHE: dict[str, str] = {}


async def load_module_source(metadata: dict[str, object]) -> str:
    s3_key = str(metadata.get("module_s3_key") or metadata.get("toolkit_s3_key") or "")
    sha256 = str(metadata.get("module_sha256") or metadata.get("toolkit_sha256") or "")
    if not s3_key:
        raise RuntimeError("Customer toolkit tool is missing module_s3_key metadata")
    cache_key = f"{sha256}:{s3_key}"
    cached = _MODULE_SOURCE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    tenant_id = get_current_tenant()
    if not tenant_id:
        raise RuntimeError("Tenant context is required to load customer toolkit module source")
    source_bytes = await get_s3_service(tenant_id).download_file(s3_key, return_content=True)
    source = source_bytes if isinstance(source_bytes, str) else source_bytes.decode("utf-8")
    _MODULE_SOURCE_CACHE[cache_key] = source
    return source


__all__ = ["load_module_source"]
