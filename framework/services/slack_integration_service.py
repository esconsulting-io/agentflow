"""Slack Agent integration persistence and OAuth helpers.

This module intentionally talks to Slack's product APIs directly for native
AgentFlow Slack app installs. When no native install is available, it can also
consume the shared integration-grant availability contract so users do not have
to reconnect Slack in AgentFlow after connecting it in another participating
platform.
"""

from __future__ import annotations

from collections.abc import Iterable
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any, cast
from urllib.parse import urlencode, urlsplit
import uuid

import httpx
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, ProgrammingError

from config.settings import MAIN_AGENT_NAME, settings
from framework.database._sqlstate import PG_UNDEFINED_TABLE, constraint_name, sqlstate
from framework.database.base import SLACK_THREAD_ORIGIN_TYPE, json_object_arg
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import (
    Agent,
    SlackBot,
    SlackEventReceipt,
    SlackInstallation,
    SlackOAuthState,
    SlackThreadBinding,
    SlackUserLink,
)
from framework.identity.principal import parse_canonical_principal_id
from framework.integrations.availability import IntegrationAvailability
from framework.integrations.manifests import INTEGRATION_SPECS
from framework.integrations.shared_grants import (
    SharedIntegrationCapabilityGrant,
    SharedIntegrationGrant,
    SharedIntegrationGrantRequirement,
    resolve_shared_integration_grants,
)
from framework.logging.enhanced_logger import get_logger
from framework.security.fingerprints import credential_fingerprint
from framework.security.redaction import redact_text, redact_value
from framework.slack.provisioning_models import PROVISIONING_KEY, SlackProvisioningStatus
from framework.tools.integration_dependencies import ToolIntegrationDependency, ToolIntegrationDependencyAvailability
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.encryption import get_encryption_service

logger = get_logger()

SLACK_OAUTH_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
SLACK_OAUTH_ACCESS_URL = "https://slack.com/api/oauth.v2.access"
SLACK_AUTH_TEST_URL = "https://slack.com/api/auth.test"
SLACK_OAUTH_STATE_TTL_SECONDS = 10 * 60
SLACK_APP_INTEGRATION_ID = "slack_agent"
DEFAULT_SLACK_BOT_ID = uuid.uuid5(uuid.NAMESPACE_URL, "agentflow:slack:default")
SLACK_SHARED_PROVIDER_ID = "slack"
SLACK_SHARED_BASE_CAPABILITIES = ("channels_read", "users_read", "message_send")
SLACK_CLIENT_ID_FIELD = "client_id"
SLACK_CLIENT_SECRET_FIELD = "client_secret"
SLACK_SIGNING_SECRET_FIELD = "signing_secret"
SLACK_APP_TOKEN_FIELD = "app_token"
_SLACK_APP_REQUIRED_FIELDS = (
    SLACK_CLIENT_ID_FIELD,
    SLACK_CLIENT_SECRET_FIELD,
    SLACK_SIGNING_SECRET_FIELD,
)
_LOCAL_HTTP_REDIRECT_HOSTS = {"localhost", "127.0.0.1", "::1"}
_UNSET = object()


@dataclass(frozen=True, slots=True)
class SlackIntegrationAvailabilitySnapshot:
    """One native/shared Slack availability read projected onto agent and tool gates."""

    native_availability: IntegrationAvailability
    shared_grants: tuple[SharedIntegrationGrant, ...] = ()
    lookup_error: str | None = None

    def for_integration(self) -> IntegrationAvailability:
        if self.native_availability.configured:
            return self.native_availability
        if self.lookup_error is not None:
            return IntegrationAvailability(
                integration_id=SLACK_APP_INTEGRATION_ID,
                configured=False,
                source="none",
                status="error",
                reason=self.lookup_error,
            )

        slack_grant = next(
            (grant for grant in self.shared_grants if grant.provider_id == SLACK_SHARED_PROVIDER_ID),
            None,
        )
        capabilities = (
            {capability.capability: capability for capability in slack_grant.capabilities}
            if slack_grant is not None
            else {}
        )
        base_capabilities_available = all(
            capability in capabilities and capabilities[capability].available
            for capability in SLACK_SHARED_BASE_CAPABILITIES
        )
        if slack_grant is not None and base_capabilities_available:
            return IntegrationAvailability(
                integration_id=SLACK_APP_INTEGRATION_ID,
                configured=True,
                source="shared",
                status="configured",
                reason=f"Slack is available through {slack_grant.owner_platform}.",
            )
        return self.native_availability

    def for_dependency(
        self,
        dependency: ToolIntegrationDependency,
    ) -> ToolIntegrationDependencyAvailability:
        if dependency.provider_id != SLACK_APP_INTEGRATION_ID:
            raise ValueError(f"Slack dependency resolver received {dependency.provider_id!r}.")
        if self.native_availability.configured:
            return _slack_dependency_availability(
                dependency,
                configured=True,
                source=self.native_availability.source,
            )
        if self.lookup_error is not None:
            return _slack_dependency_availability(
                dependency,
                configured=False,
                source="none",
                reason=self.lookup_error,
                reason_code="availability_lookup_failed",
            )
        if not dependency.capability:
            return _slack_dependency_availability(
                dependency,
                configured=False,
                source=self.native_availability.source,
                reason=self.native_availability.reason,
            )

        slack_grant, capability_grant = _shared_slack_grant_for_capability(
            self.shared_grants,
            dependency.capability,
        )
        if capability_grant is not None and capability_grant.available:
            return _slack_dependency_availability(
                dependency,
                configured=True,
                source="shared",
                reason=f"Slack is available through {slack_grant.owner_platform}.",
            )

        reason_code = (
            capability_grant.reason_code
            if capability_grant is not None
            else slack_grant.reason_code
            if slack_grant is not None
            else None
        )
        owner_platform = slack_grant.owner_platform if slack_grant is not None else None
        reason = (
            f"Slack capability {dependency.capability!r} is unavailable through {owner_platform}: {reason_code}."
            if owner_platform and reason_code
            else self.native_availability.reason
        )
        return _slack_dependency_availability(
            dependency,
            configured=False,
            source="shared" if slack_grant is not None else self.native_availability.source,
            reason=reason,
            reason_code=reason_code,
        )


class SlackIntegrationError(RuntimeError):
    """Base error for Slack integration operations."""


class SlackOAuthRedirectUriError(ValueError):
    """Raised when a supplied Slack OAuth redirect URI is not allowed."""


class SlackAppNotConfiguredError(ValueError):
    """Raised when a tenant has not configured the optional native Slack app."""


class SlackInstallationNotFoundError(SlackIntegrationError):
    """Raised when the tenant has no matching Slack workspace installation."""


class SlackInstallationDisabledError(SlackIntegrationError):
    """Raised when a Slack workspace installation exists but is disabled."""


class SlackUserEmailMismatchError(SlackIntegrationError):
    """Raised when a Slack user email does not match the AgentFlow user email."""


class SlackUserLinkAssignmentConflictError(SlackIntegrationError):
    """Raised when an admin link would violate one-to-one workspace ownership."""


@dataclass(frozen=True)
class SlackInstallationTokens:
    """Decrypted Slack tokens for direct Slack API calls."""

    bot_token: str
    user_token: str | None = None


@dataclass(frozen=True)
class SlackAppSettings:
    """Tenant-owned Slack app configuration status.

    Secret values stay write-only. ``client_id`` is returned because Slack
    treats it as an app identifier and admins need to verify which app is wired.
    """

    client_id: str | None
    client_id_configured: bool
    client_secret_configured: bool
    signing_secret_configured: bool
    app_token_configured: bool
    client_secret_last_four: str | None
    signing_secret_last_four: str | None
    app_token_last_four: str | None
    last_tested_at: datetime | None
    last_test_error: str | None
    agent_id: str | None = None
    bot_scopes: tuple[str, ...] = ()
    is_active: bool = False
    provisioning: SlackProvisioningStatus | None = None


@dataclass(frozen=True)
class SlackAppCredentials:
    """Decrypted tenant Slack app credentials for OAuth and HTTP verification."""

    client_id: str
    client_secret: str
    signing_secret: str
    app_token: str | None = None


@dataclass(frozen=True)
class SlackThreadIdentity:
    """Canonical Slack thread identity used for origin ids and bindings."""

    slack_team_id: str
    slack_channel_id: str
    slack_thread_ts: str

    @property
    def origin_type(self) -> str:
        return SLACK_THREAD_ORIGIN_TYPE

    @property
    def origin_id(self) -> str:
        return slack_thread_origin_id(
            slack_team_id=self.slack_team_id,
            slack_channel_id=self.slack_channel_id,
            slack_thread_ts=self.slack_thread_ts,
        )


@dataclass(frozen=True)
class SlackInstallationTestResult:
    """Result of validating a saved Slack workspace token against Slack."""

    slack_team_id: str
    ok: bool
    tested_at: datetime
    team: str | None = None
    team_id: str | None = None
    user_id: str | None = None
    bot_id: str | None = None
    error: str | None = None


def _normalize_non_empty(value: str, *, field_name: str, max_length: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} is required")
    normalized = value.strip()
    if max_length is not None and len(normalized) > max_length:
        raise ValueError(f"{field_name} cannot exceed {max_length} characters")
    return normalized


def _normalize_optional(value: str | None, *, max_length: int | None = None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if max_length is not None and len(normalized) > max_length:
        raise ValueError(f"Value cannot exceed {max_length} characters")
    return normalized


def _normalize_email(email: str | None) -> str | None:
    if not isinstance(email, str):
        return None
    normalized = email.strip().lower()
    return normalized or None


def _resolve_oauth_redirect_uri(redirect_uri: str | None) -> str | None:
    normalized = _normalize_optional(redirect_uri, max_length=2048)
    if normalized is None:
        return None
    try:
        parsed = urlsplit(normalized)
    except ValueError as exc:
        raise SlackOAuthRedirectUriError("redirect_uri must be a valid URL") from exc
    if parsed.scheme not in {"http", "https"}:
        raise SlackOAuthRedirectUriError("redirect_uri must use http or https")
    if not parsed.hostname:
        raise SlackOAuthRedirectUriError("redirect_uri must include a host")
    if parsed.username or parsed.password:
        raise SlackOAuthRedirectUriError("redirect_uri must not include credentials")
    if parsed.fragment:
        raise SlackOAuthRedirectUriError("redirect_uri must not include a fragment")
    if parsed.scheme == "http" and parsed.hostname.lower() not in _LOCAL_HTTP_REDIRECT_HOSTS:
        raise SlackOAuthRedirectUriError("redirect_uri must use https; http is allowed only for localhost")
    return normalized


def slack_user_emails_match(slack_email: str | None, agentflow_email: str | None) -> bool:
    """Return true when Slack and AgentFlow emails are both present and equal."""
    normalized_slack = _normalize_email(slack_email)
    normalized_agentflow = _normalize_email(agentflow_email)
    return normalized_slack is not None and normalized_slack == normalized_agentflow


def slack_thread_origin_id(*, slack_team_id: str, slack_channel_id: str, slack_thread_ts: str) -> str:
    team = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
    channel = _normalize_non_empty(slack_channel_id, field_name="slack_channel_id", max_length=64)
    thread_ts = _normalize_non_empty(slack_thread_ts, field_name="slack_thread_ts", max_length=64)
    return f"slack:{team}:{channel}:{thread_ts}"


def _normalize_scopes(scopes: str | Iterable[str] | None) -> list[str]:
    if scopes is None:
        return []
    parts = scopes.replace(",", " ").split() if isinstance(scopes, str) else [str(scope) for scope in scopes]
    seen: set[str] = set()
    normalized: list[str] = []
    for scope in parts:
        cleaned = scope.strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        normalized.append(cleaned)
    return normalized


def _token_fingerprint(token: str | None) -> str | None:
    normalized = _normalize_optional(token)
    if normalized is None:
        return None
    return credential_fingerprint(normalized)


def _token_last_four(token: str | None) -> str | None:
    normalized = _normalize_optional(token)
    if normalized is None:
        return None
    return normalized[-4:]


def _credential_metadata(value: str) -> tuple[str, str]:
    stripped = _normalize_non_empty(value, field_name="credential")
    return stripped[-4:], credential_fingerprint(stripped)


def _credentials_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def _metadata_last_four(metadata: dict[str, Any], field_id: str) -> str | None:
    field_metadata = metadata.get(field_id)
    if not isinstance(field_metadata, dict):
        return None
    last_four = field_metadata.get("last_four")
    return last_four if isinstance(last_four, str) and last_four else None


_SENSITIVE_RESPONSE_KEYS = frozenset(
    {
        "access_token",
        "bot_access_token",
        "refresh_token",
        "token",
        "url",
        "configuration_url",
    }
)


def _sanitize_slack_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_RESPONSE_KEYS:
                continue
            sanitized[key] = _sanitize_slack_metadata(item)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_slack_metadata(item) for item in value]
    return value


def _slack_api_error_message(payload: dict[str, Any], *, default: str = "Slack API request failed") -> str:
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    return default


class SlackIntegrationService:
    """Tenant-scoped Slack installation, identity, and event persistence."""

    def __init__(self, *, bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID) -> None:
        self.bot_id = bot_id
        self._encryption = None

    async def list_bots(self, *, tenant_id: str) -> list[SlackBot]:
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            rows = await session.execute(sa.select(SlackBot).order_by(SlackBot.name, SlackBot.id))
            return list(rows.scalars())

    async def require_bot(self, *, tenant_id: str) -> SlackBot:
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            bot = await session.get(SlackBot, self.bot_id)
            if bot is None:
                raise SlackAppNotConfiguredError("Slack bot not found.")
            return bot

    async def save_bot(
        self,
        *,
        tenant_id: str,
        agent_id: str,
        name: str,
        commands: list[str],
        bot_scopes: list[str],
        is_active: bool,
        updated_by_user_id: str,
    ) -> SlackBot:
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            agent = await session.get(Agent, agent_id)
            if agent is None or not bool(agent.is_active):
                raise ValueError("Select an active agent in this tenant.")
            bot = await session.get(SlackBot, self.bot_id, with_for_update=True)
            required_scopes = [scope for scope in bot_scopes if scope != "commands" or commands]
            if commands and "commands" not in required_scopes:
                required_scopes.append("commands")
            if bot is None:
                bot = SlackBot(id=self.bot_id, created_by_user_id=updated_by_user_id)
                session.add(bot)
            elif (bot.name, bot.commands, bot.bot_scopes) != (name, commands, required_scopes):
                metadata = _credentials_dict(bot.credentials_metadata)
                if PROVISIONING_KEY in metadata:
                    provisioning = SlackProvisioningStatus.model_validate(metadata[PROVISIONING_KEY])
                    if provisioning.stage == "creating":
                        raise ValueError("Slack app creation is in progress; wait before editing its configuration.")
                    if provisioning.stage == "configured":
                        metadata[PROVISIONING_KEY] = provisioning.model_copy(update={"stage": "created"}).model_dump()
                        cast(Any, bot).credentials_metadata = metadata
            bot.agent_id = agent_id
            bot.name = name
            bot.commands = commands
            bot.bot_scopes = required_scopes
            bot.is_active = is_active
            bot.updated_by_user_id = updated_by_user_id
            await session.commit()
            await session.refresh(bot)
            return bot

    def _get_encryption(self):
        if self._encryption is None:
            try:
                self._encryption = get_encryption_service()
            except ValueError as exc:
                logger.warning(f"Encryption service not available for Slack installation storage: {exc}")
                raise ValueError(
                    "ENCRYPTION_KEY environment variable must be set to store Slack installation tokens."
                ) from exc
        return self._encryption

    @contextlib.asynccontextmanager
    async def _database_for_tenant(self, tenant_id: str):
        tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
        async with tenant_context(tenant):
            yield await get_database()

    def _encrypt_token(self, token: str | None) -> str | None:
        normalized = _normalize_optional(token)
        if normalized is None:
            return None
        return self._get_encryption().encrypt(normalized)

    def _decrypt_token(self, encrypted_token: str | None, *, field_name: str) -> str | None:
        if not encrypted_token:
            return None
        try:
            token = self._get_encryption().decrypt(encrypted_token).strip()
        except ValueError as exc:
            raise RuntimeError(f"Slack {field_name} could not be decrypted.") from exc
        if not token:
            raise RuntimeError(f"Slack {field_name} decrypted to an empty value.")
        return token

    async def get_app_settings(self, *, tenant_id: str) -> SlackAppSettings:
        row = await self._get_slack_app_row(tenant_id)
        if row is None:
            return SlackAppSettings(
                client_id=None,
                client_id_configured=False,
                client_secret_configured=False,
                signing_secret_configured=False,
                app_token_configured=False,
                client_secret_last_four=None,
                signing_secret_last_four=None,
                app_token_last_four=None,
                last_tested_at=None,
                last_test_error=None,
            )

        encrypted_credentials = _credentials_dict(row.encrypted_credentials)
        metadata = _credentials_dict(row.credentials_metadata)
        client_id = self._decrypt_integration_field(
            encrypted_credentials.get(SLACK_CLIENT_ID_FIELD),
            field_name=SLACK_CLIENT_ID_FIELD,
        )
        return SlackAppSettings(
            client_id=client_id,
            client_id_configured=SLACK_CLIENT_ID_FIELD in encrypted_credentials,
            client_secret_configured=SLACK_CLIENT_SECRET_FIELD in encrypted_credentials,
            signing_secret_configured=SLACK_SIGNING_SECRET_FIELD in encrypted_credentials,
            app_token_configured=SLACK_APP_TOKEN_FIELD in encrypted_credentials,
            client_secret_last_four=_metadata_last_four(metadata, SLACK_CLIENT_SECRET_FIELD),
            signing_secret_last_four=_metadata_last_four(metadata, SLACK_SIGNING_SECRET_FIELD),
            app_token_last_four=_metadata_last_four(metadata, SLACK_APP_TOKEN_FIELD),
            last_tested_at=row.last_tested_at,
            last_test_error=row.last_test_error,
            agent_id=str(row.agent_id),
            bot_scopes=tuple(row.bot_scopes),
            is_active=bool(row.is_active),
            provisioning=(
                SlackProvisioningStatus.model_validate(metadata[PROVISIONING_KEY])
                if PROVISIONING_KEY in metadata
                else None
            ),
        )

    async def save_app_settings(
        self,
        *,
        tenant_id: str,
        updated_by_user_id: str,
        client_id: str | None | object = _UNSET,
        client_secret: str | None | object = _UNSET,
        signing_secret: str | None | object = _UNSET,
        app_token: str | None | object = _UNSET,
    ) -> SlackAppSettings:
        tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
        updated_by = _normalize_non_empty(updated_by_user_id, field_name="updated_by_user_id", max_length=255)
        updates = {
            SLACK_CLIENT_ID_FIELD: client_id,
            SLACK_CLIENT_SECRET_FIELD: client_secret,
            SLACK_SIGNING_SECRET_FIELD: signing_secret,
            SLACK_APP_TOKEN_FIELD: app_token,
        }

        async with self._database_for_tenant(tenant) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackBot)
                .where(
                    sa.and_(
                        SlackBot.id == self.bot_id,
                    )
                )
                .with_for_update()
            )
            row = result.scalar_one_or_none()
            encrypted_credentials = _credentials_dict(row.encrypted_credentials if row is not None else {})
            metadata = _credentials_dict(row.credentials_metadata if row is not None else {})

            if any(value is not _UNSET for value in updates.values()):
                # Explicit credential edits take ownership away from automatic app provisioning.
                metadata.pop(PROVISIONING_KEY, None)

            for field_id, raw_value in updates.items():
                if raw_value is _UNSET:
                    continue
                if raw_value is None:
                    encrypted_credentials.pop(field_id, None)
                    metadata.pop(field_id, None)
                    continue
                if not isinstance(raw_value, str):
                    raise ValueError(f"{field_id} must be a string or null")
                value = _normalize_non_empty(
                    raw_value,
                    field_name=field_id,
                    max_length=4096 if field_id != SLACK_CLIENT_ID_FIELD else 255,
                )
                encrypted_credentials[field_id] = self._get_encryption().encrypt(value)
                last_four, fingerprint = _credential_metadata(value)
                metadata[field_id] = {"last_four": last_four, "fingerprint": fingerprint}

            if row is None:
                if self.bot_id != DEFAULT_SLACK_BOT_ID:
                    raise SlackAppNotConfiguredError("Create the Slack bot binding before saving credentials.")
                row = SlackBot(
                    id=self.bot_id,
                    agent_id=(
                        await session.execute(sa.select(Agent.id).where(Agent.name == MAIN_AGENT_NAME))
                    ).scalar_one(),
                    name="Default Slack bot",
                    bot_scopes=_normalize_scopes(settings.SLACK_BOT_SCOPES),
                    encrypted_credentials=encrypted_credentials,
                    credentials_metadata=metadata,
                    is_active=True,
                    created_by_user_id=updated_by,
                    updated_by_user_id=updated_by,
                )
                session.add(row)
            else:
                row.encrypted_credentials = encrypted_credentials
                row.credentials_metadata = metadata
                row.updated_by_user_id = updated_by
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                if constraint_name(exc) != "uq_slack_bots_client":
                    raise
                raise ValueError("This Slack application already belongs to another bot binding.") from exc

        return await self.get_app_settings(tenant_id=tenant)

    async def get_app_credentials(self, *, tenant_id: str) -> SlackAppCredentials:
        row = await self._get_slack_app_row(tenant_id)
        if row is None:
            raise SlackAppNotConfiguredError("Slack app credentials are not configured for this tenant.")
        encrypted_credentials = _credentials_dict(row.encrypted_credentials)
        missing = [field_id for field_id in _SLACK_APP_REQUIRED_FIELDS if field_id not in encrypted_credentials]
        if missing:
            raise SlackAppNotConfiguredError("Slack app credentials are not configured for this tenant.")

        client_id = self._decrypt_required_integration_field(encrypted_credentials, SLACK_CLIENT_ID_FIELD)
        client_secret = self._decrypt_required_integration_field(encrypted_credentials, SLACK_CLIENT_SECRET_FIELD)
        signing_secret = self._decrypt_required_integration_field(encrypted_credentials, SLACK_SIGNING_SECRET_FIELD)
        app_token = self._decrypt_integration_field(
            encrypted_credentials.get(SLACK_APP_TOKEN_FIELD),
            field_name=SLACK_APP_TOKEN_FIELD,
        )
        return SlackAppCredentials(
            client_id=client_id,
            client_secret=client_secret,
            signing_secret=signing_secret,
            app_token=app_token,
        )

    async def get_app_signing_secret(self, *, tenant_id: str) -> str | None:
        row = await self._get_slack_app_row(tenant_id)
        if row is None:
            return None
        encrypted_credentials = _credentials_dict(row.encrypted_credentials)
        return self._decrypt_integration_field(
            encrypted_credentials.get(SLACK_SIGNING_SECRET_FIELD),
            field_name=SLACK_SIGNING_SECRET_FIELD,
        )

    async def build_oauth_authorize_url(self, *, tenant_id: str, state: str, redirect_uri: str | None = None) -> str:
        app_credentials = await self.get_app_credentials(tenant_id=tenant_id)
        bot = await self.require_bot(tenant_id=tenant_id)
        scopes = ",".join(bot.bot_scopes) if bool(bot.bot_scopes) else _normalize_optional(settings.SLACK_BOT_SCOPES)
        if scopes is None:
            raise ValueError("SLACK_BOT_SCOPES must include the bot scopes requested from Slack.")

        params: dict[str, str] = {
            "client_id": app_credentials.client_id,
            "scope": scopes,
            "state": _normalize_non_empty(state, field_name="state", max_length=512),
        }
        resolved_redirect_uri = _resolve_oauth_redirect_uri(redirect_uri)
        if resolved_redirect_uri:
            params["redirect_uri"] = resolved_redirect_uri
        user_scopes = _normalize_optional(settings.SLACK_USER_SCOPES)
        if user_scopes:
            requested_user_scopes = {scope.strip() for scope in user_scopes.split(",")}
            conflicting_scopes = requested_user_scopes & {"openid", "profile", "email"}
            if conflicting_scopes:
                raise ValueError(
                    "Sign in with Slack scopes must use the separate Slack user-linking OpenID Connect flow."
                )
            params["user_scope"] = user_scopes
        return f"{SLACK_OAUTH_AUTHORIZE_URL}?{urlencode(params)}"

    async def create_oauth_state(
        self,
        *,
        tenant_id: str,
        admin_user_id: str,
        redirect_uri: str | None = None,
    ) -> str:
        tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
        admin = _normalize_non_empty(admin_user_id, field_name="admin_user_id", max_length=255)
        now = utc_now_aware()
        expires_at = now + timedelta(seconds=SLACK_OAUTH_STATE_TTL_SECONDS)

        async with self._database_for_tenant(tenant) as db, db.async_session_factory() as session:
            if await session.get(SlackBot, self.bot_id) is None:
                raise SlackAppNotConfiguredError("Slack bot not found.")
            await session.execute(
                sa.delete(SlackOAuthState)
                .where(SlackOAuthState.bot_id == self.bot_id)
                .where(SlackOAuthState.expires_at < now)
            )
            for _attempt in range(3):
                state = new_slack_oauth_state()
                session.add(
                    SlackOAuthState(
                        bot_id=self.bot_id,
                        state=state,
                        tenant_id=tenant,
                        admin_user_id=admin,
                        redirect_uri=_resolve_oauth_redirect_uri(redirect_uri),
                        expires_at=expires_at,
                        created_at=now,
                    )
                )
                try:
                    await session.commit()
                    return state
                except IntegrityError:
                    await session.rollback()
            raise RuntimeError("Could not create a unique Slack OAuth state.")

    async def consume_oauth_state(
        self,
        *,
        tenant_id: str,
        admin_user_id: str,
        state: str,
        redirect_uri: str | None = None,
    ) -> None:
        tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
        admin = _normalize_non_empty(admin_user_id, field_name="admin_user_id", max_length=255)
        normalized_state = _normalize_non_empty(state, field_name="state", max_length=512)
        expected_redirect_uri = _resolve_oauth_redirect_uri(redirect_uri)
        now = utc_now_aware()

        async with self._database_for_tenant(tenant) as db, db.async_session_factory() as session:
            result = await session.execute(self._valid_oauth_state_query(normalized_state).with_for_update())
            oauth_state = result.scalar_one_or_none()
            if self._oauth_state_is_invalid(
                oauth_state,
                tenant=tenant,
                admin=admin,
                expected_redirect_uri=expected_redirect_uri,
                now=now,
            ):
                raise ValueError("Invalid or expired Slack OAuth state.")
            oauth_state.consumed_at = now
            await session.commit()

    async def validate_oauth_state(
        self,
        *,
        tenant_id: str,
        admin_user_id: str,
        state: str,
        redirect_uri: str | None = None,
    ) -> None:
        tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
        admin = _normalize_non_empty(admin_user_id, field_name="admin_user_id", max_length=255)
        normalized_state = _normalize_non_empty(state, field_name="state", max_length=512)
        expected_redirect_uri = _resolve_oauth_redirect_uri(redirect_uri)
        now = utc_now_aware()

        async with self._database_for_tenant(tenant) as db, db.async_session_factory() as session:
            result = await session.execute(self._valid_oauth_state_query(normalized_state))
            oauth_state = result.scalar_one_or_none()
            if self._oauth_state_is_invalid(
                oauth_state,
                tenant=tenant,
                admin=admin,
                expected_redirect_uri=expected_redirect_uri,
                now=now,
            ):
                raise ValueError("Invalid or expired Slack OAuth state.")

    def _valid_oauth_state_query(self, state: str):
        return (
            sa.select(SlackOAuthState)
            .where(SlackOAuthState.bot_id == self.bot_id)
            .where(SlackOAuthState.state == state)
        )

    def _oauth_state_is_invalid(
        self,
        oauth_state: SlackOAuthState | None,
        *,
        tenant: str,
        admin: str,
        expected_redirect_uri: str | None,
        now: datetime,
    ) -> bool:
        if oauth_state is None:
            return True
        row = cast(Any, oauth_state)
        return (
            row.tenant_id != tenant
            or row.admin_user_id != admin
            or row.redirect_uri != expected_redirect_uri
            or row.consumed_at is not None
            or row.expires_at <= now
        )

    async def exchange_oauth_code(
        self,
        *,
        tenant_id: str,
        code: str,
        installed_by_user_id: str,
        redirect_uri: str | None = None,
    ) -> SlackInstallation:
        app_credentials = await self.get_app_credentials(tenant_id=tenant_id)

        payload: dict[str, str] = {
            "client_id": app_credentials.client_id,
            "client_secret": app_credentials.client_secret,
            "code": _normalize_non_empty(code, field_name="code", max_length=1024),
        }
        resolved_redirect_uri = _resolve_oauth_redirect_uri(redirect_uri)
        if resolved_redirect_uri:
            payload["redirect_uri"] = resolved_redirect_uri

        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(SLACK_OAUTH_ACCESS_URL, data=payload)
                response.raise_for_status()
                response_payload = response.json()
        except httpx.HTTPError as exc:
            raise SlackIntegrationError("Slack OAuth exchange request failed.") from exc
        except ValueError as exc:
            raise SlackIntegrationError("Slack OAuth exchange returned a malformed response.") from exc
        if not isinstance(response_payload, dict):
            raise SlackIntegrationError("Slack OAuth exchange returned a malformed response.")
        if response_payload.get("ok") is not True:
            raise SlackIntegrationError(
                _slack_api_error_message(response_payload, default="Slack OAuth exchange failed")
            )

        return await self.save_installation_from_oauth_response(
            tenant_id=tenant_id,
            oauth_response=response_payload,
            installed_by_user_id=installed_by_user_id,
        )

    async def save_installation_from_oauth_response(
        self,
        *,
        tenant_id: str,
        oauth_response: dict[str, Any],
        installed_by_user_id: str,
    ) -> SlackInstallation:
        team = oauth_response.get("team")
        enterprise = oauth_response.get("enterprise")
        authed_user = oauth_response.get("authed_user")
        return await self.save_installation(
            tenant_id=tenant_id,
            slack_team_id=(team or {}).get("id") if isinstance(team, dict) else None,
            slack_team_name=(team or {}).get("name") if isinstance(team, dict) else None,
            slack_enterprise_id=(enterprise or {}).get("id") if isinstance(enterprise, dict) else None,
            slack_enterprise_name=(enterprise or {}).get("name") if isinstance(enterprise, dict) else None,
            app_id=oauth_response.get("app_id"),
            bot_user_id=oauth_response.get("bot_user_id"),
            bot_token=oauth_response.get("access_token"),
            user_token=(authed_user or {}).get("access_token") if isinstance(authed_user, dict) else None,
            bot_scopes=oauth_response.get("scope"),
            user_scopes=(authed_user or {}).get("scope") if isinstance(authed_user, dict) else None,
            installed_by_slack_user_id=(authed_user or {}).get("id") if isinstance(authed_user, dict) else None,
            installed_by_user_id=installed_by_user_id,
            incoming_webhook=oauth_response.get("incoming_webhook"),
            response_metadata=redact_value(oauth_response),
        )

    async def save_installation(
        self,
        *,
        tenant_id: str,
        slack_team_id: str | None,
        bot_token: str | None,
        installed_by_user_id: str,
        slack_team_name: str | None = None,
        slack_enterprise_id: str | None = None,
        slack_enterprise_name: str | None = None,
        app_id: str | None = None,
        bot_user_id: str | None = None,
        user_token: str | None = None,
        bot_scopes: str | Iterable[str] | None = None,
        user_scopes: str | Iterable[str] | None = None,
        installed_by_slack_user_id: str | None = None,
        incoming_webhook: dict[str, Any] | None = None,
        response_metadata: dict[str, Any] | None = None,
    ) -> SlackInstallation:
        team_id = _normalize_non_empty(slack_team_id or "", field_name="slack_team_id", max_length=64)
        encrypted_bot_token = self._encrypt_token(bot_token)
        if encrypted_bot_token is None:
            raise ValueError("bot_token is required")
        encrypted_user_token = self._encrypt_token(user_token)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackInstallation)
                .where(SlackInstallation.bot_id == self.bot_id)
                .where(SlackInstallation.slack_team_id == team_id)
            )
            installation = result.scalar_one_or_none()

            if installation is None:
                installation = SlackInstallation(
                    bot_id=self.bot_id,
                    slack_team_id=team_id,
                    created_at=utc_now_aware(),
                )
                session.add(installation)

            installation.slack_team_name = _normalize_optional(slack_team_name, max_length=255)
            installation.slack_enterprise_id = _normalize_optional(slack_enterprise_id, max_length=64)
            installation.slack_enterprise_name = _normalize_optional(slack_enterprise_name, max_length=255)
            installation.app_id = _normalize_optional(app_id, max_length=64)
            installation.bot_user_id = _normalize_optional(bot_user_id, max_length=64)
            installation.installed_by_slack_user_id = _normalize_optional(installed_by_slack_user_id, max_length=64)
            installation.installed_by_user_id = _normalize_non_empty(
                installed_by_user_id,
                field_name="installed_by_user_id",
                max_length=255,
            )
            installation.encrypted_bot_token = encrypted_bot_token
            installation.encrypted_user_token = encrypted_user_token
            installation.bot_token_fingerprint = _token_fingerprint(bot_token)
            installation.bot_token_last_four = _token_last_four(bot_token)
            installation.user_token_fingerprint = _token_fingerprint(user_token)
            installation.user_token_last_four = _token_last_four(user_token)
            installation.bot_scopes = _normalize_scopes(bot_scopes)
            installation.user_scopes = _normalize_scopes(user_scopes)
            installation.incoming_webhook = (
                _sanitize_slack_metadata(incoming_webhook) if isinstance(incoming_webhook, dict) else None
            )
            installation.response_metadata = (
                _sanitize_slack_metadata(response_metadata) if isinstance(response_metadata, dict) else {}
            )
            installation.is_enabled = True
            installation.disabled_at = None
            installation.updated_at = utc_now_aware()

            await session.commit()
            await session.refresh(installation)
            return installation

    async def _get_slack_app_row(self, tenant_id: str) -> SlackBot | None:
        tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
        async with self._database_for_tenant(tenant) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(SlackBot).where(
                            sa.and_(
                                SlackBot.id == self.bot_id,
                            )
                        )
                    )
                    return result.scalar_one_or_none()
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    logger.debug(f"tenant_integrations table not found. No Slack app settings for {tenant}.")
                    return None
                raise

    def _decrypt_required_integration_field(self, encrypted_credentials: dict[str, Any], field_id: str) -> str:
        value = self._decrypt_integration_field(encrypted_credentials.get(field_id), field_name=field_id)
        if value is None:
            raise ValueError("Slack app credentials are not configured for this tenant.")
        return value

    def _decrypt_integration_field(self, encrypted_value: Any, *, field_name: str) -> str | None:
        if encrypted_value is None:
            return None
        if not isinstance(encrypted_value, str) or not encrypted_value:
            raise RuntimeError(f"Slack app credential {field_name} is malformed.")
        try:
            value = self._get_encryption().decrypt(encrypted_value).strip()
        except ValueError as exc:
            raise RuntimeError(f"Slack app credential {field_name} could not be decrypted.") from exc
        if not value:
            raise RuntimeError(f"Slack app credential {field_name} decrypted to an empty value.")
        return value

    async def list_installations(self, *, tenant_id: str, include_disabled: bool = False) -> list[SlackInstallation]:
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    query = (
                        sa.select(SlackInstallation)
                        .where(SlackInstallation.bot_id == self.bot_id)
                        .order_by(SlackInstallation.updated_at.desc())
                    )
                    if not include_disabled:
                        query = query.where(SlackInstallation.is_enabled)
                    result = await session.execute(query)
                    return list(result.scalars().all())
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return []
                raise

    async def get_installation(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        include_disabled: bool = False,
    ) -> SlackInstallation | None:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    query = (
                        sa.select(SlackInstallation)
                        .where(SlackInstallation.bot_id == self.bot_id)
                        .where(SlackInstallation.slack_team_id == team_id)
                    )
                    if not include_disabled:
                        query = query.where(SlackInstallation.is_enabled)
                    result = await session.execute(query)
                    return result.scalar_one_or_none()
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return None
                raise

    async def require_enabled_installation(self, *, tenant_id: str, slack_team_id: str) -> SlackInstallation:
        bot = await self.require_bot(tenant_id=tenant_id)
        if not bool(bot.is_active):
            raise SlackInstallationDisabledError("Slack bot is disabled.")
        installation = await self.get_installation(
            tenant_id=tenant_id,
            slack_team_id=slack_team_id,
            include_disabled=True,
        )
        if installation is None:
            raise SlackInstallationNotFoundError(f"Slack workspace {slack_team_id!r} is not installed.")
        if not bool(installation.is_enabled):
            raise SlackInstallationDisabledError(f"Slack workspace {slack_team_id!r} is disabled.")
        return installation

    def _decrypt_installation_tokens(
        self,
        *,
        slack_team_id: str,
        encrypted_bot_token: str | None,
        encrypted_user_token: str | None,
    ) -> SlackInstallationTokens:
        bot_token = self._decrypt_token(encrypted_bot_token, field_name="bot token")
        if bot_token is None:
            raise RuntimeError(f"Slack workspace {slack_team_id!r} is missing its bot token.")
        return SlackInstallationTokens(
            bot_token=bot_token,
            user_token=self._decrypt_token(encrypted_user_token, field_name="user token"),
        )

    async def get_installation_tokens(self, *, tenant_id: str, slack_team_id: str) -> SlackInstallationTokens:
        installation = await self.require_enabled_installation(tenant_id=tenant_id, slack_team_id=slack_team_id)
        return self._decrypt_installation_tokens(
            slack_team_id=slack_team_id,
            encrypted_bot_token=installation.encrypted_bot_token,
            encrypted_user_token=installation.encrypted_user_token,
        )

    async def get_enabled_installation_tokens_by_team(
        self,
        *,
        tenant_id: str,
        slack_team_ids: Iterable[str],
    ) -> dict[str, SlackInstallationTokens]:
        team_ids = sorted(
            {_normalize_non_empty(team_id, field_name="slack_team_id", max_length=64) for team_id in slack_team_ids}
        )
        if not team_ids:
            return {}

        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(
                            SlackInstallation.slack_team_id,
                            SlackInstallation.is_enabled,
                            SlackInstallation.encrypted_bot_token,
                            SlackInstallation.encrypted_user_token,
                        )
                        .join(SlackBot, SlackBot.id == SlackInstallation.bot_id)
                        .where(
                            SlackBot.is_active,
                            SlackInstallation.bot_id == self.bot_id,
                            SlackInstallation.slack_team_id.in_(team_ids),
                        )
                    )
                    installations_by_team = {row.slack_team_id: row for row in result.all()}
            except ProgrammingError as exc:
                if sqlstate(exc) != PG_UNDEFINED_TABLE:
                    raise
                installations_by_team = {}

        for team_id in team_ids:
            installation = installations_by_team.get(team_id)
            if installation is None:
                raise SlackInstallationNotFoundError(f"Slack workspace {team_id!r} is not installed.")
            if not bool(installation.is_enabled):
                raise SlackInstallationDisabledError(f"Slack workspace {team_id!r} is disabled.")

        return {
            team_id: self._decrypt_installation_tokens(
                slack_team_id=team_id,
                encrypted_bot_token=installations_by_team[team_id].encrypted_bot_token,
                encrypted_user_token=installations_by_team[team_id].encrypted_user_token,
            )
            for team_id in team_ids
        }

    async def set_installation_enabled(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        is_enabled: bool,
    ) -> SlackInstallation:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackInstallation)
                .where(SlackInstallation.bot_id == self.bot_id)
                .where(SlackInstallation.slack_team_id == team_id)
            )
            installation = result.scalar_one_or_none()
            if installation is None:
                raise SlackInstallationNotFoundError(f"Slack workspace {team_id!r} is not installed.")
            installation.is_enabled = bool(is_enabled)
            installation.disabled_at = None if is_enabled else utc_now_aware()
            installation.updated_at = utc_now_aware()
            await session.commit()
            await session.refresh(installation)
            return installation

    async def revoke_installation(self, *, tenant_id: str, slack_team_id: str) -> None:
        """Remove a Slack workspace installation and its encrypted tokens."""
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackInstallation)
                .where(SlackInstallation.bot_id == self.bot_id)
                .where(SlackInstallation.slack_team_id == team_id)
            )
            installation = result.scalar_one_or_none()
            if installation is None:
                raise SlackInstallationNotFoundError(f"Slack workspace {team_id!r} is not installed.")
            await session.delete(installation)
            await session.commit()

    async def upsert_user_link(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_user_id: str,
        principal_id: str,
        email: str | None,
        display_name: str | None = None,
        linked_by_user_id: str | None = None,
    ) -> SlackUserLink:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        user_id = _normalize_non_empty(slack_user_id, field_name="slack_user_id", max_length=64)
        normalized_principal_id = _normalize_non_empty(principal_id, field_name="principal_id", max_length=255)
        try:
            principal = parse_canonical_principal_id(normalized_principal_id)
        except ValueError as exc:
            raise ValueError("principal_id must be a canonical AgentFlow principal ID") from exc
        if principal.kind != "human":
            raise ValueError("principal_id must identify a human principal")
        normalized_email = _normalize_email(email)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackUserLink)
                .where(
                    SlackUserLink.slack_team_id == team_id,
                    SlackUserLink.is_active,
                    sa.or_(
                        SlackUserLink.slack_user_id == user_id,
                        SlackUserLink.principal_id == normalized_principal_id,
                    ),
                )
                .with_for_update()
            )
            existing = [cast(Any, link) for link in result.scalars().all()]
            link = next(
                (
                    row
                    for row in existing
                    if row.slack_user_id == user_id and row.principal_id == normalized_principal_id
                ),
                None,
            )
            if existing and link is None:
                raise SlackUserLinkAssignmentConflictError(
                    "The Slack user or principal is already linked to another identity in this workspace."
                )
            if link is None:
                link = SlackUserLink(slack_team_id=team_id, slack_user_id=user_id)
                session.add(link)

            link.principal_id = normalized_principal_id
            link.email = normalized_email
            link.display_name = _normalize_optional(display_name, max_length=255)
            link.linked_by_user_id = _normalize_optional(linked_by_user_id, max_length=255)
            link.is_active = True
            link.updated_at = utc_now_aware()

            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise SlackUserLinkAssignmentConflictError(
                    "The Slack user or principal is already linked to another identity in this workspace."
                ) from exc
            await session.refresh(link)
            return link

    async def deactivate_user_link(
        self,
        *,
        tenant_id: str,
        link_id: uuid.UUID,
        updated_by_user_id: str,
    ) -> bool:
        """Deactivate a workspace link accessible through this bot's installations."""
        actor = _normalize_non_empty(updated_by_user_id, field_name="updated_by_user_id", max_length=255)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.update(SlackUserLink)
                .where(
                    SlackUserLink.id == link_id,
                    SlackUserLink.slack_team_id.in_(
                        sa.select(SlackInstallation.slack_team_id).where(SlackInstallation.bot_id == self.bot_id)
                    ),
                )
                .values(is_active=False, linked_by_user_id=actor, updated_at=utc_now_aware())
                .returning(SlackUserLink.id)
            )
            matched = result.scalar_one_or_none() is not None
            await session.commit()
            return matched

    async def link_user_from_matching_email(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_user_id: str,
        slack_email: str | None,
        principal_id: str,
        auth0_email: str | None,
        display_name: str | None = None,
    ) -> SlackUserLink:
        if not slack_user_emails_match(slack_email, auth0_email):
            raise SlackUserEmailMismatchError("Slack user email does not match the AgentFlow user email.")
        return await self.upsert_user_link(
            tenant_id=tenant_id,
            slack_team_id=slack_team_id,
            slack_user_id=slack_user_id,
            principal_id=principal_id,
            email=auth0_email,
            display_name=display_name,
            linked_by_user_id=principal_id,
        )

    async def find_user_link_by_slack_user(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_user_id: str,
    ) -> SlackUserLink | None:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        user_id = _normalize_non_empty(slack_user_id, field_name="slack_user_id", max_length=64)
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(SlackUserLink).where(
                            SlackUserLink.slack_team_id == team_id,
                            SlackUserLink.slack_user_id == user_id,
                            SlackUserLink.is_active,
                        )
                    )
                    return result.scalar_one_or_none()
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return None
                raise

    async def list_user_links(self, *, tenant_id: str, slack_team_id: str | None = None) -> list[SlackUserLink]:
        team_id = None
        if slack_team_id is not None:
            team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)

        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    query = sa.select(SlackUserLink).where(SlackUserLink.is_active)
                    if team_id is not None:
                        query = query.where(SlackUserLink.slack_team_id == team_id)
                    query = query.order_by(SlackUserLink.updated_at.desc())
                    result = await session.execute(query)
                    return list(result.scalars().all())
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return []
                raise

    async def record_event_receipt(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_event_id: str,
        slack_event_type: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> tuple[SlackEventReceipt, bool]:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        event_id = _normalize_non_empty(slack_event_id, field_name="slack_event_id", max_length=255)
        event_type = _normalize_optional(slack_event_type, max_length=128)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            receipt = SlackEventReceipt(
                bot_id=self.bot_id,
                slack_team_id=team_id,
                slack_event_id=event_id,
                slack_event_type=event_type,
                payload=payload or {},
            )
            session.add(receipt)
            try:
                await session.commit()
                await session.refresh(receipt)
                return receipt, True
            except IntegrityError:
                await session.rollback()
                result = await session.execute(
                    sa.select(SlackEventReceipt)
                    .where(SlackEventReceipt.bot_id == self.bot_id)
                    .where(
                        SlackEventReceipt.slack_team_id == team_id,
                        SlackEventReceipt.slack_event_id == event_id,
                    )
                )
                existing = result.scalar_one()
                return existing, False

    async def mark_event_receipt(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_event_id: str,
        processing_status: str,
        error_info: dict[str, Any] | None = None,
    ) -> SlackEventReceipt | None:
        if processing_status not in {"received", "processing", "processed", "failed", "ignored"}:
            raise ValueError(f"Unsupported Slack event processing_status: {processing_status}")
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        event_id = _normalize_non_empty(slack_event_id, field_name="slack_event_id", max_length=255)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackEventReceipt)
                .where(SlackEventReceipt.bot_id == self.bot_id)
                .where(
                    SlackEventReceipt.slack_team_id == team_id,
                    SlackEventReceipt.slack_event_id == event_id,
                )
            )
            receipt = result.scalar_one_or_none()
            if receipt is None:
                return None
            receipt.processing_status = processing_status
            receipt.error_info = error_info
            receipt.updated_at = utc_now_aware()
            if processing_status in {"processed", "failed", "ignored"}:
                receipt.processed_at = utc_now_aware()
            await session.commit()
            await session.refresh(receipt)
            return receipt

    async def get_latest_event_receipt(
        self,
        *,
        tenant_id: str,
        slack_team_id: str | None = None,
        processing_status: str | None = None,
    ) -> SlackEventReceipt | None:
        if processing_status is not None and processing_status not in {
            "received",
            "processing",
            "processed",
            "failed",
            "ignored",
        }:
            raise ValueError(f"Unsupported Slack event processing_status: {processing_status}")
        team_id = None
        if slack_team_id is not None:
            team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)

        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    query = sa.select(SlackEventReceipt).where(SlackEventReceipt.bot_id == self.bot_id)
                    if team_id is not None:
                        query = query.where(SlackEventReceipt.slack_team_id == team_id)
                    if processing_status is not None:
                        query = query.where(SlackEventReceipt.processing_status == processing_status)
                    query = query.order_by(
                        SlackEventReceipt.received_at.desc(),
                        SlackEventReceipt.updated_at.desc(),
                    ).limit(1)
                    result = await session.execute(query)
                    return result.scalar_one_or_none()
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return None
                raise

    async def record_app_test_result(
        self,
        *,
        tenant_id: str,
        tested_at: datetime,
        error: str | None,
    ) -> None:
        tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
        async with self._database_for_tenant(tenant) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackBot).where(
                    sa.and_(
                        SlackBot.id == self.bot_id,
                    )
                )
            )
            row = result.scalar_one_or_none()
            if row is None:
                return
            row.last_tested_at = tested_at
            row.last_test_error = str(redact_value(error)) if error else None
            await session.commit()

    async def test_installation_connection(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
    ) -> SlackInstallationTestResult:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        tested_at = utc_now_aware()
        try:
            tokens = await self.get_installation_tokens(tenant_id=tenant_id, slack_team_id=team_id)
        except SlackIntegrationError:
            raise
        except RuntimeError as exc:
            error = str(exc)
            await self.record_app_test_result(tenant_id=tenant_id, tested_at=tested_at, error=error)
            return SlackInstallationTestResult(slack_team_id=team_id, ok=False, tested_at=tested_at, error=error)

        response_payload: Any
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.post(
                    SLACK_AUTH_TEST_URL,
                    headers={"Authorization": f"Bearer {tokens.bot_token}"},
                )
                response.raise_for_status()
                response_payload = response.json()
        except httpx.HTTPError:
            error = "Slack auth.test request failed."
            await self.record_app_test_result(tenant_id=tenant_id, tested_at=tested_at, error=error)
            return SlackInstallationTestResult(slack_team_id=team_id, ok=False, tested_at=tested_at, error=error)
        except ValueError:
            error = "Slack auth.test returned a malformed response."
            await self.record_app_test_result(tenant_id=tenant_id, tested_at=tested_at, error=error)
            return SlackInstallationTestResult(slack_team_id=team_id, ok=False, tested_at=tested_at, error=error)

        if not isinstance(response_payload, dict):
            error = "Slack auth.test returned a malformed response."
            await self.record_app_test_result(tenant_id=tenant_id, tested_at=tested_at, error=error)
            return SlackInstallationTestResult(slack_team_id=team_id, ok=False, tested_at=tested_at, error=error)

        if response_payload.get("ok") is not True:
            error = _slack_api_error_message(response_payload)
            await self.record_app_test_result(tenant_id=tenant_id, tested_at=tested_at, error=error)
            return SlackInstallationTestResult(slack_team_id=team_id, ok=False, tested_at=tested_at, error=error)

        await self.record_app_test_result(tenant_id=tenant_id, tested_at=tested_at, error=None)
        return SlackInstallationTestResult(
            slack_team_id=team_id,
            ok=True,
            tested_at=tested_at,
            team=response_payload.get("team") if isinstance(response_payload.get("team"), str) else None,
            team_id=response_payload.get("team_id") if isinstance(response_payload.get("team_id"), str) else None,
            user_id=response_payload.get("user_id") if isinstance(response_payload.get("user_id"), str) else None,
            bot_id=response_payload.get("bot_id") if isinstance(response_payload.get("bot_id"), str) else None,
        )

    async def get_thread_binding(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_channel_id: str,
        slack_thread_ts: str,
        include_archived: bool = False,
    ) -> SlackThreadBinding | None:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        channel_id = _normalize_non_empty(slack_channel_id, field_name="slack_channel_id", max_length=64)
        thread_ts = _normalize_non_empty(slack_thread_ts, field_name="slack_thread_ts", max_length=64)
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    query = (
                        sa.select(SlackThreadBinding)
                        .where(SlackThreadBinding.bot_id == self.bot_id)
                        .where(
                            SlackThreadBinding.slack_team_id == team_id,
                            SlackThreadBinding.slack_channel_id == channel_id,
                            SlackThreadBinding.slack_thread_ts == thread_ts,
                        )
                    )
                    if not include_archived:
                        query = query.where(SlackThreadBinding.archived_at.is_(None))
                    result = await session.execute(query)
                    return result.scalar_one_or_none()
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return None
                raise

    async def create_thread_binding(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_channel_id: str,
        slack_thread_ts: str,
        conversation_id: str,
        created_by_slack_user_id: str | None = None,
        created_by_user_id: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> SlackThreadBinding:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        channel_id = _normalize_non_empty(slack_channel_id, field_name="slack_channel_id", max_length=64)
        thread_ts = _normalize_non_empty(slack_thread_ts, field_name="slack_thread_ts", max_length=64)
        normalized_conversation_id = _normalize_non_empty(conversation_id, field_name="conversation_id", max_length=255)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            binding = SlackThreadBinding(
                bot_id=self.bot_id,
                slack_team_id=team_id,
                slack_channel_id=channel_id,
                slack_thread_ts=thread_ts,
                conversation_id=normalized_conversation_id,
                created_by_slack_user_id=_normalize_optional(created_by_slack_user_id, max_length=64),
                created_by_user_id=_normalize_optional(created_by_user_id, max_length=255),
                extra_metadata=extra_metadata or {},
            )
            session.add(binding)
            await session.commit()
            await session.refresh(binding)
            return binding

    async def get_or_create_thread_binding(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_channel_id: str,
        slack_thread_ts: str,
        conversation_id: str,
        created_by_slack_user_id: str | None = None,
        created_by_user_id: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> tuple[SlackThreadBinding, bool]:
        existing = await self.get_thread_binding(
            tenant_id=tenant_id,
            slack_team_id=slack_team_id,
            slack_channel_id=slack_channel_id,
            slack_thread_ts=slack_thread_ts,
        )
        if existing is not None:
            return existing, False
        try:
            return (
                await self.create_thread_binding(
                    tenant_id=tenant_id,
                    slack_team_id=slack_team_id,
                    slack_channel_id=slack_channel_id,
                    slack_thread_ts=slack_thread_ts,
                    conversation_id=conversation_id,
                    created_by_slack_user_id=created_by_slack_user_id,
                    created_by_user_id=created_by_user_id,
                    extra_metadata=extra_metadata,
                ),
                True,
            )
        except IntegrityError:
            existing_after_race = await self.get_thread_binding(
                tenant_id=tenant_id,
                slack_team_id=slack_team_id,
                slack_channel_id=slack_channel_id,
                slack_thread_ts=slack_thread_ts,
            )
            if existing_after_race is None:
                raise
            return existing_after_race, False

    async def update_thread_binding_metadata(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_channel_id: str,
        slack_thread_ts: str,
        extra_metadata: dict[str, Any],
        last_slack_message_ts: str | None = None,
    ) -> SlackThreadBinding | None:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        channel_id = _normalize_non_empty(slack_channel_id, field_name="slack_channel_id", max_length=64)
        thread_ts = _normalize_non_empty(slack_thread_ts, field_name="slack_thread_ts", max_length=64)
        metadata_patch = json_object_arg(extra_metadata, "extra_metadata")
        normalized_last_message_ts = _normalize_optional(last_slack_message_ts, max_length=64)

        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    result = await session.execute(
                        sa.select(SlackThreadBinding)
                        .where(SlackThreadBinding.bot_id == self.bot_id)
                        .where(
                            SlackThreadBinding.slack_team_id == team_id,
                            SlackThreadBinding.slack_channel_id == channel_id,
                            SlackThreadBinding.slack_thread_ts == thread_ts,
                            SlackThreadBinding.archived_at.is_(None),
                        )
                        .with_for_update()
                    )
                    binding = result.scalar_one_or_none()
                    if binding is None:
                        return None
                    existing_metadata = binding.extra_metadata if isinstance(binding.extra_metadata, dict) else {}
                    binding.extra_metadata = {**existing_metadata, **metadata_patch}
                    if normalized_last_message_ts is not None:
                        binding.last_slack_message_ts = normalized_last_message_ts
                    await session.commit()
                    await session.refresh(binding)
                    return binding
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return None
                raise


@lru_cache(maxsize=256)
def get_slack_integration_service(bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID) -> SlackIntegrationService:
    return SlackIntegrationService(bot_id=bot_id)


async def resolve_workspace_slack_bot_id(*, tenant_id: str, slack_team_id: str) -> uuid.UUID:
    """The active bot whose enabled installation serves a workspace for human self-linking.

    User links are keyed by workspace, not bot, so every app installed in the
    workspace verifies the same Slack identity. The earliest installation is
    chosen so repeated link attempts present one app consistently.
    """
    tenant = _normalize_non_empty(tenant_id, field_name="tenant_id", max_length=255)
    team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
    async with tenant_context(tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            bot_id = (
                await session.execute(
                    sa.select(SlackInstallation.bot_id)
                    .join(SlackBot, SlackBot.id == SlackInstallation.bot_id)
                    .where(
                        SlackInstallation.slack_team_id == team_id,
                        SlackInstallation.is_enabled,
                        SlackBot.is_active,
                    )
                    .order_by(SlackInstallation.created_at, SlackInstallation.bot_id)
                    .limit(1)
                )
            ).scalar_one_or_none()
    if bot_id is None:
        raise SlackInstallationNotFoundError(
            f"Slack workspace {team_id!r} has no enabled installation of an active Slack bot."
        )
    return bot_id


def _shared_slack_grant_for_capability(
    grants: tuple[SharedIntegrationGrant, ...],
    capability: str,
) -> tuple[SharedIntegrationGrant | None, SharedIntegrationCapabilityGrant | None]:
    slack_grant = next((grant for grant in grants if grant.provider_id == SLACK_SHARED_PROVIDER_ID), None)
    if slack_grant is None:
        return None, None
    capability_grant = next((grant for grant in slack_grant.capabilities if grant.capability == capability), None)
    return slack_grant, capability_grant


def _slack_dependency_availability(
    dependency: ToolIntegrationDependency,
    *,
    configured: bool,
    source: str,
    reason: str | None = None,
    reason_code: str | None = None,
) -> ToolIntegrationDependencyAvailability:
    missing_capabilities = (
        (dependency.capability,) if dependency.required and dependency.capability and not configured else ()
    )
    return ToolIntegrationDependencyAvailability(
        provider_id=dependency.provider_id,
        display_name=INTEGRATION_SPECS[SLACK_APP_INTEGRATION_ID].display_name,
        required=dependency.required,
        capability=dependency.capability,
        visibility=dependency.visibility,
        configured=configured,
        available=configured or not dependency.required,
        source=source if source in {"tenant", "platform", "default", "shared", "mixed"} else "none",
        missing_fields=(),
        fields=(),
        missing_capabilities=missing_capabilities,
        reason_code=reason_code,
        reason=reason,
    )


async def _resolve_native_slack_integration_availability(tenant_id: str | None) -> IntegrationAvailability:
    if not tenant_id:
        return IntegrationAvailability(
            integration_id=SLACK_APP_INTEGRATION_ID,
            configured=False,
            source="none",
            status="unconfigured",
            reason="Slack integration requires a tenant context.",
        )

    service = get_slack_integration_service()
    app_settings = await service.get_app_settings(tenant_id=tenant_id)
    missing_app_fields = [
        field_name
        for field_name, configured in (
            ("client_id", app_settings.client_id_configured),
            ("client_secret", app_settings.client_secret_configured),
            ("signing_secret", app_settings.signing_secret_configured),
        )
        if not configured
    ]
    if missing_app_fields:
        return IntegrationAvailability(
            integration_id=SLACK_APP_INTEGRATION_ID,
            configured=False,
            source="none",
            status="unconfigured",
            reason="Slack app credentials are not configured.",
        )

    installations = await service.list_installations(tenant_id=tenant_id, include_disabled=False)
    if not installations:
        return IntegrationAvailability(
            integration_id=SLACK_APP_INTEGRATION_ID,
            configured=False,
            source="tenant",
            status="unconfigured",
            reason="Slack app credentials are configured, but no Slack workspace is installed.",
        )

    return IntegrationAvailability(
        integration_id=SLACK_APP_INTEGRATION_ID,
        configured=True,
        source="tenant",
        status="configured",
    )


async def resolve_slack_availability_snapshot(
    tenant_id: str | None,
    capabilities: Iterable[str],
) -> SlackIntegrationAvailabilitySnapshot:
    """Resolve native Slack once, then all requested shared capabilities in one call."""
    requested_capabilities = tuple(dict.fromkeys(capabilities))
    native_availability: IntegrationAvailability | None = None
    try:
        native_availability = await _resolve_native_slack_integration_availability(tenant_id)
        if native_availability.configured or not tenant_id or not requested_capabilities:
            return SlackIntegrationAvailabilitySnapshot(native_availability=native_availability)

        shared_grants = await resolve_shared_integration_grants(
            (
                SharedIntegrationGrantRequirement(
                    provider_id=SLACK_SHARED_PROVIDER_ID,
                    capabilities=requested_capabilities,
                ),
            ),
            tenant_id=tenant_id,
            consumer_surface="slack_tool_catalog",
        )
        return SlackIntegrationAvailabilitySnapshot(
            native_availability=native_availability,
            shared_grants=shared_grants,
        )
    except Exception as exc:  # noqa: BLE001 - availability gates should fail closed and redact diagnostics.
        reason = redact_text(str(exc), max_chars=500) or "Slack integration availability could not be resolved."
        logger.warning(
            f"Slack availability lookup failed for tenant '{tenant_id}': {reason}",
            event="slack_integration.availability_lookup_failed",
            data={"tenant_id": tenant_id, "error_type": type(exc).__name__},
        )
        return SlackIntegrationAvailabilitySnapshot(
            native_availability=native_availability
            or IntegrationAvailability(
                integration_id=SLACK_APP_INTEGRATION_ID,
                configured=False,
                source="none",
                status="error",
                reason=reason,
            ),
            lookup_error=reason,
        )


async def resolve_slack_dependency_availability(
    tenant_id: str | None,
    dependency: ToolIntegrationDependency,
) -> ToolIntegrationDependencyAvailability:
    """Resolve one Slack tool dependency, preserving shared-grant capability detail."""
    if dependency.provider_id != SLACK_APP_INTEGRATION_ID:
        raise ValueError(f"Slack dependency resolver received {dependency.provider_id!r}.")
    from framework.integrations.availability import get_integration_dependency_availability

    return await get_integration_dependency_availability(dependency, tenant_id=tenant_id)


async def resolve_slack_integration_availability(tenant_id: str | None) -> IntegrationAvailability:
    """Resolve whether Slack agent/tool surfaces can execute for a tenant."""
    from framework.integrations.availability import get_integration_availability

    return await get_integration_availability(SLACK_APP_INTEGRATION_ID, tenant_id=tenant_id)


def new_slack_oauth_state() -> str:
    return f"slack_{uuid.uuid4().hex}"
