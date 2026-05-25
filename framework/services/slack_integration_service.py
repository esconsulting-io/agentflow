"""Slack Agent integration persistence and OAuth helpers.

This module intentionally talks to Slack's product APIs directly. It does not
depend on Syncly GraphQL surfaces; Syncly remains only the source of
tenant/user identity via the authenticated AgentFlow principal.
"""

from __future__ import annotations

from collections.abc import Iterable
import contextlib
from dataclasses import dataclass
from datetime import timedelta
from functools import cache
import hashlib
from typing import Any
from urllib.parse import urlencode
import uuid

import httpx
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError, ProgrammingError

from config.settings import settings
from framework.database._sqlstate import PG_UNDEFINED_TABLE, sqlstate
from framework.database.base import SLACK_THREAD_ORIGIN_TYPE
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import (
    SlackEventReceipt,
    SlackInstallation,
    SlackOAuthState,
    SlackThreadBinding,
    SlackUserLink,
)
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_value
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.encryption import get_encryption_service

logger = get_logger()

SLACK_OAUTH_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
SLACK_OAUTH_ACCESS_URL = "https://slack.com/api/oauth.v2.access"
SLACK_OAUTH_STATE_TTL_SECONDS = 10 * 60


class SlackIntegrationError(RuntimeError):
    """Base error for Slack integration operations."""


class SlackInstallationNotFoundError(SlackIntegrationError):
    """Raised when the tenant has no matching Slack workspace installation."""


class SlackInstallationDisabledError(SlackIntegrationError):
    """Raised when a Slack workspace installation exists but is disabled."""


class SlackUserEmailMismatchError(SlackIntegrationError):
    """Raised when a Slack user email does not match the AgentFlow user email."""


@dataclass(frozen=True)
class SlackInstallationTokens:
    """Decrypted Slack tokens for direct Slack API calls."""

    bot_token: str
    user_token: str | None = None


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
    return _normalize_optional(redirect_uri, max_length=2048) or _normalize_optional(
        settings.SLACK_REDIRECT_URI,
        max_length=2048,
    )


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
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _token_last_four(token: str | None) -> str | None:
    normalized = _normalize_optional(token)
    if normalized is None:
        return None
    return normalized[-4:]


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


def _slack_api_error_message(payload: dict[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    return "Slack OAuth exchange failed"


class SlackIntegrationService:
    """Tenant-scoped Slack installation, identity, and event persistence."""

    def __init__(self) -> None:
        self._encryption = None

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
        async with tenant_context(tenant_id):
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

    def build_oauth_authorize_url(self, *, state: str, redirect_uri: str | None = None) -> str:
        client_id = _normalize_optional(settings.SLACK_CLIENT_ID)
        if client_id is None:
            raise ValueError("SLACK_CLIENT_ID must be configured before generating a Slack install URL.")
        scopes = _normalize_optional(settings.SLACK_BOT_SCOPES)
        if scopes is None:
            raise ValueError("SLACK_BOT_SCOPES must include the bot scopes requested from Slack.")

        params: dict[str, str] = {
            "client_id": client_id,
            "scope": scopes,
            "state": _normalize_non_empty(state, field_name="state", max_length=512),
        }
        resolved_redirect_uri = _resolve_oauth_redirect_uri(redirect_uri)
        if resolved_redirect_uri:
            params["redirect_uri"] = resolved_redirect_uri
        user_scopes = _normalize_optional(settings.SLACK_USER_SCOPES)
        if user_scopes:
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
            await session.execute(sa.delete(SlackOAuthState).where(SlackOAuthState.expires_at < now))
            for _attempt in range(3):
                state = new_slack_oauth_state()
                session.add(
                    SlackOAuthState(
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
            result = await session.execute(
                sa.select(SlackOAuthState).where(SlackOAuthState.state == normalized_state).with_for_update()
            )
            oauth_state = result.scalar_one_or_none()
            if (
                oauth_state is None
                or oauth_state.tenant_id != tenant
                or oauth_state.admin_user_id != admin
                or oauth_state.redirect_uri != expected_redirect_uri
                or oauth_state.consumed_at is not None
                or oauth_state.expires_at <= now
            ):
                raise ValueError("Invalid or expired Slack OAuth state.")
            oauth_state.consumed_at = now
            await session.commit()

    async def exchange_oauth_code(
        self,
        *,
        tenant_id: str,
        code: str,
        installed_by_user_id: str,
        redirect_uri: str | None = None,
    ) -> SlackInstallation:
        client_id = _normalize_optional(settings.SLACK_CLIENT_ID)
        client_secret = _normalize_optional(settings.SLACK_CLIENT_SECRET)
        if client_id is None or client_secret is None:
            raise ValueError("SLACK_CLIENT_ID and SLACK_CLIENT_SECRET must be configured for Slack OAuth exchange.")

        payload: dict[str, str] = {
            "client_id": client_id,
            "client_secret": client_secret,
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
            raise SlackIntegrationError(_slack_api_error_message(response_payload))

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
                sa.select(SlackInstallation).where(SlackInstallation.slack_team_id == team_id)
            )
            installation = result.scalar_one_or_none()

            if installation is None:
                installation = SlackInstallation(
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

    async def list_installations(self, *, tenant_id: str, include_disabled: bool = False) -> list[SlackInstallation]:
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    query = sa.select(SlackInstallation).order_by(SlackInstallation.updated_at.desc())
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
                    query = sa.select(SlackInstallation).where(SlackInstallation.slack_team_id == team_id)
                    if not include_disabled:
                        query = query.where(SlackInstallation.is_enabled)
                    result = await session.execute(query)
                    return result.scalar_one_or_none()
            except ProgrammingError as exc:
                if sqlstate(exc) == PG_UNDEFINED_TABLE:
                    return None
                raise

    async def require_enabled_installation(self, *, tenant_id: str, slack_team_id: str) -> SlackInstallation:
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

    async def get_installation_tokens(self, *, tenant_id: str, slack_team_id: str) -> SlackInstallationTokens:
        installation = await self.require_enabled_installation(tenant_id=tenant_id, slack_team_id=slack_team_id)
        bot_token = self._decrypt_token(installation.encrypted_bot_token, field_name="bot token")
        if bot_token is None:
            raise RuntimeError(f"Slack workspace {slack_team_id!r} is missing its bot token.")
        return SlackInstallationTokens(
            bot_token=bot_token,
            user_token=self._decrypt_token(installation.encrypted_user_token, field_name="user token"),
        )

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
                sa.select(SlackInstallation).where(SlackInstallation.slack_team_id == team_id)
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
                sa.select(SlackInstallation).where(SlackInstallation.slack_team_id == team_id)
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
        auth0_user_id: str,
        email: str | None,
        display_name: str | None = None,
        linked_by_user_id: str | None = None,
    ) -> SlackUserLink:
        team_id = _normalize_non_empty(slack_team_id, field_name="slack_team_id", max_length=64)
        user_id = _normalize_non_empty(slack_user_id, field_name="slack_user_id", max_length=64)
        normalized_auth0_user_id = _normalize_non_empty(auth0_user_id, field_name="auth0_user_id", max_length=255)
        normalized_email = _normalize_email(email)

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackUserLink).where(
                    SlackUserLink.slack_team_id == team_id,
                    SlackUserLink.slack_user_id == user_id,
                    SlackUserLink.is_active,
                )
            )
            link = result.scalar_one_or_none()
            if link is None:
                link = SlackUserLink(slack_team_id=team_id, slack_user_id=user_id)
                session.add(link)

            link.auth0_user_id = normalized_auth0_user_id
            link.email = normalized_email
            link.display_name = _normalize_optional(display_name, max_length=255)
            link.linked_by_user_id = _normalize_optional(linked_by_user_id, max_length=255)
            link.is_active = True
            link.updated_at = utc_now_aware()

            await session.commit()
            await session.refresh(link)
            return link

    async def link_user_from_matching_email(
        self,
        *,
        tenant_id: str,
        slack_team_id: str,
        slack_user_id: str,
        slack_email: str | None,
        auth0_user_id: str,
        auth0_email: str | None,
        display_name: str | None = None,
    ) -> SlackUserLink:
        if not slack_user_emails_match(slack_email, auth0_email):
            raise SlackUserEmailMismatchError("Slack user email does not match the AgentFlow user email.")
        return await self.upsert_user_link(
            tenant_id=tenant_id,
            slack_team_id=slack_team_id,
            slack_user_id=slack_user_id,
            auth0_user_id=auth0_user_id,
            email=auth0_email,
            display_name=display_name,
            linked_by_user_id=auth0_user_id,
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
        async with self._database_for_tenant(tenant_id) as db:
            try:
                async with db.async_session_factory() as session:
                    query = sa.select(SlackUserLink).where(SlackUserLink.is_active)
                    if slack_team_id:
                        query = query.where(SlackUserLink.slack_team_id == slack_team_id.strip())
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
                    sa.select(SlackEventReceipt).where(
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
                sa.select(SlackEventReceipt).where(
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
                    query = sa.select(SlackThreadBinding).where(
                        SlackThreadBinding.slack_team_id == team_id,
                        SlackThreadBinding.slack_channel_id == channel_id,
                        SlackThreadBinding.slack_thread_ts == thread_ts,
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


@cache
def get_slack_integration_service() -> SlackIntegrationService:
    return SlackIntegrationService()


def new_slack_oauth_state() -> str:
    return f"slack_{uuid.uuid4().hex}"
