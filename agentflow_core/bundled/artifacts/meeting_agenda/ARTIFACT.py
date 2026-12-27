from agentflow_core.artifacts.snapshot import register_snapshot

register_snapshot(
    __file__,
    "Agenda",
    "Show a chronological schedule for a conference, itinerary, workshop, meeting or other event. "
    "Supply a short title and events with unique IDs, titles and start/end times with UTC offsets. "
    "For all-day events use all_day=true and dates with an exclusive end. Include locations and descriptions if known.",
)
