from agentflow_core.app.api_errors import ApiError
from fastapi import HTTPException


def missing(name: str):
    raise ApiError(404, "not_found", f"{name} was not found", {"name": name})


def legacy(name: str):
    raise HTTPException(status_code=400, detail={"message": name})


def plain(name: str):
    raise HTTPException(status_code=404, detail="missing")
