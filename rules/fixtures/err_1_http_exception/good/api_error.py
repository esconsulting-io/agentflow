from agentflow_core.app.api_errors import ApiError


def get(agent_id: str, agents: dict):
    if agent_id not in agents:
        raise ApiError(404, "agent.not_found", "agent not found", {"agent_id": agent_id})
    return agents[agent_id]
