"""Artifact registration for ``records_table``."""

from __future__ import annotations

from framework.artifacts import artifact
from framework.tools.result_summarizers import _summarize_record_list


@artifact(
    type="records_table",
    label="Records",
    icon="table",
    default_status="Loaded",
    streaming_status="Loading",
    supports_streaming=False,
)
def summarize(result: dict, _tool_name: str) -> dict:
    summary = _summarize_record_list(result, "records")
    if "counts_by_object" in result:
        summary["counts_by_type"] = result["counts_by_object"]
    if "pagination" in result:
        summary["pagination"] = result["pagination"]
    return summary
