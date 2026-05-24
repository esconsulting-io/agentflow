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
