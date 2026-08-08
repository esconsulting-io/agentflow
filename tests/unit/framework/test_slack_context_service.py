"""Slack context resolution tests.

Every fixture here deliberately gives the incoming ref a **stale** ``label`` that
differs from what Slack currently returns. Names are an output of resolution,
never an input, so a test whose label matches the live value cannot tell the two
apart and would pass even with resolution deleted.
"""

from types import SimpleNamespace

import httpx
import pytest

from framework.services import slack_context_service
from framework.services.slack_integration_service import (
    SlackInstallationDisabledError,
    SlackInstallationNotFoundError,
)

STALE = "stale-label-that-must-never-be-rendered"


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        if isinstance(self._payload, Exception):
            raise self._payload

    def json(self):
        return self._payload


def fake_slack_client(handlers, calls=None, *, expected_token=None):
    """An ``httpx.AsyncClient`` stand-in dispatching Slack Web API methods to ``handlers``."""

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url, headers=None, params=None):
            method = url.rsplit("/", 1)[-1]
            if calls is not None:
                calls.append((method, params or {}))
            if expected_token is not None:
                assert headers == {"Authorization": f"Bearer {expected_token}"}
            handler = handlers.get(method)
            if handler is None:
                raise AssertionError(f"Unexpected Slack API method {method}")
            return _FakeResponse(handler(params or {}))

    return _Client


def fake_graphql(*, conversations=(), users=(), messages_by_channel=None, calls=None):
    """A ``execute_graphql`` stand-in backed by explicit Slack fixtures."""
    messages = messages_by_channel or {}

    async def _execute(op_name, _query, variables=None, tool_name=None):
        assert tool_name == "slack_context_service"
        variables = variables or {}
        if calls is not None:
            calls.append((op_name, variables))
        if op_name == "SlackConversations":
            return {"slackConversations": list(conversations)}
        if op_name == "SlackUsers":
            requested = variables.get("userIds")
            return {"slackUsers": [u for u in users if not requested or u["id"] in requested]}
        if op_name == "SlackChannelHistory":
            return {
                "slackChannelHistory": {
                    "conversation_id": variables["channel"],
                    "messages": messages.get(variables["channel"], []),
                }
            }
        raise AssertionError(f"Unexpected GraphQL operation {op_name}")

    return _execute


def use_direct_slack(monkeypatch, handlers, calls=None, *, token="xoxb-token", teams=("T123",)):
    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            assert tenant_id == "tenant-a"
            assert slack_team_ids == list(teams)
            return {team: SimpleNamespace(bot_token=token) for team in teams}

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(
        slack_context_service.httpx,
        "AsyncClient",
        fake_slack_client(handlers, calls, expected_token=token),
    )


def test_workspace_metadata_fields_rejects_non_dict_values():
    assert slack_context_service._workspace_metadata_fields(None) == {}
    assert slack_context_service._workspace_metadata_fields("team:T123") == {}


# --------------------------------------------------------------------------
# Names resolve from Slack, never from the ref
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_and_user_names_come_from_slack_not_the_stale_ref_label(monkeypatch):
    """A channel renamed after the ref was stored resolves to its current name."""
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(
            conversations=[{"id": "C123", "name": "platform-alerts", "conversation_type": "public_channel"}],
            users=[{"id": "U123", "name": "dana", "display_name": "Dana Lovelace", "email": "dana@example.com"}],
            messages_by_channel={"C123": [{"user": "U123", "text": "Deploy is green"}]},
        ),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_system": "slack", "ref_type": "channel", "ref_id": "C123", "label": STALE},
            {"ref_system": "slack", "ref_type": "user", "ref_id": "U123", "label": STALE},
        ]
    )

    channel, user = result
    assert channel["name"] == "platform-alerts"
    assert user["name"] == "Dana Lovelace"
    assert 'name="platform-alerts"' in channel["content"]
    assert "[Dana Lovelace]: Deploy is green" in channel["content"]
    assert STALE not in channel["content"] + user["content"]


@pytest.mark.asyncio
async def test_dm_conversation_resolves_alongside_its_user(monkeypatch):
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(
            conversations=[{"id": "D123", "name": "dana-lovelace", "conversation_type": "direct_message"}],
            users=[{"id": "U123", "name": "dana", "display_name": "Dana Lovelace", "email": "dana@example.com"}],
            messages_by_channel={"D123": [{"user": "U123", "text": "Can you look at <escalation> & status?"}]},
        ),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_system": "slack", "ref_type": "direct_message", "ref_id": "D123", "label": STALE},
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U123",
                "label": STALE,
                "metadata": {"conversation_id": "D123"},
            },
        ]
    )

    assert [entity["type"] for entity in result] == ["channel", "user"]
    assert result[0]["name"] == "dana-lovelace"
    assert "Can you look at &lt;escalation&gt; &amp; status?" in result[0]["content"]
    assert "dana@example.com" in result[1]["content"]


@pytest.mark.asyncio
async def test_resolved_profile_text_is_escaped(monkeypatch):
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(users=[{"id": "U1", "name": "x", "display_name": "Dana <script>", "email": "d@example.com"}]),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [{"ref_system": "slack", "ref_type": "user", "ref_id": "U1", "label": STALE}]
    )

    assert result[0]["name"] == "Dana <script>"
    assert 'name="Dana &lt;script&gt;"' in result[0]["content"]
    assert "<script>" not in result[0]["content"]


# --------------------------------------------------------------------------
# Unresolvable entities produce nothing, never a stale-named stub
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_deactivated_user_resolves_to_no_entity(monkeypatch):
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(users=[{"id": "U1", "name": "dana", "display_name": "Dana", "is_deleted": True}]),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [{"ref_system": "slack", "ref_type": "user", "ref_id": "U1", "label": STALE}]
    )

    assert result == []


@pytest.mark.asyncio
async def test_unknown_user_resolves_to_no_entity(monkeypatch):
    monkeypatch.setattr(slack_context_service, "execute_graphql", fake_graphql(users=[]))

    result = await slack_context_service.get_slack_entity_contexts(
        [{"ref_system": "slack", "ref_type": "user", "ref_id": "U404", "label": STALE}]
    )

    assert result == []


@pytest.mark.asyncio
async def test_channel_not_visible_to_the_integration_resolves_to_no_entity(monkeypatch):
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(conversations=[{"id": "C999", "name": "other"}]),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [{"ref_system": "slack", "ref_type": "channel", "ref_id": "C123", "label": STALE}]
    )

    assert result == []


@pytest.mark.asyncio
async def test_message_author_missing_from_the_directory_renders_as_unknown(monkeypatch):
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(
            conversations=[{"id": "C123", "name": "launch"}],
            users=[],
            messages_by_channel={"C123": [{"user": "U404", "text": "orphaned message"}]},
        ),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [{"ref_system": "slack", "ref_type": "channel", "ref_id": "C123", "label": STALE}]
    )

    assert "[unknown]: orphaned message" in result[0]["content"]
    assert "U404" not in result[0]["content"]


# --------------------------------------------------------------------------
# Request-path shape
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_profiles_resolve_in_one_batched_call_regardless_of_ref_count(monkeypatch):
    """Guards the N+1: users and message authors share a single SlackUsers round trip."""
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(
            conversations=[{"id": "C1", "name": "one"}, {"id": "C2", "name": "two"}],
            users=[{"id": f"U{i}", "name": f"u{i}", "display_name": f"User {i}"} for i in range(10)],
            messages_by_channel={
                "C1": [{"user": "U5", "text": "a"}, {"user": "U6", "text": "b"}],
                "C2": [{"user": "U7", "text": "c"}],
            },
            calls=calls,
        ),
    )

    await slack_context_service.get_slack_entity_contexts(
        [{"ref_system": "slack", "ref_type": "channel", "ref_id": "C1", "label": STALE}]
        + [{"ref_system": "slack", "ref_type": "channel", "ref_id": "C2", "label": STALE}]
        + [{"ref_system": "slack", "ref_type": "user", "ref_id": f"U{i}", "label": STALE} for i in range(4)]
    )

    user_calls = [call for call in calls if call[0] == "SlackUsers"]
    assert len(user_calls) == 1
    # Mentioned users and every message author resolve together.
    assert set(user_calls[0][1]["userIds"]) == {"U0", "U1", "U2", "U3", "U5", "U6", "U7"}


@pytest.mark.asyncio
async def test_channel_history_fanout_is_capped(monkeypatch):
    calls: list[tuple[str, dict]] = []
    channel_count = slack_context_service.MAX_CONTEXT_CHANNELS + 3
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(
            conversations=[{"id": f"C{i}", "name": f"channel-{i}"} for i in range(channel_count)],
            calls=calls,
        ),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_system": "slack", "ref_type": "channel", "ref_id": f"C{i}", "label": STALE}
            for i in range(channel_count)
        ]
    )

    history_calls = [call for call in calls if call[0] == "SlackChannelHistory"]
    assert len(history_calls) == slack_context_service.MAX_CONTEXT_CHANNELS
    assert len(result) == slack_context_service.MAX_CONTEXT_CHANNELS


@pytest.mark.asyncio
async def test_duplicate_channel_refs_fetch_history_once(monkeypatch):
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(conversations=[{"id": "C123", "name": "general"}], calls=calls),
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_system": "slack", "ref_type": "channel", "ref_id": "C123", "label": STALE},
            {"ref_system": "slack", "ref_type": "channel", "ref_id": "C123", "label": STALE},
        ]
    )

    history_calls = [call for call in calls if call[0] == "SlackChannelHistory"]
    assert history_calls == [
        ("SlackChannelHistory", {"channel": "C123", "limit": slack_context_service.CONTEXT_HISTORY_LIMIT})
    ]
    assert len(result) == 1


# --------------------------------------------------------------------------
# Direct (workspace-token) path
# --------------------------------------------------------------------------

WORKSPACE_METADATA = {"team_id": "T123", "workspace_name": "Acme", "workspace_domain": "acme"}


@pytest.mark.asyncio
async def test_direct_path_resolves_names_from_slack(monkeypatch):
    calls: list[tuple[str, dict]] = []
    use_direct_slack(
        monkeypatch,
        {
            "conversations.info": lambda p: {"ok": True, "channel": {"id": p["channel"], "name": "platform-alerts"}},
            "conversations.history": lambda _p: {
                "ok": True,
                "messages": [{"user": "U123", "text": "Can you review <launch> & risks?"}],
            },
            "users.info": lambda p: {
                "ok": True,
                "user": {
                    "id": p["user"],
                    "name": "dana",
                    "profile": {"display_name": "Dana Lovelace", "email": "dana@example.com"},
                },
            },
            "files.info": lambda p: {
                "ok": True,
                "file": {
                    "id": p["file"],
                    "title": "Launch brief",
                    "name": "launch.md",
                    "url_private": "https://files.slack.com/private-url",
                },
            },
        },
        calls,
    )
    monkeypatch.setattr(
        slack_context_service,
        "execute_graphql",
        fake_graphql(),  # direct path must not fall through to GraphQL
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_type": "public_channel", "ref_id": "C123", "label": STALE, "metadata": WORKSPACE_METADATA},
            {"ref_type": "user", "ref_id": "U123", "label": STALE, "metadata": WORKSPACE_METADATA},
            {"ref_type": "file", "ref_id": "F123", "label": STALE, "metadata": WORKSPACE_METADATA},
        ]
    )

    channel, user, file_entity = result
    assert channel["name"] == "platform-alerts"
    assert user["name"] == "Dana Lovelace"
    assert file_entity["name"] == "Launch brief"
    for entity in result:
        assert entity["team_id"] == "T123"
        assert entity["workspace_name"] == "Acme"
        # Direct Slack context routes by team_id; integration_uuid is not workspace metadata.
        assert "integration_uuid" not in entity
        assert STALE not in entity["content"]
    assert "Can you review &lt;launch&gt; &amp; risks?" in channel["content"]
    assert "files.slack.com" not in file_entity["content"]


@pytest.mark.asyncio
async def test_direct_path_names_a_dm_by_its_counterpart(monkeypatch):
    use_direct_slack(
        monkeypatch,
        {
            "conversations.info": lambda p: {"ok": True, "channel": {"id": p["channel"], "user": "U123"}},
            "conversations.history": lambda _p: {"ok": True, "messages": []},
            "users.info": lambda p: {
                "ok": True,
                "user": {"id": p["user"], "name": "dana", "profile": {"display_name": "Dana Lovelace"}},
            },
        },
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [{"ref_type": "direct_message", "ref_id": "D123", "label": STALE, "metadata": {"team_id": "T123"}}]
    )

    assert result[0]["name"] == "Dana Lovelace"
    assert result[0]["content"] == "Slack channel #Dana Lovelace (D123) — no recent messages."


@pytest.mark.asyncio
async def test_direct_path_skips_deactivated_user(monkeypatch):
    use_direct_slack(
        monkeypatch,
        {
            "users.info": lambda p: {"ok": True, "user": {"id": p["user"], "name": "dana", "deleted": True}},
            "files.info": lambda p: {"ok": True, "file": {"id": p["file"], "title": "Launch brief"}},
        },
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_type": "user", "ref_id": "U1", "label": STALE, "metadata": {"team_id": "T123"}},
            {"ref_type": "file", "ref_id": "F123", "label": STALE, "metadata": {"team_id": "T123"}},
        ]
    )

    assert [entity["type"] for entity in result] == ["file"]


@pytest.mark.asyncio
async def test_direct_path_skips_user_lookup_failure(monkeypatch):
    use_direct_slack(
        monkeypatch,
        {
            "users.info": lambda _p: {"ok": False, "error": "user_not_found"},
            "files.info": lambda p: {"ok": True, "file": {"id": p["file"], "title": "Launch brief"}},
        },
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_type": "user", "ref_id": "U404", "label": STALE, "metadata": {"team_id": "T123"}},
            {"ref_type": "file", "ref_id": "F123", "label": STALE, "metadata": {"team_id": "T123"}},
        ]
    )

    assert [entity["type"] for entity in result] == ["file"]
    assert result[0]["id"] == "F123"


@pytest.mark.asyncio
async def test_direct_path_channel_survives_author_profile_http_error(monkeypatch):
    request = httpx.Request("GET", "https://slack.com/api/users.info")
    http_error = httpx.HTTPStatusError(
        "Slack unavailable", request=request, response=httpx.Response(500, request=request)
    )
    use_direct_slack(
        monkeypatch,
        {
            "conversations.info": lambda p: {"ok": True, "channel": {"id": p["channel"], "name": "launch"}},
            "conversations.history": lambda _p: {"ok": True, "messages": [{"user": "U123", "text": "Still include"}]},
            "users.info": lambda _p: http_error,
        },
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [{"ref_type": "public_channel", "ref_id": "C123", "label": STALE, "metadata": {"team_id": "T123"}}]
    )

    assert result[0]["name"] == "launch"
    assert "[unknown]: Still include" in result[0]["content"]


@pytest.mark.asyncio
async def test_direct_path_skips_entries_without_team_id(monkeypatch):
    calls: list[tuple[str, dict]] = []
    use_direct_slack(
        monkeypatch,
        {"files.info": lambda p: {"ok": True, "file": {"id": p["file"], "title": "Launch brief"}}},
        calls,
    )

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_type": "user", "ref_id": "U123", "label": STALE, "metadata": {"workspace_name": "Acme"}},
            {"ref_type": "file", "ref_id": "F123", "label": STALE, "metadata": {"team_id": "T123"}},
        ]
    )

    assert [entity["type"] for entity in result] == ["file"]
    assert calls == [("files.info", {"file": "F123"})]


@pytest.mark.asyncio
async def test_direct_path_routes_multiple_team_tokens_from_one_bulk_lookup(monkeypatch):
    slack_calls = []
    bulk_calls = []

    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            bulk_calls.append((tenant_id, slack_team_ids))
            return {
                "T123": SimpleNamespace(bot_token="xoxb-team-a"),
                "T456": SimpleNamespace(bot_token="xoxb-team-b"),
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def get(self, url, headers=None, params=None):
            assert url.endswith("/files.info")
            params = params or {}
            slack_calls.append((headers, params))
            return _FakeResponse({"ok": True, "file": {"id": params["file"], "title": f"File {params['file']}"}})

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", _Client)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_type": "file", "ref_id": "F456", "label": STALE, "metadata": {"team_id": "T456"}},
            {"ref_type": "file", "ref_id": "F123", "label": STALE, "metadata": {"team_id": "T123"}},
            {"ref_type": "file", "ref_id": "F123", "label": STALE, "metadata": {"team_id": "T123"}},
        ]
    )

    assert bulk_calls == [("tenant-a", ["T123", "T456"])]
    assert slack_calls == [
        ({"Authorization": "Bearer xoxb-team-b"}, {"file": "F456"}),
        ({"Authorization": "Bearer xoxb-team-a"}, {"file": "F123"}),
    ]
    assert [entity["id"] for entity in result] == ["F456", "F123"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bulk_error",
    [
        SlackInstallationNotFoundError("Slack workspace is not installed."),
        SlackInstallationDisabledError("Slack workspace is disabled."),
        RuntimeError("Slack bot token could not be decrypted: access_token=xoxb-secret"),
    ],
    ids=["missing", "disabled", "decryption"],
)
async def test_direct_path_token_failure_resolves_nothing_and_redacts(monkeypatch, caplog, bulk_error):
    """Without a workspace token a Slack file cannot be resolved, so it yields no entity."""
    calls = []

    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            calls.append((tenant_id, slack_team_ids))
            raise bulk_error

    class FailAsyncClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("partial direct Slack hydration must not start")

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", FailAsyncClient)
    monkeypatch.setattr(slack_context_service, "execute_graphql", fake_graphql())

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {"ref_type": "file", "ref_id": "F123", "label": STALE, "metadata": {"team_id": "T123"}},
            {"ref_type": "file", "ref_id": "F456", "label": STALE, "metadata": {"team_id": "T456"}},
        ]
    )

    assert calls == [("tenant-a", ["T123", "T456"])]
    assert result == []
    assert "xoxb-secret" not in caplog.text
    if type(bulk_error) is RuntimeError:
        assert "access_token=[REDACTED]" in caplog.text
