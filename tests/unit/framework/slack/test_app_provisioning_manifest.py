"""Characterization of the Slack app manifest and callback checks used by automatic provisioning."""

from __future__ import annotations

import httpx
import pytest

from agentflow_core.slack.app_provisioning import (
    _DEFINITE_CREATE_REJECTIONS,
    SlackAppProvisioningService,
    _callback_manifest,
    _require_public_callback_urls,
    _SlackRejectedError,
)
from agentflow_core.slack.scopes import invalid_bot_scopes

_BASE = {
    "display_information": {"name": "Helper"},
    "features": {"bot_user": {"display_name": "Helper", "always_online": False}},
    "oauth_config": {"redirect_urls": ["https://app.example.com/cb"], "scopes": {"bot": ["commands"]}},
    "settings": {"socket_mode_enabled": False},
}


def _manifest(commands: list[str], scopes: list[str]) -> dict:
    return _callback_manifest(
        _BASE,
        bot_name="Helper",
        commands=commands,
        bot_scopes=scopes,
        command_request_url="https://api.example.com/commands",
        event_request_url="https://api.example.com/events",
        interactivity_request_url="https://api.example.com/interactive",
    )


def test_callback_manifest_adds_commands_interactivity_and_scoped_events_without_mutating_base() -> None:
    manifest = _manifest(["/ask", "/help"], ["commands", "app_mentions:read", "im:history", "groups:history"])

    assert manifest["features"]["slash_commands"] == [
        {"command": "/ask", "description": "Ask Helper", "url": "https://api.example.com/commands"},
        {"command": "/help", "description": "Ask Helper", "url": "https://api.example.com/commands"},
    ]
    assert manifest["settings"] == {
        "socket_mode_enabled": False,
        "interactivity": {"is_enabled": True, "request_url": "https://api.example.com/interactive"},
        "event_subscriptions": {
            "request_url": "https://api.example.com/events",
            "bot_events": ["app_mention", "message.groups", "message.im"],
        },
    }
    assert manifest["features"]["app_home"] == {
        "home_tab_enabled": False,
        "messages_tab_enabled": True,
        "messages_tab_read_only_enabled": False,
    }
    assert manifest["oauth_config"] is _BASE["oauth_config"]
    assert "slash_commands" not in _BASE["features"]
    assert _BASE["settings"] == {"socket_mode_enabled": False}


def test_callback_manifest_omits_commands_and_events_when_none_are_configured() -> None:
    manifest = _manifest([], ["commands"])

    assert "slash_commands" not in manifest["features"]
    assert "event_subscriptions" not in manifest["settings"]
    assert "app_home" not in manifest["features"]


def test_dm_and_thread_scopes_subscribe_every_message_event_and_open_the_messages_tab() -> None:
    """A bot that DMs people, reads their replies and follows its channel threads (Project Memory's Slack setup)."""
    scopes = [
        "commands", "app_mentions:read", "channels:history", "groups:history", "mpim:history",
        "chat:write", "users:read", "im:write", "im:history",
    ]  # fmt: skip
    manifest = _manifest(["/record"], scopes)

    assert manifest["settings"]["event_subscriptions"]["bot_events"] == [
        "app_mention",
        "message.channels",
        "message.groups",
        "message.im",
        "message.mpim",
    ]
    assert manifest["features"]["app_home"]["messages_tab_enabled"] is True
    assert manifest["features"]["app_home"]["messages_tab_read_only_enabled"] is False
    assert [command["command"] for command in manifest["features"]["slash_commands"]] == ["/record"]


@pytest.mark.parametrize(
    "scope",
    ["commands", "incoming-webhook", "chat:write", "chat:write.public", "users:read.email", "links.embed:write"],
)
def test_granular_bot_scopes_are_accepted(scope: str) -> None:
    assert invalid_bot_scopes([scope]) == []


@pytest.mark.parametrize(
    "scope", ["read", "post", "bot", "client", "identify", "identity.basic", "Chat:write", "chat:"]
)
def test_classic_identity_and_malformed_scopes_are_rejected(scope: str) -> None:
    assert invalid_bot_scopes(["chat:write", scope]) == [scope]


async def test_invalid_manifest_reports_slacks_pointer_and_message() -> None:
    def slack(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": False,
                "error": "invalid_manifest",
                "errors": [
                    {"message": "Invalid scope: read", "pointer": "/oauth_config/scopes/bot"},
                    {"message": "x" * 500, "pointer": "/features/slash_commands/0/command"},
                    "not an error object",
                ],
            },
        )

    service = SlackAppProvisioningService(transport=httpx.MockTransport(slack))
    with pytest.raises(_SlackRejectedError) as raised:
        await service._api("apps.manifest.validate", {"manifest": {}}, token="xoxe-test")

    assert raised.value.code == "invalid_manifest"
    assert raised.value.details[0] == "/oauth_config/scopes/bot: Invalid scope: read"
    assert len(raised.value.details) == 2 and len(raised.value.details[1]) == 200
    assert str(raised.value).startswith(
        "Slack provisioning failed: invalid_manifest. /oauth_config/scopes/bot: Invalid scope: read;"
    )


async def test_other_rejections_keep_only_the_error_code() -> None:
    service = SlackAppProvisioningService(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, json={"ok": False, "error": "invalid_auth", "errors": [{"message": "m"}]}
            )
        )
    )
    with pytest.raises(_SlackRejectedError, match=r"^Slack provisioning failed: invalid_auth\.$"):
        await service._api("apps.manifest.validate", {"manifest": {}}, token="xoxe-test")


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.com/x",
        "https://localhost/x",
        "https://bot.localhost/x",
        "https://10.0.0.4/x",
        "https://127.0.0.1/x",
        "https://user:pw@api.example.com/x",
        "https://api.example.com/x#frag",
        "https:///x",
    ],
)
def test_non_public_https_callback_urls_are_rejected(url: str) -> None:
    with pytest.raises(ValueError, match="public HTTPS callback URLs"):
        _require_public_callback_urls("https://api.example.com/ok", url)


def test_public_https_callback_urls_are_accepted() -> None:
    _require_public_callback_urls("https://api.example.com/a", "https://8.8.8.8/b")


def test_only_definite_slack_rejections_mark_creation_failed() -> None:
    assert "invalid_manifest" in _DEFINITE_CREATE_REJECTIONS
    assert "ratelimited" in _DEFINITE_CREATE_REJECTIONS
    assert "internal_error" not in _DEFINITE_CREATE_REJECTIONS
    assert len(_DEFINITE_CREATE_REJECTIONS) == 14
