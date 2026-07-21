from types import SimpleNamespace

import httpx
import pytest

from framework.services import slack_context_service
from framework.services.slack_integration_service import (
    SlackInstallationDisabledError,
    SlackInstallationNotFoundError,
)


def test_workspace_metadata_fields_rejects_non_dict_values():
    assert slack_context_service._workspace_metadata_fields(None) == {}
    assert slack_context_service._workspace_metadata_fields("team:T123") == {}


@pytest.mark.asyncio
async def test_slack_user_context_uses_dm_conversation_when_provided(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(op_name, _query, variables=None, tool_name=None):
        assert tool_name == "slack_context_service"
        calls.append((op_name, variables or {}))
        if op_name == "SlackUsers":
            return {
                "slackUsers": [
                    {
                        "id": "U123",
                        "name": "dana",
                        "display_name": "Dana",
                        "real_name": "Dana Example",
                        "email": "dana@example.com",
                    }
                ]
            }
        if op_name == "SlackChannelHistory":
            assert variables == {"channel": "D123", "limit": slack_context_service.CONTEXT_HISTORY_LIMIT}
            return {
                "slackChannelHistory": {
                    "conversation_id": "D123",
                    "messages": [
                        {
                            "ts": "1710000000.000000",
                            "text": "Can you look at <escalation> & status?",
                            "user": "U123",
                        }
                    ],
                }
            }
        raise AssertionError(f"Unexpected GraphQL operation {op_name}")

    monkeypatch.setattr(slack_context_service, "execute_graphql", fake_execute_graphql)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "direct_message",
                "ref_id": "D123",
                "label": "Dana",
            },
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U123",
                "label": "Dana",
                "metadata": {"conversation_id": "D123"},
            },
        ]
    )

    assert [call[0] for call in calls] == ["SlackUsers", "SlackChannelHistory"]
    assert len(result) == 2
    assert result[0]["type"] == "channel"
    assert "Can you look at &lt;escalation&gt; &amp; status?" in result[0]["content"]
    assert result[1]["type"] == "user"
    assert "dana@example.com" in result[1]["content"]


@pytest.mark.asyncio
async def test_slack_context_uses_direct_api_for_standalone_refs(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return False

        async def get(self, url, headers=None, params=None):
            method = url.rsplit("/", 1)[-1]
            calls.append((method, params or {}))
            assert headers == {"Authorization": "Bearer xoxb-token"}
            if method == "conversations.history":
                return FakeResponse(
                    {
                        "ok": True,
                        "messages": [
                            {
                                "user": "U123",
                                "text": "Can you review <launch> & risks?",
                            }
                        ],
                    }
                )
            if method == "users.info":
                return FakeResponse(
                    {
                        "ok": True,
                        "user": {
                            "id": params["user"],
                            "name": "dana",
                            "profile": {
                                "display_name": "Dana",
                                "real_name": "Dana Example",
                                "email": "dana@example.com",
                            },
                        },
                    }
                )
            if method == "files.info":
                return FakeResponse(
                    {
                        "ok": True,
                        "file": {
                            "id": params["file"],
                            "title": "Launch brief",
                            "name": "launch.md",
                            "mimetype": "text/markdown",
                            "size": 128,
                            "url_private": "https://files.slack.com/private-url",
                        },
                    }
                )
            raise AssertionError(f"Unexpected Slack API method {method}")

    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            assert tenant_id == "tenant-a"
            assert slack_team_ids == ["T123"]
            return {"T123": SimpleNamespace(bot_token="xoxb-token")}

    async def fail_execute_graphql(*_args, **_kwargs):
        raise AssertionError("direct Slack refs should not call GraphQL")

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(slack_context_service, "execute_graphql", fail_execute_graphql)

    workspace_metadata = {
        "team_id": "T123",
        "workspace_name": "Acme",
        "workspace_domain": "acme",
    }
    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "public_channel",
                "ref_id": "C123",
                "label": "launch",
                "metadata": workspace_metadata,
            },
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U123",
                "label": "Dana",
                "metadata": workspace_metadata,
            },
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F123",
                "label": "Launch brief",
                "metadata": workspace_metadata,
            },
        ]
    )

    assert [entity["type"] for entity in result] == ["channel", "user", "file"]
    for entity in result:
        assert entity["team_id"] == "T123"
        assert entity["workspace_name"] == "Acme"
        assert entity["workspace_domain"] == "acme"
        # Direct Slack context routes by team_id; integration_uuid is not workspace metadata.
        assert "integration_uuid" not in entity
    assert "Can you review &lt;launch&gt; &amp; risks?" in result[0]["content"]
    assert "dana@example.com" in result[1]["content"]
    assert "Launch brief" in result[2]["content"]
    assert "files.slack.com" not in result[2]["content"]
    assert [call[0] for call in calls] == ["conversations.history", "users.info", "users.info", "files.info"]


@pytest.mark.asyncio
async def test_direct_slack_context_routes_multiple_team_tokens_from_one_bulk_lookup(monkeypatch):
    slack_calls = []
    bulk_calls = []

    class FakeResponse:
        def __init__(self, file_id):
            self._file_id = file_id

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True, "file": {"id": self._file_id, "title": f"File {self._file_id}"}}

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return False

        async def get(self, url, headers=None, params=None):
            assert url.endswith("/files.info")
            slack_calls.append((headers, params))
            return FakeResponse(params["file"])

    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            bulk_calls.append((tenant_id, slack_team_ids))
            return {
                "T123": SimpleNamespace(bot_token="xoxb-team-a"),
                "T456": SimpleNamespace(bot_token="xoxb-team-b"),
            }

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", FakeAsyncClient)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F456",
                "label": "Team B file",
                "metadata": {"team_id": "T456"},
            },
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F123",
                "label": "Team A file",
                "metadata": {"team_id": "T123"},
            },
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F123",
                "label": "Duplicate team A file",
                "metadata": {"team_id": "T123"},
            },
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
async def test_direct_slack_context_bulk_failure_falls_back_atomically_and_redacts(
    monkeypatch,
    caplog,
    bulk_error,
):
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

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F123",
                "label": "Team A file",
                "metadata": {"team_id": "T123"},
            },
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F456",
                "label": "Team B file",
                "metadata": {"team_id": "T456"},
            },
        ]
    )

    assert calls == [("tenant-a", ["T123", "T456"])]
    assert [entity["id"] for entity in result] == ["F123", "F456"]
    assert "xoxb-secret" not in caplog.text
    if type(bulk_error) is RuntimeError:
        assert "access_token=[REDACTED]" in caplog.text


@pytest.mark.asyncio
async def test_direct_slack_channel_context_preserves_metadata_without_messages():
    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True, "messages": []}

    class FakeClient:
        async def get(self, url, headers=None, params=None):
            assert url.endswith("/conversations.history")
            assert headers == {"Authorization": "Bearer xoxb-token"}
            assert params == {"channel": "C123", "limit": slack_context_service.CONTEXT_HISTORY_LIMIT}
            return FakeResponse()

    result = await slack_context_service._direct_fetch_channel_context(
        FakeClient(),
        bot_token="xoxb-token",
        channel_id="C123",
        name="launch",
        metadata={
            "team_id": "T123",
            "workspace_name": "Acme",
            "workspace_domain": "acme",
        },
        user_cache={},
    )

    assert result == {
        "system": "slack",
        "type": "channel",
        "id": "C123",
        "name": "launch",
        "team_id": "T123",
        "workspace_name": "Acme",
        "workspace_domain": "acme",
        "content": "Slack channel #launch (C123) — no recent messages.",
    }


@pytest.mark.asyncio
async def test_slack_context_graphql_fallback_ignores_unsupported_integration_uuid(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(op_name, _query, variables=None, tool_name=None):
        assert tool_name == "slack_context_service"
        variables = variables or {}
        calls.append((op_name, variables))
        if op_name == "SlackUsers":
            return {
                "slackUsers": [
                    {
                        "id": "U123",
                        "name": "dana",
                        "display_name": "Dana",
                    }
                ]
            }
        if op_name == "SlackChannelHistory":
            assert variables["channel"] == "C123"
            assert "integrationUuid" not in variables
            return {
                "slackChannelHistory": {
                    "conversation_id": "C123",
                    "messages": [
                        {
                            "ts": "1710000000.000000",
                            "text": "Message from fallback",
                            "user": "U123",
                        }
                    ],
                }
            }
        raise AssertionError(f"Unexpected GraphQL operation {op_name}")

    monkeypatch.setattr(slack_context_service, "execute_graphql", fake_execute_graphql)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "channel",
                "ref_id": "C123",
                "label": "general",
                "metadata": {"integration_uuid": "slack-int-a"},
            },
            {
                "ref_system": "slack",
                "ref_type": "channel",
                "ref_id": "C123",
                "label": "general",
                "metadata": {"integration_uuid": "slack-int-b"},
            },
        ]
    )

    assert len(result) == 1
    assert result[0]["type"] == "channel"
    assert "[Dana]: Message from fallback" in result[0]["content"]
    history_calls = [call for call in calls if call[0] == "SlackChannelHistory"]
    assert history_calls == [
        ("SlackChannelHistory", {"channel": "C123", "limit": slack_context_service.CONTEXT_HISTORY_LIMIT})
    ]


@pytest.mark.asyncio
async def test_direct_slack_context_skips_failed_user_ref(monkeypatch):
    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return False

        async def get(self, url, headers=None, params=None):
            method = url.rsplit("/", 1)[-1]
            if method == "users.info":
                return FakeResponse({"ok": False, "error": "user_not_found"})
            if method == "files.info":
                return FakeResponse({"ok": True, "file": {"id": params["file"], "title": "Launch brief"}})
            raise AssertionError(f"Unexpected Slack API method {method}")

    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            assert tenant_id == "tenant-a"
            assert slack_team_ids == ["T123"]
            return {"T123": SimpleNamespace(bot_token="xoxb-token")}

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", FakeAsyncClient)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U404",
                "label": "Missing user",
                "metadata": {"team_id": "T123"},
            },
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F123",
                "label": "Launch brief",
                "metadata": {"team_id": "T123"},
            },
        ]
    )

    assert [entity["type"] for entity in result] == ["file"]
    assert result[0]["id"] == "F123"


@pytest.mark.asyncio
async def test_direct_slack_context_skips_entries_without_team_id(monkeypatch):
    calls: list[tuple[str, dict]] = []

    class FakeResponse:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return False

        async def get(self, url, headers=None, params=None):
            method = url.rsplit("/", 1)[-1]
            calls.append((method, params or {}))
            if method == "files.info":
                return FakeResponse({"ok": True, "file": {"id": params["file"], "title": "Launch brief"}})
            raise AssertionError(f"Unexpected Slack API method {method}")

    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            assert tenant_id == "tenant-a"
            assert slack_team_ids == ["T123"]
            return {"T123": SimpleNamespace(bot_token="xoxb-token")}

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", FakeAsyncClient)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U123",
                "label": "Dana",
                "metadata": {"workspace_name": "Acme"},
            },
            {
                "ref_system": "slack",
                "ref_type": "file",
                "ref_id": "F123",
                "label": "Launch brief",
                "metadata": {"team_id": "T123"},
            },
        ]
    )

    assert [entity["type"] for entity in result] == ["file"]
    assert calls == [("files.info", {"file": "F123"})]


@pytest.mark.asyncio
async def test_direct_slack_channel_context_survives_profile_http_error(monkeypatch):
    request = httpx.Request("GET", "https://slack.com/api/users.info")

    class FakeResponse:
        def __init__(self, payload=None, *, status_error=False):
            self._payload = payload or {}
            self._status_error = status_error

        def raise_for_status(self):
            if self._status_error:
                response = httpx.Response(500, request=request)
                raise httpx.HTTPStatusError("Slack unavailable", request=request, response=response)

        def json(self):
            return self._payload

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return False

        async def get(self, url, headers=None, params=None):
            method = url.rsplit("/", 1)[-1]
            if method == "conversations.history":
                return FakeResponse({"ok": True, "messages": [{"user": "U123", "text": "Still include this"}]})
            if method == "users.info":
                return FakeResponse(status_error=True)
            raise AssertionError(f"Unexpected Slack API method {method}")

    class FakeService:
        async def get_enabled_installation_tokens_by_team(self, tenant_id, slack_team_ids):
            assert tenant_id == "tenant-a"
            assert slack_team_ids == ["T123"]
            return {"T123": SimpleNamespace(bot_token="xoxb-token")}

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", FakeAsyncClient)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "public_channel",
                "ref_id": "C123",
                "label": "launch",
                "metadata": {"team_id": "T123"},
            }
        ]
    )

    assert len(result) == 1
    assert result[0]["type"] == "channel"
    assert "Still include this" in result[0]["content"]


@pytest.mark.asyncio
async def test_slack_user_context_escapes_fallback_profile_text(monkeypatch):
    async def fake_execute_graphql(op_name, _query, variables=None, tool_name=None):
        assert tool_name == "slack_context_service"
        assert op_name == "SlackUsers"
        assert variables == {"query": "Dana <script>", "limit": 5}
        return {"slackUsers": []}

    monkeypatch.setattr(slack_context_service, "execute_graphql", fake_execute_graphql)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U<script>",
                "label": "Dana <script>",
            }
        ]
    )

    assert len(result) == 1
    assert result[0]["content"] == "Slack user Dana &lt;script&gt; (U&lt;script&gt;)."


@pytest.mark.asyncio
async def test_slack_context_caps_channel_history_fanout(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(op_name, _query, variables=None, tool_name=None):
        assert tool_name == "slack_context_service"
        calls.append((op_name, variables or {}))
        if op_name == "SlackUsers":
            return {"slackUsers": []}
        if op_name == "SlackChannelHistory":
            return {"slackChannelHistory": {"conversation_id": variables["channel"], "messages": []}}
        raise AssertionError(f"Unexpected GraphQL operation {op_name}")

    monkeypatch.setattr(slack_context_service, "execute_graphql", fake_execute_graphql)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "channel",
                "ref_id": f"C{i}",
                "label": f"channel-{i}",
            }
            for i in range(slack_context_service.MAX_CONTEXT_CHANNELS + 3)
        ]
    )

    history_calls = [call for call in calls if call[0] == "SlackChannelHistory"]
    assert len(history_calls) == slack_context_service.MAX_CONTEXT_CHANNELS
    assert len(result) == slack_context_service.MAX_CONTEXT_CHANNELS
