"""First-party pricing pages the reviewed provider rate cards were priced from.

These are documentation anchors recorded on the rate cards AgentFlow publishes,
not a runtime data source: nothing in the request path fetches them. The nightly
``scripts/verify_published_provider_pricing.py`` drift check is the only reader
that visits the URLs.
"""

from __future__ import annotations

from decimal import Decimal

OPENAI_MODEL_PRICING_URL = "https://developers.openai.com/api/docs/pricing.md"
ANTHROPIC_PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
GOOGLE_PRICING_URL = "https://ai.google.dev/gemini-api/docs/pricing"
XAI_TTS_PRICING_URL = "https://docs.x.ai/developers/models/text-to-speech"
XAI_TTS_UNIT_PRICE = Decimal("15")

__all__ = [
    "ANTHROPIC_PRICING_URL",
    "GOOGLE_PRICING_URL",
    "OPENAI_MODEL_PRICING_URL",
    "XAI_TTS_PRICING_URL",
    "XAI_TTS_UNIT_PRICE",
]
