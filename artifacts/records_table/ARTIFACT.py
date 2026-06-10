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
    display_mode="canvas",
    description="Clickable CRM records table for cached Records-tool rows.",
    agent=["MainAgent", "RecordsAgent"],
)
def summarize(result: dict[str, Any]) -> dict[str, Any]:
    """**Records Table:**
    `<records_table ref="CACHE_ID" />` — cached Records-tool CRM rows requiring
    clickable record-table UX. Not for arbitrary SQL or aggregate rows.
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
