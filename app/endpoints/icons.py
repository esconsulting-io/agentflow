"""Tenant-shared icon library; only processed PNG pixels leave the server."""

import asyncio
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, Path, Response, UploadFile
from pydantic import AfterValidator, BaseModel, ConfigDict, JsonValue
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError, api_error_responses
from app.authorization import TENANT_ADMIN, authorize
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database._sqlstate import constraint_name
from framework.database.connection import get_async_session
from framework.database.migration_models import IconAsset
from framework.error_codes import ErrorCode
from framework.icons.contracts import MAX_ICON_UPLOAD_BYTES, MAX_TENANT_ICONS, validate_icon_name
from framework.icons.images import prepare_icon
from framework.services.admin_audit_log_service import record_audit_event_in_session

router = APIRouter(prefix="/icons", tags=["icons"])
_IMAGE_PROCESSING = asyncio.Semaphore(4)
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]
IconAdmin = Annotated[
    AuthenticatedPrincipal,
    authorize(
        TENANT_ADMIN,
        detail="Tenant admin permission required to manage icons.",
        principal=Depends(get_current_user),
    ),
]
AssetId = Annotated[UUID, Path()]
IconName = Annotated[str, AfterValidator(validate_icon_name)]


class IconRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    name: str


class IconLibrary(BaseModel):
    icons: list[IconRecord]
    can_manage: bool
    max_icons: int = MAX_TENANT_ICONS
    max_upload_bytes: int = MAX_ICON_UPLOAD_BYTES


class IconRename(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: IconName


async def _audit(
    session: AsyncSession,
    principal: AuthenticatedPrincipal,
    asset_id: UUID,
    action: str,
    *,
    before: dict[str, JsonValue] | None,
    after: dict[str, JsonValue] | None,
) -> None:
    await record_audit_event_in_session(
        session,
        tenant_name=principal.tenant_name,
        actor_user_id=principal.user_id,
        actor_principal_kind=principal.principal_kind,
        action=action,
        resource_type="icon",
        resource_id=str(asset_id),
        before=before,
        after=after,
    )


@router.get("", response_model=IconLibrary, responses=api_error_responses(401, 403))
async def list_icons(current_user: CurrentUser) -> IconLibrary:
    can_manage = await is_tenant_admin_principal(current_user, detail="Tenant admin permission required.")
    async with get_async_session() as session:
        rows = (
            await session.execute(select(IconAsset.id, IconAsset.name).order_by(IconAsset.name, IconAsset.id))
        ).all()
    return IconLibrary(icons=[IconRecord(id=row.id, name=row.name) for row in rows], can_manage=can_manage)


@router.post("", response_model=IconRecord, status_code=201, responses=api_error_responses(401, 403, 409, 422))
async def upload_icon(
    current_user: IconAdmin,
    name: Annotated[IconName, Form()],
    file: Annotated[UploadFile, File()],
) -> IconRecord:
    content = await file.read(MAX_ICON_UPLOAD_BYTES + 1)
    try:
        async with _IMAGE_PROCESSING:
            png = await asyncio.to_thread(prepare_icon, content)
    except ValueError as exc:
        raise ApiError(422, ErrorCode.ICON_FILE_INVALID, str(exc)) from exc
    async with get_async_session() as session, session.begin():
        # Uploads serialize only the capacity check and insert; no image work is performed under this lock.
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('tenant_icon_upload'))"))
        count = await session.scalar(select(func.count()).select_from(IconAsset))
        if count is not None and count >= MAX_TENANT_ICONS:
            raise ApiError(409, ErrorCode.ICON_LIBRARY_FULL, f"A tenant can upload at most {MAX_TENANT_ICONS} icons.")
        asset_id = uuid4()
        asset = IconAsset(id=asset_id, name=name, png=png)
        session.add(asset)
        await session.flush()
        await _audit(session, current_user, asset_id, "icon.upload", before=None, after={"name": name})
        result = IconRecord(id=asset_id, name=name)
    return result


@router.get(
    "/{asset_id}/image",
    response_class=Response,
    responses={
        200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}},
        **api_error_responses(401, 403, 404),
    },
)
async def get_icon_image(asset_id: AssetId, current_user: CurrentUser) -> Response:
    async with get_async_session() as session:
        png = await session.scalar(select(IconAsset.png).where(IconAsset.id == asset_id))
    if png is None:
        raise ApiError(404, ErrorCode.ICON_NOT_FOUND, "This icon is unavailable.")
    return Response(
        png,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300", "Vary": "Authorization", "X-Content-Type-Options": "nosniff"},
    )


@router.patch("/{asset_id}", response_model=IconRecord, responses=api_error_responses(401, 403, 404, 422))
async def rename_icon(asset_id: AssetId, body: IconRename, current_user: IconAdmin) -> IconRecord:
    async with get_async_session() as session, session.begin():
        previous = await session.scalar(select(IconAsset.name).where(IconAsset.id == asset_id).with_for_update())
        row = (
            await session.execute(
                update(IconAsset).where(IconAsset.id == asset_id).values(name=body.name).returning(IconAsset.id)
            )
        ).scalar_one_or_none()
        if row is None:
            raise ApiError(404, ErrorCode.ICON_NOT_FOUND, "This icon is unavailable.")
        await _audit(
            session, current_user, asset_id, "icon.rename", before={"name": previous}, after={"name": body.name}
        )
    return IconRecord(id=asset_id, name=body.name)


@router.delete("/{asset_id}", status_code=204, responses=api_error_responses(401, 403, 404, 409))
async def delete_icon(asset_id: AssetId, current_user: IconAdmin) -> Response:
    try:
        async with get_async_session() as session, session.begin():
            removed = await session.scalar(delete(IconAsset).where(IconAsset.id == asset_id).returning(IconAsset.name))
            if removed is None:
                raise ApiError(404, ErrorCode.ICON_NOT_FOUND, "This icon is unavailable.")
            await _audit(session, current_user, asset_id, "icon.delete", before={"name": removed}, after=None)
    except IntegrityError as exc:
        if constraint_name(exc) != "fk_icon_asset_reference":
            raise
        raise ApiError(409, ErrorCode.ICON_IN_USE, "This icon is still used by an object or saved history.") from exc
    return Response(status_code=204)
