"""Exact event-icon keys shared by native and A2MDX timeline contracts."""

from typing import Literal, get_args

TimelineIcon = Literal[
    "calendar",
    "flag",
    "check_circle",
    "progress-circle-3-of-4",
    "clock",
    "warning",
    "bolt",
    "email",
    "phone",
    "document_text",
    "building_office",
    "user",
    "group",
    "map_pin",
    "globe_alt",
    "code_bracket",
    "currency_dollar",
    "presentation_chart_bar",
    "sparkles",
    "chat",
    "beaker",
    "play",
    "pause",
    "lock",
    "link",
]
TIMELINE_ICON_KEYS = frozenset(get_args(TimelineIcon))
