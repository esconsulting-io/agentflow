"""Server-private creation context when a reviewed draft enters an existing multipart route."""

from typing import cast

from fastapi import Request

from agentflow_core.agents.resource_drafts import ResourceDraftCreation

_DRAFT_CREATION = "agentflow.resource_draft_creation"


def request_with_resource_draft(request: Request, creation: ResourceDraftCreation) -> Request:
    return Request({**request.scope, _DRAFT_CREATION: creation})


def resource_draft_creation(request: Request) -> ResourceDraftCreation | None:
    return cast(ResourceDraftCreation | None, request.scope.get(_DRAFT_CREATION))
