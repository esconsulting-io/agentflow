"""Curated, status-free integration directory metadata.

Topics are generic nouns, never provider brands. Service identifiers explicitly
identify overlaps across integration families; names are not identity evidence.
"""

from __future__ import annotations

import re

from agentflow_core.utils.validation import is_unpadded_str

TOPIC_PATTERN = r"^[a-z]+( [a-z]+)?$"


def validate_directory_metadata(*, summary: object, topic: object, keywords: object, service: object) -> None:
    if not isinstance(summary, str) or not is_unpadded_str(summary) or not 1 <= len(summary) <= 180 or "\n" in summary:
        raise ValueError("directory summary must be one unpadded line of 1–180 characters")
    if not isinstance(topic, str) or len(topic) > 24 or re.fullmatch(TOPIC_PATTERN, topic) is None:
        raise ValueError("directory topic must be one or two generic lowercase words, at most 24 characters")
    if not isinstance(service, str) or re.fullmatch(r"[a-z][a-z0-9_]{1,63}", service) is None:
        raise ValueError("directory service must be an explicit lowercase service identifier")
    if not isinstance(keywords, tuple) or not 1 <= len(keywords) <= 12:
        raise ValueError("directory keywords must contain 1–12 search terms")
    if len(set(keywords)) != len(keywords) or any(
        not isinstance(word, str) or not 1 <= len(word) <= 32 or not is_unpadded_str(word) or word != word.lower()
        for word in keywords
    ):
        raise ValueError("directory keywords must be unique lowercase unpadded terms of at most 32 characters")
