from fastapi import HTTPException


def get(agent_id: str, agents: dict):
    if agent_id not in agents:
        raise HTTPException(status_code=404, detail="agent not found")  # expect: ERR-1/HTTPException
    return agents[agent_id]
