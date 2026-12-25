"""Copy-starting-point for a new artifact type.

To add a new artifact:

  1. Copy this folder to ``artifacts/<my_type>/`` (drop the ``_`` prefix —
     underscore folders are skipped by discovery).
  2. Update BOTH the folder name AND the ``name=`` kwarg below — they must
     match or discovery will log a mismatch warning at startup.
  3. Fill in ``label`` (required, user-visible chip), ``description``
     (one-sentence summary shown in the /artifact-types catalog), and
     optional ``icon``.
  4. Declare ``content_schema`` (a Pydantic model describing the content
     dict) so the schema is published to the ``/artifact-types/schemas``
     endpoint for API consumers and frontend type generation.
  5. Declare ``actions`` as a dict keyed by action name. Use
     ``StateAction(timestamp_key="...")`` for flags that fire on
     ``PATCH /state`` transitions (e.g. ``sent``) and
     ``EventAction(summary_schema=..., triggers_follow_up=True)`` for
     multi-event actions that post to ``/artifacts/{id}/action``
     (e.g. ``choice_selected``).
  6. Declare ``state_schema`` when the artifact has user/action state. Keep
     lifecycle fields typed there instead of scattering raw dict keys through
     endpoints.
  7. Write the teaching prompt the LLM should see when it considers emitting
     this artifact. Two equivalent options:
       - **``PROMPT.md`` alongside this file** (recommended for multi-line
         content) — cleaner to author, syntax-highlighted in editors, and
         keeps backticked XML examples away from Python string escaping.
       - **Docstring on ``summarize``** (below) — used when no ``PROMPT.md``
         is found. Handy for short one-liners.
     Either way, ``available_artifacts`` renders it verbatim.
  8. Replace the function body with a summarizer that maps the artifact's
     validated content to a compact preview dict for message history: a
     non-empty ``title``, facts about the content, and a ``preview`` key
     holding a short verbatim excerpt of it.
  9. Render the type in your client. ``GET /api/v1/artifact-types`` lists
     each type's label, icon, display mode, actions, and render spec; ``icon``
     is a key from ``framework.ui_icon_contract.UI_ICON_KEYS``. Backend
     metadata should own labels, icons, display mode, and action semantics
     wherever possible, so a client needs type-specific code only for the
     content body.
 10. If a tool creates this artifact, return ordinary JSON containing its
     exact ID in ``artifact_ids``. Tools do not present artifacts; the receiving
     agent chooses which IDs to reference in its response.

Run ``python scripts/inspect_artifact.py my_type`` to verify discovery
picked it up and the schemas resolved correctly.
"""

from typing import Any

from pydantic import BaseModel, Field

from agentflow_core.artifacts import EventAction, ProgressPhrase, StateAction, artifact


class MyTypeContent(BaseModel):
    """Shape of ``<my_type>`` content the LLM emits."""

    field: str = Field(description="What this field represents.")


class MyTypeEventSummary(BaseModel):
    """Summary payload the frontend sends on each user event."""

    # Example: record what the user did for the agent's next turn.
    field_changed: str


class MyTypeState(BaseModel):
    """Shape of the artifact's runtime ``state`` dict."""

    completed: bool = False


@artifact(
    name="my_type",  # MUST match the folder name once renamed.
    label="My Type",
    description="One-sentence summary of what this artifact represents.",
    icon="sparkles",
    in_progress_status="Composing",
    # Optional live streaming hints:
    # auto_open="on_complete",
    # stream_progress=True,
    # stream_result=True,
    # progress_updates=(
    #     ProgressPhrase(phase="drafting", status="Drafting..."),
    # ),
    content_schema=MyTypeContent,
    state_schema=MyTypeState,
    actions={
        # Pick the trigger that fits each action:
        #   "sent": StateAction(timestamp_key="sent_at"),
        #   "item_added": EventAction(summary_schema=MyTypeEventSummary),
        #   "choice_selected": EventAction(summary_schema=MyTypeEventSummary, triggers_follow_up=True),
    },
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**My Type:** `<my_type><field>...</field></my_type>`
    Required: field.
    Use this when ... (describe when the LLM should emit this tag).
    Delete this docstring and author a sibling ``PROMPT.md`` instead if
    the teaching content is longer than a few lines.
    """
    return {"title": "My Type", "preview": str(content.get("field") or "")[:200]}


# Reference unused symbols so linters see them exported for copy targets.
_ = ProgressPhrase, EventAction, StateAction, MyTypeEventSummary
