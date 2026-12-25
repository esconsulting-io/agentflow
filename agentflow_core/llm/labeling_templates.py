"""
Labeling templates for batch processing tasks.

Each template pairs a system/user prompt with a strict JSON-schema
response_format (via the shared `strict_json_schema` helper) so the
model's output shape is enforced, not just suggested.
"""

from typing import Any

from agentflow_core.model_requests.response_formats import strict_json_schema

LABELING_TEMPLATES: dict[str, dict[str, Any]] = {
    "sentiment": {
        "system": "You are a sentiment analysis expert. Analyze the provided text and classify it.",
        "user_template": "Analyze the sentiment of the following text:\n\n{text}",
        "response_format": strict_json_schema(
            "sentiment_response",
            properties={
                "sentiment": {"type": "string", "enum": ["positive", "negative", "neutral"]},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            required=["sentiment", "confidence"],
        ),
    },
    "classification": {
        "system": "You are a text classification expert. Classify the provided text into the given categories.",
        "user_template": "Classify the following text:\n\n{text}\n\nCategories: {categories}",
        "response_format": strict_json_schema(
            "classification_response",
            properties={
                "category": {"type": "string"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            },
            required=["category", "confidence"],
        ),
    },
    "extraction": {
        "system": (
            "You are an entity extraction expert. Extract the specified entities "
            "from the provided text. For each entity include a character span "
            "(0-indexed `start` inclusive, `end` exclusive) pointing to the exact "
            "substring in the text."
        ),
        "user_template": (
            "Extract the following entities from the text:\n\nText: {text}\n\nEntities to extract: {entities}"
        ),
        "response_format": strict_json_schema(
            "extraction_response",
            properties={
                "entities": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string"},
                            "value": {"type": "string"},
                            "span": {
                                "type": "object",
                                "properties": {
                                    "start": {"type": "integer", "minimum": 0},
                                    "end": {"type": "integer", "minimum": 0},
                                },
                                "required": ["start", "end"],
                                "additionalProperties": False,
                            },
                        },
                        "required": ["type", "value", "span"],
                        "additionalProperties": False,
                    },
                },
            },
            required=["entities"],
        ),
    },
}

__all__ = ["LABELING_TEMPLATES"]
