"""Deliver saved agent output files using the existing persistence outbox."""

import asyncio
from typing import Any, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field, model_validator
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.attachments.ingestion import download_attachment_bytes, get_attachment_metadata_by_ids
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import tenant_context, tenant_write_scope
from agentflow_core.database.outbox_contract import TerminalOutboxError
from agentflow_core.outbox_service import enqueue_outbox_in_session, register_outbox_handler
from agentflow_core.slack.block_kit import markdown_text_block
from agentflow_core.slack.citations import render_slack_citations
from agentflow_core.slack.identity import slack_member_identity
from agentflow_core.slack.mrkdwn import apply_slack_broad_mention_policy
from agentflow_core.slack.slack_integration_service import get_slack_integration_service
from agentflow_core.slack.stream_sink import delete_slack_message
from agentflow_core.slack.workspace_access import SlackWorkspaceAccessError, SlackWorkspaceAccessService
from agentflow_core.utils.http_client import create_http_client

_UPLOAD = "slack_upload_file"
_SHARE = "slack_share_file"
# Slack processes a completed upload asynchronously and rejects image blocks that
# reference it until then. The wait stays well inside the outbox tenant poll budget.
_FILE_READY_TIMEOUT_SECONDS = 8.0
_FILE_READY_POLL_SECONDS = (0.25, 0.5, 1.0)


class SlackOutputPart(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["text", "file"]
    value: str


class SlackUploadedFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    slack_file_id: str
    filename: str
    content_type: str


class SlackResponseDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str
    bot_id: uuid.UUID
    team_id: str
    channel_id: str
    thread_ts: str | None
    user_id: str
    conversation_id: str
    principal_user_id: str
    parts: list[SlackOutputPart]
    file_ids: list[str] = Field(min_length=1)
    uploads: dict[str, SlackUploadedFile] = Field(default_factory=dict)
    progress_ts: str | None = None
    message_ts: str | None = None

    @model_validator(mode="after")
    def validate_file_references(self) -> "SlackResponseDelivery":
        if len(set(self.file_ids)) != len(self.file_ids) or not set(self.uploads).issubset(self.file_ids):
            raise ValueError("Slack response upload identities must match its unique file IDs.")
        if {part.value for part in self.parts if part.kind == "file"} != set(self.file_ids):
            raise ValueError("Slack response references must match its planned files.")
        return self


async def queue_response_delivery(delivery: SlackResponseDelivery, *, session: AsyncSession | None = None) -> None:
    async with tenant_write_scope(session) as scoped:
        await enqueue_outbox_in_session(scoped, _UPLOAD, delivery.model_dump(mode="json"))


async def _delivery_client(delivery: SlackResponseDelivery, *, session: AsyncSession) -> AsyncWebClient:
    """Authorize the delivery through the outbox row's session; the handler already holds it (QRY-2)."""
    service = get_slack_integration_service(delivery.bot_id)
    link = await service.find_user_link_by_slack_user(
        tenant_id=delivery.tenant_id,
        slack_team_id=delivery.team_id,
        slack_user_id=delivery.user_id,
        session=session,
    )
    tokens = await service.get_installation_tokens(
        tenant_id=delivery.tenant_id, slack_team_id=delivery.team_id, session=session
    )
    client = AsyncWebClient(token=tokens.bot_token, retry_handlers=[])
    if link is not None:
        if str(link.principal_id) != delivery.principal_user_id:
            raise TerminalOutboxError("Slack requester is no longer linked.")
    else:
        access = SlackWorkspaceAccessService()
        if delivery.principal_user_id != slack_member_identity(
            delivery.team_id, delivery.user_id
        ).user_id or not await access.enabled(tenant_id=delivery.tenant_id, team_id=delivery.team_id, session=session):
            raise TerminalOutboxError("Slack requester is no longer linked or authorized by the workspace.")
        try:
            await access.verify_member(slack_client=client, team_id=delivery.team_id, user_id=delivery.user_id)
        except SlackWorkspaceAccessError as exc:
            raise TerminalOutboxError(str(exc)) from exc
    return client


async def upload_file(payload: dict[str, Any], *, session: AsyncSession) -> None:
    delivery = SlackResponseDelivery.model_validate(payload)
    # Each upload gets its own existing outbox checkpoint; a later file failure
    # does not discard earlier reserved Slack identities.
    file_id = next(file_id for file_id in delivery.file_ids if file_id not in delivery.uploads)
    async with tenant_context(delivery.tenant_id):
        client = await _delivery_client(delivery, session=session)
        metadata = (await get_attachment_metadata_by_ids([file_id], session=session)).get(file_id)
        if metadata is None or metadata["conversation_id"] != delivery.conversation_id:
            raise TerminalOutboxError("Slack output attachment does not belong to this conversation.")
        data = await download_attachment_bytes(metadata, tenant=delivery.tenant_id)
        upload = await client.files_getUploadURLExternal(filename=metadata["original_name"], length=len(data))
        upload_url = upload["upload_url"]
        if not isinstance(upload_url, str):
            raise RuntimeError("Slack did not return a valid upload URL.")
        async with create_http_client(timeout=20) as http:
            response = await http.post(upload_url, content=data)
            if response.status_code != 200:
                raise RuntimeError(f"Slack file upload failed (HTTP {response.status_code}).")
        delivery.uploads[file_id] = SlackUploadedFile.model_validate(
            {
                "slack_file_id": upload["file_id"],
                "filename": metadata["original_name"],
                "content_type": metadata["content_type"],
            }
        )
        next_handler = _SHARE if len(delivery.uploads) == len(delivery.file_ids) else _UPLOAD
        await enqueue_outbox_in_session(session, next_handler, delivery.model_dump(mode="json"))


def _file_metadata(info: Any) -> dict[str, Any]:
    file_info = info["file"]
    if not isinstance(file_info, dict):
        raise RuntimeError("Slack did not return valid file metadata.")
    return file_info


def _is_processed(file_info: dict[str, Any]) -> bool:
    """Slack fills ``mimetype`` once it has finished processing an upload."""
    mimetype = file_info.get("mimetype")
    return isinstance(mimetype, str) and bool(mimetype)


async def _await_processed_files(client: AsyncWebClient, slack_file_ids: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Poll ``files.info`` until every upload is processed; past the bound, raise so the outbox retries."""
    processed: dict[str, dict[str, Any]] = {}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _FILE_READY_TIMEOUT_SECONDS
    attempt = 0
    while True:
        for file_id, slack_file_id in slack_file_ids.items():
            if file_id in processed:
                continue
            try:
                file_info = _file_metadata(await client.files_info(file=slack_file_id))
            except SlackApiError as exc:
                if exc.response["error"] != "file_not_found":
                    raise
                continue
            if _is_processed(file_info):
                processed[file_id] = file_info
        waiting = [slack_file_ids[file_id] for file_id in slack_file_ids if file_id not in processed]
        if not waiting:
            return processed
        delay = _FILE_READY_POLL_SECONDS[min(attempt, len(_FILE_READY_POLL_SECONDS) - 1)]
        if loop.time() + delay > deadline:
            raise RuntimeError(
                f"Slack has not finished processing uploaded files {waiting} within {_FILE_READY_TIMEOUT_SECONDS}s."
            )
        attempt += 1
        await asyncio.sleep(delay)


async def share_file(payload: dict[str, Any], *, session: AsyncSession) -> None:
    delivery = SlackResponseDelivery.model_validate(payload)
    if set(delivery.uploads) != set(delivery.file_ids):
        raise TerminalOutboxError("Missing reserved Slack upload identity.")
    async with tenant_context(delivery.tenant_id):
        client = await _delivery_client(delivery, session=session)
        pending = []
        infos = {}
        unprocessed = {}
        for file_id in delivery.file_ids:
            upload = delivery.uploads[file_id]
            try:
                info = await client.files_info(file=upload.slack_file_id)
            except SlackApiError as exc:
                if exc.response["error"] not in {"file_not_found", "file_deleted"}:
                    raise
                pending.append({"id": upload.slack_file_id})
                unprocessed[file_id] = upload.slack_file_id
            else:
                file_info = _file_metadata(info)
                if _is_processed(file_info):
                    infos[file_id] = file_info
                else:
                    unprocessed[file_id] = upload.slack_file_id
                shares = file_info.get("shares", {})
                if delivery.message_ts is None and any(
                    share.get("thread_ts") == delivery.thread_ts
                    for visibility in ("public", "private")
                    for share in shares.get(visibility, {}).get(delivery.channel_id, [])
                ):
                    if delivery.progress_ts is not None:
                        await delete_slack_message(client, channel_id=delivery.channel_id, ts=delivery.progress_ts)
                    return
        if pending:
            # Finalize privately: channel-sharing here would append a separate file
            # card after all prose instead of preserving the agent's presentation.
            await client.files_completeUploadExternal(files=pending)
        if unprocessed:
            infos.update(await _await_processed_files(client, unprocessed))
        blocks = []
        for part in delivery.parts:
            if part.kind == "text":
                if part.value.strip():
                    blocks.append(markdown_text_block(render_slack_citations(part.value.strip())))
                continue
            upload = delivery.uploads[part.value]
            if upload.content_type in {"image/png", "image/jpeg", "image/gif"}:
                blocks.append(
                    {"type": "image", "slack_file": {"id": upload.slack_file_id}, "alt_text": upload.filename}
                )
            else:
                info = infos[part.value]
                label = upload.filename.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
                blocks.append(markdown_text_block(f"[{label}]({info['permalink']})"))
        fallback = "\n".join(
            part.value if part.kind == "text" else delivery.uploads[part.value].filename for part in delivery.parts
        )
        payload = {
            "channel": delivery.channel_id,
            "text": apply_slack_broad_mention_policy(
                render_slack_citations(fallback, text_format="plain_text"), policy=settings.SLACK_BROAD_MENTION_POLICY
            ),
            "blocks": blocks,
        }
        if delivery.message_ts is not None:
            # Updating a known message is safe to repeat after a lost acknowledgement.
            await client.chat_update(ts=delivery.message_ts, **payload)
        else:
            await client.chat_postMessage(thread_ts=delivery.thread_ts, **payload)
        if delivery.progress_ts is not None and delivery.progress_ts != delivery.message_ts:
            await delete_slack_message(client, channel_id=delivery.channel_id, ts=delivery.progress_ts)


register_outbox_handler(_UPLOAD, upload_file)
register_outbox_handler(_SHARE, share_file)
