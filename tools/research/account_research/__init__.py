"""
Account Research Tools Package

Individual micro-tools for fetching company data from various sources:
- Account summary (LLM-generated briefings with recommendations)
- Company news digest (multi-source orchestrator, LLM-synthesized)
- Account health assessment (risk level, signals, risk factors)
- Account recommendations (LLM-generated, persisted to the Core API; freshness-gated)
- Activity timelines (interleaved email + meeting activity)
- Hiring signals (TheirStack job posting aggregator)
- Social mentions (official X API)
- Technographics (TechnologyChecker)

All tools are automatically discovered via @tool decorators.
"""
