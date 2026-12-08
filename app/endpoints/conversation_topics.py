"""Tenant-admin topic settings and bulk assignment reads."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.conversation_topics import store
from framework.conversation_topics.analytics import TopicAnalytics, analytics
from framework.conversation_topics.models import Topic, TopicOverview, TopicSettings, TopicWrite
from framework.database.connection import get_current_tenant
from framework.database.errors import ConstraintViolation


async def require_admin(user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)]) -> None:
    await require_tenant_admin_principal(user, detail="Tenant admin permission required for conversation topics.")


router = APIRouter(prefix="/conversation-topics", tags=["conversation-topics"], dependencies=[Depends(require_admin)])


@router.get("", response_model=TopicOverview)
async def get_topics() -> TopicOverview:
    return await store.overview()


@router.put("/settings", status_code=204, response_model=None)
async def update_settings(value: TopicSettings) -> None:
    tenant = get_current_tenant()
    if tenant is None:
        raise RuntimeError("Conversation topic settings require tenant context.")
    try:
        await store.save_settings(value, tenant)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.post("/catalog", status_code=204, response_model=None)
async def create_topic(value: TopicWrite) -> None:
    try:
        await store.save_topic(value)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ConstraintViolation as exc:
        raise HTTPException(409, detail="A topic with this name already exists.") from exc


@router.put("/catalog/{topic_id}", status_code=204, response_model=None)
async def update_topic(topic_id: Annotated[str, Path(min_length=1, max_length=100)], value: TopicWrite) -> None:
    try:
        await store.save_topic(value, topic_id)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    except ConstraintViolation as exc:
        raise HTTPException(409, detail="A topic with this name already exists.") from exc


class AssignmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_ids: list[Annotated[str, Field(strict=True, min_length=1, max_length=255)]] = Field(max_length=100)


@router.post("/assignments", response_model=dict[str, list[Topic]])
async def get_assignments(value: AssignmentRequest) -> dict[str, list[Topic]]:
    return await store.assignments(value.conversation_ids)


@router.get("/analytics", response_model=TopicAnalytics)
async def get_analytics(start: date = Query(...), end: date = Query(...)) -> TopicAnalytics:
    """Creation-date range [start, end), in UTC; at most one year."""
    if not 0 < (end - start).days <= 366:
        raise HTTPException(422, detail="Choose a date range of 1 to 366 days; end is exclusive.")
    return await analytics(start, end)
