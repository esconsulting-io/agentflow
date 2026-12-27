from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Meeting invitation",
    "Draft a meeting invitation with title and agenda. Supply date and endDate (YYYY-MM-DD), "
    "start and end (24-hour HH:mm, end after start across both dates), and timeZone (IANA identifier). Use comma-separated email "
    "addresses for recipients. Ask for missing addresses or ambiguous times and zones. Never invent addresses, send or book.",
    draft=True,
)
