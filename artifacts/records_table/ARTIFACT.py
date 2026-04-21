from typing import Any

from framework.artifacts import artifact


@artifact(
    type="records_table",
    label="Records",
    icon="table",
    default_status="Loaded",
    streaming_status="Loading",
    supports_streaming=False,
    description="A tabular view of CRM records loaded from a tool result.",
)
def summarize(result: dict[str, Any], _type: str) -> dict[str, Any]:
    # Cache-ref / tool-result driven — no LLM-emitted teaching prompt.
    from framework.tools.result_summarizers import _summarize_record_list

    summary = _summarize_record_list(result, "records")
    if "counts_by_object" in result:
        summary["counts_by_type"] = result["counts_by_object"]
    if "pagination" in result:
        summary["pagination"] = result["pagination"]
    return summary
