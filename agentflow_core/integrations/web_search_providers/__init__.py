"""Web search providers ``search_web`` can call, keyed by integration id."""

from framework.integrations.web_search_providers.contract import WebSearchProvider
from framework.integrations.web_search_providers.exa import EXA
from framework.integrations.web_search_providers.parallel import PARALLEL
from framework.integrations.web_search_providers.perplexity import PERPLEXITY
from framework.provider_catalog.web_search import web_search_provider_ids

WEB_SEARCH_PROVIDERS: dict[str, WebSearchProvider] = {
    provider.provider_id: provider for provider in (PERPLEXITY, EXA, PARALLEL)
}

if set(WEB_SEARCH_PROVIDERS) != set(web_search_provider_ids()):
    raise RuntimeError(
        f"Web search provider modules {sorted(WEB_SEARCH_PROVIDERS)} differ from the integrations declaring the "
        f"web_search capability {sorted(web_search_provider_ids())}"
    )

__all__ = ["WEB_SEARCH_PROVIDERS"]
