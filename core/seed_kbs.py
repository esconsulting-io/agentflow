"""Tenant-specific system knowledge base seeds.

These are test/demo VDBs, not part of the framework. They register only
for the tenants that need them via ``register_seed_kbs(tenant_name)``,
called during tenant bootstrap.
"""

from config.settings import MAIN_AGENT_NAME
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
    if tenant_name == "syncly":
        _register_syncly_kbs()


def _register_syncly_kbs() -> None:
    _add_seed(
        id="a1b2c3d4-e5f6-7890-abcd-ef1234567890",
        name="Customer Success Playbook",
        description="Internal playbook for customer success best practices and workflows",
        agents=[MAIN_AGENT_NAME],
        source_path="knowledge_bases/customer_success_playbook.txt",
        tags=["customer-success", "playbook"],
        icon="book-open",
        icon_color="green",
    )

    _add_seed(
        id="b2c3d4e5-f6a7-8901-bcde-f12345678901",
        name="Mariana Tek Product Guide",
        description="Complete guide to Mariana Tek fitness studio management software",
        agents=[MAIN_AGENT_NAME],
        source_path="knowledge_bases/mariana_tek_product_guide.txt",
        tags=["mariana-tek", "product-guide"],
        icon="document-text",
        icon_color="blue",
    )

    _add_seed(
        id="c3d4e5f6-a7b8-9012-cdef-234567890123",
        name="Palantir Equity Research",
        description=(
            "Q4 2025 / FY 2025 equity research report covering financials,"
            " guidance, and valuation for Palantir Technologies (PLTR)"
        ),
        agents=[MAIN_AGENT_NAME],
        source_path="knowledge_bases/palantir_equity_research.md",
        tags=["palantir", "equity-research", "financial-analysis"],
        icon="presentation-chart-bar",
        icon_color="indigo",
    )

    _add_seed(
        id="d4e5f6a7-b8c9-0123-defa-345678901234",
        name="Palantir Competitive Landscape",
        description=(
            "2026 competitive analysis of Palantir's positioning in the enterprise AI platform market"
            " against hyperscalers, defense specialists, and data platforms"
        ),
        agents=[MAIN_AGENT_NAME],
        source_path="knowledge_bases/palantir_competitive_landscape.md",
        tags=["palantir", "competitive-analysis", "market-research"],
        icon="chart-bar-square",
        icon_color="violet",
    )

    _add_seed(
        id="e5f6a7b8-c9d0-1234-efab-456789012345",
        name="Palantir Expert Call Transcript",
        description="AlphaSights expert network call transcript with a former Palantir AIP implementation lead",
        agents=[MAIN_AGENT_NAME],
        source_path="knowledge_bases/palantir_expert_call_transcript.md",
        tags=["palantir", "expert-network", "alphasights", "transcript"],
        icon="microphone",
        icon_color="amber",
    )
