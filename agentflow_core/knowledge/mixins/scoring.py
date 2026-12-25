"""Freshness (time-decay) scoring for search results."""

from datetime import datetime, timezone
import math

from agentflow_core.knowledge.document import Document
from agentflow_core.knowledge.utils import parse_chunk_timestamp


def apply_freshness_boost(
    results: list[tuple[Document, float]],
    half_life_days: float,
) -> list[tuple[Document, float]]:
    """Multiply each score by ``exp(-ln 2 * age_days / half_life_days)``.

    The age comes from the chunk's ``modified_date``, else its
    ``created_date``. A chunk with neither keeps its score. A malformed date
    raises ``ValueError`` naming the chunk.
    """
    now = datetime.now(timezone.utc)
    decay_lambda = math.log(2) / half_life_days

    boosted = []
    for doc, score in results:
        date_value = doc.metadata.get("modified_date") or doc.metadata.get("created_date")
        if date_value is None:
            boosted.append((doc, score))
            continue
        try:
            stamped = parse_chunk_timestamp(date_value)
        except ValueError as e:
            raise ValueError(f"Chunk {doc.id!r} has a malformed date for freshness scoring: {e}") from e
        age_days = max((now - stamped).total_seconds() / 86400.0, 0.0)
        boosted.append((doc, score * math.exp(-decay_lambda * age_days)))

    return boosted
