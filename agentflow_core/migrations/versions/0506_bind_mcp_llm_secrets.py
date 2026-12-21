"""Bind MCP and LLM ciphertexts to tenant, resource and owner identity.

Requires a maintenance cutover: stop API/worker credential users before upgrade or
rollback. Old and new readers cannot share these ciphertexts. Every page belongs to
one migration transaction; authentication failure rolls back all rewritten values.
No plaintext or recovery copy is persisted. ENCRYPTION_KEY must be retained.

Revision ID: 0506_bind_mcp_llm_secrets
Revises: 0505_drop_retired_tables
"""

from __future__ import annotations

from base64 import b64decode, b64encode
import hashlib
import json
import os

from alembic import op
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import sqlalchemy as sa

revision = "0506_bind_mcp_llm_secrets"
down_revision = "0505_drop_retired_tables"
branch_labels = None
depends_on = None
backward_compatible = False
incompatible_reason = (
    "A rolling compatibility window retains usable tenant-unbound credential copies. "
    "This cutover removes those copies atomically per tenant and requires drained readers and writers. "
    "Strict-maintenance dev-next cutover approved by Justin Swansburg on 2026-12-10."
)

# Frozen wire format; migrations must not import application crypto or identity code.
_CREDENTIAL_MARKER = "agentflow.encrypted_mcp_credentials.v1"
_SERVER_MARKER = "agentflow.encrypted_mcp_server_secret.v1:"
_PAGE_SIZE = 200


def _associated_data(tenant: str, domain: str, identity: tuple[str | None, ...]) -> bytes:
    return json.dumps(
        {"v": 1, "domain": domain, "tenant": tenant, "identity": identity},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _client_fingerprint(row: sa.RowMapping, ciphertext: str) -> str:
    material = "\x1f".join(
        (row["oauth_issuer"] or "", row["oauth_client_id"] or "", row["oauth_scopes"] or "", ciphertext)
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _rewrite(*, bind_identity: bool) -> None:
    connection = op.get_bind()
    tenant = connection.scalar(sa.text("SELECT current_database()"))
    cipher = None
    # Preserve pending OAuth consent across re-encryption without reviving a superseded setup.
    # The mapping is transaction-local in PostgreSQL, not an unbounded in-process tenant inventory.
    connection.execute(
        sa.text("""CREATE TEMP TABLE secret_binding_fingerprints (
        server_id uuid PRIMARY KEY, previous_fingerprint text NOT NULL, current_fingerprint text NOT NULL
    ) ON COMMIT DROP""")
    )
    # Expressions alias every domain's unique natural key into its identity array.
    targets = (
        (
            "llm_configurations",
            "id",
            "encrypted_api_key",
            "llm_configuration",
            "ARRAY[uuid, provider]",
            "plain",
            "TRUE",
        ),
        ("mcp_servers", "id", "oauth_client_secret_encrypted", "mcp_server", "ARRAY[id::text]", "server", "TRUE"),
        (
            "mcp_credentials",
            "id",
            "encrypted_payload",
            "mcp_credential",
            "ARRAY[server_id::text, credential_scope, user_id, auth_type]",
            "payload",
            "TRUE",
        ),
        (
            "mcp_registered_oauth_clients",
            "(server_id::text || client_key)",
            "encrypted_payload",
            "mcp_registration",
            "ARRAY[server_id::text, client_key]",
            "payload",
            "TRUE",
        ),
        (
            "oauth_flow_states",
            "state_hash",
            "payload",
            "mcp_flow",
            "ARRAY[state_hash, server_id::text, user_id]",
            "payload",
            "flow_kind = 'mcp_server'",
        ),
    )
    for table, key, column, domain, identity, wrapper, predicate in targets:
        # Fixed identifiers above, never input. Keyset pages bound memory without one SELECT per secret.
        after = None
        extra_columns = ""
        source = table
        if table == "mcp_servers":
            extra_columns = ", oauth_issuer, oauth_client_id, oauth_scopes"
        elif table == "oauth_flow_states":
            source += " LEFT JOIN secret_binding_fingerprints USING (server_id)"
            extra_columns = ", previous_fingerprint, current_fingerprint, flow_status, consumed_at"
        while True:
            rows = (
                connection.execute(
                    sa.text(
                        f"SELECT {key} AS row_key, {column} AS secret, "
                        f"{identity} AS identity{extra_columns} FROM {source} "
                        f"WHERE {column} IS NOT NULL AND ({predicate}) "
                        f"AND (CAST(:after AS text) IS NULL OR {key}::text > :after) ORDER BY {key}::text LIMIT :limit"
                    ),
                    {"after": after, "limit": _PAGE_SIZE},
                )
                .mappings()
                .all()
            )
            if not rows:
                break
            if cipher is None:
                raw = os.environ.get("ENCRYPTION_KEY")
                if not raw:
                    raise RuntimeError("ENCRYPTION_KEY is required to migrate MCP and LLM secrets")
                master = bytes.fromhex(raw)
                if len(master) != 32:
                    raise RuntimeError("ENCRYPTION_KEY must be 32 bytes")
                cipher = AESGCM(master)
            updates = []
            fingerprints = []
            for row in rows:
                secret = row["secret"]
                if wrapper == "payload":
                    if not isinstance(secret, dict) or secret.get("__type") != _CREDENTIAL_MARKER:
                        raise RuntimeError(f"Unexpected encrypted payload in {table}")
                    ciphertext = secret["ciphertext"]
                elif wrapper == "server":
                    if not isinstance(secret, str) or not secret.startswith(_SERVER_MARKER):
                        raise RuntimeError("Unexpected encrypted MCP server secret")
                    ciphertext = secret[len(_SERVER_MARKER) :]
                else:
                    ciphertext = secret
                envelope = json.loads(ciphertext)
                aad = _associated_data(tenant, domain, tuple(row["identity"]))
                plaintext = cipher.decrypt(
                    b64decode(envelope["nonce"], validate=True),
                    b64decode(envelope["ciphertext"], validate=True),
                    None if bind_identity else aad,
                )
                if table == "oauth_flow_states" and row["previous_fingerprint"] is not None:
                    payload = json.loads(plaintext)
                    if (
                        row["flow_status"] == "pending"
                        and row["consumed_at"] is None
                        and payload.get("client_setup_fingerprint") == row["previous_fingerprint"]
                    ):
                        payload["client_setup_fingerprint"] = row["current_fingerprint"]
                        plaintext = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                nonce = os.urandom(12)
                ciphertext = json.dumps(
                    {
                        "nonce": b64encode(nonce).decode("ascii"),
                        "ciphertext": b64encode(
                            cipher.encrypt(nonce, plaintext, aad if bind_identity else None)
                        ).decode("ascii"),
                    }
                )
                if wrapper == "payload":
                    stored = json.dumps({"__type": _CREDENTIAL_MARKER, "ciphertext": ciphertext})
                elif wrapper == "server":
                    stored = _SERVER_MARKER + ciphertext
                else:
                    stored = ciphertext
                if table == "mcp_servers":
                    fingerprints.append(
                        {
                            "server": row["row_key"],
                            "previous": _client_fingerprint(row, secret),
                            "current": _client_fingerprint(row, stored),
                        }
                    )
                updates.append({"key": row["row_key"], "secret": stored})
            value = "CAST(:secret AS jsonb)" if wrapper == "payload" else ":secret"
            connection.execute(sa.text(f"UPDATE {table} SET {column} = {value} WHERE {key} = :key"), updates)
            if fingerprints:
                connection.execute(
                    sa.text("""INSERT INTO secret_binding_fingerprints
                    (server_id, previous_fingerprint, current_fingerprint) VALUES (:server,:previous,:current)"""),
                    fingerprints,
                )
            after = str(rows[-1]["row_key"])


def upgrade() -> None:
    _rewrite(bind_identity=True)


def downgrade() -> None:
    _rewrite(bind_identity=False)
