"""Deliver saved agent output files using the existing persistence outbox."""

from typing import Any
import uuid

import httpx
from pydantic import BaseModel, ConfigDict
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
import sqlalchemy as sa

from framework.attachments import fetch_attachment_bytes, get_attachment_metadata
from framework.database.connection import get_async_session, tenant_context
from framework.database.migration_models import PersistenceOutbox
from framework.services.outbox_service import (
    TerminalOutboxError,
    enqueue_outbox_in_session,
    register_outbox_handler,
)
from framework.services.slack_integration_service import get_slack_integration_service
from framework.slack.principal import linked_user_principal_id

_UPLOAD = "slack_upload_file"
_SHARE = "slack_share_file"


class SlackFileDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    bot_id: uuid.UUID
    team_id: str
    channel_id: str
    thread_ts: str | None
    user_id: str
    conversation_id: str
    principal_user_id: str
    file_id: str
    slack_file_id: str | None = None


async def queue_file_deliveries(deliveries: list[SlackFileDelivery]) -> None:
    if not deliveries:
        return
    async with get_async_session() as session:
        await session.execute(
            sa.insert(PersistenceOutbox),
            [{"handler": _UPLOAD, "payload": delivery.model_dump(mode="json")} for delivery in deliveries],
        )
        await session.commit()


async def _delivery_client(delivery: SlackFileDelivery) -> AsyncWebClient:
    service = get_slack_integration_service(delivery.bot_id)
    await service.require_enabled_installation(tenant_id=delivery.tenant_id, slack_team_id=delivery.team_id)
    link = await service.find_user_link_by_slack_user(
        tenant_id=delivery.tenant_id,
        slack_team_id=delivery.team_id,
        slack_user_id=delivery.user_id,
    )
    if link is None or linked_user_principal_id(str(link.auth0_user_id)) != delivery.principal_user_id:
        raise TerminalOutboxError("Slack requester is no longer linked.")
    tokens = await service.get_installation_tokens(tenant_id=delivery.tenant_id, slack_team_id=delivery.team_id)
    return AsyncWebClient(token=tokens.bot_token, retry_handlers=[])


async def upload_file(payload: dict[str, Any], *, session: Any) -> None:
    delivery = SlackFileDelivery.model_validate(payload)
    async with tenant_context(delivery.tenant_id):
        client = await _delivery_client(delivery)
        metadata = await get_attachment_metadata(delivery.file_id, tenant=delivery.tenant_id)
        if metadata is None or metadata["conversation_id"] != delivery.conversation_id:
            raise TerminalOutboxError("Slack output attachment does not belong to this conversation.")
        data = await fetch_attachment_bytes(delivery.file_id, tenant=delivery.tenant_id)
        upload = await client.files_getUploadURLExternal(filename=metadata["original_name"], length=len(data))
        # Only Slack supplies the upload destination; it is never accepted from tool output.
        async with httpx.AsyncClient(timeout=20) as http:
            response = await http.post(upload["upload_url"], content=data)
            if response.status_code != 200:
                raise RuntimeError(f"Slack file upload failed (HTTP {response.status_code}).")
        delivery.slack_file_id = upload["file_id"]
        # Commit the reserved Slack file ID before attempting the channel share. A crash here can
        # orphan an unshared upload, but cannot cause a second generation or duplicate channel share.
        await enqueue_outbox_in_session(session, _SHARE, delivery.model_dump(mode="json"))


async def share_file(payload: dict[str, Any]) -> None:
    delivery = SlackFileDelivery.model_validate(payload)
    if delivery.slack_file_id is None:
        raise TerminalOutboxError("Missing reserved Slack upload identity.")
    async with tenant_context(delivery.tenant_id):
        client = await _delivery_client(delivery)
        try:
            info = await client.files_info(file=delivery.slack_file_id)
        except SlackApiError as exc:
            if exc.response["error"] != "file_not_found":
                raise
            shares = {}
        else:
            shares = info["file"].get("shares", {})
        for visibility in ("public", "private"):
            if any(
                share.get("thread_ts") == delivery.thread_ts
                for share in shares.get(visibility, {}).get(delivery.channel_id, [])
            ):
                return
        await client.files_completeUploadExternal(
            files=[{"id": delivery.slack_file_id}],
            channel_id=delivery.channel_id,
            thread_ts=delivery.thread_ts,
        )


register_outbox_handler(_UPLOAD, upload_file)
register_outbox_handler(_SHARE, share_file)
