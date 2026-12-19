"""How long one user's stored OAuth MCP tool list may be used, judged when it is read.

A change notification normally suspends the user's tools until a refresh stores a new list. A server that notifies
during every refresh would keep them suspended for good, so a refresh that was already answering a notification is
stored even when another one arrived while it ran. That list is usable for ``UNSETTLED_TOOL_ACCESS_SECONDS`` only.
Readers enforce the limit themselves, so it holds when no worker is running to withdraw anything.

Two columns of ``mcp_credentials`` carry the state, where a server's own freshness hint is never before the refresh:

=====================================  ================================================================
``tool_projection_refreshed_at``       ``tool_projection_refresh_after``
=====================================  ================================================================
NULL                                   NULL: never stored. Otherwise: suspended by a notification.
set                                    NULL, or not before ``refreshed_at``: settled.
set                                    before ``refreshed_at``: unsettled, another refresh is owed.
=====================================  ================================================================
"""

from datetime import datetime, timedelta

# A fixed limit on access, deliberately not derived from the configurable poll interval. The default 60-second poll
# settles a list one interval plus one refresh after it was stored; the rest is room for that refresh.
UNSETTLED_TOOL_ACCESS_SECONDS = 75

# Moves the marker of an unsettled list, so that a refresh already in flight sees it was notified again, without
# moving ``refreshed_at`` and with it the limit.
UNSETTLED_MARKER_STEP = timedelta(microseconds=1)

# Expects the ``mcp_credentials`` row as ``credential`` and binds ``access_checked_at``, ``projection_max_stale`` and
# ``unsettled_access_seconds``.
TOOL_ACCESS_IS_CURRENT = """(
    credential.tool_projection_refreshed_at
        > CAST(:access_checked_at AS timestamptz) - make_interval(secs => :projection_max_stale)
    AND (
        credential.tool_projection_refresh_after IS NULL
        OR credential.tool_projection_refresh_after >= credential.tool_projection_refreshed_at
        OR (
            credential.tool_projection_refreshed_at
                > CAST(:access_checked_at AS timestamptz) - make_interval(secs => :unsettled_access_seconds)
            AND (credential.token_expires_at IS NULL
                 OR credential.token_expires_at > CAST(:access_checked_at AS timestamptz))
        )
    )
)"""


def answers_notification(refreshed_at: datetime | None, refresh_after: datetime | None) -> bool:
    """Whether a refresh starting from this state answers a change notification."""
    return refresh_after is not None and (refreshed_at is None or refresh_after < refreshed_at)
