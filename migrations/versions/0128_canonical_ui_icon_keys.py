"""Replace persisted legacy UI icon keys with canonical SIcon keys.

Revision ID: 0128_canonical_ui_icon_keys
Revises: 0127_merge_agent_tool_and_skill_heads
Create Date: 2026-07-13
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa

revision = "0128_canonical_ui_icon_keys"
down_revision = "0127_merge_agent_tool_and_skill_heads"
branch_labels = None
depends_on = None
backward_compatible = False

_ICON_RENAMES = {
    "bell-alert": "bell_alert",
    "book-open": "book",
    "book_open": "book",
    "building-office": "building_office",
    "calendar-days": "calendar_days",
    "calendar-days-icon": "calendar_days",
    "calendar_days_icon": "calendar_days",
    "calendardaysicon": "calendar_days",
    "calendaricon": "calendar_days",
    "chat-bubble-left-right": "chat_bubble_left_right",
    "circle-stack": "circle_stack",
    "clipboard-document-check": "clipboard_document_check",
    "cog": "cpu_chip",
    "command-line": "command_line",
    "currency-dollar": "currency_dollar",
    "document-magnifying-glass": "document_magnifying_glass",
    "document-text": "document_text",
    "envelope": "gmail",
    "exclamation-circle": "error",
    "globe": "globe_alt",
    "google-calendar": "google_calendar",
    "google-drive": "google_drive",
    "list": "list_bullet",
    "list-bullet": "queue_list",
    "news": "newspaper",
    "pencil-square": "pencil_square",
    "plug": "plug-2",
    "python": "python_brand",
    "s3": "aws_s3",
    "sec": "sec_seal",
    "snowflake": "snowflake_brand",
    "tasks": "clipboard_document_check",
    "user-circle": "user_circle",
    "user-plus": "user_plus",
    "users": "group",
    "yt": "youtube",
}

_ICON_RENAMES_CTE = """
WITH icon_renames AS (
    SELECT key AS legacy, value AS canonical
    FROM jsonb_each_text(CAST(:icon_renames AS jsonb))
)
"""

_UPDATES = (
    "UPDATE agents AS target SET icon = icon_renames.canonical "
    "FROM icon_renames WHERE target.icon = icon_renames.legacy",
    "UPDATE artifacts AS target SET icon = icon_renames.canonical "
    "FROM icon_renames WHERE target.icon = icon_renames.legacy",
    "UPDATE mention_types AS target SET icon = icon_renames.canonical "
    "FROM icon_renames WHERE target.icon = icon_renames.legacy",
    "UPDATE mcp_servers AS target SET icon = icon_renames.canonical "
    "FROM icon_renames WHERE target.icon = icon_renames.legacy",
    "UPDATE knowledge_bases AS target "
    "SET config = jsonb_set(target.config, '{icon}', to_jsonb(icon_renames.canonical), false) "
    "FROM icon_renames WHERE target.config->>'icon' = icon_renames.legacy",
    "UPDATE tools AS target "
    "SET configuration = jsonb_set(target.configuration, '{icon}', to_jsonb(icon_renames.canonical), false) "
    "FROM icon_renames WHERE target.configuration->>'icon' = icon_renames.legacy",
    "UPDATE conversation_parts AS target "
    "SET display_metadata = jsonb_set(target.display_metadata, '{icon}', to_jsonb(icon_renames.canonical), false) "
    "FROM icon_renames WHERE target.display_metadata->>'icon' = icon_renames.legacy",
    "UPDATE batch_jobs AS target "
    "SET metadata = jsonb_set(target.metadata, '{config,display_icon}', to_jsonb(icon_renames.canonical), false) "
    "FROM icon_renames WHERE target.metadata->'config'->>'display_icon' = icon_renames.legacy",
)


def upgrade() -> None:
    icon_renames = json.dumps(_ICON_RENAMES)
    for update in _UPDATES:
        op.execute(sa.text(_ICON_RENAMES_CTE + update).bindparams(icon_renames=icon_renames))


def downgrade() -> None:
    # Canonical values cannot be mapped back without corrupting rows that were
    # already canonical before this migration.
    pass
