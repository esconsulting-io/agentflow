"""
Labeling templates for batch processing tasks.

This module provides templates for various labeling and data processing operations.
"""

from typing import Any

# Template definitions for labeling tasks
LABELING_TEMPLATES: dict[str, dict[str, Any]] = {
    "sentiment": {
        "system": "You are a sentiment analysis expert. Analyze the provided text and classify it.",
        "user_template": "Analyze the sentiment of the following text:\n\n{text}",
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "sentiment_response",
                "schema": {
                    "type": "object",
                    "properties": {
                        "sentiment": {"type": "string", "enum": ["positive", "negative", "neutral"]},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["sentiment", "confidence"],
                },
            },
        },
    },
    "classification": {
        "system": "You are a text classification expert. Classify the provided text into the given categories.",
        "user_template": "Classify the following text:\n\n{text}\n\nCategories: {categories}",
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "classification_response",
                "schema": {
                    "type": "object",
                    "properties": {
                        "category": {"type": "string"},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["category", "confidence"],
                },
            },
        },
    },
    "extraction": {
        "system": (
            "You are an entity extraction expert. "
            "Extract the specified entities from the provided text."
        ),
        "user_template": (
            "Extract the following entities from the text:\n\n"
            "Text: {text}\n\n"
            "Entities to extract: {entities}"
        ),
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "extraction_response",
                "schema": {
                    "type": "object",
                    "properties": {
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
                                            "start": {"type": "integer"},
                                            "end": {"type": "integer"},
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "required": ["entities"],
                },
            },
        },
    },
}

__all__ = ["LABELING_TEMPLATES"]
