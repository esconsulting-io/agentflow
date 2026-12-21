"""Remove stored data that names the OpenWeather integration.

The OpenWeather integration has no manifest, so nothing can satisfy or manage it:

- Stored tool definitions drop every ``integration_dependencies`` entry that names it: the provider form
  (``provider_id = 'openweather'``), the toolkit form (``integration_id = 'openweather'``) and a capability-only
  entry for ``current_weather`` or ``weather_forecast``, which only OpenWeather declared. A capability-only entry
  fails validation when the tool loads; an ``openweather`` id reads as a custom API reference the tenant does not
  define, so a required one withholds the tool from every agent. Every other entry keeps its value and position.
- Tenant OpenWeather credentials are deleted: every ``tenant_integrations`` row for it, active or soft-deleted. No
  code reads them, and the integrations API manages manifest ids only, so a kept row would be a secret no one can
  view or delete. ``llm_configurations`` holds none: its ``check_llm_provider`` constraint admits LLM providers only.

``backward_compatible = False``: the previous release still serves the OpenWeather integration, so while it runs on
this schema it can store a new OpenWeather key or tool dependency that this release cannot load or satisfy.

Revision ID: 0373_remove_openweather_integration
Revises: 0372_merge_model_election_into_council
Create Date: 2026-11-24
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0373_remove_openweather_integration"
down_revision = "0372_merge_model_election_into_council"
branch_labels = None
depends_on = None
backward_compatible = False

_NAMES_OPENWEATHER = """(
    dep->>'provider_id' = 'openweather'
    OR dep->>'integration_id' = 'openweather'
    OR (
        jsonb_typeof(dep) = 'object'
        AND dep->>'provider_id' IS NULL
        AND NOT dep ? 'integration_id'
        AND dep->>'capability' IN ('current_weather', 'weather_forecast')
    )
)"""


def upgrade() -> None:
    op.execute(
        sa.text(
            f"""
            UPDATE tools
            SET configuration = jsonb_set(
                configuration,
                '{{integration_dependencies}}',
                COALESCE(
                    (
                        SELECT jsonb_agg(dep ORDER BY position)
                        FROM jsonb_array_elements(configuration->'integration_dependencies')
                            WITH ORDINALITY AS kept(dep, position)
                        WHERE {_NAMES_OPENWEATHER} IS NOT TRUE
                    ),
                    '[]'::jsonb
                )
            )
            WHERE jsonb_typeof(configuration->'integration_dependencies') = 'array'
              AND EXISTS (
                  SELECT 1
                  FROM jsonb_array_elements(configuration->'integration_dependencies') AS stored(dep)
                  WHERE {_NAMES_OPENWEATHER} IS TRUE
              )
            """
        )
    )
    op.execute(sa.text("DELETE FROM tenant_integrations WHERE integration_id = 'openweather'"))


def downgrade() -> None:
    """Deleted credentials and dependency entries name an integration that no longer ships; they stay removed."""
