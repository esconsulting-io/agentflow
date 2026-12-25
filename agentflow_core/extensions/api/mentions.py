"""Public mention definition, provider and entity resolver contracts."""

from agentflow_core.context.entity_resolvers import entity_resolver
from agentflow_core.integrations.availability import get_integration_availability
from agentflow_core.mentions.defaults import (
    mention_display_config,
    register_mention_definitions,
    system_mention_definition,
)
from agentflow_core.mentions.models import (
    DataObjectMentionConfig,
    MentionDataObject,
    MentionDataObjectField,
    MentionDefinition,
    MentionHydrationResult,
    MentionOption,
    MentionOptionHover,
    MentionOptionHoverField,
    MentionSearchContext,
)
from agentflow_core.mentions.provider_contract import MentionProviderError, MentionSearchProvider
from agentflow_core.mentions.providers import (
    is_mention_provider_registered,
    register_mention_provider as _register_mention_provider,
    register_placeholder_mention_provider,
)

__all__ = [
    "DataObjectMentionConfig",
    "MentionDataObject",
    "MentionDataObjectField",
    "MentionDefinition",
    "MentionHydrationResult",
    "MentionOption",
    "MentionOptionHover",
    "MentionOptionHoverField",
    "MentionProviderError",
    "MentionSearchContext",
    "MentionSearchProvider",
    "entity_resolver",
    "is_mention_provider_registered",
    "mention_display_config",
    "register_mention_definitions",
    "register_mention_provider",
    "register_placeholder_mention_provider",
    "system_mention_definition",
]


def register_mention_provider(provider: MentionSearchProvider) -> None:
    """Check live integration availability at lookup time, in the requesting tenant."""
    _register_mention_provider(provider, availability=get_integration_availability)
