"""The parts of website extraction that need the optional ``[brand]`` extra (``extruct``, ``tldextract``).

Core installs and starts without the extra. Brand checks it before running (``require_brand_dependencies``), so the
functions here raise ``BrandUnavailableError`` only if someone calls them in an installation without it.
"""

from __future__ import annotations

from functools import cache
from typing import Any

from agentflow_core.first_party.brand import BrandUnavailableError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data

logger = get_logger()

_SEMANTIC_METADATA_SYNTAXES = ["json-ld", "microdata", "opengraph"]


def _missing_extra() -> BrandUnavailableError:
    return BrandUnavailableError("Brand requires the Core [brand] extra (extruct, tldextract)")


@cache
def _tld_extractor() -> Any:
    try:
        import tldextract  # noqa: PLC0415  # LAYER-1[optional-sdk]: the optional [brand] extra loads only when a website is read
    except ImportError:  # the optional [brand] extra is not installed
        raise _missing_extra() from None
    return tldextract.TLDExtract(suffix_list_urls=(), fallback_to_snapshot=True, include_psl_private_domains=True)


def registered_domain_parts(hostname: str) -> Any:
    """``tldextract``'s split of ``hostname`` (subdomain, domain, suffix), from the bundled suffix snapshot."""
    return _tld_extractor()(hostname)


def extract_semantic_metadata(html: str, base_url: str) -> dict[str, Any]:
    """Embedded JSON-LD, microdata and OpenGraph metadata; empty when the page's structured data is malformed."""
    try:
        import extruct  # noqa: PLC0415  # LAYER-1[optional-sdk]: the optional [brand] extra loads only when a website is read
    except ImportError:  # the optional [brand] extra is not installed
        raise _missing_extra() from None
    try:
        metadata = extruct.extract(
            html,
            base_url=base_url,
            syntaxes=_SEMANTIC_METADATA_SYNTAXES,
            errors="ignore",
            uniform=True,
            with_og_array=True,
        )
    except Exception as exc:  # noqa: BLE001 - malformed structured data should not block scraping
        logger.info(
            "Structured metadata extraction skipped",
            event="website_to_brand.semantic_metadata_skipped",
            data={"url": base_url, **exception_log_data(exc)},
            exc_info=True,
        )
        return {}
    return metadata if isinstance(metadata, dict) else {}
