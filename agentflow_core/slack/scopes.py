"""Which Slack bot scope names an app manifest can request.

Slack's granular bot scopes are ``resource:action`` names, where either part may be dotted (``chat:write.public``,
``links.embed:write``, ``users.profile:read``). ``commands`` and ``incoming-webhook`` are the only bare bot scopes.
Classic-app scopes such as ``read``, ``post``, ``bot`` or ``client``, and identity scopes, are rejected by
``apps.manifest.validate`` with ``invalid_manifest``, so they are rejected here before Slack is called.
"""

from __future__ import annotations

from collections.abc import Iterable
import re

SLACK_BOT_SCOPE_PATTERN = r"^(?:commands|incoming-webhook|[a-z_]+(?:\.[a-z_]+)*:[a-z_]+(?:\.[a-z_]+)*)$"
_SLACK_BOT_SCOPE_RE = re.compile(SLACK_BOT_SCOPE_PATTERN)


def invalid_bot_scopes(scopes: Iterable[str]) -> list[str]:
    """The scopes an app manifest cannot request as bot scopes, in their given order."""
    return [scope for scope in scopes if not _SLACK_BOT_SCOPE_RE.fullmatch(scope)]
