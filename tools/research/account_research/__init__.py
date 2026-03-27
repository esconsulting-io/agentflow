"""
Account Research Tools Package

Individual micro-tools for fetching company data from various sources:
- News and announcements (NewsAPI, Google Custom Search)
- Financial data and SEC filings (SEC EDGAR)
- Company registry data (OpenCorporates)
- Social discussion and sentiment (Reddit)
- Company news digest (multi-source orchestrator, LLM-synthesized, artifact-backed)

All tools are automatically discovered via @tool decorators.
"""

# Ensure sub-modules with @tool decorators are imported for auto-discovery
# (the framework scanner only goes 2 levels deep from the `tools` root)
from tools.research.account_research import account_summary as _account_summary  # noqa: F401
from tools.research.account_research import company_news as _company_news  # noqa: F401
from tools.research.account_research.sources import news_api as _news_api  # noqa: F401
