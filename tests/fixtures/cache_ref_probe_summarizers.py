"""Cache summarizer for the cache-ref probe tool, registered apart from the probe's ``@artifact``.

Extensions register their read tools' summarizers in a shared module, not beside the artifact
type that displays them; the probe reproduces that layout.
"""

from agentflow_core.tools.result_summarizers import register_cached_tool

PROBE_TOOL = "cache_ref_probe_tool"


def register_probe_summarizer() -> None:
    register_cached_tool(tool_name=PROBE_TOOL, summarizer=lambda _result: {"title": "Probe"}, items_key="")
