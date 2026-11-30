"""Move tenant integration credentials into workspace connections.

Every active ``tenant_integrations`` row becomes one workspace-owned row in ``connections``:

- a first-party API-key provider (Perplexity, YouTube, Reddit, ...) becomes an ``api_key`` connection with
  ``external_account_id='workspace'``. A row holding every required field is the provider's default; a row missing
  one is kept, not default, with ``status='needs_reauth'`` and ``last_error_code='incomplete_credentials'``;
- a custom API key (``custom_api:<uuid>`` whose definition is active) becomes an ``api_key`` connection under the
  same provider id;
- the Slack app-configuration authorization (``slack_app_provisioner``) becomes a ``personal_access_token``
  connection; an in-flight rotation keeps its claim in ``last_error_code='rotation_pending'`` and
  ``last_checked_at``, and an uncertain rotation is ``needs_reauth`` with ``last_error_code='rotation_unknown'``.

Every API-key provider whose platform key this deployment configures (each required field's environment variable)
also gets a ``platform`` connection: a reference to that key, holding no ciphertext, which is the default only when
the workspace has no complete key of its own. Tenant convergence keeps these references in step with the
deployment afterwards.

Rows of any other integration id, inactive rows and soft-deleted rows are not copied. ``tenant_integrations`` itself
is left unchanged; no released code reads or writes it after this revision, and the next release drops it.

The legacy field ciphertexts (AES-256-GCM under ``ENCRYPTION_KEY``, no associated data) are decrypted and the secret
is re-encrypted the way ``framework.connections.key_provider.EnvironmentKeyProvider`` does: AES-256-GCM under an
HKDF-SHA256 purpose key, bound through associated data to the tenant, connection id, provider and owner. The tenant
is resolved as the storage layer resolves it: ``TENANT``, else the database name. Copying needs ``ENCRYPTION_KEY``
only when a row is copied; a ciphertext that does not decrypt stops the migration.

The schema change adds ``credential_source`` (``stored`` or ``platform``: a reference to the deployment's own key,
which holds no ciphertext), ``secret_hints`` (non-secret last four characters per field) and
``last_error_message``, and lets a workspace connection's ``shared_with`` be null (shared with every agent).

Re-running ``upgrade`` is a no-op: schema changes are guarded and copied rows conflict on the workspace account key.

``backward_compatible = False``: the previous release keeps writing ``tenant_integrations``, so a credential saved
by it during the copy would be lost.

Revision ID: 0434_workspace_key_connections
Revises: 0433_shared_connections_merge
"""

from __future__ import annotations

from base64 import b64decode, b64encode
import json
import os
import uuid

from alembic import op
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
import sqlalchemy as sa

revision = "0434_workspace_key_connections"
down_revision = "0433_shared_connections_merge"
branch_labels = None
depends_on = None
backward_compatible = False

_KEY_ID = "env-hkdf-v1"
_KEY_INFO = b"agentflow:connections:secret-encryption:v1"
_WORKSPACE_ACCOUNT = "workspace"
_SLACK_PROVISIONER = "slack_app_provisioner"
_CUSTOM_API_PREFIX = "custom_api:"

# Environment variables of each required field of the platform key, at this revision: any one of a tuple supplies it.
_PLATFORM_KEY_ENV_VARS: dict[str, tuple[tuple[str, ...], ...]] = {
    "alpaca": (("ALPACA_API_KEY_ID",), ("ALPACA_SECRET_KEY",)),
    "exa": (("EXA_API_KEY",),),
    "newsapi": (("NEWSAPI_API_KEY",),),
    "opencorporates": (("OPENCORPORATES_API_KEY",),),
    "parallel": (("PARALLEL_API_KEY",),),
    "perplexity": (("PERPLEXITY_API_KEY",),),
    "reddit": (("REDDIT_CLIENT_ID",), ("REDDIT_CLIENT_SECRET",)),
    "technologychecker": (("TECHNOLOGYCHECKER_API_KEY",),),
    "theirstack": (("THEIRSTACK_API_KEY",),),
    "x_bearer_token": (("X_BEARER_TOKEN", "TWITTER_BEARER_TOKEN"),),
    "youtube": (("GOOGLE_API_KEY",),),
}

# First-party API-key providers at this revision: provider id -> (field ids, required field ids).
_API_KEY_PROVIDERS: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "alpaca": (("api_key_id", "secret_key"), frozenset({"api_key_id", "secret_key"})),
    "exa": (("api_key",), frozenset({"api_key"})),
    "newsapi": (("api_key",), frozenset({"api_key"})),
    "opencorporates": (("api_key",), frozenset({"api_key"})),
    "parallel": (("api_key",), frozenset({"api_key"})),
    "perplexity": (("api_key",), frozenset({"api_key"})),
    "reddit": (("client_id", "client_secret", "user_agent"), frozenset({"client_id", "client_secret"})),
    "technologychecker": (("api_key",), frozenset({"api_key"})),
    "theirstack": (("api_key",), frozenset({"api_key"})),
    "x_bearer_token": (("api_key",), frozenset({"api_key"})),
    "youtube": (("api_key",), frozenset({"api_key"})),
}

_OWNER_CHECK = (
    "(owner_kind = 'user' AND owner_user_id IS NOT NULL AND owner_user_id = btrim(owner_user_id) "
    "AND owner_user_id <> '' AND shared_with IS NULL) OR "
    "(owner_kind = 'workspace' AND owner_user_id IS NULL "
    "AND (shared_with IS NULL OR jsonb_typeof(shared_with) = 'array'))"
)
_PREVIOUS_OWNER_CHECK = (
    "(owner_kind = 'user' AND owner_user_id IS NOT NULL AND owner_user_id = btrim(owner_user_id) "
    "AND owner_user_id <> '' AND shared_with IS NULL) OR "
    "(owner_kind = 'workspace' AND owner_user_id IS NULL AND jsonb_typeof(shared_with) = 'array')"
)
_CREDENTIAL_SOURCE_CHECK = (
    "(credential_source = 'stored' AND secret_ciphertext IS NOT NULL AND key_id IS NOT NULL) OR "
    "(credential_source = 'platform' AND secret_ciphertext IS NULL AND key_id IS NULL "
    "AND auth_method = 'api_key' AND owner_kind = 'workspace')"
)


class _Cipher:
    """Opens legacy field ciphertexts and seals connection secrets, as the runtime key provider does."""

    def __init__(self, master_key_hex: str | None) -> None:
        if not master_key_hex:
            raise RuntimeError("ENCRYPTION_KEY is required to move stored integration credentials into connections")
        master_key = bytes.fromhex(master_key_hex)
        if len(master_key) != 32:
            raise RuntimeError("ENCRYPTION_KEY must be 32 bytes (64 hex characters)")
        self._legacy = AESGCM(master_key)
        derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_KEY_INFO).derive(master_key)
        self._connections = AESGCM(derived)

    def open_legacy(self, integration_id: str, field_id: str, value: object) -> str:
        if not isinstance(value, str) or not value:
            raise RuntimeError(f"tenant_integrations {integration_id!r}.{field_id!r} holds no ciphertext")
        payload = json.loads(value)
        plaintext = self._legacy.decrypt(b64decode(payload["nonce"]), b64decode(payload["ciphertext"]), None)
        return plaintext.decode("utf-8")

    def seal(self, plaintext: bytes, *, tenant: str, connection_id: str, provider_id: str) -> str:
        associated_data = json.dumps(
            {
                "v": 1,
                "tenant": tenant,
                "connection_id": connection_id,
                "provider_id": provider_id,
                "owner_kind": "workspace",
                "owner_user_id": None,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        nonce = os.urandom(12)
        return b64encode(nonce + self._connections.encrypt(nonce, plaintext, associated_data)).decode("ascii")


def _tenant(bind: sa.engine.Connection) -> str:
    tenant = os.getenv("TENANT") or bind.engine.url.database
    if not tenant:
        raise RuntimeError("The tenant of this database is unknown; set TENANT")
    return tenant


def _upgrade_schema() -> None:
    op.execute(
        sa.text(
            "ALTER TABLE connections "
            "ADD COLUMN IF NOT EXISTS credential_source VARCHAR(16) NOT NULL DEFAULT 'stored', "
            "ADD COLUMN IF NOT EXISTS secret_hints JSONB, "
            "ADD COLUMN IF NOT EXISTS last_error_message TEXT, "
            "ALTER COLUMN secret_ciphertext DROP NOT NULL, "
            "ALTER COLUMN key_id DROP NOT NULL"
        )
    )
    op.execute(sa.text("ALTER TABLE connections DROP CONSTRAINT IF EXISTS check_connections_owner"))
    op.execute(sa.text(f"ALTER TABLE connections ADD CONSTRAINT check_connections_owner CHECK ({_OWNER_CHECK})"))
    op.execute(sa.text("ALTER TABLE connections DROP CONSTRAINT IF EXISTS check_connections_credential_source"))
    op.execute(
        sa.text(
            "ALTER TABLE connections ADD CONSTRAINT check_connections_credential_source "
            f"CHECK ({_CREDENTIAL_SOURCE_CHECK})"
        )
    )
    op.execute(sa.text("ALTER TABLE connections DROP CONSTRAINT IF EXISTS check_connections_secret_hints"))
    op.execute(
        sa.text(
            "ALTER TABLE connections ADD CONSTRAINT check_connections_secret_hints "
            "CHECK (secret_hints IS NULL OR jsonb_typeof(secret_hints) = 'object')"
        )
    )


def _insert_connection(
    bind: sa.engine.Connection,
    cipher: _Cipher,
    tenant: str,
    *,
    provider_id: str,
    auth_method: str,
    label: str,
    secret: bytes,
    hints: dict[str, str] | None,
    complete: bool,
    status: str,
    last_error_code: str | None,
    last_error_message: str | None,
    last_checked_at: object,
    created_by: str,
    created_at: object,
    updated_at: object,
) -> None:
    connection_id = str(uuid.uuid4())
    bind.execute(
        sa.text(
            """
            INSERT INTO connections (
                id, provider_id, auth_method, owner_kind, owner_user_id, external_account_id, label, is_default,
                granted_capabilities, granted_scopes, shared_with, credential_source, secret_ciphertext, key_id,
                secret_hints, secret_version, offline, status, last_checked_at, last_error_code,
                last_error_message, created_by, created_at, updated_at
            )
            SELECT
                CAST(:id AS uuid), CAST(:provider_id AS VARCHAR), :auth_method, 'workspace', NULL, :account, :label,
                :complete AND NOT EXISTS (
                    SELECT 1 FROM connections
                    WHERE owner_kind = 'workspace' AND provider_id = CAST(:provider_id AS VARCHAR) AND is_default
                ),
                '[]'::jsonb, '[]'::jsonb, NULL, 'stored', :ciphertext, :key_id, CAST(:hints AS jsonb), 1, false,
                :status, :last_checked_at, :last_error_code, :last_error_message, :created_by, :created_at,
                :updated_at
            ON CONFLICT (provider_id, external_account_id) WHERE owner_kind = 'workspace' DO NOTHING
            """
        ),
        {
            "id": connection_id,
            "provider_id": provider_id,
            "auth_method": auth_method,
            "account": _WORKSPACE_ACCOUNT,
            "label": label,
            "complete": complete,
            "ciphertext": cipher.seal(secret, tenant=tenant, connection_id=connection_id, provider_id=provider_id),
            "key_id": _KEY_ID,
            "hints": json.dumps(hints) if hints is not None else None,
            "status": status,
            "last_checked_at": last_checked_at,
            "last_error_code": last_error_code,
            "last_error_message": last_error_message,
            "created_by": created_by,
            "created_at": created_at,
            "updated_at": updated_at,
        },
    )


def _api_key_secret(fields: dict[str, str]) -> bytes:
    return json.dumps({"fields": fields}, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _copy_credentials(bind: sa.engine.Connection) -> None:
    rows = bind.execute(
        sa.text(
            """
            SELECT ti.integration_id, ti.encrypted_credentials, ti.status, ti.last_tested_at, ti.last_test_error,
                   ti.created_by_user_id, ti.created_at, ti.updated_at
            FROM tenant_integrations AS ti
            WHERE ti.deleted_at IS NULL
              AND ti.is_active
              AND (
                  ti.integration_id = ANY(:provider_ids)
                  OR ti.integration_id = :slack_provisioner
                  OR EXISTS (
                      SELECT 1 FROM custom_api_integrations AS c
                      WHERE c.deleted_at IS NULL
                        AND ti.integration_id = :custom_prefix || CAST(c.id AS text)
                  )
              )
            ORDER BY ti.integration_id
            """
        ),
        {
            "provider_ids": sorted(_API_KEY_PROVIDERS),
            "slack_provisioner": _SLACK_PROVISIONER,
            "custom_prefix": _CUSTOM_API_PREFIX,
        },
    ).all()
    if not rows:
        return
    cipher = _Cipher(os.getenv("ENCRYPTION_KEY"))
    tenant = _tenant(bind)
    for row in rows:
        stored = row.encrypted_credentials
        if not isinstance(stored, dict):
            raise RuntimeError(f"tenant_integrations {row.integration_id!r} credentials are not an object")
        if row.integration_id == _SLACK_PROVISIONER:
            if "authorization" not in stored:
                continue
            authorization = cipher.open_legacy(row.integration_id, "authorization", stored["authorization"])
            status, error_code = {
                "configured": ("active", None),
                "rotation_pending": ("active", "rotation_pending"),
            }.get(str(row.status), ("needs_reauth", "rotation_unknown"))
            _insert_connection(
                bind,
                cipher,
                tenant,
                provider_id=_SLACK_PROVISIONER,
                auth_method="personal_access_token",
                label="Slack app configuration",
                secret=authorization.encode("utf-8"),
                hints=None,
                complete=True,
                status=status,
                last_error_code=error_code,
                last_error_message=None,
                last_checked_at=row.last_tested_at,
                created_by=row.created_by_user_id,
                created_at=row.created_at,
                updated_at=row.updated_at,
            )
            continue
        if row.integration_id.startswith(_CUSTOM_API_PREFIX):
            field_ids: tuple[str, ...] = ("api_key",)
            required: frozenset[str] = frozenset({"api_key"})
        else:
            field_ids, required = _API_KEY_PROVIDERS[row.integration_id]
        fields = {
            field_id: cipher.open_legacy(row.integration_id, field_id, stored[field_id]).strip()
            for field_id in field_ids
            if field_id in stored
        }
        fields = {field_id: value for field_id, value in fields.items() if value}
        if not fields:
            continue
        complete = required <= set(fields)
        probe_failed = complete and row.status == "error"
        if not complete:
            status, error_code = "needs_reauth", "incomplete_credentials"
        else:
            status, error_code = "active", "probe_failed" if probe_failed else None
        _insert_connection(
            bind,
            cipher,
            tenant,
            provider_id=row.integration_id,
            auth_method="api_key",
            label="Workspace key",
            secret=_api_key_secret(fields),
            hints={field_id: value[-4:] for field_id, value in fields.items()},
            complete=complete,
            status=status,
            last_error_code=error_code,
            last_error_message=row.last_test_error if probe_failed else None,
            last_checked_at=row.last_tested_at if row.status in ("connected", "error") else None,
            created_by=row.created_by_user_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


def _platform_key_configured(env_var_options: tuple[tuple[str, ...], ...]) -> bool:
    return all(any((os.getenv(name) or "").strip() for name in names) for names in env_var_options)


def _add_platform_connections(bind: sa.engine.Connection) -> None:
    for provider_id in sorted(_PLATFORM_KEY_ENV_VARS):
        if not _platform_key_configured(_PLATFORM_KEY_ENV_VARS[provider_id]):
            continue
        bind.execute(
            sa.text(
                """
                INSERT INTO connections (
                    id, provider_id, auth_method, owner_kind, owner_user_id, external_account_id, label, is_default,
                    granted_capabilities, granted_scopes, shared_with, credential_source, secret_ciphertext, key_id,
                    secret_hints, secret_version, offline, status, created_by, created_at, updated_at
                )
                SELECT
                    CAST(:id AS uuid), CAST(:provider_id AS VARCHAR), 'api_key', 'workspace', NULL, 'platform',
                    'Platform key',
                    NOT EXISTS (
                        SELECT 1 FROM connections
                        WHERE owner_kind = 'workspace' AND provider_id = CAST(:provider_id AS VARCHAR) AND is_default
                    ),
                    '[]'::jsonb, '[]'::jsonb, NULL, 'platform', NULL, NULL, NULL, 1, false, 'active',
                    'agentflow:platform', now(), now()
                ON CONFLICT (provider_id, external_account_id) WHERE owner_kind = 'workspace' DO NOTHING
                """
            ),
            {"id": str(uuid.uuid4()), "provider_id": provider_id},
        )


def upgrade() -> None:
    _upgrade_schema()
    bind = op.get_bind()
    _copy_credentials(bind)
    _add_platform_connections(bind)


def downgrade() -> None:
    """Remove the workspace key connections and restore the previous schema.

    The previous release reads ``tenant_integrations``, which this revision never changed; a key saved or deleted
    after the upgrade is not carried back.
    """
    op.execute(
        sa.text(
            "DELETE FROM connections WHERE owner_kind = 'workspace' "
            "AND auth_method IN ('api_key', 'personal_access_token')"
        )
    )
    op.execute(sa.text("ALTER TABLE connections DROP CONSTRAINT IF EXISTS check_connections_secret_hints"))
    op.execute(sa.text("ALTER TABLE connections DROP CONSTRAINT IF EXISTS check_connections_credential_source"))
    op.execute(sa.text("ALTER TABLE connections DROP CONSTRAINT IF EXISTS check_connections_owner"))
    op.execute(
        sa.text(f"ALTER TABLE connections ADD CONSTRAINT check_connections_owner CHECK ({_PREVIOUS_OWNER_CHECK})")
    )
    op.execute(
        sa.text(
            "ALTER TABLE connections "
            "ALTER COLUMN secret_ciphertext SET NOT NULL, "
            "ALTER COLUMN key_id SET NOT NULL, "
            "DROP COLUMN IF EXISTS last_error_message, "
            "DROP COLUMN IF EXISTS secret_hints, "
            "DROP COLUMN IF EXISTS credential_source"
        )
    )
