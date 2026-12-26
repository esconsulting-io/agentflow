"""Validate Slack slash commands without retaining callback capabilities."""

import hashlib
from urllib.parse import parse_qs
import uuid

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentflow_core.slack.events import SlackTurn
from agentflow_core.slack.http_events import SlackHttpRequestError


class SlackCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invocation_id: uuid.UUID
    api_app_id: str = Field(pattern=r"^A[A-Z0-9]+$", max_length=64)
    team_id: str = Field(pattern=r"^T[A-Z0-9]+$", max_length=64)
    channel_id: str = Field(pattern=r"^[CDG][A-Z0-9]+$", max_length=64)
    user_id: str = Field(pattern=r"^[UW][A-Z0-9]+$", max_length=64)
    command: str = Field(pattern=r"^/[a-z0-9_-]{1,31}$")
    text: str
    channel_name: str | None = Field(default=None, max_length=255)

    @property
    def typed_text(self) -> str:
        """Return the invocation as the user typed it so one bot can tell its commands apart."""
        return f"{self.command} {self.text}" if self.text else self.command

    def to_turn(self) -> SlackTurn:
        invocation = str(self.invocation_id)
        return SlackTurn(
            route="slash_command",
            team_id=self.team_id,
            channel_id=self.channel_id,
            thread_ts=None,
            message_ts=invocation,
            event_ts=invocation,
            text=self.typed_text,
            message_id=invocation,
            event_id=invocation,
            origin_id=f"slack-command:{self.team_id}:{invocation}",
            origin_metadata={
                "source": "slack",
                "route": "slash_command",
                "command": self.command,
                "team_id": self.team_id,
                "channel_id": self.channel_id,
                "user_id": self.user_id,
            },
            context_refs=[],
            raw_event={},
            raw_payload=self.model_dump(mode="json"),
            user_id=self.user_id,
        )


def parse_slack_command(body: bytes) -> SlackCommand:
    try:
        fields = parse_qs(
            body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=40, errors="strict"
        )
        if any(len(values) != 1 for values in fields.values()):
            raise ValueError("Duplicate command fields")
        trigger = fields["trigger_id"][0]
        if not 1 <= len(trigger) <= 512:
            raise ValueError("Invalid trigger identity")
        names = ("api_app_id", "team_id", "channel_id", "user_id", "command", "text")
        values = {name: fields[name][0] for name in names}
        digest = hashlib.sha256(f"{values['api_app_id']}:{values['team_id']}:{trigger}".encode()).hexdigest()
        return SlackCommand(
            invocation_id=uuid.uuid5(uuid.NAMESPACE_URL, digest),
            channel_name=fields.get("channel_name", [None])[0],
            **values,
        )
    except (UnicodeError, KeyError, ValueError, ValidationError) as exc:
        raise SlackHttpRequestError("Invalid Slack slash command.") from exc
