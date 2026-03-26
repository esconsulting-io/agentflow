"""
Account Research Tools Package

Individual micro-tools for fetching company data from various sources:
- News and announcements (NewsAPI, Google, Yahoo Finance, FMP)
- Financial data and SEC filings (SEC EDGAR, FMP, Yahoo Finance)
- Company registry data (OpenCorporates)
- Stock quotes and charts (Yahoo Finance, FMP)
- Company news digest (LLM-powered, artifact-backed)

All tools are automatically discovered via @tool decorators.
"""

# Ensure sub-modules with @tool decorators are imported for auto-discovery
# (the framework scanner only goes 2 levels deep from the `tools` root)
from tools.research.account_research import account_summary as _account_summary  # noqa: F401
from tools.research.account_research import company_news as _company_news  # noqa: F401
