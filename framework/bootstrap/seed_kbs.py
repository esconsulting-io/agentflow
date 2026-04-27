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


def register_seed_kbs(tenant_name: str) -> None:
    """Register seed KBs for a specific tenant.

    Clears the PREVIOUS tenant's seed entries first (scoped to names this
    module owns — framework-level KBs are preserved), then re-registers
    from scratch for the current tenant. ``sync_system_kbs`` handles DB
    idempotency via ON CONFLICT.
    """
    reset_seed_kbs()
    for kwargs in load_system_kb_template_kwargs(tenant_name):
        _add_seed(**kwargs)
