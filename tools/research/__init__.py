"""
Research Tools Package

This package contains tools for web search, deep research, URL context extraction,
account intelligence, and activity timelines.
All tools are automatically discovered via @tool decorators.
"""

# Ensure activity_timeline tools are discovered (2+ levels deep from tools root)
from tools.research import activity_timeline as _activity_timeline  # noqa: F401
