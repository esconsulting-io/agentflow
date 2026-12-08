"""Display-only observations of verified principals; never authorization data."""

from collections.abc import Mapping, Sequence
from datetime import datetime
import json
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_current_tenant
from framework.execution.runtime_scope_keys import canonical_scope_partition
from framework.identity.principal import AuthenticatedPrincipal, parse_canonical_principal_id


class PrincipalDisplay(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    principal_id: str
    kind: Literal["human", "service", "system", "unknown"]
    display_name: str | None = None
    source: Literal["verified_auth", "historical_snapshot"] | None = None
    observed_at: AwareDatetime | None = None
    profile_status: Literal["known", "unknown", "deleted"] = "unknown"


class ProfileObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_name: str
    principal_id: str
    scope_partition_key: str = Field(pattern=r"^scope:v1:sha256:[0-9a-f]{64}$")
    display_name: str = Field(min_length=1, max_length=512)
    source: Literal["verified_auth", "historical_snapshot"]
    observed_at: AwareDatetime

    @field_validator("principal_id")
    @classmethod
    def _principal(cls, value: str) -> str:
        return parse_canonical_principal_id(value).user_id

    @field_validator("display_name")
    @classmethod
    def _name(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("display_name must be trimmed")
        return value


def _optional_profile_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def extract_standard_profile_name(claims: Mapping[str, Any]) -> str | None:
    """Extract canonical OIDC profile claims without provider-specific aliases."""
    first_name = _optional_profile_text(claims.get("given_name"))
    last_name = _optional_profile_text(claims.get("family_name"))
    name = (
        _optional_profile_text(claims.get("name"))
        or " ".join(part for part in (first_name, last_name) if part).strip()
        or None
    )
    return name


def _require_tenant(tenant_name: str) -> None:
    if get_current_tenant() != tenant_name:
        raise PermissionError("Principal profiles must use the authenticated tenant database")


async def record_profiles(session: AsyncSession, observations: Sequence[ProfileObservation]) -> None:
    """One ordered upsert per batch, including replayed historical observations."""
    if not observations:
        return
    rows: dict[tuple[str, str, str], ProfileObservation] = {}
    for item in observations:
        _require_tenant(item.tenant_name)
        key = (item.tenant_name, item.principal_id, item.scope_partition_key)
        if key not in rows or (item.source == "verified_auth", item.observed_at) > (
            rows[key].source == "verified_auth",
            rows[key].observed_at,
        ):
            rows[key] = item
    await session.execute(
        sa.text("""
            INSERT INTO principal_display_profiles
                (tenant_name, principal_id, scope_partition_key, display_name, source, observed_at)
            SELECT tenant_name, principal_id, scope_partition_key, display_name, source, observed_at
            FROM jsonb_to_recordset(CAST(:profiles AS jsonb)) AS p(
                tenant_name text, principal_id text, scope_partition_key text,
                display_name text, source text, observed_at timestamptz)
            ORDER BY tenant_name, principal_id, scope_partition_key
            ON CONFLICT (tenant_name, principal_id, scope_partition_key) DO UPDATE
            SET display_name = EXCLUDED.display_name, source = EXCLUDED.source, observed_at = EXCLUDED.observed_at
            WHERE (EXCLUDED.source = 'verified_auth' AND principal_display_profiles.source = 'historical_snapshot')
               OR (EXCLUDED.source = principal_display_profiles.source
                   AND EXCLUDED.observed_at > principal_display_profiles.observed_at)
        """),
        {"profiles": json.dumps([rows[key].model_dump(mode="json") for key in sorted(rows)])},
    )


async def load_principal_displays(
    session: AsyncSession,
    *,
    tenant_name: str,
    principal_ids: Sequence[str],
    partition_keys: tuple[str, ...] | None,
) -> dict[str, PrincipalDisplay]:
    """Only enrich IDs already returned by an authorized scoped read."""
    if not principal_ids:
        return {}
    _require_tenant(tenant_name)
    displays: dict[str, PrincipalDisplay] = {}
    canonical_ids = []
    for id_ in dict.fromkeys(principal_ids):
        try:
            identity = parse_canonical_principal_id(id_)
        except ValueError:
            displays[id_] = PrincipalDisplay(principal_id=id_, kind="unknown")
        else:
            canonical_ids.append(id_)
            displays[id_] = PrincipalDisplay(principal_id=id_, kind=identity.kind)
    if not canonical_ids or partition_keys == ():
        return displays
    scope_clause = "" if partition_keys is None else "AND scope_partition_key = ANY(CAST(:partitions AS text[]))"
    rows = await session.execute(
        sa.text(f"""
            SELECT DISTINCT ON (principal_id) principal_id, display_name, source, observed_at
            FROM principal_display_profiles
            WHERE tenant_name = :tenant AND principal_id = ANY(CAST(:ids AS text[])) {scope_clause}
            ORDER BY principal_id, (source = 'verified_auth') DESC, observed_at DESC, scope_partition_key
        """),  # noqa: S608  # QRY-5[literal-fragment]: `scope_clause` is a literal picked by a None check; partitions bind as :partitions
        {"tenant": tenant_name, "ids": canonical_ids, "partitions": list(partition_keys or ())},
    )
    for row in rows.mappings():
        id_ = row["principal_id"]
        displays[id_] = PrincipalDisplay(
            principal_id=id_,
            kind=displays[id_].kind,
            display_name=row["display_name"],
            source=row["source"],
            observed_at=row["observed_at"],
            profile_status="known",
        )
    return displays


def authenticated_profile_observation(
    principal: AuthenticatedPrincipal,
    *,
    partition_key: str | None,
    observed_at: datetime,
) -> ProfileObservation | None:
    # Delegated credentials can label the calling service in `name`; there is
    # no separate verified actor-name contract to associate with the human ID.
    if principal.delegated_actor is not None:
        return None
    # Runtime refresh and later requests reuse a sealed old profile. Only an
    # external exchange records that profile; replay must not outrank a new login.
    if principal.token_use == "runtime_session" or principal.name is None:
        return None
    display_name = principal.name.strip()
    if not display_name or len(display_name) > 512:
        return None
    return ProfileObservation(
        tenant_name=principal.tenant_name,
        principal_id=principal.user_id,
        scope_partition_key=partition_key
        or canonical_scope_partition(
            principal.tenant_name,
            list(principal.runtime_scope_path),
        ),
        display_name=display_name,
        source="verified_auth",
        observed_at=observed_at,
    )
