"""Explicit inputs for load campaigns; credentials never belong in the manifest."""

from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

LimitName = Literal["read_path", "chat", "chat_first_token"]


class CampaignModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Actor(CampaignModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    credential_command: list[StrictStr] = Field(min_length=1)


class Tenant(CampaignModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")
    agent_id: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9_-]+$")
    actors: list[Actor] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_actors(self) -> "Tenant":
        if len({actor.name for actor in self.actors}) != len(self.actors):
            raise ValueError("Actor names must be distinct within a tenant")
        return self


class Campaign(CampaignModel):
    base_url: str
    environment: str = Field(min_length=1)
    deployed_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    image_digest: str = Field(min_length=1)
    tenants: list[Tenant] = Field(min_length=1)
    profiles: list[Literal["read_path", "chat"]] = Field(default_factory=lambda: ["read_path", "chat"], min_length=1)
    read_rates: list[int] = Field(default_factory=lambda: [5, 10, 20], min_length=1)
    chat_rates: list[int] = Field(default_factory=lambda: [1, 2, 4], min_length=1)
    duration_seconds: int = Field(default=300, ge=1, le=1800)
    drain_seconds: int = Field(default=10, ge=0, le=120)
    max_vus: int = Field(default=50, ge=1, le=1000)
    max_chat_turns: int = Field(ge=0)
    seed_conversations: int = Field(default=3, ge=1, le=200)
    inference: Literal["mocked", "real"] = "mocked"
    model: str = Field(default="anthropic/claude-sonnet-4-6", min_length=1)
    prompt: str = Field(default="Say hello in one short sentence.", min_length=1)
    expected_answer: str = Field(default="pong " * 39 + "pong", min_length=1)
    p95_limits_ms: dict[LimitName, float] = Field(default_factory=dict)
    ecs_service: str | None = None
    aurora_cluster: str | None = None
    aws_region: str | None = None

    @field_validator("base_url")
    @classmethod
    def api_origin(cls, value: str) -> str:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("base_url must be an HTTP(S) origin without credentials, path, or query")
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Remote campaigns require HTTPS")
        return value

    @model_validator(mode="after")
    def valid_workload(self) -> "Campaign":
        if len({tenant.name for tenant in self.tenants}) != len(self.tenants):
            raise ValueError("Tenant names must be distinct")
        if len(set(self.profiles)) != len(self.profiles):
            raise ValueError("Profiles must be distinct")
        for rates in (self.read_rates, self.chat_rates):
            if any(type(rate) is not int or rate <= 0 for rate in rates):
                raise ValueError("Rates must be positive integers")
            if rates != sorted(set(rates)):
                raise ValueError("Rates must be distinct and increasing")
        if any(not 0 < limit < float("inf") for limit in self.p95_limits_ms.values()):
            raise ValueError("Latency limits must be positive finite milliseconds")
        return self


class Credential(CampaignModel):
    token: str = Field(min_length=1, pattern=r"^\S+$")
    tenant: str
    user_id: str = Field(min_length=1)
    scope_key: str = Field(min_length=1)
    expires_at: int


def stages(config: Campaign) -> list[dict]:
    """Global rates, including the same-total and same-per-tenant comparisons."""
    groups = [("single", config.tenants[:1], 1)]
    if len(config.tenants) > 1:
        groups += [
            ("multi_same_total", config.tenants, 1),
            ("multi_same_per_tenant", config.tenants, len(config.tenants)),
        ]
    return [
        {
            "comparison": comparison,
            "tenants": [tenant.name for tenant in tenants],
            "profile": profile,
            "rate": rate * factor,
        }
        for profile in config.profiles
        for comparison, tenants, factor in groups
        for rate in (config.read_rates if profile == "read_path" else config.chat_rates)
    ]
