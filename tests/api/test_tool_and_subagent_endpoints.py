import pytest
from httpx import ASGITransport, AsyncClient

# Mark all tests in this module as API tests
pytestmark = [pytest.mark.api, pytest.mark.sub_agents, pytest.mark.streaming]

from framework.agents.agent import Agent
from framework.agents.sub_agent import SubAgent
from framework.models.executable import Event, ExecutionContext
from main import agent_registry, app


class MinimalSubAgent(SubAgent):
    def __init__(self):
        super().__init__(name="Mini", description="Minimal")

    async def _do(self, input: str, context: ExecutionContext, **kwargs):  # type: ignore[override]
        yield Event.delta(
            call_id=context.call_id,
            content="ok",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=context.metadata,
        )


@pytest.mark.anyio
async def test_subagent_run_aggregated_events():
    # Setup registry with a master agent and sub-agent
    master = Agent(name="MasterAgent", description="test")
    sub = MinimalSubAgent()
    master.register_sub_agent(sub)
    agent_id = agent_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "message": "hi",
            "conversation_id": "c1",
            "message_id": "m1",
            "stream": False,
            "verbose": True,
        }
        resp = await ac.post(f"/agent/{agent_id}/subagents/Mini/run", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert "events" in data and isinstance(data["events"], list)
        # Should include an END event for the wrapper
        assert any(e.get("type") == "end" for e in data["events"])


@pytest.mark.anyio
async def test_tool_run_aggregated_events_returns_events_key():
    # Reuse same agent; register a trivial tool that returns a dict
    from framework.tools.tool import Tool

    def simple_tool(x: int = 1) -> dict:
        return {"x": x}

    master = Agent(name="MasterAgent", description="test2")
    t = Tool(name="simple_tool", description="d", func=simple_tool)
    master.register_tool(t)
    agent_id = agent_registry.register(master)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        payload = {
            "arguments": {"x": 7},
            "conversation_id": "c2",
            "message_id": "m2",
            "stream": False,
        }
        resp = await ac.post(f"/agent/{agent_id}/tools/simple_tool/run", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert "events" in data and isinstance(data["events"], list)
        # Ensure an end event exists and carries result JSON
        end = next((e for e in data["events"] if e.get("type") == "end"), None)
        assert end is not None
        assert isinstance(end.get("content"), dict)
        assert "result" in end["content"]
