import asyncio
import json
import os
import sys

# Ensure imports resolve when run as a script
SCRIPT_DIR = os.path.dirname(__file__)
PROJECT_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from framework.agents.agent import Agent
from framework.models.executable import ExecutionContext
from framework.services import ServiceRegistry
from framework.utils.kwargs_utils import build_call_id

# Import the deterministic FakeWordAgent from the new tests
from tests.integration.test_sub_agent_memory_master import FakeWordAgent


async def run_tool_calls(master: Agent, sub: FakeWordAgent) -> None:
    conversation_id = "conv_demo_tool"
    context = ExecutionContext(
        call_id=build_call_id("master"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=True,
        conversation_id=conversation_id,
        message_id="m1",
        conversation_history=[],
    )

    print("\n=== Tool call #1 events ===")
    tool_calls = [
        {
            "id": "tc1",
            "type": "function",
            "function": {
                "name": sub.name,
                "arguments": json.dumps(
                    {
                        "message": "What is the word of the day?",
                        "additional_context": "",
                    }
                ),
            },
        }
    ]
    async for e in master._execute_tool_calls(
        tool_calls, context, content="Delegating to sub-agent"
    ):
        print(f"{e.type}: {e.content}")

    print("\n=== Tool call #2 events ===")
    context.message_id = "m2"
    tool_calls_2 = [
        {
            "id": "tc2",
            "type": "function",
            "function": {
                "name": sub.name,
                "arguments": json.dumps(
                    {
                        "message": "Please tell me the word of the day.",
                        "additional_context": "",
                    }
                ),
            },
        }
    ]
    async for e in master._execute_tool_calls(
        tool_calls_2, context, content="Delegating again"
    ):
        print(f"{e.type}: {e.content}")

    # Show stored messages for this thread
    print("\n=== Stored conversation (tool path) ===")
    store = ServiceRegistry.get("conversation_store")
    thread_key = f"{conversation_id}::{sub.identifier}"
    for idx, m in enumerate(store.load_messages(thread_key), start=1):
        role = m.get("role")
        content = m.get("content")
        print(f"{idx}. {role}: {content}")


async def run_direct_calls(master: Agent, sub: FakeWordAgent) -> None:
    conversation_id = "conv_demo_direct"
    context = ExecutionContext(
        call_id=build_call_id("master2"),
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=True,
        conversation_id=conversation_id,
        message_id="m1",
        conversation_history=[],
    )

    print("\n=== Direct call #1 events ===")
    async for e in master.call_sub_agent(
        sub.name, "What is the word of the day?", context
    ):
        print(f"{e.type}: {e.content}")

    print("\n=== Direct call #2 events ===")
    context.message_id = "m2"
    async for e in master.call_sub_agent(
        sub.name, "Please tell me the word of the day.", context
    ):
        print(f"{e.type}: {e.content}")

    # Show stored messages for this thread
    print("\n=== Stored conversation (direct path) ===")
    store = ServiceRegistry.get("conversation_store")
    thread_key = f"{conversation_id}::{sub.identifier}"
    for idx, m in enumerate(store.load_messages(thread_key), start=1):
        role = m.get("role")
        content = m.get("content")
        print(f"{idx}. {role}: {content}")


async def main():
    # Ensure an llm_service exists so Agent._do passes preflight checks
    if not ServiceRegistry.has("llm_service"):

        class _DummyLLM:  # minimal stub
            pass

        ServiceRegistry.register("llm_service", _DummyLLM())

    master = Agent(name="MasterShow")
    sub = FakeWordAgent()
    master.register_sub_agent(sub)

    await run_tool_calls(master, sub)
    await run_direct_calls(master, sub)


if __name__ == "__main__":
    asyncio.run(main())
