"""Run reviewed sample code without registering a tool or granting network/credential capabilities."""

import asyncio
from datetime import timedelta
import json
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from sqlalchemy import select

from framework.artifacts.json_contract import canonical_json_hash
from framework.database.connection import get_database
from framework.database.migration_models import ArtifactInstance, ConversationPart
from framework.identity.authorization import principal_is_tenant_admin
from framework.identity.principal import AuthenticatedPrincipal
from framework.json_types import JsonObject
from framework.security.redaction import is_sensitive_key, redact_known_secrets, redact_text, redact_value
from framework.services.catalog_draft_service import CatalogDraftError, lock_catalog_draft, require_catalog_draft
from framework.services.conversation_service import ConversationService
from framework.tools.draft_preview import ToolDraftPreviewReceipt
from framework.tools.sandbox.channel import SandboxWorkerTimeoutError
from framework.tools.sandbox.deno_executor import DenoSandboxExecutor
from framework.tools.sandbox.host_bridge import SandboxHostBridge, SandboxHostContext
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class _PreviewHostBridge(SandboxHostBridge):
    """A sample has no host capabilities, including credential-policy or credential resolution RPCs."""

    async def handle_async(self, method: str, params: dict[str, Any]) -> Any:  # noqa: ARG002 - deny every RPC input
        raise PermissionError("Network and integration capabilities are unavailable in a draft preview")


def _receipt_id(draft_id: str, request_id: UUID) -> str:
    return f"draft_preview_{draft_id}_{request_id}"


def _receipt(part: ConversationPart, draft_id: str) -> ToolDraftPreviewReceipt:
    if cast(str, part.part_type) != "system_event" or part.extra_metadata.get("tool_draft_preview") != draft_id:
        raise CatalogDraftError("The preview identifier belongs to an unrelated record")
    try:
        return ToolDraftPreviewReceipt.model_validate_json(cast(str, part.content))
    except ValueError as exc:
        raise CatalogDraftError("The retained preview receipt is invalid") from exc


def _preview(value: Any, limit: int) -> str:
    return redact_text(json.dumps(redact_value(value), ensure_ascii=False), max_chars=limit)


def _argument_secrets(value: Any) -> set[str]:
    if isinstance(value, dict):
        return {
            secret
            for key, item in value.items()
            for secret in (
                {item} if is_sensitive_key(key) and isinstance(item, str) and item else _argument_secrets(item)
            )
        }
    if isinstance(value, list):
        return {secret for item in value for secret in _argument_secrets(item)}
    return set()


async def _store(session, draft, receipt: ToolDraftPreviewReceipt, *, latest: bool) -> None:
    await ConversationService.add_system_event_part(
        conversation_id=draft.conversation_id,
        part_id=_receipt_id(receipt.draft_id, receipt.request_id),
        content=receipt.model_dump_json(),
        extra_metadata={
            "ui_hidden": True,
            "show_in_history": latest and receipt.status in {"succeeded", "failed"},
            "tool_draft_preview": receipt.draft_id,
        },
        session=session,
    )
    if latest:
        draft.state = {**draft.state, "preview": receipt.model_dump(mode="json")}
        draft.updated_at = utc_now_aware()


async def latest_preview(draft_id: str, user_id: str) -> ToolDraftPreviewReceipt | None:
    draft = await require_catalog_draft(draft_id, "tool", user_id)
    value = draft.state.get("preview")
    if value is None:
        return None
    try:
        receipt = ToolDraftPreviewReceipt.model_validate(value)
    except ValueError as exc:
        raise CatalogDraftError("The retained preview receipt is invalid") from exc
    if receipt.status == "running" and utc_now_aware() > receipt.started_at + timedelta(seconds=60):
        return receipt.model_copy(
            update={"status": "interrupted", "error": "This preview was interrupted. Start a new preview."}
        )
    return receipt


async def execute_preview(
    *,
    draft_id: str,
    principal: AuthenticatedPrincipal,
    request_id: UUID,
    permission_review_fingerprint: str,
    arguments: JsonObject,
    timeout_seconds: int,
    content: JsonObject,
    export_name: str,
    param_names: list[str],
) -> ToolDraftPreviewReceipt:
    """The API owns source/argument review; this service owns claim, sandbox and durable receipt.

    The claim commits before the sandbox runs, so a concurrent request sees the running preview, and the result
    commits in a second transaction. Each transaction is its own helper.
    """
    if not principal_is_tenant_admin(principal):
        raise PermissionError("Tenant admin permission is required to preview tool code")
    request_hash = canonical_json_hash(
        {
            "permission_review_fingerprint": permission_review_fingerprint,
            "arguments": arguments,
            "timeout_seconds": timeout_seconds,
        }
    )
    receipt, replayed = await _claim_preview(
        draft_id=draft_id,
        principal=principal,
        request_id=request_id,
        permission_review_fingerprint=permission_review_fingerprint,
        arguments=arguments,
        timeout_seconds=timeout_seconds,
        content=content,
        request_hash=request_hash,
    )
    if replayed:
        return receipt
    bridge = _PreviewHostBridge(
        SandboxHostContext(tool_name=content["name"], tenant_id=principal.tenant_name),
        event_loop=asyncio.get_running_loop(),
    )
    secrets = _argument_secrets(arguments)
    try:
        result = await asyncio.to_thread(
            DenoSandboxExecutor(timeout=timeout_seconds).execute_export,
            tenant_id=principal.tenant_name,
            source=content["function_code"],
            export_name=export_name,
            args=arguments,
            param_names=param_names,
            network_allowlist=(),
            host_bridge=bridge,
        )
        receipt.status = "succeeded" if result.success else "failed"
        if result.success:
            receipt.result_preview = _preview(redact_known_secrets(result.result, secrets), 8192)
        else:
            receipt.error = redact_text(
                cast(str, redact_known_secrets(result.error or "Preview failed", secrets)), max_chars=2048
            )
    except SandboxWorkerTimeoutError:
        receipt.status, receipt.error = "failed", "The preview exceeded its execution time limit"
    receipt.completed_at = utc_now_aware()
    return await _complete_preview(draft_id=draft_id, request_id=request_id, content=content, receipt=receipt)


async def _claim_preview(
    *,
    draft_id: str,
    principal: AuthenticatedPrincipal,
    request_id: UUID,
    permission_review_fingerprint: str,
    arguments: dict[str, Any],
    timeout_seconds: int,
    content: dict[str, Any],
    request_hash: str,
    session: "AsyncSession | None" = None,
) -> tuple[ToolDraftPreviewReceipt, bool]:
    """Claim the draft for a running preview; ``True`` when ``request_id`` already has a receipt to return."""
    db = await get_database()
    async with write_scope(db, session) as write_session:
        draft = await lock_catalog_draft(write_session, draft_id, "tool", content)
        part = await write_session.scalar(
            select(ConversationPart).where(
                ConversationPart.id == _receipt_id(draft_id, request_id),
                ConversationPart.conversation_id == draft.conversation_id,
            )
        )
        if part is not None:
            previous = _receipt(part, draft_id)
            if previous.request_sha256 != request_hash:
                raise CatalogDraftError(
                    "This preview request identifier was already used with different arguments or code"
                )
            if previous.status == "running" and utc_now_aware() > previous.started_at + timedelta(seconds=60):
                previous.status, previous.error = "interrupted", "This preview was interrupted. Start a new preview."
                previous.completed_at = utc_now_aware()
                current = draft.state.get("preview")
                await _store(
                    write_session,
                    draft,
                    previous,
                    latest=current is not None and current.get("request_id") == str(request_id),
                )
            return previous, True
        if draft.state.get("created"):
            raise CatalogDraftError("Preview the draft before registering it")
        previous = draft.state.get("preview")
        if previous is not None:
            previous = ToolDraftPreviewReceipt.model_validate(previous)
            if (
                previous.status == "running"
                and previous.permission_review_fingerprint == permission_review_fingerprint
                and utc_now_aware() < previous.started_at + timedelta(seconds=60)
            ):
                raise CatalogDraftError("A preview is already running for this draft")
        if previous is not None:
            await ConversationService.add_system_event_part(
                conversation_id=cast(str, draft.conversation_id),
                part_id=_receipt_id(draft_id, previous.request_id),
                content=previous.model_dump_json(),
                extra_metadata={"ui_hidden": True, "show_in_history": False, "tool_draft_preview": draft_id},
                session=write_session,
            )
        receipt = ToolDraftPreviewReceipt(
            content_hash=canonical_json_hash(content),
            request_id=request_id,
            draft_id=draft_id,
            actor_user_id=principal.user_id,
            permission_review_fingerprint=permission_review_fingerprint,
            request_sha256=request_hash,
            status="running",
            started_at=utc_now_aware(),
            timeout_seconds=timeout_seconds,
            arguments_preview=_preview(arguments, 4096),
        )
        await _store(write_session, draft, receipt, latest=True)
    return receipt, False


async def _complete_preview(
    *,
    draft_id: str,
    request_id: UUID,
    content: dict[str, Any],
    receipt: ToolDraftPreviewReceipt,
    session: "AsyncSession | None" = None,
) -> ToolDraftPreviewReceipt:
    """Retain a finished preview's receipt, unless its claim was settled or superseded meanwhile."""
    db = await get_database()
    async with write_scope(db, session) as write_session:
        draft = await write_session.scalar(
            select(ArtifactInstance).where(ArtifactInstance.id == draft_id).with_for_update()
        )
        if draft is None:
            raise CatalogDraftError("The catalog draft no longer exists")
        part = await write_session.scalar(
            select(ConversationPart).where(
                ConversationPart.id == _receipt_id(draft_id, request_id),
                ConversationPart.conversation_id == draft.conversation_id,
            )
        )
        if part is None:
            raise CatalogDraftError("The preview claim is no longer available")
        claimed = _receipt(part, draft_id)
        if claimed.status != "running":
            return claimed
        latest = draft.state.get("preview")
        is_latest = latest is not None and latest.get("request_id") == str(request_id)
        if cast(dict[str, Any], draft.content) != content or draft.state.get("discarded") or not is_latest:
            receipt.status, receipt.error = "superseded", "The draft changed while this preview was running"
        await _store(write_session, draft, receipt, latest=is_latest)
    return receipt
