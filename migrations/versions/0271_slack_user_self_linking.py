"""Add canonical Slack user self-linking contracts.

Revision ID: 0271_slack_user_self_linking
Revises: 0270_dataset_source_lookup
Create Date: 2026-08-03
"""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
import json
import os
from typing import Any

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0271_slack_user_self_linking"
down_revision = "0270_dataset_source_lookup"
branch_labels = None
depends_on = None
backward_compatible = False

_FORWARD_MAP_ENV = "AGENTFLOW_SLACK_USER_LINK_PRINCIPAL_MAP_JSON"
_ROLLBACK_ISSUER_ENV = "AGENTFLOW_SLACK_USER_LINK_ROLLBACK_AUTH0_ISSUER"
_IDENTITY_KEYS = {"provider", "issuer", "subject", "kind"}


def _required_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeError(f"{field_name} must be a non-empty exact string")
    return value


def _segment(value: str) -> str:
    return urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _canonical_human_id(*, provider: str, issuer: str, subject: str, kind: str) -> str:
    provider = _required_text(provider, "provider")
    issuer = _required_text(issuer, "issuer").rstrip("/")
    subject = _required_text(subject, "subject")
    if not issuer:
        raise RuntimeError("issuer must contain a value after removing trailing separators")
    if kind != "human":
        raise RuntimeError("Slack user links must map to human principals")
    return f"afp:v1:human:{_segment(provider)}:{_segment(issuer)}:{_segment(subject)}"


def _parse_human_principal_id(value: str) -> tuple[str, str, str]:
    exact = _required_text(value, "principal_id")
    parts = exact.split(":")
    if len(parts) != 6 or parts[:3] != ["afp", "v1", "human"]:
        raise RuntimeError(f"Slack user link principal is not canonical human identity: {exact!r}")
    try:
        provider, issuer, subject = (
            urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode("utf-8") for part in parts[3:]
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"Slack user link principal is malformed: {exact!r}") from exc
    rebuilt = _canonical_human_id(provider=provider, issuer=issuer, subject=subject, kind="human")
    if rebuilt != exact:
        raise RuntimeError(f"Slack user link principal is not canonically encoded: {exact!r}")
    return provider, issuer, subject


def _forward_mapping(legacy_ids: set[str]) -> dict[str, str]:
    raw = os.environ.get(_FORWARD_MAP_ENV)
    if raw is None:
        configured: dict[str, Any] = {}
    else:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"{_FORWARD_MAP_ENV} must be a valid JSON object") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"{_FORWARD_MAP_ENV} must be a JSON object")
        configured = parsed

    unused = set(configured) - legacy_ids
    if unused:
        raise RuntimeError(f"{_FORWARD_MAP_ENV} contains IDs not present in slack_user_links: {sorted(unused)!r}")

    resolved: dict[str, str] = {}
    for legacy_id in sorted(legacy_ids):
        if legacy_id.startswith("afp:"):
            _parse_human_principal_id(legacy_id)
            resolved[legacy_id] = legacy_id
            continue
        facts = configured.get(legacy_id)
        if not isinstance(facts, dict) or set(facts) != _IDENTITY_KEYS:
            raise RuntimeError(
                f"legacy Slack user link {legacy_id!r} requires an exact {_FORWARD_MAP_ENV} identity object"
            )
        resolved[legacy_id] = _canonical_human_id(
            provider=facts["provider"],
            issuer=facts["issuer"],
            subject=facts["subject"],
            kind=facts["kind"],
        )
    if len(set(resolved.values())) != len(resolved):
        raise RuntimeError("multiple legacy Slack user IDs map to the same canonical principal")
    return resolved


def _create_self_link_state_table() -> None:
    op.create_table(
        "slack_user_link_oauth_states",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("tenant_id", sa.String(length=255), nullable=False),
        sa.Column("principal_id", sa.String(length=255), nullable=False),
        sa.Column("expected_slack_team_id", sa.String(length=64), nullable=False),
        sa.Column("redirect_uri", sa.String(length=2048), nullable=False),
        sa.Column("nonce_hash", sa.String(length=64), nullable=False),
        sa.Column("encrypted_code_verifier", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "state_hash = btrim(state_hash) AND length(state_hash) = 64",
            name="ck_slack_link_state_hash",
        ),
        sa.CheckConstraint("tenant_id = btrim(tenant_id) AND tenant_id <> ''", name="ck_slack_link_state_tenant"),
        sa.CheckConstraint(
            "principal_id = btrim(principal_id) AND principal_id LIKE 'afp:v1:human:%'",
            name="ck_slack_link_state_principal",
        ),
        sa.CheckConstraint(
            "expected_slack_team_id = btrim(expected_slack_team_id) AND expected_slack_team_id <> ''",
            name="ck_slack_link_state_team",
        ),
        sa.CheckConstraint(
            "redirect_uri = btrim(redirect_uri) AND redirect_uri <> ''",
            name="ck_slack_link_state_redirect",
        ),
        sa.CheckConstraint(
            "nonce_hash = btrim(nonce_hash) AND length(nonce_hash) = 64",
            name="ck_slack_link_nonce_hash",
        ),
        sa.UniqueConstraint("state_hash", name="uq_slack_user_link_oauth_state_hash"),
    )
    op.create_index(
        "idx_slack_user_link_oauth_states_expires",
        "slack_user_link_oauth_states",
        ["expires_at"],
    )


def upgrade() -> None:
    bind = op.get_bind()
    legacy_ids = {
        str(value) for value in bind.execute(sa.text("SELECT DISTINCT auth0_user_id FROM slack_user_links")).scalars()
    }
    mapping = _forward_mapping(legacy_ids)

    op.add_column("slack_user_links", sa.Column("principal_id", sa.String(length=255), nullable=True))
    for legacy_id, principal_id in mapping.items():
        bind.execute(
            sa.text("UPDATE slack_user_links SET principal_id = :principal_id WHERE auth0_user_id = :legacy_id"),
            {"principal_id": principal_id, "legacy_id": legacy_id},
        )

    unmapped = bind.scalar(sa.text("SELECT COUNT(*) FROM slack_user_links WHERE principal_id IS NULL"))
    if unmapped:
        raise RuntimeError("Slack user link principal migration left unmapped rows")
    duplicate = bind.execute(
        sa.text(
            """
            SELECT slack_team_id, principal_id
            FROM slack_user_links
            WHERE is_active
            GROUP BY slack_team_id, principal_id
            HAVING COUNT(*) > 1
            LIMIT 1
            """
        )
    ).first()
    if duplicate is not None:
        raise RuntimeError(
            "Cannot enforce Slack self-link uniqueness while one principal has multiple active users in a workspace"
        )

    op.alter_column("slack_user_links", "principal_id", nullable=False)
    op.create_check_constraint(
        "ck_slack_user_links_human_principal",
        "slack_user_links",
        "principal_id = btrim(principal_id) AND principal_id LIKE 'afp:v1:human:%'",
    )
    op.drop_index("idx_slack_user_links_auth0_user", table_name="slack_user_links")
    op.drop_column("slack_user_links", "auth0_user_id")
    op.create_index("idx_slack_user_links_principal", "slack_user_links", ["principal_id"])
    op.create_index(
        "uq_slack_user_links_active_principal",
        "slack_user_links",
        ["slack_team_id", "principal_id"],
        unique=True,
        postgresql_where=sa.text("is_active"),
    )
    _create_self_link_state_table()


def downgrade() -> None:
    bind = op.get_bind()
    principal_ids = {
        str(value) for value in bind.execute(sa.text("SELECT DISTINCT principal_id FROM slack_user_links")).scalars()
    }
    rollback_issuer = os.environ.get(_ROLLBACK_ISSUER_ENV)
    if principal_ids and rollback_issuer is None:
        raise RuntimeError(
            f"{_ROLLBACK_ISSUER_ENV} is required to downgrade canonical Slack user links to the Auth0-only schema"
        )
    exact_issuer = _required_text(rollback_issuer, _ROLLBACK_ISSUER_ENV).rstrip("/") if rollback_issuer else None

    legacy_values: dict[str, str] = {}
    for principal_id in sorted(principal_ids):
        provider, issuer, subject = _parse_human_principal_id(principal_id)
        if provider != "auth0" or issuer != exact_issuer:
            raise RuntimeError(
                "Cannot downgrade Slack user links unless every principal is a human "
                "from the exact rollback Auth0 issuer"
            )
        legacy_values[principal_id] = subject

    op.drop_index("idx_slack_user_link_oauth_states_expires", table_name="slack_user_link_oauth_states")
    op.drop_table("slack_user_link_oauth_states")
    op.drop_index("uq_slack_user_links_active_principal", table_name="slack_user_links")
    op.drop_index("idx_slack_user_links_principal", table_name="slack_user_links")
    op.drop_constraint("ck_slack_user_links_human_principal", "slack_user_links", type_="check")
    op.add_column("slack_user_links", sa.Column("auth0_user_id", sa.String(length=255), nullable=True))
    for principal_id, subject in legacy_values.items():
        bind.execute(
            sa.text("UPDATE slack_user_links SET auth0_user_id = :subject WHERE principal_id = :principal_id"),
            {"subject": subject, "principal_id": principal_id},
        )
    op.alter_column("slack_user_links", "auth0_user_id", nullable=False)
    op.drop_column("slack_user_links", "principal_id")
    op.create_index("idx_slack_user_links_auth0_user", "slack_user_links", ["auth0_user_id"])
