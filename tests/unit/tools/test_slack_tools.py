import pytest

from framework.exceptions import ToolError
from tools.slack import slack_tools


pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]


async def test_send_slack_message_passes_scheduled_at_and_returns_schedule_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(
        operation_name: str,
        query: str,
        variables: dict[str, object],
        tool_name: str,
    ) -> dict[str, object]:
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["tool_name"] = tool_name
        return {
            "sendSlackMessage": {
                "ok": True,
                "ts": None,
                "channel": "C123",
                "scheduled": True,
                "scheduled_message_id": "Q123",
                "scheduledAt": "2026-03-07T19:22:14Z",
                "error": None,
            }
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.send_slack_message(
        channel="#general",
        text="Schedule this follow-up",
        thread_ts="1737678000.123456",
        scheduled_at="2026-03-07T14:22:14-05:00",
    )

    assert captured["operation_name"] == "SendSlackMessage"
    assert captured["tool_name"] == "send_slack_message"
    assert captured["variables"] == {
        "input": {
            "channel": "general",
            "text": "Schedule this follow-up",
            "thread_ts": "1737678000.123456",
            "scheduledAt": "2026-03-07T19:22:14Z",
        }
    }
    assert result == {
        "success": True,
        "ts": None,
        "channel": "C123",
        "text": "Schedule this follow-up",
        "scheduled": True,
        "scheduled_message_id": "Q123",
        "scheduled_at": "2026-03-07T19:22:14Z",
        "thread_ts": "1737678000.123456",
    }


async def test_send_slack_message_rejects_scheduled_at_without_timezone() -> None:
    with pytest.raises(ToolError, match="scheduled_at must include a timezone offset or Z"):
        await slack_tools.send_slack_message(
            channel="general",
            text="Hello",
            scheduled_at="2026-03-07T14:22:14",
        )
