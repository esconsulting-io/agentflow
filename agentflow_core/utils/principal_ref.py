"""Canonical principal references independent of the runtime budget."""

from __future__ import annotations

from base64 import urlsafe_b64decode, urlsafe_b64encode
from typing import Literal, cast, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, computed_field, field_validator

from agentflow_core.utils.validation import is_exact_str

SLACK_BOT_PROVIDER = "slack-bot"
TEAMS_BOT_PROVIDER = "teams-bot"


BOT_ISSUERS = {SLACK_BOT_PROVIDER: "slack-bots", TEAMS_BOT_PROVIDER: "teams-bots"}


def is_chat_bot_principal(
    principal_id: str | None, *, tenant_id: str | None = None, provider: str | None = None
) -> bool:
    if principal_id is None or not principal_id.startswith("afp:v1:service:"):
        return False
    identity = parse_canonical_principal_id(principal_id)
    namespace = BOT_ISSUERS.get(identity.provider)
    if namespace is None or (provider is not None and identity.provider != provider):
        return False
    prefix = f"agentflow://{namespace}/"
    issuer_tenant = identity.issuer.removeprefix(prefix)
    if not identity.issuer.startswith(prefix) or not issuer_tenant or "/" in issuer_tenant:
        return False
    if tenant_id is not None and issuer_tenant != tenant_id:
        return False
    try:
        return str(UUID(identity.subject)) == identity.subject
    except ValueError:
        return False


PrincipalKind = Literal["human", "service", "system"]


def _required_text(value: str, field_name: str) -> str:
    if not is_exact_str(value):
        raise ValueError(f"{field_name} must be a non-empty string without padding")
    return value


def _segment(value: str) -> str:
    return urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_segment(value: str) -> str:
    try:
        return urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("invalid canonical principal ID segment") from exc


def normalize_issuer(issuer: str) -> str:
    """Return the issuer without trailing slashes; reject padded or empty issuers."""
    issuer = _required_text(issuer, "issuer").rstrip("/")
    if not issuer:
        raise ValueError("issuer must contain a non-empty value after removing trailing separators")
    return issuer


def canonical_principal_id(*, provider: str, issuer: str, subject: str, kind: PrincipalKind) -> str:
    """Derive the durable principal key from verified identity facts."""
    provider = _required_text(provider, "provider")
    issuer = normalize_issuer(issuer)
    subject = _required_text(subject, "subject")
    return f"afp:v1:{kind}:{_segment(provider)}:{_segment(issuer)}:{_segment(subject)}"


def parse_canonical_principal_id(value: str) -> PrincipalRef:
    """Parse and verify a canonical principal ID without repairing it."""
    value = _required_text(value, "user_id")
    parts = value.split(":")
    if len(parts) != 6 or parts[:2] != ["afp", "v1"] or parts[2] not in get_args(PrincipalKind):
        raise ValueError("user_id is not a canonical AgentFlow principal ID")
    ref = PrincipalRef(
        kind=cast(PrincipalKind, parts[2]),
        provider=_decode_segment(parts[3]),
        issuer=_decode_segment(parts[4]),
        subject=_decode_segment(parts[5]),
    )
    if ref.user_id != value:
        raise ValueError("user_id is not canonically encoded")
    return ref


class PrincipalRef(BaseModel):
    """Immutable provider-qualified identity established by authentication."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str
    issuer: str
    subject: str
    kind: PrincipalKind

    @field_validator("provider", "issuer", "subject")
    @classmethod
    def _validate_required_text(cls, value: str, info) -> str:
        if info.field_name == "issuer":
            return normalize_issuer(value)
        return _required_text(value, info.field_name)

    @computed_field
    @property
    def user_id(self) -> str:
        return canonical_principal_id(
            provider=self.provider,
            issuer=self.issuer,
            subject=self.subject,
            kind=self.kind,
        )
