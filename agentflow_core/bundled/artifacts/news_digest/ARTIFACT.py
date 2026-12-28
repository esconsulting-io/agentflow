from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "News digest",
    "Show dated company news in the supplied order. Keep the summary in description and the publisher in source. "
    "Use the original article URL in url. Include supplied thumbnail, thumbnail_alt and publisher favicon when available. "
    "Prefer a vector or at least 32px favicon. Omit missing fields. Never invent URLs or repeat the source in the summary.",
)
