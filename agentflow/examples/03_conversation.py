"""Multi-turn conversation with local message history.

`client.conversations.create(agent=...)` returns a `Conversation` that holds
the conversation_id and message history client-side. Subsequent `.send(...)`
calls reuse that state automatically.
"""

from agentflow import AgentFlow

with AgentFlow.from_profile("default") as client:
    agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
    conv = client.conversations.create(agent=agent_id)
    print(f"conversation_id={conv.id}")

    print("user> My name is Justin.")
    r1 = conv.send("My name is Justin.")
    print(f"agent> {r1.text}")

    print("user> What's my name?")
    r2 = conv.send("What's my name?")
    print(f"agent> {r2.text}")

    print(f"\nlocal history: {len(conv.messages)} messages")
    for m in conv.messages:
        print(f"  [{m.role}] {m.content[:60]}")
