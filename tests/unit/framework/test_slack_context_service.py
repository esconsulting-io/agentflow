from types import SimpleNamespace

import httpx
import pytest

from framework.services import slack_context_service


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
        async def get_installation_tokens(self, tenant_id, slack_team_id):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            return SimpleNamespace(bot_token="xoxb-token")

    async def fail_execute_graphql(*_args, **_kwargs):
        raise AssertionError("direct Slack refs should not call GraphQL")

    monkeypatch.setattr(slack_context_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(slack_context_service, "get_slack_integration_service", lambda: FakeService())
    monkeypatch.setattr(slack_context_service.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(slack_context_service, "execute_graphql", fail_execute_graphql)

    result = await slack_context_service.get_slack_entity_contexts(
        [
            {
                "ref_system": "slack",
                "ref_type": "public_channel",
                "ref_id": "C123",
                "label": "launch",
                "metadata": {"team_id": "T123"},
            },
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U123",
                "label": "Dana",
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

    assert [entity["type"] for entity in result] == ["channel", "user", "file"]
    assert "Can you review &lt;launch&gt; &amp; risks?" in result[0]["content"]
    assert "dana@example.com" in result[1]["content"]
    assert "Launch brief" in result[2]["content"]
    assert "files.slack.com" not in result[2]["content"]
    assert [call[0] for call in calls] == ["conversations.history", "users.info", "users.info", "files.info"]


@pytest.mark.asyncio
async def test_fetch_user_directory_filters_by_integration_uuid_without_query_argument(monkeypatch):
    calls: list[dict[str, object]] = []

    async def fake_execute_graphql(op_name, _query, variables=None, tool_name=None):
        assert op_name == "SlackUsers"
        assert tool_name == "slack_context_service"
        calls.append(variables or {})
        return {
            "slackUsers": [
                {
                    "id": "U123",
                    "integrationUuid": "slack-int-a",
                    "workspaceName": "Acme",
                    "display_name": "Dana Acme",
                },
                {
                    "id": "U456",
                    "integrationUuid": "slack-int-b",
                    "workspaceName": "Beta",
                    "display_name": "Dana Beta",
                },
            ]
        }

    monkeypatch.setattr(slack_context_service, "execute_graphql", fake_execute_graphql)

    directory = await slack_context_service._fetch_user_directory("slack-int-a")

    assert calls == [{"limit": slack_context_service.DIRECTORY_LIMIT}]
    assert set(directory) == {"U123"}
    assert directory["U123"]["integrationUuid"] == "slack-int-a"


@pytest.mark.asyncio
async def test_slack_context_scopes_graphql_fallback_by_integration_uuid(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(op_name, _query, variables=None, tool_name=None):
        assert tool_name == "slack_context_service"
        variables = variables or {}
        calls.append((op_name, variables))
        if op_name == "SlackUsers":
            assert variables == {"limit": slack_context_service.DIRECTORY_LIMIT}
            return {
                "slackUsers": [
                    {
                        "id": "U123",
                        "integrationUuid": "slack-int-a",
                        "teamId": "T123",
                        "workspaceName": "Acme",
                        "workspaceDomain": "acme",
                        "name": "dana",
                        "display_name": "Dana Acme",
                    },
                    {
                        "id": "U123",
                        "integrationUuid": "slack-int-b",
                        "teamId": "T456",
                        "workspaceName": "Beta",
                        "workspaceDomain": "beta",
                        "name": "dana",
                        "display_name": "Dana Beta",
                    },
                ]
            }
        if op_name == "SlackChannelHistory":
            assert variables["channel"] == "C123"
            integration_uuid = variables.get("integrationUuid")
            return {
                "slackChannelHistory": {
                    "conversation_id": "C123",
                    "integrationUuid": integration_uuid,
                    "teamId": "T123" if integration_uuid == "slack-int-a" else "T456",
                    "workspaceName": "Acme" if integration_uuid == "slack-int-a" else "Beta",
                    "workspaceDomain": "acme" if integration_uuid == "slack-int-a" else "beta",
                    "messages": [
                        {
                            "ts": "1710000000.000000",
                            "text": f"Message from {integration_uuid}",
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

    assert {entity["integration_uuid"] for entity in result} == {"slack-int-a", "slack-int-b"}
    assert any("[Dana Acme]: Message from slack-int-a" in entity["content"] for entity in result)
    assert any("[Dana Beta]: Message from slack-int-b" in entity["content"] for entity in result)
    user_calls = [call for call in calls if call[0] == "SlackUsers"]
    assert all("integrationUuid" not in call[1] for call in user_calls)
    history_calls = [call for call in calls if call[0] == "SlackChannelHistory"]
    assert {call[1]["integrationUuid"] for call in history_calls} == {"slack-int-a", "slack-int-b"}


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
        async def get_installation_tokens(self, tenant_id, slack_team_id):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            return SimpleNamespace(bot_token="xoxb-token")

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
        async def get_installation_tokens(self, tenant_id, slack_team_id):
            assert tenant_id == "tenant-a"
            assert slack_team_id == "T123"
            return SimpleNamespace(bot_token="xoxb-token")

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
