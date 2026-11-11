"""Rename artifact-renderer-authoring without dropping agent assignments.

Revision ID: 0175_rename_artifact_authoring_skill
Revises: 0174_retire_legacy_prompt_blocks
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0175_rename_artifact_authoring_skill"
down_revision = "0174_retire_legacy_prompt_blocks"
branch_labels = None
depends_on = None
backward_compatible = False

_OLD_ID = "e5fdc222-d218-574d-b1dc-d30a77aa1f76"
_NEW_ID = "7281b1fb-d40a-5990-aee2-5cf01f08e24b"
_OLD_NAME = "artifact-renderer-authoring"
_NEW_NAME = "artifact-authoring"


def upgrade() -> None:
    bind = op.get_bind()
    rows = (
        bind.execute(
            sa.text(
                "SELECT id::text, name, is_system_skill, is_active FROM skills "
                "WHERE id IN (CAST(:old_id AS uuid), CAST(:new_id AS uuid)) "
                "OR name IN (:old_name, :new_name) ORDER BY name, id"
            ),
            {"old_id": _OLD_ID, "new_id": _NEW_ID, "old_name": _OLD_NAME, "new_name": _NEW_NAME},
        )
        .mappings()
        .all()
    )
    old = next((row for row in rows if row["name"] == _OLD_NAME), None)
    new = next((row for row in rows if row["name"] == _NEW_NAME), None)
    if any(row["id"] == _OLD_ID and row["name"] != _OLD_NAME for row in rows):
        raise RuntimeError("Cannot rename artifact-renderer-authoring: the expected legacy skill ID has another name")
    if any(row["id"] == _NEW_ID and row["name"] != _NEW_NAME for row in rows):
        raise RuntimeError("Cannot rename artifact-renderer-authoring: the expected new skill ID has another name")
    if new is not None and (new["id"] != _NEW_ID or not new["is_system_skill"] or not new["is_active"]):
        raise RuntimeError(
            "Cannot rename artifact-renderer-authoring: artifact-authoring is not the expected system skill"
        )
    if old is None:
        return
    if old["id"] != _OLD_ID or not old["is_system_skill"]:
        raise RuntimeError(
            "Cannot rename artifact-renderer-authoring: the legacy name is not the expected system skill"
        )
    if not old["is_active"]:
        return
    if new is not None:
        raise RuntimeError("Cannot rename artifact-renderer-authoring: artifact-authoring already exists")

    bind.execute(
        sa.text(
            "INSERT INTO skills (id, name, description, body, tags, required_tools, created_by_user_id, "
            "created_at, updated_at, revision, enabled, is_system_skill, is_active) "
            "SELECT CAST(:new_id AS uuid), :new_name, description, body, tags, required_tools, created_by_user_id, "
            "created_at, NOW(), revision + 1, enabled, is_system_skill, true FROM skills "
            "WHERE id = CAST(:old_id AS uuid)"
        ),
        {"old_id": _OLD_ID, "new_id": _NEW_ID, "new_name": _NEW_NAME},
    )
    bind.execute(
        sa.text(
            "INSERT INTO skill_files (skill_id, path, content, created_at, updated_at) "
            "SELECT CAST(:new_id AS uuid), path, content, created_at, NOW() FROM skill_files "
            "WHERE skill_id = CAST(:old_id AS uuid)"
        ),
        {"old_id": _OLD_ID, "new_id": _NEW_ID},
    )
    bind.execute(
        sa.text(
            "INSERT INTO agent_skills (agent_id, skill_id, is_active, created_at, updated_at) "
            "SELECT agent_id, CAST(:new_id AS uuid), is_active, created_at, NOW() FROM agent_skills "
            "WHERE skill_id = CAST(:old_id AS uuid)"
        ),
        {"old_id": _OLD_ID, "new_id": _NEW_ID},
    )
    bind.execute(
        sa.text("UPDATE agent_skills SET is_active = false, updated_at = NOW() WHERE skill_id = CAST(:old_id AS uuid)"),
        {"old_id": _OLD_ID},
    )
    bind.execute(
        sa.text(
            "UPDATE skills SET is_active = false, enabled = false, revision = revision + 1, updated_at = NOW() "
            "WHERE id = CAST(:old_id AS uuid)"
        ),
        {"old_id": _OLD_ID},
    )


def downgrade() -> None:
    raise RuntimeError("0175_rename_artifact_authoring_skill cannot be downgraded without restoring renamed skill data")
