"""Teams bot installation and verified account enrollment contracts."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class TeamsBotSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=255)
    name: str = Field(min_length=1, max_length=255)
    microsoft_tenant_id: UUID
    client_id: UUID
    client_secret: SecretStr | None = None
    enabled: bool = True
    thread_replies_enabled: bool = True


class TeamsBotView(BaseModel):
    id: UUID
    agent_id: str
    name: str
    microsoft_tenant_id: UUID
    client_id: UUID
    configured: bool
    enabled: bool
    thread_replies_enabled: bool
    account_connected: bool
    account_email: str | None = None
    messaging_endpoint: str = ""


class TeamsAccountConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    teams_email: str | None = Field(default=None, min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
