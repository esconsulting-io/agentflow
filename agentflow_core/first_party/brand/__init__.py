"""Managed brand rendering and website autofill, shipped by default for compatibility."""

from importlib.util import find_spec
from pathlib import Path

from agentflow_core.content_sources.first_party import BRAND_MODULE, first_party_enabled
from agentflow_core.extensions import AgentFlowExtension


class BrandUnavailableError(RuntimeError):
    """The optional managed Brand capability cannot run in this installation."""


def require_brand_dependencies() -> None:
    missing = [name for name in ("extruct", "tldextract") if find_spec(name) is None]
    if missing:
        raise BrandUnavailableError(
            "Brand requires the Core [brand] extra; missing dependencies: " + ", ".join(missing)
        )


def require_brand_capability() -> None:

    if not first_party_enabled(BRAND_MODULE):
        raise BrandUnavailableError("The Brand contribution is not enabled in this installation.")
    require_brand_dependencies()


extension = AgentFlowExtension(
    id="agentflow-brand",
    version="0.1.0",
    register=require_brand_dependencies,
    content_root=Path(__file__).resolve().parent / "content",
)
