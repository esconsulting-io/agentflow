"""Public contract for an install-time AgentFlow extension."""

from framework.content_sources import SUPPORTED_CONTENT_SUBDIRS
from framework.content_sources.descriptors import (
    AgentFlowExtension,
    EvaluationQuestionSetContribution,
    ExtensionMigrationSet,
    InvalidExtensionError,
)
from framework.exceptions import ExtensionContributionError

EXTENSION_API_VERSION = 1
EXTENSION_EXPORT_NAME = "extension"
SUPPORTED_EXTENSION_CONTENT_SUBDIRS = (*SUPPORTED_CONTENT_SUBDIRS, "eval_question_sets")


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
