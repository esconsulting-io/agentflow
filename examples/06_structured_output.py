"""Structured output via `RunOptions.response_model`.

Pass any Pydantic model as `response_model`; the SDK appends a JSON-schema
prompt suffix and parses the agent's reply into `result.structured`.
"""

from pydantic import BaseModel

from agentflow import AgentFlow, RunOptions


class Sentiment(BaseModel):
    label: str
    score: float
    rationale: str


with AgentFlow.from_profile("default") as client:
    agent_id = {a.name: a.id for a in client.agents.list()}["MainAgent"]
    result = client.agents.run(
        agent=agent_id,
        message="Classify: 'I loved the concert, the band was on fire.'",
        options=RunOptions(response_model=Sentiment),
    )
    sentiment: Sentiment = result.structured
    print(f"label    : {sentiment.label}")
    print(f"score    : {sentiment.score:.2f}")
    print(f"rationale: {sentiment.rationale}")
