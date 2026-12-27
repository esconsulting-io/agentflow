"""Provision separate Slack applications through Slack's public manifest APIs."""

from __future__ import annotations

import asyncio
import base64
import contextlib
from datetime import datetime, timedelta
from io import BytesIO
import ipaddress
import json
import re
from typing import Any, Literal, cast
from urllib.parse import urlsplit
import uuid

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.config.settings import settings
from agentflow_core.connections.store import (
    ConnectionRecord,
    ConnectionStatus,
    open_connection_secret,
    record_workspace_connection_check,
    save_workspace_secret,
    stored_workspace_connection,
)
from agentflow_core.database._sqlstate import sqlstate
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import Agent, SlackBot, SlackInstallation
from agentflow_core.models.slack_provisioning import PROVISIONING_KEY, SlackBotUsername, SlackProvisioningStatus
from agentflow_core.security.fingerprints import credential_fingerprint
from agentflow_core.settings.tenant_config_store import get_agent_display_name_overrides
from agentflow_core.slack.scopes import invalid_bot_scopes
from agentflow_core.slack.slack_integration_service import _normalize_scopes, _resolve_oauth_redirect_uri
from agentflow_core.slack.user_links import slack_user_link_redirect_uris
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import session_scope
from agentflow_core.utils.display_name import resolve_agent_display_name
from agentflow_core.utils.encryption import get_encryption_service
from agentflow_core.utils.http_client import create_http_client

AUTHORIZATION_INTEGRATION_ID = "slack_app_provisioner"
_ROTATION_PENDING = "rotation_pending"
_ROTATION_UNKNOWN = "rotation_unknown"
_HTTP_TIMEOUT = 10
MAX_SLACK_ICON_BYTES = 5 * 1024 * 1024


class SlackBotAppearance(BaseModel):
    display_name: str
    image_data_url: str | None = None


def prepare_slack_icon(content: bytes) -> tuple[bytes, str]:
    """Validate uploads for Slack; retain only a small preview in bot metadata."""
    if not content or len(content) > MAX_SLACK_ICON_BYTES:
        raise ValueError("Choose a PNG or JPEG image no larger than 5 MB.")
    try:
        with Image.open(BytesIO(content)) as image:
            width, height = image.size
            if image.format not in {"PNG", "JPEG"} or getattr(image, "n_frames", 1) != 1:
                raise ValueError("Choose a static PNG or JPEG image.")
            if width != height or not 512 <= width <= 2000:
                raise ValueError("Choose a square image between 512 and 2000 pixels wide.")
            image.load()
            image = ImageOps.exif_transpose(image).convert("RGBA")
            upload = BytesIO()
            image.save(upload, format="PNG")
            image.thumbnail((128, 128))
            preview = BytesIO()
            image.save(preview, format="PNG")
            return upload.getvalue(), "data:image/png;base64," + base64.b64encode(preview.getvalue()).decode("ascii")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise ValueError("Choose a readable PNG or JPEG image.") from None


class SlackProvisioningError(RuntimeError):
    """A safe, non-secret Slack provisioning failure."""


class SlackProvisioningNotConfiguredError(SlackProvisioningError):
    """Tenant app-creation authorization is absent or requires replacement."""


class SlackProvisioningConflictError(SlackProvisioningError):
    """Another operation or a manually configured app prevents provisioning."""


class SlackAppCreationUncertainError(SlackProvisioningConflictError):
    """App creation may have succeeded and must not be repeated automatically."""


class _SlackRejectedError(SlackProvisioningError):
    """Slack explicitly rejected a request; some documented errors remain uncertain."""

    def __init__(self, code: str, details: tuple[str, ...] = ()) -> None:
        self.code = code
        self.details = details
        reasons = f" {'; '.join(details)}." if details else ""
        super().__init__(f"Slack provisioning failed: {code}.{reasons}")


# Slack's manifest validation names each problem by message and JSON pointer; neither carries a credential.
_MAX_MANIFEST_ERRORS = 5
_MAX_MANIFEST_ERROR_CHARS = 200
_MANIFEST_ERROR_TEXT = re.compile(r"[^\x20-\x7e]")


def _manifest_error_details(result: dict[str, Any]) -> tuple[str, ...]:
    errors = result.get("errors")
    if not isinstance(errors, list):
        return ()
    details: list[str] = []
    for error in errors[:_MAX_MANIFEST_ERRORS]:
        if not isinstance(error, dict) or not isinstance(error.get("message"), str):
            continue
        pointer = error.get("pointer")
        text = f"{pointer}: {error['message']}" if isinstance(pointer, str) and pointer else error["message"]
        details.append(_MANIFEST_ERROR_TEXT.sub(" ", text)[:_MAX_MANIFEST_ERROR_CHARS])
    return tuple(details)


class SlackAuthorizationState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str = Field(min_length=1, repr=False)
    slack_team_id: str = Field(pattern=r"^T[A-Z0-9]+$")
    slack_user_id: str = Field(pattern=r"^[UW][A-Z0-9]+$")
    expires_at: AwareDatetime


class SlackProvisionerStatus(BaseModel):
    configured: bool
    slack_team_id: str | None = None
    expires_at: AwareDatetime | None = None
    access_token_last_four: str | None = None


class SlackConfiguredApp(BaseModel):
    app_id: str = Field(pattern=r"^A[A-Z0-9]+$")
    stage: Literal["configured"] = "configured"


class _RotatedToken(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    token: str = Field(min_length=1, repr=False)
    refresh_token: str = Field(min_length=1, repr=False)
    team_id: str = Field(pattern=r"^T[A-Z0-9]+$")
    user_id: str = Field(pattern=r"^[UW][A-Z0-9]+$")
    exp: int = Field(strict=True)


class _AppCredentials(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1, repr=False)
    signing_secret: str = Field(min_length=1, repr=False)


class _CreatedApp(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    app_id: str = Field(pattern=r"^A[A-Z0-9]+$")
    credentials: _AppCredentials


# Slack error codes proving apps.manifest.create made no app; anything else may have created one.
_DEFINITE_CREATE_REJECTIONS = frozenset(
    {
        "invalid_manifest",
        "invalid_app",
        "invalid_arguments",
        "invalid_auth",
        "not_authed",
        "token_expired",
        "token_revoked",
        "account_inactive",
        "missing_scope",
        "not_allowed_token_type",
        "ratelimited",
        "invalid_manager_app",
        "managed_app_limit_reached",
        "team_access_not_granted",
    }
)


def _require_public_callback_urls(*urls: str) -> None:
    for url in urls:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        try:
            private_ip = not ipaddress.ip_address(host).is_global
        except ValueError:
            private_ip = False
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or host == "localhost"
            or host.endswith(".localhost")
            or private_ip
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise ValueError("Automatic Slack setup requires public HTTPS callback URLs.")


def _callback_manifest(
    manifest: dict[str, Any],
    *,
    bot_name: str,
    commands: list[str],
    bot_scopes: list[str],
    command_request_url: str,
    event_request_url: str,
    interactivity_request_url: str,
) -> dict[str, Any]:
    """Add the commands, interactivity and event callbacks configured once the app exists."""
    final_manifest = {
        **manifest,
        "features": dict(manifest["features"]),
        "settings": {
            "socket_mode_enabled": False,
            "interactivity": {"is_enabled": True, "request_url": interactivity_request_url},
        },
    }
    if commands:
        final_manifest["features"]["slash_commands"] = [
            {"command": command, "description": f"Ask {bot_name}", "url": command_request_url} for command in commands
        ]
    events = ["app_mention"] if "app_mentions:read" in bot_scopes else []
    events.extend(
        event
        for scope, event in (
            ("channels:history", "message.channels"),
            ("groups:history", "message.groups"),
            ("im:history", "message.im"),
            ("mpim:history", "message.mpim"),
        )
        if scope in bot_scopes
    )
    if "im:history" in bot_scopes:
        # People can DM the bot and reply to its DMs only when the App Home Messages tab accepts messages.
        final_manifest["features"]["app_home"] = {
            "home_tab_enabled": False,
            "messages_tab_enabled": True,
            "messages_tab_read_only_enabled": False,
        }
    if events:
        final_manifest["settings"]["event_subscriptions"] = {
            "request_url": event_request_url,
            "bot_events": events,
        }
    return final_manifest


_SLACK_BOT_USERNAME_ADAPTER = TypeAdapter(SlackBotUsername)


class SlackAppProvisioningService:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def _appearance(self, session, bot) -> SlackBotAppearance:
        agent = None
        overrides = {}
        if bot.credentials_metadata.get("bot_display_name") is None:
            agent = (await session.execute(sa.select(Agent).where(Agent.id == bot.agent_id))).scalar_one()
            overrides = await get_agent_display_name_overrides(session=session)
        return SlackBotAppearance(
            display_name=self._display_name(bot, agent, overrides),
            image_data_url=bot.credentials_metadata.get("icon_preview"),
        )

    @staticmethod
    def _display_name(bot, agent, overrides: dict[str, str]) -> str:
        name = bot.credentials_metadata.get("bot_display_name")
        if name is None:
            name = resolve_agent_display_name(
                name=agent.name,
                decorator_label=agent.extra_metadata.get("label") if isinstance(agent.extra_metadata, dict) else None,
                tenant_override=overrides.get(agent.name),
            )
        if not isinstance(name, str) or not name:
            raise ValueError("The agent must have a name before configuring its Slack appearance.")
        return name

    async def list_bot_profiles(self, *, tenant_id: str, limit: int | None = None) -> list[tuple[SlackBot, str]]:
        """Bots with their agent display names, by bot name; at most ``limit`` when given."""
        async with self._session(tenant_id) as session:
            rows = await session.execute(
                sa.select(SlackBot, Agent)
                .join(Agent, Agent.id == SlackBot.agent_id)
                .order_by(SlackBot.name, SlackBot.id)
                .limit(limit)
            )
            overrides = await get_agent_display_name_overrides(session=session)
            return [(bot, self._display_name(bot, agent, overrides)) for bot, agent in rows]

    async def _app_id(self, session, bot) -> str | None:
        state = self._bot_status(bot)
        if state is not None and state.app_id is not None:
            return state.app_id
        app_ids = list(
            (
                await session.scalars(
                    sa.select(SlackInstallation.app_id)
                    .where(
                        SlackInstallation.bot_id == bot.id,
                        SlackInstallation.app_id.is_not(None),
                    )
                    .distinct()
                    .limit(2)
                )
            ).all()
        )
        if len(app_ids) > 1:
            raise SlackProvisioningConflictError(
                "This bot is connected to multiple Slack apps; choose a separate binding."
            )
        return app_ids[0] if app_ids else None

    async def get_bot_appearance(self, *, tenant_id: str, bot_id: uuid.UUID) -> SlackBotAppearance:
        async with self._session(tenant_id) as session:
            bot = await session.get(SlackBot, bot_id)
            if bot is None:
                raise ValueError("Slack bot not found.")
            return await self._appearance(session, cast(Any, bot))

    async def set_bot_display_name(
        self, *, tenant_id: str, bot_id: uuid.UUID, user_id: str, display_name: str
    ) -> SlackBotAppearance:
        if not display_name or display_name != display_name.strip() or len(display_name) > 80:
            raise ValueError("Use a display name of 1–80 characters without leading or trailing spaces.")
        async with self._session(tenant_id) as session:
            bot = await session.get(SlackBot, bot_id)
            app_id = await self._app_id(session, cast(Any, bot)) if bot is not None else None
        # The authorization takes its own session, so fetch it before locking the bot (QRY-2).
        token = await self._access_token(tenant_id=tenant_id, user_id=user_id) if app_id is not None else None
        async with self._session(tenant_id) as session:
            bot = await session.get(SlackBot, bot_id, with_for_update={"nowait": True})
            if bot is None:
                raise ValueError("Slack bot not found.")
            stored = cast(Any, bot)
            state = self._bot_status(bot)
            if state is not None and state.stage in {"creating", "creation_unknown"}:
                raise SlackProvisioningConflictError("Finish Slack app creation before changing its display name.")
            if await self._app_id(session, stored) != app_id:
                raise SlackProvisioningConflictError("The Slack app changed during this update; try again.")
            if app_id is not None and token is not None:
                exported = await self._api("apps.manifest.export", {"app_id": app_id}, token=token)
                manifest = exported.get("manifest")
                features = manifest.get("features") if isinstance(manifest, dict) else None
                bot_user = features.get("bot_user") if isinstance(features, dict) else None
                if not isinstance(bot_user, dict):
                    raise SlackProvisioningError("Slack did not return a bot manifest to update.")
                bot_user["display_name"] = display_name
                await self._api("apps.manifest.update", {"app_id": app_id, "manifest": manifest}, token=token)
            stored.credentials_metadata = {**stored.credentials_metadata, "bot_display_name": display_name}
            stored.updated_by_user_id = user_id
            await session.commit()
            return await self._appearance(session, stored)

    async def set_bot_icon(
        self, *, tenant_id: str, bot_id: uuid.UUID, user_id: str, content: bytes
    ) -> SlackBotAppearance:
        upload, preview = await asyncio.to_thread(prepare_slack_icon, content)
        token = await self._access_token(tenant_id=tenant_id, user_id=user_id)
        async with self._session(tenant_id) as session:
            bot = await session.get(SlackBot, bot_id, with_for_update={"nowait": True})
            if bot is None:
                raise ValueError("Slack bot not found.")
            app_id = await self._app_id(session, cast(Any, bot))
            if app_id is None:
                raise SlackProvisioningConflictError("Create or connect a Slack app before setting its icon.")
            await self._api(
                "apps.icon.set", {"app_id": app_id}, token=token, files={"file": ("icon.png", upload, "image/png")}
            )
            stored = cast(Any, bot)
            stored.credentials_metadata = {**stored.credentials_metadata, "icon_preview": preview}
            stored.updated_by_user_id = user_id
            await session.commit()
            return await self._appearance(session, stored)

    @contextlib.asynccontextmanager
    async def _session(self, tenant_id: str):
        # Boundary: each setup step enters the tenant, calls Slack and commits its own transaction.
        async with tenant_context(tenant_id):
            db = await get_database()
            async with session_scope(db, None) as session:
                try:
                    yield session
                except DBAPIError as exc:
                    if sqlstate(exc) == "55P03":
                        raise SlackProvisioningConflictError("Slack setup is already in progress.") from None
                    raise

    async def _authorization_row(self, session: AsyncSession, *, lock: bool = False) -> ConnectionRecord | None:
        """The stored app-configuration authorization; ``lock`` claims it or fails at once when another request
        holds it."""
        if lock:
            acquired = await session.scalar(
                sa.text("SELECT pg_try_advisory_xact_lock(hashtext(:identity))"),
                {"identity": f"connections:workspace:{AUTHORIZATION_INTEGRATION_ID}"},
            )
            if not acquired:
                raise SlackProvisioningConflictError("Slack creation authorization is being updated.")
        return await stored_workspace_connection(session, provider_id=AUTHORIZATION_INTEGRATION_ID, lock=lock)

    def _authorization(self, record: ConnectionRecord) -> SlackAuthorizationState:
        if record.status != "active" or record.last_error_code is not None:
            raise SlackProvisioningNotConfiguredError("Replace Slack creation authorization before continuing.")
        try:
            return SlackAuthorizationState.model_validate_json(open_connection_secret(record))
        except (ValueError, ValidationError):
            raise SlackProvisioningNotConfiguredError("Stored Slack creation authorization is invalid.") from None

    async def get_authorization_status(self, *, tenant_id: str) -> SlackProvisionerStatus:
        async with self._session(tenant_id) as session:
            record = await self._authorization_row(session)
            if record is None:
                return SlackProvisionerStatus(configured=False)
            state = self._authorization(record)
            return SlackProvisionerStatus(
                configured=True,
                slack_team_id=state.slack_team_id,
                expires_at=state.expires_at,
                access_token_last_four=state.access_token[-4:],
            )

    async def _require_rotation_claim(self, session, claim: datetime | None) -> ConnectionRecord | None:
        """The authorization row as this request's rotation left it; a ``None`` claim (the first authorization)
        requires that none was stored meanwhile."""
        current = await self._authorization_row(session, lock=True)
        if claim is None:
            if current is not None:
                raise SlackProvisioningConflictError(
                    "Slack creation authorization was replaced by another setup request."
                )
            return None
        if current is None or current.last_checked_at != claim or current.last_error_code != _ROTATION_PENDING:
            raise SlackProvisioningConflictError("Slack creation authorization was replaced by another setup request.")
        return current

    async def _store_authorization(self, session, *, user_id, state, claim):
        await self._require_rotation_claim(session, claim)
        await save_workspace_secret(
            session,
            provider_id=AUTHORIZATION_INTEGRATION_ID,
            auth_method="personal_access_token",
            label="Slack app configuration",
            secret=state.model_dump_json().encode("utf-8"),
            secret_hints=None,
            saved_by=user_id,
        )
        await session.commit()

    async def _rotate(self, refresh_token: str) -> SlackAuthorizationState:
        response = await self._api("tooling.tokens.rotate", {"refresh_token": refresh_token})
        try:
            result = _RotatedToken.model_validate(response)
        except ValidationError:
            raise SlackProvisioningError("Slack returned invalid creation authorization.") from None
        expires_at = datetime.fromtimestamp(result.exp, tz=utc_now_aware().tzinfo)
        if expires_at <= utc_now_aware():
            raise SlackProvisioningError("Slack returned expired creation authorization.")
        return SlackAuthorizationState(
            access_token=result.token,
            refresh_token=result.refresh_token,
            slack_team_id=result.team_id,
            slack_user_id=result.user_id,
            expires_at=expires_at,
        )

    async def _claim_rotation(self, session, record: ConnectionRecord | None) -> datetime | None:
        """Mark a stored authorization as rotating and release the lock; the first authorization has nothing to
        mark."""
        if record is None:
            await session.commit()
            return None
        claim = utc_now_aware()
        await record_workspace_connection_check(
            session,
            connection_id=record.id,
            error_code=_ROTATION_PENDING,
            error_message=None,
            checked_at=claim,
            status=record.status,
        )
        await session.commit()
        return claim

    async def _settle_rotation(
        self, session, claim: datetime | None, *, status: ConnectionStatus, error_code: str | None
    ) -> None:
        """Leave a claimed authorization in ``status``/``error_code`` once its rotation did not store a new one."""
        if claim is None:
            await session.commit()
            return
        current = await self._require_rotation_claim(session, claim)
        if current is None:
            raise SlackProvisioningConflictError("Slack creation authorization was replaced by another setup request.")
        await record_workspace_connection_check(
            session,
            connection_id=current.id,
            error_code=error_code,
            error_message=None,
            checked_at=utc_now_aware(),
            status=status,
        )
        await session.commit()

    async def configure_authorization(
        self, *, tenant_id: str, refresh_token: str, user_id: str
    ) -> SlackProvisionerStatus:
        if not refresh_token or refresh_token != refresh_token.strip():
            raise ValueError("Provide a non-empty Slack configuration refresh token without padding.")
        async with self._session(tenant_id) as session:
            record = await self._authorization_row(session, lock=True)
            if (
                record is not None
                and record.last_error_code == _ROTATION_PENDING
                and record.last_checked_at is not None
                and record.last_checked_at > utc_now_aware() - timedelta(seconds=3 * _HTTP_TIMEOUT)
            ):
                raise SlackProvisioningConflictError("Slack creation authorization is being updated.")
            previous = (record.status, record.last_error_code) if record is not None else None
            claim = await self._claim_rotation(session, record)
            try:
                state = await self._rotate(refresh_token)
            except _SlackRejectedError:
                if previous is not None:
                    await self._settle_rotation(session, claim, status=previous[0], error_code=previous[1])
                raise
            except BaseException:
                await asyncio.shield(
                    self._settle_rotation(session, claim, status="needs_reauth", error_code=_ROTATION_UNKNOWN)
                )
                raise
            await self._store_authorization(session, user_id=user_id, state=state, claim=claim)
        return await self.get_authorization_status(tenant_id=tenant_id)

    async def _access_token(self, *, tenant_id: str, user_id: str) -> str:
        async with self._session(tenant_id) as session:
            record = await self._authorization_row(session, lock=True)
            if record is None:
                raise SlackProvisioningNotConfiguredError("Connect Slack app creation authorization first.")
            state = self._authorization(record)
            if state.expires_at <= utc_now_aware() + timedelta(minutes=5):
                claim = await self._claim_rotation(session, record)
                try:
                    updated = await self._rotate(state.refresh_token)
                    if updated.slack_team_id != state.slack_team_id or updated.slack_user_id != state.slack_user_id:
                        raise SlackProvisioningError("Slack creation authorization changed workspace or owner.")
                except BaseException:
                    await asyncio.shield(
                        self._settle_rotation(session, claim, status="needs_reauth", error_code=_ROTATION_UNKNOWN)
                    )
                    raise
                await self._store_authorization(session, user_id=user_id, state=updated, claim=claim)
                return updated.access_token
            return state.access_token

    async def get_bot_status(self, *, tenant_id: str, bot_id: uuid.UUID) -> SlackProvisioningStatus | None:
        async with self._session(tenant_id) as session:
            bot = await session.get(SlackBot, bot_id)
            if bot is None:
                raise ValueError("Slack bot not found.")
            return self._bot_status(bot)

    @staticmethod
    def _bot_status(bot: SlackBot) -> SlackProvisioningStatus | None:
        value = cast(Any, bot).credentials_metadata.get(PROVISIONING_KEY)
        return SlackProvisioningStatus.model_validate(value) if value is not None else None

    @staticmethod
    def _set_bot_status(bot: SlackBot, state: SlackProvisioningStatus) -> None:
        row = cast(Any, bot)
        row.credentials_metadata = {**row.credentials_metadata, PROVISIONING_KEY: state.model_dump(mode="json")}

    async def _record_state(self, tenant_id, bot_id, user_id, state, credentials=None):
        async with self._session(tenant_id) as session:
            bot = await session.get(SlackBot, bot_id, with_for_update={"nowait": True})
            if bot is None:
                raise ValueError("Slack bot not found.")
            bot = cast(Any, bot)
            current = self._bot_status(bot)
            if current is None or current.stage != "creating" or bot.encrypted_credentials:
                if credentials is not None:
                    raise SlackProvisioningConflictError(
                        f"Slack credentials changed during creation; existing credentials were preserved. "
                        f"Review newly created Slack app {state.app_id}."
                    )
                return
            if credentials is not None:
                encryption = get_encryption_service()
                values = credentials.model_dump()
                bot.encrypted_credentials = {key: encryption.encrypt(value) for key, value in values.items()}
                bot.credentials_metadata = {
                    **bot.credentials_metadata,
                    **{
                        key: {"last_four": value[-4:], "fingerprint": credential_fingerprint(value)}
                        for key, value in values.items()
                    },
                }
            self._set_bot_status(bot, state)
            bot.updated_by_user_id = user_id
            await session.commit()

    def _provisionable_state(self, bot: SlackBot | None, bot_username: str) -> SlackProvisioningStatus | None:
        """The bot's provisioning state, refusing a bot that cannot start or resume app creation."""
        if bot is None:
            raise ValueError("Slack bot not found.")
        stored = cast(Any, bot)
        mentions_enabled = "app_mentions:read" in stored.bot_scopes
        if not stored.commands and not mentions_enabled:
            raise ValueError("Select slash commands, mentions, or both for this Slack bot.")
        if len(stored.name) > 35 or len(stored.commands) > 50:
            raise ValueError("Slack supports app names up to 35 characters and at most 50 commands.")
        state = self._bot_status(bot)
        if state is None and stored.encrypted_credentials:
            raise SlackProvisioningConflictError(
                "This bot uses a manually configured Slack app; it will not be replaced."
            )
        if state is not None and state.bot_username != bot_username:
            raise ValueError("The Slack bot username cannot be changed after app creation starts.")
        if state is not None and state.stage in {"creating", "creation_unknown"}:
            raise SlackAppCreationUncertainError(
                "Slack app creation is pending or uncertain. Check your Slack apps before creating another app."
            )
        return state

    async def provision_bot(
        self,
        *,
        tenant_id: str,
        bot_id: uuid.UUID,
        user_id: str,
        redirect_uri: str,
        bot_username: str,
        command_request_url: str,
        event_request_url: str,
        interactivity_request_url: str,
    ) -> SlackConfiguredApp:
        bot_username = _SLACK_BOT_USERNAME_ADAPTER.validate_python(bot_username, strict=True)
        redirect = _resolve_oauth_redirect_uri(redirect_uri)
        if redirect is None:
            raise ValueError("Slack OAuth redirect URI is required.")
        _require_public_callback_urls(command_request_url, event_request_url, interactivity_request_url)
        # A rejected bot never uses Slack authority. The authorization takes its own session, so it is fetched
        # between this check and the locked re-check rather than while the bot is locked (QRY-2).
        async with self._session(tenant_id) as session:
            candidate = await session.get(SlackBot, bot_id)
            self._provisionable_state(candidate, bot_username)
            invalid = invalid_bot_scopes(cast(Any, candidate).bot_scopes)
            if invalid:
                raise ValueError(
                    "Remove Slack scopes that an app cannot request as bot scopes, then save the bot: "
                    f"{', '.join(invalid)}."
                )
        token = await self._access_token(tenant_id=tenant_id, user_id=user_id)
        async with self._session(tenant_id) as session:
            bot = cast(Any, await session.get(SlackBot, bot_id, with_for_update={"nowait": True}))
            state = self._provisionable_state(bot, bot_username)
            appearance = await self._appearance(session, bot)
            if len(appearance.display_name) > 80:
                raise ValueError("Set a Slack display name of at most 80 characters before creating the app.")
            profile = (bot.name, list(bot.commands), list(bot.bot_scopes))
            scopes = {"bot": bot.bot_scopes}
            user_scopes = _normalize_scopes(settings.SLACK_USER_SCOPES)
            if user_scopes:
                scopes["user"] = user_scopes
            manifest = {
                "display_information": {"name": bot.name},
                "features": {"bot_user": {"display_name": appearance.display_name, "always_online": False}},
                "oauth_config": {
                    "redirect_urls": list(dict.fromkeys((redirect, *slack_user_link_redirect_uris()))),
                    "scopes": scopes,
                },
                "settings": {"socket_mode_enabled": False},
            }
            final_manifest = _callback_manifest(
                manifest,
                bot_name=bot.name,
                commands=bot.commands,
                bot_scopes=bot.bot_scopes,
                command_request_url=command_request_url,
                event_request_url=event_request_url,
                interactivity_request_url=interactivity_request_url,
            )
            if state is None or state.stage == "creation_failed":
                await self._api("apps.manifest.validate", {"manifest": final_manifest}, token=token)
                state = SlackProvisioningStatus(stage="creating", bot_username=bot_username)
                self._set_bot_status(bot, state)
                bot.updated_by_user_id = user_id
                await session.commit()
        if state.stage != "creating":
            return await self._configure_app(
                tenant_id, bot_id, user_id, token, final_manifest, cast(str, state.app_id), profile
            )
        try:
            created = _CreatedApp.model_validate(
                await self._api("apps.manifest.create", {"manifest": manifest}, token=token)
            )
        except _SlackRejectedError as exc:
            uncertain = exc.code not in _DEFINITE_CREATE_REJECTIONS
            stage = "creation_unknown" if uncertain else "creation_failed"
            await self._record_state(
                tenant_id, bot_id, user_id, SlackProvisioningStatus(stage=stage, bot_username=bot_username)
            )
            if uncertain:
                raise SlackAppCreationUncertainError(
                    "Slack app creation could not be confirmed. Check your Slack apps before trying again."
                ) from None
            raise
        except BaseException as exc:
            await asyncio.shield(
                self._record_state(
                    tenant_id,
                    bot_id,
                    user_id,
                    SlackProvisioningStatus(stage="creation_unknown", bot_username=bot_username),
                )
            )
            if not isinstance(exc, Exception):
                raise
            raise SlackAppCreationUncertainError(
                "Slack app creation could not be confirmed. Check your Slack apps before trying again."
            ) from None
        state = SlackProvisioningStatus(stage="created", app_id=created.app_id, bot_username=bot_username)
        await self._record_state(tenant_id, bot_id, user_id, state, created.credentials)
        return await self._configure_app(tenant_id, bot_id, user_id, token, final_manifest, created.app_id, profile)

    async def _configure_app(
        self, tenant_id, bot_id, user_id, token, manifest, expected_app_id: str, expected_profile
    ) -> SlackConfiguredApp:
        async with self._session(tenant_id) as session:
            bot = await session.get(SlackBot, bot_id, with_for_update={"nowait": True})
            if bot is None:
                raise ValueError("Slack bot not found.")
            state = self._bot_status(bot)
            if state is None or state.app_id != expected_app_id or state.stage not in {"created", "configured"}:
                raise SlackProvisioningConflictError("Slack app is not ready for configuration.")
            stored = cast(Any, bot)
            if (stored.name, stored.commands, stored.bot_scopes) != expected_profile:
                raise SlackProvisioningConflictError(
                    "Slack bot settings changed during setup; apply the changes again."
                )
            appearance = await self._appearance(session, stored)
            manifest["features"]["bot_user"]["display_name"] = appearance.display_name
            app_id = expected_app_id
            await self._api("apps.manifest.update", {"app_id": app_id, "manifest": manifest}, token=token)
            state = SlackProvisioningStatus(stage="configured", app_id=state.app_id, bot_username=state.bot_username)
            self._set_bot_status(bot, state)
            cast(Any, bot).updated_by_user_id = user_id
            await session.commit()
            return SlackConfiguredApp(app_id=app_id)

    async def _api(self, method: str, body: dict, *, token: str | None = None, files: dict | None = None) -> dict:
        try:
            async with (
                asyncio.timeout(_HTTP_TIMEOUT),
                create_http_client(transport=self._transport, timeout=_HTTP_TIMEOUT) as client,
            ):
                response = await client.post(
                    f"https://slack.com/api/{method}",
                    data={**body, "manifest": json.dumps(body["manifest"])} if "manifest" in body else body,
                    headers={"Authorization": f"Bearer {token}"} if token else {},
                    files=files,
                )
                if response.status_code == 429:
                    raise _SlackRejectedError("ratelimited")
                response.raise_for_status()
                result = response.json()
        except (TimeoutError, httpx.HTTPError, ValueError):
            raise SlackProvisioningError("Slack did not return a confirmed provisioning response.") from None
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            raise SlackProvisioningError("Slack returned an invalid provisioning response.")
        if not result["ok"]:
            code = result.get("error")
            safe_code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code) else "request_rejected"
            details = _manifest_error_details(result) if safe_code == "invalid_manifest" else ()
            raise _SlackRejectedError(safe_code, details)
        return result
