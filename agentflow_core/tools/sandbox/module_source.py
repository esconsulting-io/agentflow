"""Load archived customer toolkit module source."""

from __future__ import annotations

import hashlib

from agentflow_core.database.connection import get_current_tenant
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.utils.local_ttl_cache import MISSING
from agentflow_core.utils.lru_cache import LruCache

_MODULE_SOURCE_CACHE_MAX_BYTES = 32 * 1024 * 1024
_MODULE_SOURCE_CACHE: LruCache[str, bytes] = LruCache(
    max_weight=_MODULE_SOURCE_CACHE_MAX_BYTES, weigh=lambda _sha256, source: len(source)
)


class ModuleSourceIntegrityError(RuntimeError):
    """Archived toolkit module bytes do not match the persisted ``module_sha256``."""


async def load_module_source(metadata: dict[str, object]) -> str:
    """Return the archived module source after verifying it hashes to ``module_sha256``.

    Verified sources are cached in-process by digest and evicted least recently used first once the cache
    exceeds ``_MODULE_SOURCE_CACHE_MAX_BYTES``.
    """
    s3_key = metadata.get("module_s3_key")
    sha256 = metadata.get("module_sha256")
    if not isinstance(s3_key, str) or not s3_key:
        raise RuntimeError("Customer toolkit tool is missing module_s3_key metadata")
    if not isinstance(sha256, str) or not sha256:
        raise RuntimeError("Customer toolkit tool is missing module_sha256 metadata")
    cached = _MODULE_SOURCE_CACHE.get(sha256)
    if cached is not MISSING:
        return cached.decode("utf-8")
    tenant_id = get_current_tenant()
    if not tenant_id:
        raise RuntimeError("Tenant context is required to load customer toolkit module source")
    downloaded = await get_s3_service(tenant_id).download_file(s3_key, return_content=True)
    source_bytes = downloaded.encode("utf-8") if isinstance(downloaded, str) else downloaded
    actual_sha256 = hashlib.sha256(source_bytes).hexdigest()
    if actual_sha256 != sha256:
        raise ModuleSourceIntegrityError(
            f"Customer toolkit module {s3_key!r} failed its integrity check: "
            f"expected sha256 {sha256}, downloaded {actual_sha256}"
        )
    _MODULE_SOURCE_CACHE.set(sha256, source_bytes)
    return source_bytes.decode("utf-8")


__all__ = ["ModuleSourceIntegrityError", "load_module_source"]
