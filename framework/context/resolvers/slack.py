"""
Slack entity resolver — resolves @ mention refs for Slack channels and users.

Wraps the existing slack_context_service for use with the entity resolver registry.
"""

from __future__ import annotations

from typing import Any

from framework.context.entity_resolvers import entity_resolver
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@entity_resolver("slack")
async def resolve_slack_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve Slack entity @ mentions via the Slack context service."""
    from framework.services.slack_context_service import get_slack_entity_contexts

    return await get_slack_entity_contexts(refs)
