"""Seed the workspace default image model for tenants that have none.

An image call without a model runs only on ``tenant_config.default_image_generation_model``. Before this revision a
tenant with no default ran on the first available image model, so the upgrade stores, for each tenant whose default
is unset, the first image model its model settings enable, in image-model catalog order. A tenant whose settings
enable no image model stays unset; its image calls without a model are refused until a workspace admin sets one. A
tenant provisioned later runs this revision before any image model is enabled, so it stays unset here.

The enabled check is frozen here as the model-settings half of ``TenantModelPolicy.is_model_enabled`` for image models
at this revision: the model's provider is not disabled, the model is not disabled, and the model is in the enabled
selection (platform mode) or allowed by an active tenant key configuration (BYO mode). Credentials are not checked,
so a tenant whose first enabled image model has no usable provider key is seeded with that model and its image calls
without a model name it as unavailable instead of running on another provider.

``backward_compatible = True``: the column already exists and stays nullable; the previous release reads a seeded value
as the explicit default it already supports and runs on it.

Revision ID: 0370_seed_default_image_model
Revises: 0369_default_council_models
Create Date: 2026-11-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0370_seed_default_image_model"
down_revision = "0369_default_council_models"
branch_labels = None
depends_on = None
backward_compatible = True

# The image-generation models in catalog order at this revision, with each model's provider.
_IMAGE_MODELS: tuple[tuple[str, str], ...] = (
    ("gemini/gemini-3.1-flash-image", "google"),
    ("openai/gpt-image-1.5", "openai"),
)


def _string_list(value: object, column: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise RuntimeError(f"tenant_config.{column} must be a list of strings to seed default_image_generation_model")
    return value


def _first_enabled_image_model(connection: sa.Connection) -> str | None:
    row = connection.execute(
        sa.text(
            "SELECT llm_key_mode, llm_disabled_providers, llm_disabled_models, llm_enabled_models FROM tenant_config"
        )
    ).one()
    mode, disabled_providers, disabled_models, enabled_models = row
    disabled_providers = set(_string_list(disabled_providers, "llm_disabled_providers"))
    disabled_models = set(_string_list(disabled_models, "llm_disabled_models"))
    if mode == "platform":
        selected = set(_string_list(enabled_models, "llm_enabled_models"))
    elif mode == "byo":
        selected = set()
        for (allowed,) in connection.execute(
            sa.text(
                "SELECT allowed_models FROM llm_configurations "
                "WHERE is_active AND deleted_at IS NULL AND CAST(key_source AS text) = 'tenant'"
            )
        ):
            selected.update(_string_list(allowed, "llm_configurations.allowed_models"))
    else:
        raise RuntimeError(f"tenant_config.llm_key_mode {mode!r} is not platform or byo")
    return next(
        (
            model
            for model, provider in _IMAGE_MODELS
            if provider not in disabled_providers and model not in disabled_models and model in selected
        ),
        None,
    )


def upgrade() -> None:
    connection = op.get_bind()
    model = _first_enabled_image_model(connection)
    if model is None:
        return
    connection.execute(
        sa.text(
            "UPDATE tenant_config SET default_image_generation_model = :model "
            "WHERE default_image_generation_model IS NULL"
        ),
        {"model": model},
    )


def downgrade() -> None:
    """Seeded defaults are indistinguishable from defaults an admin chose, so they stay."""
