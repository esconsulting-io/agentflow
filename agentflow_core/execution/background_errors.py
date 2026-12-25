"""A resumable interruption shared by foreground and background writers."""

from __future__ import annotations


class BackgroundTurnDeferred(Exception):
    """A background turn yielded; its durable job is deferred, not failed."""
