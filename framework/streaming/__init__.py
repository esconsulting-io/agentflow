"""
Streaming utilities for processing LLM output streams.
"""

from framework.streaming.artifact_middleware import ArtifactMiddleware, wrap_stream_with_artifact_middleware
from framework.streaming.artifact_parsers import ARTIFACT_TYPES, parse_artifact_xml, register_artifact_type
from framework.streaming.context_builder import (
    build_messages_for_llm,
    build_messages_with_history,
    extract_artifact_actions,
    format_system_context,
)

__all__ = [
    "ArtifactMiddleware",
    "wrap_stream_with_artifact_middleware",
    "ARTIFACT_TYPES",
    "parse_artifact_xml",
    "register_artifact_type",
    "build_messages_for_llm",
    "build_messages_with_history",
    "extract_artifact_actions",
    "format_system_context",
]
