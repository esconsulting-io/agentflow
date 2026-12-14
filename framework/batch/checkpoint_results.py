"""Map a provider batch chunk's results back to the job's original item indexes."""

from __future__ import annotations

from typing import Any


def _format_checkpoint_results(
    *,
    job_id: str,
    item_chunk: list[tuple[int, Any]],
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    original_indexes = [original_index for original_index, _item in item_chunk]
    seen_local_indexes: set[int] = set()
    formatted: list[dict[str, Any]] = []
    for record in results:
        local_index = record.get("index")
        if not isinstance(local_index, int) or local_index < 0 or local_index >= len(original_indexes):
            raise RuntimeError(f"Batch job {job_id} returned invalid item index {local_index!r}")
        if local_index in seen_local_indexes:
            raise RuntimeError(f"Batch job {job_id} returned duplicate item index {local_index}")
        seen_local_indexes.add(local_index)
        formatted.append(
            {
                "index": original_indexes[local_index],
                "success": record["success"],
                "result": record["result"],
                "error": record["error"],
            }
        )
    if len(seen_local_indexes) != len(original_indexes):
        missing = sorted(set(range(len(original_indexes))) - seen_local_indexes)
        raise RuntimeError(f"Batch job {job_id} returned incomplete chunk results; missing indexes: {missing}")
    return formatted
