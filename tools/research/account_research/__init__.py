"""
Account Research Tools Package

Individual micro-tools for fetching company data from various sources:
- Account summary (LLM-generated briefings with recommendations)
- Company news digest (multi-source orchestrator, LLM-synthesized)
- Account health assessment (risk level, signals, risk factors)
- Account recommendations (cached from account summary)

All tools are automatically discovered via @tool decorators.
"""

# Ensure sub-modules with @tool decorators are imported for auto-discovery
# (the framework scanner only goes 2 levels deep from the `tools` root)
from tools.research.account_research import (
    account_health as _account_health,  # noqa: F401
    account_recommendations as _account_recommendations,  # noqa: F401
    account_summary as _account_summary,  # noqa: F401
    churn_likelihood as _churn_likelihood,  # noqa: F401
    company_news as _company_news,  # noqa: F401
)
from tools.research.account_research.sources import news_api as _news_api  # noqa: F401
