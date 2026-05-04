"""Tenant-specific system knowledge base seeds.

Code-managed KB defaults are authored as ``knowledge_bases/<name>/KB.yaml``
templates and registered here for the tenants that opt into them. Tenant-owned
KBs and data sources still live in the tenant database.
"""

from framework.knowledge.kb_templates import load_system_kb_template_kwargs
from framework.knowledge.system_kbs import SYSTEM_KB_SPECS, system_kb

# Track which KB names were added by this module so that a subsequent
# tenant bootstrap can remove just those entries, without wiping any
# framework-level system KBs that might be registered at module import time.
_SEEDED_NAMES: set[str] = set()


def _add_seed(**kwargs) -> None:
    """Register a seed KB and remember its name for later scoped cleanup."""
    system_kb(**kwargs)
    _SEEDED_NAMES.add(kwargs["name"])


def reset_seed_kbs() -> None:
    """Remove only the entries added by register_seed_kbs (previous tenant).

    Preserves framework-level system_kb() calls that live elsewhere.
    """
    for name in _SEEDED_NAMES:
        SYSTEM_KB_SPECS.pop(name, None)
    _SEEDED_NAMES.clear()


async def load_seed_kb_kwargs(tenant_name: str) -> list[dict]:
    """Pure async path: resolve dynamic templates against the tenant's
    ``tenant_config`` (does a DB read) and return the kwargs that
    :func:`apply_seed_kbs` will plug into ``system_kb()``.

    Split out from the registration so callers that need to serialize the
    register → snapshot sequence under a lock can pre-fetch the kwargs
    outside the lock — keeping the lock window in-memory only.
    """
    return await load_system_kb_template_kwargs(tenant_name)


def apply_seed_kbs(kwargs_list: list[dict]) -> None:
    """In-memory step: clear the previous tenant's seeded entries and
    register the new tenant's KBs into ``SYSTEM_KB_SPECS``.

    Synchronous on purpose — callers can wrap this in their lock to keep
    the register → snapshot sequence atomic without holding the lock
    across DB I/O.
    """
    reset_seed_kbs()
    for kwargs in kwargs_list:
        _add_seed(**kwargs)


async def register_seed_kbs(tenant_name: str) -> None:
    """Register seed KBs for a specific tenant.

    Clears the PREVIOUS tenant's seed entries first (scoped to names this
    module owns — framework-level KBs are preserved), then re-registers
    from scratch for the current tenant. ``sync_system_kbs`` handles DB
    idempotency via ON CONFLICT.

    Convenience wrapper: pre-loads kwargs (DB read), then applies them.
    Use :func:`load_seed_kb_kwargs` + :func:`apply_seed_kbs` directly
    when you need to keep the apply step under a lock.
    """
    apply_seed_kbs(await load_seed_kb_kwargs(tenant_name))
