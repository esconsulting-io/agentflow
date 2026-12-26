"""Example addition: one authenticated HTTP route, mounted at ``GET /api/v1/hello/greetings``.

Every extension route depends on the host's principal check; Core rejects routers that do not at startup.
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from agentflow_core.app.extension_api import get_current_principal

# The router-level dependency covers every route on it.
router = APIRouter(prefix="/hello", tags=["hello"], dependencies=[Depends(get_current_principal)])


class Greetings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    greetings: list[str]


@router.get("/greetings", response_model=Greetings)
async def list_greetings() -> Greetings:
    return Greetings(greetings=["Hello", "Hi", "Good morning"])
