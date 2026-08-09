from typing import Any

from framework.artifacts import artifact
from framework.tools.result_summarizers import infer_record_object_type, summarize_record_list


@artifact(
    artifact_type="records_table",
    label="Records",
    icon="table",
    default_status="Loaded",
    in_progress_status="Loading",
    supports_streaming=False,
    display_mode="panel",
    export_formats=("csv", "xlsx"),
    default_export_format="xlsx",
    description="A clickable, editable CRM records table for cached Records-tool rows. Surface it by emitting the ref tag after a Records tool returns a cache_id; use for CRM record lists that need table UX — not for arbitrary SQL or aggregate rows.",
    agent=["MainAgent", "RecordsAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """
    **Records Table:** `<records_table ref="CACHE_ID" />` - emit after a Records tool returns a cache_id for CRM rows.
    Use for clickable, editable CRM record-list UX. Do not use this for arbitrary SQL, aggregate rows, or hand-authored
    table JSON.
    """
    summary = summarize_record_list(result, "records")
    if "counts_by_object" in result:
        summary["counts_by_type"] = result["counts_by_object"]
    if "pagination" in result:
        summary["pagination"] = result["pagination"]
    object_type = infer_record_object_type(result)
    if object_type:
        summary["object_type"] = object_type
    # ``summarize_record_list`` already derived ``total`` (totalSize/total/
    # count/len(items), in that order). Read it back here instead of a second
    # ``pagination.total`` lookup so the chip subtitle can't diverge from the
    # details payload the agent sees.
    total = summary["total"]
    title = f"{object_type.title()} records" if object_type else "Records"
    subtitle = f"{total} total"
    # ``title``/``subtitle`` are the standardized keys the inline card reads;
    # everything else in ``summary`` is the details payload the agent sees.
    summary["title"] = title
    summary["subtitle"] = subtitle
    return summary
