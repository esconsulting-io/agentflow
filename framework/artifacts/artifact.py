"""
Artifact lifecycle registry.

Each artifact type is declared in its own folder under ``artifacts/`` and
registered via the ``@artifact`` decorator:

    @artifact(type="draft_email", label="Email", icon="email",
              agent=["MainAgent"], actions={"sent": "sent_at"})
    def summarize(content, _type):
        \"\"\"**Email Draft:** `<draft_email>...</draft_email>` ...\"\"\"
        return {"to": content.get("to", "?"), ...}

The decorator treats the decorated function's docstring as the teaching
prompt (auto-registered as an ``artifact_<type>`` static prompt block so
the LLM sees it in the system prompt) and the function body as the
summarizer (``(content, type) -> dict`` interface consumed by the context
writer, streaming middleware, and cache-ref expansion).

The registry is consumed by the context writer, streaming middleware, and
the ``/artifact-types`` API endpoint. Discovery at startup imports every
``artifacts/<type>/ARTIFACT.py`` file, triggering each decorator.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import inspect
from typing import Any

from framework.prompts.block_registry import normalize_agents

Summarizer = Callable[[dict[str, Any], str], dict[str, Any]]


def _artifact_agents(agent: str | list[str] | None) -> tuple[str, ...]:
    """Artifact specs store agents as a tuple (frozen dataclass)."""
    return tuple(normalize_agents(agent))


@dataclass(frozen=True)
class Artifact:
    """Lifecycle spec for a single artifact type."""

    type_name: str
    label: str
    icon: str
    summarizer: Summarizer
    default_status: str
    streaming_status: str
    actions: dict[str, str | None] = field(default_factory=dict)
    supports_streaming: bool = True
    display_mode: str = "panel"
    prompt: str | None = None
    agents: tuple[str, ...] = ()

    @property
    def inline_title(self) -> str:
        """Derive inline card title from label (sentence-case)."""
        label = self.label
        if len(label) > 1:
            return label[0] + label[1:].lower()
        return label


ARTIFACTS: dict[str, Artifact] = {}

# Artifact teaching blocks render in the capabilities band after framework-shipped
# capabilities blocks (whose orders go up to 99) but before any unordered customer
# additions. Shared across every artifact to preserve their relative ordering.
_ARTIFACT_BLOCK_ORDER: int = 500


def artifact(
    *,
    type: str,
    label: str,
    icon: str,
    agent: str | list[str] | None = None,
    actions: dict[str, str | None] | None = None,
    default_status: str = "Draft",
    streaming_status: str = "",
    supports_streaming: bool = True,
    display_mode: str = "panel",
) -> Callable[[Summarizer], Summarizer]:
    """Decorator that registers an artifact type from a summarizer function.

    The decorated function is the summarizer (``(content, type) -> dict``).
    Its docstring — if present — becomes the teaching prompt block the LLM
    sees in the system prompt (via auto-registration as a static
    ``artifact_<type>`` block). Without a docstring the artifact still
    registers, but no per-agent teaching block is created.

    ``agent`` scopes which agents receive the teaching prompt. Accepts a
    string, a list, or ``None``. Artifacts without an ``agent`` list (e.g.
    purely tool-result-driven types like ``records_table``, ``calendar``)
    still appear in the global artifact catalog but add nothing to any
    agent's base prompt.

    ``actions`` maps *action_name* → *timestamp_key* for user-initiated
    state transitions (e.g. ``{"sent": "sent_at"}``).

    ``display_mode`` controls frontend rendering: ``"panel"`` (compact
    card + right-side panel) or ``"inline"`` (full component in chat).

    Example:

        @artifact(type="draft_email", label="Email", icon="email",
                  agent=["MainAgent"], actions={"sent": "sent_at"},
                  default_status="Draft", streaming_status="Composing")
        def summarize(content, _type):
            \"\"\"**Email Draft:** ...\"\"\"
            return {...}
    """

    def decorator(fn: Summarizer) -> Summarizer:
        doc = inspect.getdoc(fn) or None  # getdoc strips leading whitespace consistently
        _register_artifact(
            type=type,
            label=label,
            icon=icon,
            summarizer=fn,
            agent=agent,
            actions=actions,
            default_status=default_status,
            streaming_status=streaming_status,
            supports_streaming=supports_streaming,
            display_mode=display_mode,
            prompt=doc,
        )
        return fn

    return decorator


def _register_artifact(
    *,
    type: str,
    label: str,
    icon: str,
    summarizer: Summarizer,
    agent: str | list[str] | None = None,
    actions: dict[str, str | None] | None = None,
    default_status: str = "Draft",
    streaming_status: str = "",
    supports_streaming: bool = True,
    display_mode: str = "panel",
    prompt: str | None = None,
) -> None:
    """Internal artifact registration — use the ``@artifact`` decorator instead.

    Kept as a private helper because the decorator is the only public surface,
    and because some internal code (cache-ref auto-derivation in ``@tool``) still
    registers artifacts programmatically.
    """
    agents = _artifact_agents(agent)
    ARTIFACTS[type] = Artifact(
        type_name=type,
        label=label,
        icon=icon,
        summarizer=summarizer,
        default_status=default_status,
        streaming_status=streaming_status,
        actions=actions or {},
        supports_streaming=supports_streaming,
        display_mode=display_mode,
        prompt=prompt,
        agents=agents,
    )

    # Register the artifact's teaching prompt as a real static prompt block so
    # the normal registry path handles rendering — no artifact_* special cases.
    if prompt and agents:
        from framework.prompts.block_registry import static_block

        static_block(
            f"artifact_{type}",
            prompt,
            agent=list(agents),
            category="capabilities",
            order=_ARTIFACT_BLOCK_ORDER,
            description=f"{label} artifact XML schema and revision syntax",
        )
    elif prompt and not agents:
        # A docstring was written (so the author meant it as a teaching prompt)
        # but no ``agent=`` targeting was declared. Elsewhere in the framework
        # an empty agent list means "all agents"; for artifact teaching blocks
        # we intentionally keep the asymmetry — tool-result-driven types like
        # ``calendar`` and ``records_table`` must not leak teaching into every
        # agent's base prompt. Warn so the mismatch is visible instead of
        # silently dropping the docstring.
        from framework.logging.enhanced_logger import get_logger

        get_logger().warning(
            "artifact %r has a docstring but no agent= targeting, so no teaching "
            "prompt block was registered. Either add agent=[...] to publish the "
            "teaching to specific agents, or remove the docstring if this is a "
            "tool-result-only artifact (e.g. calendar, records_table).",
            type,
        )


def derive_status(spec: Artifact, state: dict[str, Any]) -> str:
    """Derive human-readable status from artifact state using the spec's actions."""
    for action_name in reversed(list(spec.actions)):
        if state.get(action_name):
            return action_name
    return spec.default_status
