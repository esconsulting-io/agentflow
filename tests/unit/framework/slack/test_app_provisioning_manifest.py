"""Characterization of the Slack app manifest and callback checks used by automatic provisioning."""

from __future__ import annotations

import pytest

from agentflow_core.slack.app_provisioning import (
    _DEFINITE_CREATE_REJECTIONS,
    _callback_manifest,
    _require_public_callback_urls,
)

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
    assert manifest["oauth_config"] is _BASE["oauth_config"]
    assert "slash_commands" not in _BASE["features"]
    assert _BASE["settings"] == {"socket_mode_enabled": False}


def test_callback_manifest_omits_commands_and_events_when_none_are_configured() -> None:
    manifest = _manifest([], ["commands"])

    assert "slash_commands" not in manifest["features"]
    assert "event_subscriptions" not in manifest["settings"]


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
