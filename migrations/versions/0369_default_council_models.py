"""Add the workspace default council models.

``tenant_config.default_council_models`` is the ordered list of chat models a ``model_council`` or ``model_election``
call without ``models`` seats: all of them, or the first ``council_size``.

The upgrade seeds each tenant with the members the tools drew from before this revision, in their original order,
keeping only the models that tenant's model settings enable. A tenant left with fewer than two models stores what
remains (possibly an empty list); its council calls without ``models`` are refused until a workspace admin sets the
list. A tenant provisioned later gets the same seed when this revision runs during its provisioning.

The enabled check is frozen here as the model-settings half of ``TenantModelPolicy.is_model_enabled`` for these chat
catalog models at this revision: the model's provider is not disabled, the model is not disabled, the model is in the
enabled selection, and in BYO mode an active tenant key configuration allows it. Credentials are not checked, so a
platform key missing from this environment does not change the seed.

``backward_compatible = True``: the column is additive and NOT NULL with a server default; the previous release
neither reads nor writes it.

Revision ID: 0369_default_council_models
Revises: 0368_strip_kb_chunk_numbering_keys
Create Date: 2026-11-23
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0369_default_council_models"
down_revision = "0368_strip_kb_chunk_numbering_keys"
branch_labels = None
depends_on = None
backward_compatible = True

# The members the council tools drew from before this revision, in seat order, with each model's provider.
_PREVIOUS_POOL: tuple[tuple[str, str], ...] = (
    ("anthropic/claude-opus-4-6", "anthropic"),
    ("openai/gpt-5.5", "openai"),
    ("xai/grok-4", "xai"),
    ("gemini/gemini-3.1-pro-preview", "google"),
    ("anthropic/claude-sonnet-4-5-20250929", "anthropic"),
)


def _string_list(value: object, column: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RuntimeError(f"tenant_config.{column} must be a list of strings to seed default_council_models")
    return value


def _seed(connection: sa.Connection) -> list[str]:
    row = connection.execute(
        sa.text(
            "SELECT llm_key_mode, llm_disabled_providers, llm_disabled_models, llm_enabled_models FROM tenant_config"
        )
    ).one()
    mode, disabled_providers, disabled_models, enabled_models = row
    disabled_providers = set(_string_list(disabled_providers, "llm_disabled_providers"))
    disabled_models = set(_string_list(disabled_models, "llm_disabled_models"))
    enabled_models = set(_string_list(enabled_models, "llm_enabled_models"))
    byo_allowed: set[str] | None = None
    if mode == "byo":
        byo_allowed = set()
        for (allowed,) in connection.execute(
            sa.text(
                "SELECT allowed_models FROM llm_configurations "
                "WHERE is_active AND deleted_at IS NULL AND CAST(key_source AS text) = 'tenant'"
            )
        ):
            byo_allowed.update(_string_list(allowed, "llm_configurations.allowed_models"))
    elif mode != "platform":
        raise RuntimeError(f"tenant_config.llm_key_mode {mode!r} is not platform or byo")
    return [
        model
        for model, provider in _PREVIOUS_POOL
        if provider not in disabled_providers
        and model not in disabled_models
        and model in enabled_models
        and (byo_allowed is None or model in byo_allowed)
    ]


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column("default_council_models", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    connection = op.get_bind()
    connection.execute(
        sa.text("UPDATE tenant_config SET default_council_models = CAST(:models AS jsonb)"),
        {"models": json.dumps(_seed(connection))},
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "default_council_models")
