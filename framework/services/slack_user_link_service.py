"""Authenticated-human Slack identity self-linking through OpenID Connect."""

from __future__ import annotations

from base64 import urlsafe_b64encode
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta
import hashlib
import hmac
import secrets
from typing import Any, cast
from urllib.parse import urlencode, urlsplit
import uuid

import httpx
import jwt
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from config.settings import settings
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import (
    SlackUserLink,
    SlackUserLinkOAuthState,
)
from framework.identity.principal import parse_canonical_principal_id
from framework.services.slack_integration_service import (
    SlackInstallationNotFoundError,
    get_slack_integration_service,
    resolve_workspace_slack_bot_id,
)
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.encryption import get_encryption_service
from framework.utils.timeout_utils import run_with_timeout

SLACK_OPENID_AUTHORIZE_URL = "https://slack.com/openid/connect/authorize"
SLACK_OPENID_EXCHANGE_URL = "https://slack.com/api/openid.connect.token"
SLACK_OPENID_USERINFO_URL = "https://slack.com/api/openid.connect.userInfo"
SLACK_OPENID_JWKS_URL = "https://slack.com/openid/connect/keys"
SLACK_OPENID_ISSUER = "https://slack.com"
SLACK_OPENID_SCOPES = "openid profile email"
SLACK_USER_LINK_STATE_TTL_SECONDS = 10 * 60

_LOCAL_HTTP_REDIRECT_HOSTS = {"127.0.0.1", "::1", "localhost"}
_slack_jwks_client = jwt.PyJWKClient(SLACK_OPENID_JWKS_URL, cache_keys=True)


class SlackUserLinkError(RuntimeError):
    """Base error for the current-user Slack identity flow."""


class SlackUserLinkConfigurationError(SlackUserLinkError):
    """The tenant or deployment cannot start the user-link flow."""


class SlackUserLinkRedirectUriError(ValueError):
    """The callback URI is not an exact configured allowlist member."""


class SlackUserLinkStateError(ValueError):
    """The state is expired, replayed, or bound to a different request identity."""


class SlackUserLinkVerificationError(SlackUserLinkError):
    """Slack did not return one valid, mutually consistent OIDC identity."""


class SlackUserLinkConflictError(SlackUserLinkError):
    """One side of the requested link already belongs to another identity."""


class SlackUserLinkNotFoundError(SlackUserLinkError):
    """The current principal has no active link in the requested workspace."""


@dataclass(frozen=True, slots=True)
class SlackUserLinkStart:
    authorization_url: str
    state: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class VerifiedSlackIdentity:
    slack_team_id: str
    slack_user_id: str


@dataclass(frozen=True, slots=True)
class _ConsumedSlackUserLinkState:
    bot_id: uuid.UUID
    expected_slack_team_id: str
    redirect_uri: str
    nonce_hash: str
    code_verifier: str


def _require_exact_text(value: object, *, field_name: str, max_length: int) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{field_name} must be a non-empty string without padding")
    if len(value) > max_length:
        raise ValueError(f"{field_name} must be at most {max_length} characters")
    if any(character.isspace() and character != " " for character in value):
        raise ValueError(f"{field_name} must not contain control whitespace")
    return value


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _require_human_principal_id(principal_id: str) -> str:
    exact = _require_exact_text(principal_id, field_name="principal_id", max_length=255)
    try:
        identity = parse_canonical_principal_id(exact)
    except ValueError as exc:
        raise ValueError("principal_id must be a canonical AgentFlow principal ID") from exc
    if identity.kind != "human":
        raise ValueError("principal_id must identify a human principal")
    return exact


def _base64url_sha256(value: str) -> str:
    digest = hashlib.sha256(value.encode("ascii")).digest()
    return urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _openid_access_token_hash(access_token: str) -> str:
    digest = hashlib.sha256(access_token.encode("ascii")).digest()
    return urlsafe_b64encode(digest[: len(digest) // 2]).decode("ascii").rstrip("=")


def slack_user_link_redirect_uris() -> tuple[str, ...]:
    """The deployment's self-link callback allowlist; empty when self-linking is not configured.

    Every Slack app that can serve a workspace's self-link must register these as OAuth redirect URLs.
    """
    configured = settings.SLACK_USER_LINK_REDIRECT_URIS
    if configured is None or not configured:
        return ()
    values = configured.split(",")
    if any(not value or value != value.strip() for value in values):
        raise SlackUserLinkConfigurationError("Slack user linking redirect URIs must be exact comma-separated URLs.")
    if len(values) != len(set(values)):
        raise SlackUserLinkConfigurationError("Slack user linking redirect URIs must not contain duplicates.")
    return tuple(values)


def _configured_redirect_uris() -> tuple[str, ...]:
    values = slack_user_link_redirect_uris()
    if not values:
        raise SlackUserLinkConfigurationError("Slack user linking redirect URIs are not configured.")
    return values


def validate_slack_user_link_redirect_uri(redirect_uri: str) -> str:
    exact = _require_exact_text(redirect_uri, field_name="redirect_uri", max_length=2048)
    try:
        parsed = urlsplit(exact)
    except ValueError as exc:
        raise SlackUserLinkRedirectUriError("redirect_uri must be a valid URL") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SlackUserLinkRedirectUriError("redirect_uri must be an absolute http or https URL")
    if parsed.username or parsed.password or parsed.fragment:
        raise SlackUserLinkRedirectUriError("redirect_uri must not include credentials or a fragment")
    if parsed.scheme == "http" and parsed.hostname.lower() not in _LOCAL_HTTP_REDIRECT_HOSTS:
        raise SlackUserLinkRedirectUriError("redirect_uri must use https; http is allowed only for localhost")
    if exact not in _configured_redirect_uris():
        raise SlackUserLinkRedirectUriError("redirect_uri is not allowlisted for Slack user linking")
    return exact


class SlackUserLinkService:
    """Own the bounded persistence and remote OIDC operations for self-linking."""

    @contextlib.asynccontextmanager
    async def _database_for_tenant(self, tenant_id: str):
        tenant = _require_exact_text(tenant_id, field_name="tenant_id", max_length=255)
        async with tenant_context(tenant):
            yield await get_database()

    async def start(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        slack_team_id: str,
        redirect_uri: str,
    ) -> SlackUserLinkStart:
        exact_principal_id = _require_human_principal_id(principal_id)
        exact_team_id = _require_exact_text(slack_team_id, field_name="slack_team_id", max_length=64)
        exact_redirect_uri = validate_slack_user_link_redirect_uri(redirect_uri)

        try:
            bot_id = await resolve_workspace_slack_bot_id(tenant_id=tenant_id, slack_team_id=exact_team_id)
        except SlackInstallationNotFoundError as exc:
            raise SlackUserLinkConfigurationError(
                "The requested Slack workspace is not enabled for this tenant."
            ) from exc
        app_credentials = await get_slack_integration_service(bot_id).get_app_credentials(tenant_id=tenant_id)

        state = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        now = utc_now_aware()
        expires_at = now + timedelta(seconds=SLACK_USER_LINK_STATE_TTL_SECONDS)
        try:
            encrypted_code_verifier = get_encryption_service().encrypt(code_verifier)
        except ValueError as exc:
            raise SlackUserLinkConfigurationError("Slack user linking state encryption is not configured.") from exc

        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            await session.execute(sa.delete(SlackUserLinkOAuthState).where(SlackUserLinkOAuthState.expires_at <= now))
            session.add(
                SlackUserLinkOAuthState(
                    state_hash=_sha256_hex(state),
                    tenant_id=tenant_id,
                    principal_id=exact_principal_id,
                    bot_id=bot_id,
                    expected_slack_team_id=exact_team_id,
                    redirect_uri=exact_redirect_uri,
                    nonce_hash=_sha256_hex(nonce),
                    encrypted_code_verifier=encrypted_code_verifier,
                    expires_at=expires_at,
                    created_at=now,
                )
            )
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise SlackUserLinkError("Could not allocate a unique Slack user linking state.") from exc

        authorization_params = {
            "response_type": "code",
            "scope": SLACK_OPENID_SCOPES,
            "client_id": app_credentials.client_id,
            "state": state,
            "team": exact_team_id,
            "nonce": nonce,
            "redirect_uri": exact_redirect_uri,
            "code_challenge": _base64url_sha256(code_verifier),
            "code_challenge_method": "S256",
        }
        authorization_url = f"{SLACK_OPENID_AUTHORIZE_URL}?{urlencode(authorization_params)}"
        return SlackUserLinkStart(authorization_url=authorization_url, state=state, expires_at=expires_at)

    async def complete(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        code: str,
        state: str,
        redirect_uri: str,
        client: httpx.AsyncClient | None = None,
    ) -> SlackUserLink:
        exact_principal_id = _require_human_principal_id(principal_id)
        exact_code = _require_exact_text(code, field_name="code", max_length=2048)
        exact_state = _require_exact_text(state, field_name="state", max_length=512)
        exact_redirect_uri = validate_slack_user_link_redirect_uri(redirect_uri)
        consumed = await self._consume_state(
            tenant_id=tenant_id,
            principal_id=exact_principal_id,
            state=exact_state,
            redirect_uri=exact_redirect_uri,
        )
        app_credentials = await get_slack_integration_service(consumed.bot_id).get_app_credentials(tenant_id=tenant_id)
        verified_identity = await self._exchange_and_verify_identity(
            client_id=app_credentials.client_id,
            client_secret=app_credentials.client_secret,
            code=exact_code,
            redirect_uri=consumed.redirect_uri,
            code_verifier=consumed.code_verifier,
            nonce_hash=consumed.nonce_hash,
            client=client,
        )
        if verified_identity.slack_team_id != consumed.expected_slack_team_id:
            raise SlackUserLinkVerificationError("Slack returned an identity from a different workspace.")
        return await self._establish_link(
            tenant_id=tenant_id,
            principal_id=exact_principal_id,
            slack_team_id=verified_identity.slack_team_id,
            slack_user_id=verified_identity.slack_user_id,
        )

    async def list_current(self, *, tenant_id: str, principal_id: str) -> list[SlackUserLink]:
        exact_principal_id = _require_human_principal_id(principal_id)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackUserLink)
                .where(SlackUserLink.principal_id == exact_principal_id, SlackUserLink.is_active)
                .order_by(SlackUserLink.slack_team_id)
            )
            return list(result.scalars().all())

    async def unlink_current(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        slack_team_id: str,
    ) -> SlackUserLink:
        exact_principal_id = _require_human_principal_id(principal_id)
        exact_team_id = _require_exact_text(slack_team_id, field_name="slack_team_id", max_length=64)
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackUserLink)
                .where(
                    SlackUserLink.slack_team_id == exact_team_id,
                    SlackUserLink.principal_id == exact_principal_id,
                    SlackUserLink.is_active,
                )
                .with_for_update()
            )
            link = result.scalar_one_or_none()
            if link is None:
                raise SlackUserLinkNotFoundError("No active Slack user link exists for the current principal.")
            link_row = cast(Any, link)
            link_row.is_active = False
            link_row.updated_at = utc_now_aware()
            await session.commit()
            await session.refresh(link)
            return link

    async def _consume_state(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        state: str,
        redirect_uri: str,
    ) -> _ConsumedSlackUserLinkState:
        now = utc_now_aware()
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.delete(SlackUserLinkOAuthState)
                .where(
                    SlackUserLinkOAuthState.state_hash == _sha256_hex(state),
                    SlackUserLinkOAuthState.tenant_id == tenant_id,
                    SlackUserLinkOAuthState.principal_id == principal_id,
                    SlackUserLinkOAuthState.redirect_uri == redirect_uri,
                    SlackUserLinkOAuthState.expires_at > now,
                )
                .returning(
                    SlackUserLinkOAuthState.bot_id,
                    SlackUserLinkOAuthState.expected_slack_team_id,
                    SlackUserLinkOAuthState.redirect_uri,
                    SlackUserLinkOAuthState.nonce_hash,
                    SlackUserLinkOAuthState.encrypted_code_verifier,
                )
            )
            row = result.one_or_none()
            await session.commit()
        if row is None:
            raise SlackUserLinkStateError("Slack user linking state is invalid, expired, or already used.")
        try:
            code_verifier = get_encryption_service().decrypt(row.encrypted_code_verifier)
        except ValueError as exc:
            raise SlackUserLinkConfigurationError("Slack user linking state could not be decrypted.") from exc
        return _ConsumedSlackUserLinkState(
            bot_id=row.bot_id,
            expected_slack_team_id=row.expected_slack_team_id,
            redirect_uri=row.redirect_uri,
            nonce_hash=row.nonce_hash,
            code_verifier=code_verifier,
        )

    async def _exchange_and_verify_identity(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
        nonce_hash: str,
        client: httpx.AsyncClient | None,
    ) -> VerifiedSlackIdentity:
        owns_client = client is None
        http = client or httpx.AsyncClient(timeout=15)
        try:
            token_response = await http.post(
                SLACK_OPENID_EXCHANGE_URL,
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                },
            )
            token_response.raise_for_status()
            token_payload = token_response.json()
            access_token, id_token = self._require_token_response(token_payload)
            id_claims = await self._verify_id_token(
                id_token=id_token,
                access_token=access_token,
                client_id=client_id,
                nonce_hash=nonce_hash,
            )
            userinfo_response = await http.post(
                SLACK_OPENID_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            userinfo_response.raise_for_status()
            userinfo = userinfo_response.json()
            return self._require_consistent_identity(id_claims=id_claims, userinfo=userinfo)
        except SlackUserLinkVerificationError:
            raise
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise SlackUserLinkVerificationError("Slack identity verification failed.") from exc
        finally:
            if owns_client:
                await http.aclose()

    @staticmethod
    def _require_token_response(payload: Any) -> tuple[str, str]:
        if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("token_type") != "Bearer":
            raise SlackUserLinkVerificationError("Slack identity verification failed.")
        access_token = payload.get("access_token")
        id_token = payload.get("id_token")
        return (
            _require_exact_text(access_token, field_name="Slack access token", max_length=8192),
            _require_exact_text(id_token, field_name="Slack ID token", max_length=16384),
        )

    async def _verify_id_token(
        self,
        *,
        id_token: str,
        access_token: str,
        client_id: str,
        nonce_hash: str,
    ) -> dict[str, Any]:
        try:
            signing_key = await run_with_timeout(
                lambda: _slack_jwks_client.get_signing_key_from_jwt(id_token),
                timeout=15,
                timeout_type="general",
                wrap_errors=False,
            )
            claims = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=["RS256"],
                audience=client_id,
                issuer=SLACK_OPENID_ISSUER,
                options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce", "at_hash"]},
            )
        except Exception as exc:  # noqa: BLE001 - provider/JWKS failures must not expose token-bearing diagnostics.
            raise SlackUserLinkVerificationError("Slack ID token verification failed.") from exc
        if not isinstance(claims, dict):
            raise SlackUserLinkVerificationError("Slack ID token payload is malformed.")
        nonce = _require_exact_text(claims.get("nonce"), field_name="Slack nonce", max_length=512)
        if not hmac.compare_digest(_sha256_hex(nonce), nonce_hash):
            raise SlackUserLinkVerificationError("Slack ID token nonce does not match the linking request.")
        at_hash = _require_exact_text(claims.get("at_hash"), field_name="Slack at_hash", max_length=512)
        if not hmac.compare_digest(at_hash, _openid_access_token_hash(access_token)):
            raise SlackUserLinkVerificationError("Slack ID token access-token hash is invalid.")
        return cast(dict[str, Any], claims)

    @staticmethod
    def _require_consistent_identity(
        *,
        id_claims: dict[str, Any],
        userinfo: Any,
    ) -> VerifiedSlackIdentity:
        if not isinstance(userinfo, dict) or userinfo.get("ok") is not True:
            raise SlackUserLinkVerificationError("Slack user identity response is invalid.")
        claim_user_id = _require_exact_text(
            id_claims.get("https://slack.com/user_id"),
            field_name="Slack ID token user ID",
            max_length=64,
        )
        claim_team_id = _require_exact_text(
            id_claims.get("https://slack.com/team_id"),
            field_name="Slack ID token team ID",
            max_length=64,
        )
        info_user_id = _require_exact_text(
            userinfo.get("https://slack.com/user_id"),
            field_name="Slack userinfo user ID",
            max_length=64,
        )
        info_team_id = _require_exact_text(
            userinfo.get("https://slack.com/team_id"),
            field_name="Slack userinfo team ID",
            max_length=64,
        )
        if id_claims.get("sub") != claim_user_id or userinfo.get("sub") != info_user_id:
            raise SlackUserLinkVerificationError("Slack subject and user ID do not match.")
        if claim_user_id != info_user_id or claim_team_id != info_team_id:
            raise SlackUserLinkVerificationError("Slack ID token and userinfo identities do not match.")
        return VerifiedSlackIdentity(slack_team_id=claim_team_id, slack_user_id=claim_user_id)

    async def _establish_link(
        self,
        *,
        tenant_id: str,
        principal_id: str,
        slack_team_id: str,
        slack_user_id: str,
    ) -> SlackUserLink:
        async with self._database_for_tenant(tenant_id) as db, db.async_session_factory() as session:
            result = await session.execute(
                sa.select(SlackUserLink)
                .where(
                    SlackUserLink.slack_team_id == slack_team_id,
                    SlackUserLink.is_active,
                    sa.or_(
                        SlackUserLink.slack_user_id == slack_user_id,
                        SlackUserLink.principal_id == principal_id,
                    ),
                )
                .with_for_update()
            )
            existing = [cast(Any, link) for link in result.scalars().all()]
            exact = next(
                (
                    link
                    for link in existing
                    if link.slack_user_id == slack_user_id and link.principal_id == principal_id
                ),
                None,
            )
            if existing and exact is None:
                raise SlackUserLinkConflictError(
                    "The Slack user or current principal is already linked to another identity in this workspace."
                )
            if exact is not None:
                exact.updated_at = utc_now_aware()
                await session.commit()
                await session.refresh(exact)
                return exact

            link = SlackUserLink(
                slack_team_id=slack_team_id,
                slack_user_id=slack_user_id,
                principal_id=principal_id,
                linked_by_user_id=principal_id,
                is_active=True,
            )
            session.add(link)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                raise SlackUserLinkConflictError(
                    "The Slack user or current principal is already linked to another identity in this workspace."
                ) from exc
            await session.refresh(link)
            return link


_service = SlackUserLinkService()


def get_slack_user_link_service() -> SlackUserLinkService:
    return _service


__all__ = [
    "SLACK_OPENID_SCOPES",
    "SlackUserLinkConfigurationError",
    "SlackUserLinkConflictError",
    "SlackUserLinkError",
    "SlackUserLinkNotFoundError",
    "SlackUserLinkRedirectUriError",
    "SlackUserLinkService",
    "SlackUserLinkStart",
    "SlackUserLinkStateError",
    "SlackUserLinkVerificationError",
    "VerifiedSlackIdentity",
    "get_slack_user_link_service",
    "slack_user_link_redirect_uris",
    "validate_slack_user_link_redirect_uri",
]
