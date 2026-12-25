"""Standardized preview shape for artifact summarizers.

The artifact ``preview`` is the bridge between agent and UI:

- The backend ``summarize(content)`` function returns a dict.
- That dict is (a) embedded into durable system events the LLM replays
  on subsequent turns, and (b) rendered by the inline card chip + detail
  panels in the chat UI.

Every summarizer must include a ``title`` field — the single universal
string the inline card renders. ``subtitle`` is optional; other factual
fields stay in the summary, while a ``preview`` excerpt is lifted beside
that summary on replay. The framework validates the shape on every
summarizer invocation, so a missing ``title`` fails loud at call time
instead of silently rendering an empty chip.
"""

from __future__ import annotations

from typing import Any

from bs4 import BeautifulSoup, Comment

from agentflow_core.artifacts.custom_renderer import is_generated_custom_artifact_type
from agentflow_core.artifacts.summarizers import get_summarizer, is_registered

_MAX_OUTLINE_HEADINGS = 12


def html_outline(html: Any) -> tuple[str, str]:
    """Return a bounded visible-text preview and facts for an HTML document."""
    if not isinstance(html, str) or not html:
        return "", ""

    soup = BeautifulSoup(html, "html.parser")
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()
    for hidden in soup(["script", "style", "title", "template", "noscript"]):
        hidden.decompose()

    headings = [" ".join(heading.get_text(" ", strip=True).split()) for heading in soup.find_all(["h1", "h2", "h3"])]
    headings = [heading for heading in headings if heading]
    visible_text = " ".join(soup.get_text(" ", strip=True).split())
    word_count = len(visible_text.split())
    facts = f"{word_count} word{'s' if word_count != 1 else ''}"
    if headings:
        facts = f"{len(headings)} section{'s' if len(headings) != 1 else ''} · {facts}"
        preview = "\n".join(heading[:120] for heading in headings[:_MAX_OUTLINE_HEADINGS])
        return preview[:200], facts
    return visible_text[:200], facts


def validate_preview(name: str, preview: Any) -> dict[str, Any]:
    """Validate the shape a summarizer returned and echo it back.

    Returns the validated dict unchanged. Raises ``TypeError`` if the
    summarizer returned something other than a dict, or ``ValueError`` if
    ``title`` is missing or not a non-empty string. Additional factual keys
    stay in the replay summary; an optional ``preview`` excerpt is lifted
    beside that summary for the agent.
    """
    if not isinstance(preview, dict):
        raise TypeError(
            f"Artifact {name!r} summarizer returned {type(preview).__name__} "
            f"but must return a dict. Include a 'title' key (str) as the minimum."
        )
    title = preview.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError(
            f"Artifact {name!r} summarizer returned a dict without a non-empty "
            f"'title' string. The title is what the inline chat card renders; it must "
            f"always be present. Got preview keys: {sorted(preview.keys())}"
        )
    return preview


def compute_artifact_preview(name: str, content: Any) -> dict[str, Any] | None:
    """Run the registered summarizer for ``name`` and return the
    validated preview dict.

    Generated custom types project their explicit instance ``title`` directly.
    Other types return ``None`` when no summarizer is registered (unknown or tenant
    type without a framework definition) or the summarizer returns falsy —
    callers should fall back to a default chip label in that case. Caller
    is expected to pass the artifact's current ``content`` dict; ``state``
    is intentionally not threaded through because the preview describes
    what the artifact IS, not where it is in its lifecycle (the status
    label handles that).

    Validation is strict: non-dict ``content`` raises ``TypeError`` so
    corrupt artifact content surfaces loudly rather than rendering a
    misleading empty preview, and a summarizer that returns a non-dict or
    a dict missing ``title`` raises loudly so a registration bug surfaces
    at first fetch rather than rendering a blank chip indefinitely. Both
    callers catch these and degrade to a no-preview response with a loud
    warning log carrying the artifact id.
    """

    if not is_registered(name):
        if is_generated_custom_artifact_type(name) and isinstance(content, dict):
            title = content.get("title")
            if isinstance(title, str) and title.strip():
                return {"title": title}
        return None
    if not isinstance(content, dict):
        raise TypeError(
            f"Artifact {name!r} content is {type(content).__name__} but must be a dict to "
            f"summarize. Corrupt artifact content cannot produce a meaningful preview."
        )
    summarizer = get_summarizer(name)
    raw = summarizer(content)
    if not raw:
        return None
    return validate_preview(name, raw)


__all__ = ["compute_artifact_preview", "html_outline", "validate_preview"]
