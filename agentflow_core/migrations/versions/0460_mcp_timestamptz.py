"""Store the MCP tables' timestamps as timestamptz (CQ-038, rulebook DATA-2).

The existing naive values are UTC wall-clock times. With the session time zone pinned to UTC, PostgreSQL converts
``timestamp`` to ``timestamptz`` (and back) as a binary-compatible change: the table is not rewritten and each value
keeps its instant, exactly as ``USING col AT TIME ZONE 'UTC'`` would, but without the rewrite that USING forces.
Indexes on a converted column are rebuilt under the ALTER's lock; these tables are small.

The previous release compares these columns with naive datetimes, so it cannot run against the new types.
"""

from alembic import op

revision = "0460_mcp_timestamptz"
down_revision = "0467_lifecycle_flag_agreement"
branch_labels = None
depends_on = None
backward_compatible = False

_COLUMNS: dict[str, tuple[str, ...]] = {
    "mcp_servers": ("created_at", "updated_at", "last_discovered_at"),
    "mcp_credentials": (
        "created_at",
        "updated_at",
        "token_expires_at",
        "tool_projection_refreshed_at",
        "tool_projection_refresh_after",
    ),
    "mcp_user_tool_access": ("discovered_at",),
    "mcp_registered_oauth_clients": ("created_at",),
    "mcp_oauth_states": ("created_at", "expires_at", "consumed_at"),
}


def _retype(target: str) -> None:
    # A UTC session time zone makes timestamp <-> timestamptz binary-compatible (no table rewrite).
    op.execute("SELECT set_config('TimeZone', 'UTC', true)")
    for table, columns in _COLUMNS.items():
        changes = ", ".join(f"ALTER COLUMN {column} TYPE {target}" for column in columns)
        op.execute(f"ALTER TABLE {table} {changes}")


def upgrade() -> None:
    _retype("timestamptz")


def downgrade() -> None:
    _retype("timestamp")
