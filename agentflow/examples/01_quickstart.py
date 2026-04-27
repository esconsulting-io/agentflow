"""Quickstart: single-turn agent run with the sync client.

Prereqs:
    uv sync --locked
    uv run agentflow login --endpoint http://localhost:8000 --method dev

Run:
    uv run python agentflow/examples/01_quickstart.py
"""

from agentflow import AgentFlow

with AgentFlow.from_profile("default") as client:
    agents = {a.name: a.id for a in client.agents.list()}
    agent_id = agents["MainAgent"]
    result = client.agents.run(agent=agent_id, message="Reply with only: 2 + 2")
    print(f"agent  : {result.agent_id}")
    print(f"convo  : {result.conversation_id}")
    print(f"answer : {result.text}")
