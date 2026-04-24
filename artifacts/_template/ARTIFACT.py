"""Copy-starting-point for a new artifact type.

To add a new artifact:

  1. Copy this folder to ``artifacts/<my_type>/`` (drop the ``_`` prefix —
     underscore folders are skipped by discovery).
  2. Update BOTH the folder name AND the ``type=`` kwarg below — they must
     match or discovery will log a mismatch warning at startup.
  3. Fill in ``label`` (required, user-visible chip), ``description``
     (one-sentence summary shown in the /artifact-types catalog), and
     optional ``icon``, ``actions``, etc.
  4. Write the teaching prompt the LLM should see when it considers emitting
     this artifact. Two equivalent options:
       - **``PROMPT.md`` alongside this file** (recommended for multi-line
         content) — cleaner to author, syntax-highlighted in editors, and
         keeps backticked XML examples away from Python string escaping.
       - **Docstring on ``summarize``** (below) — used when no ``PROMPT.md``
         is found. Handy for short one-liners.
     Either way, ``available_artifacts`` renders it verbatim.
  5. Replace the function body with a summarizer that maps the artifact's
     stored content to a compact preview dict (shown in message history).
  6. Build the frontend component at
     ``snc-spa/src/features/agentflow/components/chat/action-artifacts/components/MyTypeTag.vue``
     and add a literal entry to ``ACTION_ARTIFACT_REGISTRY`` in
     ``snc-spa/src/features/agentflow/components/chat/action-artifacts/registry.ts``.

Run ``python scripts/inspect_agent.py MainAgent`` to verify discovery picked
it up and the teaching prompt resolves correctly.
"""

from framework.artifacts import artifact


@artifact(
    type="my_type",  # MUST match the folder name once renamed.
    label="My Type",
    description="One-sentence summary of what this artifact represents.",
    icon="sparkles",
    streaming_status="Composing",
    actions={},  # e.g. {"sent": "sent_at", "deleted": None}
    agent=["MainAgent"],
)
def summarize(content, _type):
    """**My Type:** `<my_type><field>...</field></my_type>`
    Required: field.
    Use this when ... (describe when the LLM should emit this tag).
    Delete this docstring and author a sibling ``PROMPT.md`` instead if
    the teaching content is longer than a few lines.
    """
    return {"field": content.get("field")}
