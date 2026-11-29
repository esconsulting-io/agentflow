"""Store each model turn's reasoning artifact under one key on the part that anchors its assistant message.

Conversation parts carried provider reasoning in four places: OpenAI/xAI encrypted ``reasoning_items`` (with their
``model``), Anthropic ``thinking_blocks`` with a ``reasoning_provenance`` naming the model, and a Gemini
``thought_signature`` on each tool_request row. Each part that holds encrypted items or signed blocks now holds one
``extra_metadata.reasoning_artifact``:

- ``provenance``: ``model`` (the model that produced it), ``account`` (the ``billing_scope_id`` of that conversation's
  usage events for the model, preferring the event recorded for the part's own agent call; ``null`` when none was
  recorded) and ``tools_digest`` (``null``: earlier requests' tool sets were not recorded);
- ``reasoning_items``: ``{"items": [...], "reasoning_tokens": n}``, the items verbatim. ``n`` is the billed size that
  was not recorded, estimated from each item's ciphertext length with the 2026-11-28 measurement on OpenAI
  ``gpt-6-luna`` (ciphertext length is about 3,264 bytes plus 16.2 bytes per reasoning token);
- ``thinking_blocks``: the signed blocks verbatim.

Signed blocks whose provenance was never recorded and per-row Gemini signatures name no model, so no request may
replay them; their keys are removed without an artifact. Every old key is removed.

``backward_compatible = False``: the previous release reads only the old keys.

Revision ID: 0389_reasoning_artifact_parts
Revises: 0388_retire_bedrock_claude_eol_models
Create Date: 2026-11-28
"""

from __future__ import annotations

import json
from typing import Any

from alembic import op
import sqlalchemy as sa

revision = "0389_reasoning_artifact_parts"
down_revision = "0388_retire_bedrock_claude_eol_models"
branch_labels = None
depends_on = None
backward_compatible = False

_BATCH_SIZE = 500
_OLD_KEYS = ("reasoning_items", "thinking_blocks", "reasoning_provenance", "thought_signature")
_CIPHERTEXT_BASE_BYTES = 3264
_CIPHERTEXT_BYTES_PER_TOKEN = 16.2

_SELECT_OLD = sa.text(
    """
    SELECT id, conversation_id, call_id, parent_call_id, extra_metadata::text AS extra
    FROM conversation_parts
    WHERE id > :after AND extra_metadata ?| ARRAY['reasoning_items', 'thinking_blocks', 'reasoning_provenance',
                                                  'thought_signature']
    ORDER BY id
    LIMIT :limit
    FOR UPDATE
    """
)
_SELECT_NEW = sa.text(
    """
    SELECT id, extra_metadata::text AS extra
    FROM conversation_parts
    WHERE id > :after AND extra_metadata ? 'reasoning_artifact'
    ORDER BY id
    LIMIT :limit
    FOR UPDATE
    """
)
_ACCOUNT = sa.text(
    """
    SELECT billing_scope_id
    FROM llm_usage_events
    WHERE conversation_id = :conversation_id AND model_name = :model AND billing_scope_id IS NOT NULL
    ORDER BY (call_id IN (:call_id, :parent_call_id)) DESC, created_at DESC
    LIMIT 1
    """
)
_UPDATE = sa.text("UPDATE conversation_parts SET extra_metadata = CAST(:extra AS jsonb) WHERE id = :id")


def _estimated_reasoning_tokens(items: list[Any]) -> int:
    total = 0
    for item in items:
        ciphertext = item.get("encrypted_content") if isinstance(item, dict) else None
        if isinstance(ciphertext, str):
            total += max(0, round((len(ciphertext) - _CIPHERTEXT_BASE_BYTES) / _CIPHERTEXT_BYTES_PER_TOKEN))
    return total


def _artifact(bind: sa.Connection, row: Any, extra: dict[str, Any]) -> dict[str, Any] | None:
    reasoning_items = extra.get("reasoning_items")
    thinking_blocks = extra.get("thinking_blocks")
    provenance = extra.get("reasoning_provenance")
    artifact: dict[str, Any] = {}
    model = None
    if isinstance(reasoning_items, dict) and isinstance(reasoning_items.get("model"), str):
        items = reasoning_items.get("items")
        if isinstance(items, list) and items:
            model = reasoning_items["model"]
            artifact["reasoning_items"] = {"items": items, "reasoning_tokens": _estimated_reasoning_tokens(items)}
    if (
        isinstance(thinking_blocks, list)
        and thinking_blocks
        and isinstance(provenance, dict)
        and isinstance(provenance.get("model"), str)
        and model in (None, provenance["model"])
    ):
        model = provenance["model"]
        artifact["thinking_blocks"] = thinking_blocks
    if model is None:
        return None
    account = bind.execute(
        _ACCOUNT,
        {
            "conversation_id": row.conversation_id,
            "model": model,
            "call_id": row.call_id or "",
            "parent_call_id": row.parent_call_id or "",
        },
    ).scalar_one_or_none()
    return {"provenance": {"model": model, "account": account, "tools_digest": None}, **artifact}


def upgrade() -> None:
    bind = op.get_bind()
    after = ""
    while True:
        rows = bind.execute(_SELECT_OLD, {"after": after, "limit": _BATCH_SIZE}).all()
        if not rows:
            return
        updates = []
        for row in rows:
            extra = json.loads(row.extra)
            artifact = _artifact(bind, row, extra)
            migrated = {key: value for key, value in extra.items() if key not in _OLD_KEYS}
            if artifact is not None:
                migrated["reasoning_artifact"] = artifact
            updates.append({"id": row.id, "extra": json.dumps(migrated, ensure_ascii=False)})
        bind.execute(_UPDATE, updates)
        after = rows[-1].id


def downgrade() -> None:
    # Restores the old keys from each artifact; artifacts of turns run after the upgrade restore the same way.
    # Gemini signatures, account and tools digest have no old location and are not restored.
    bind = op.get_bind()
    after = ""
    while True:
        rows = bind.execute(_SELECT_NEW, {"after": after, "limit": _BATCH_SIZE}).all()
        if not rows:
            return
        updates = []
        for row in rows:
            extra = json.loads(row.extra)
            artifact = extra.pop("reasoning_artifact")
            model = artifact["provenance"]["model"]
            if artifact.get("reasoning_items"):
                extra["reasoning_items"] = {"model": model, "items": artifact["reasoning_items"]["items"]}
            if artifact.get("thinking_blocks"):
                extra["thinking_blocks"] = artifact["thinking_blocks"]
                extra["reasoning_provenance"] = {"model": model}
            updates.append({"id": row.id, "extra": json.dumps(extra, ensure_ascii=False)})
        bind.execute(_UPDATE, updates)
        after = rows[-1].id
