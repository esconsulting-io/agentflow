"""Public contract for an install-time AgentFlow extension."""

from agentflow_core.content_sources.descriptors import (
    EXTENSION_API_VERSION,
    EXTENSION_EXPORT_NAME,
    SUPPORTED_EXTENSION_CONTENT_SUBDIRS,
    AgentFlowExtension,
    EvaluationQuestionSetContribution,
    ExtensionMigrationSet,
    InvalidExtensionError,
)
from agentflow_core.exceptions import ExtensionContributionError

__all__ = [
    "EXTENSION_API_VERSION",
    "EXTENSION_EXPORT_NAME",
    "SUPPORTED_EXTENSION_CONTENT_SUBDIRS",
    "AgentFlowExtension",
    "EvaluationQuestionSetContribution",
    "ExtensionContributionError",
    "ExtensionMigrationSet",
    "InvalidExtensionError",
]
