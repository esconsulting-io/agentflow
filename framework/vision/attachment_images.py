"""Uploaded images in model input: a durable reference part, resolved to pixels for each model request.

A user turn carries each ready image attachment as an ``attachment_image`` reference part beside its text. The
reference is what the live turn, the persisted turn input and every rebuilt history hold, so an uploaded image stays
visible on later turns until history compaction drops its turn; pixels never enter durable history.

``resolve_attachment_images`` turns every reference in an outgoing request into the provider ``image_url`` part, or
into an explicit text part. Images are re-encoded once to the provider-independent normalized size
(``framework.image_formats``), so a replayed image has the same bytes on every request and stays inside the cached
prompt prefix. Each request carries at most its provider's image budget, newest first; older images are named with
a ``view_file`` pointer instead of being sent. Readability follows the attachment read rule ``view_file`` uses
(``framework.attachments.resolve.readable_attachment_ids``).

Compaction lists the images of the turns it summarizes on the checkpoint (``render_summarized_images``) so the model
can reload one with ``view_file`` after its turn has left history.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy.exc import SQLAlchemyError

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.attachments import ingestion as attachment_ingestion, resolve as attachment_resolve
from framework.attachments.policy import MAX_ATTACHMENT_FILE_COUNT, validate_attachment_file_id
from framework.context.tool_context import get_tenant_id
from framework.database.connection import tenant_session_scope
from framework.document_parsing.native_parser import read_native_document
from framework.image_formats import MAX_IMAGE_SIZE, PROVIDER_IMAGE_BUDGETS, ProviderImageBudget
from framework.llm.model_registry import get_model_provider, supports_vision
from framework.logging.enhanced_logger import get_logger
from framework.services import s3_service
from framework.utils.async_tasks import bounded_gather
from framework.vision.content_parts import ATTACHMENT_IMAGE_PART_TYPE
from framework.vision.message_formatter import is_ready_vision_file

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

ImageDetail = Literal["low", "high", "auto"]
_IMAGE_DETAILS: frozenset[str] = frozenset({"low", "high", "auto"})

# Token budget charged for one image reference before its pixels are loaded: the most any provider charges for one
# normalized image (Anthropic scales an image to about 1.15 megapixels, about 1,600 tokens; OpenAI high detail tops
# out near 1,100 and Gemini near 1,000). History sizing therefore never undercounts an image.
IMAGE_TOKEN_ESTIMATE = 1_600

# Normalized images kept in process, keyed by the stored original's checksum, so the requests of one turn and the
# following turns do not download, decode and re-encode the same image again. Normalized images are at most
# 3.7 MB of base64 and usually a few hundred KB, so this holds dozens of images.
_ENCODED_CACHE_MAX_BYTES = 64 * 1024 * 1024
_LOAD_ERRORS = (OSError, RuntimeError, SQLAlchemyError, BotoCoreError, ClientError)
_LOAD_ATTEMPTS = 2


@dataclass(frozen=True, slots=True)
class AttachmentImageRef:
    """One image attachment referenced from a user turn."""

    file_id: str
    filename: str
    detail: ImageDetail

    @classmethod
    def from_part(cls, part: Mapping[str, Any]) -> AttachmentImageRef:
        if set(part) != {"type", "file_id", "filename", "detail"} or part["type"] != ATTACHMENT_IMAGE_PART_TYPE:
            raise ValueError("attachment_image part must carry exactly type, file_id, filename and detail")
        filename = part["filename"]
        detail = part["detail"]
        if not isinstance(filename, str) or not filename:
            raise ValueError("attachment_image filename must be a non-empty string")
        if detail not in _IMAGE_DETAILS:
            raise ValueError("attachment_image detail must be low, high or auto")
        return cls(validate_attachment_file_id(part["file_id"]), filename, detail)

    def as_part(self) -> dict[str, str]:
        return {
            "type": ATTACHMENT_IMAGE_PART_TYPE,
            "file_id": self.file_id,
            "filename": self.filename,
            "detail": self.detail,
        }

    @property
    def label(self) -> str:
        return f"{json.dumps(self.filename, ensure_ascii=False)} (attachment {self.file_id})"


class ImageUnavailable(Exception):
    """An image whose pixels cannot be supplied; ``note`` is the model-facing text that replaces it."""

    def __init__(self, note: str, *, reason: str) -> None:
        super().__init__(reason)
        self.note = note
        self.reason = reason


def attachment_image_part(file_id: str, filename: str, detail: ImageDetail) -> dict[str, str]:
    """The reference part for one ready image attachment; ``detail`` "auto" chooses from the image's size."""
    return AttachmentImageRef(validate_attachment_file_id(file_id), filename, detail).as_part()


def is_attachment_image_part(part: Any) -> bool:
    return isinstance(part, Mapping) and part.get("type") == ATTACHMENT_IMAGE_PART_TYPE


def _parsed_ref(part: Mapping[str, Any]) -> AttachmentImageRef | None:
    """The reference a stored part names, or None for a malformed part (logged; it never stops a request)."""
    try:
        return AttachmentImageRef.from_part(part)
    except (ValueError, TypeError, KeyError):
        logger.warning(
            "Malformed attachment image reference in history",
            event="attachment_image.malformed_reference",
            data={"keys": sorted(str(key) for key in part)},
        )
        return None


def content_image_refs(content: Any) -> list[AttachmentImageRef]:
    """The well-formed image references in one message content, in order."""
    if not isinstance(content, list):
        return []
    return [ref for part in content if is_attachment_image_part(part) and (ref := _parsed_ref(part)) is not None]


def attachment_image_parts(content: Any) -> list[dict[str, Any]]:
    """The image reference parts of one message content, as stored."""
    return [dict(part) for part in content if is_attachment_image_part(part)] if isinstance(content, list) else []


def count_attachment_images(messages: Iterable[Mapping[str, Any]]) -> int:
    return sum(len(attachment_image_parts(message.get("content"))) for message in messages)


def without_attachment_images(message: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of ``message`` without its image references, for counting the rest with a tokenizer."""
    content = message.get("content")
    if not isinstance(content, list):
        return dict(message)
    return {**message, "content": [part for part in content if not is_attachment_image_part(part)]}


def image_placeholder_text(part: Mapping[str, Any]) -> str | None:
    """Text standing in for an image part where only text is read (summaries); None for other parts."""
    if is_attachment_image_part(part):
        ref = _parsed_ref(part)
        return f"[image {ref.label}]" if ref is not None else "[image]"
    if part.get("type") in {"image_url", "input_image"}:
        return "[image]"
    return None


def _text_part(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


_DO_NOT_DESCRIBE = "Do not describe or guess its contents."


def _cannot_view_part(ref: AttachmentImageRef) -> dict[str, str]:
    return _text_part(
        f"Image {ref.label} is attached here, but the active model cannot view images, so it was not supplied. "
        f"{_DO_NOT_DESCRIBE} If it matters, tell the user you cannot see it."
    )


def _over_budget_part(ref: AttachmentImageRef) -> dict[str, str]:
    return _text_part(
        f"Image {ref.label} is not re-sent in this request: newer images already fill the model's per-request image "
        f"limit. {_DO_NOT_DESCRIBE} If you need it, view it with view_file(source={ref.file_id})."
    )


_MALFORMED_PART = _text_part(
    "An image reference in this message is malformed, so the image was not supplied. "
    "Do not describe or guess its contents."
)


def _deleted(ref: AttachmentImageRef) -> ImageUnavailable:
    return ImageUnavailable(
        f"Image {ref.label} was deleted, so it cannot be shown. {_DO_NOT_DESCRIBE} "
        "If it matters, tell the user it is no longer available.",
        reason="deleted",
    )


def _temporarily_unavailable(ref: AttachmentImageRef) -> ImageUnavailable:
    return ImageUnavailable(
        f"Image {ref.label} is temporarily unavailable: its storage could not be reached. {_DO_NOT_DESCRIBE} "
        f"If you need it, retry with view_file(source={ref.file_id}).",
        reason="temporarily_unavailable",
    )


def _not_supplied(ref: AttachmentImageRef, reason: str, *, code: str) -> ImageUnavailable:
    return ImageUnavailable(
        f"Image {ref.label} could not be supplied: {reason}. {_DO_NOT_DESCRIBE} "
        "If it matters, tell the user it is unavailable.",
        reason=code,
    )


@dataclass(frozen=True, slots=True)
class _Normalized:
    data_url: str
    auto_detail: str


class _NormalizedImageCache:
    """Byte-bounded LRU of normalized images keyed by tenant, storage key and the original's checksum."""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._bytes = 0
        self._entries: OrderedDict[tuple[str, str, str], _Normalized] = OrderedDict()

    def get(self, key: tuple[str, str, str]) -> _Normalized | None:
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
        return entry

    def put(self, key: tuple[str, str, str], entry: _Normalized) -> None:
        size = len(entry.data_url)
        if size > self._max_bytes or key in self._entries:
            return
        while self._bytes + size > self._max_bytes:
            _, evicted = self._entries.popitem(last=False)
            self._bytes -= len(evicted.data_url)
        self._entries[key] = entry
        self._bytes += size

    def clear(self) -> None:
        self._entries.clear()
        self._bytes = 0


_normalized_images = _NormalizedImageCache(_ENCODED_CACHE_MAX_BYTES)


async def _normalize_download(path: str) -> tuple[_Normalized, str]:
    """Validate and normalize a downloaded original; return it with the original's SHA-256. The download is removed."""
    try:
        data_url, metadata = await read_native_document("image_normalize", path)
        sha256, auto_detail = metadata.get("sha256"), metadata.get("auto_detail")
        if (
            not isinstance(sha256, str)
            or len(sha256) != 64
            or any(char not in "0123456789abcdef" for char in sha256)
            or auto_detail not in ("low", "high")
            or not data_url.startswith(("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,"))
        ):
            raise ValueError("Image parser returned invalid normalization metadata")
    finally:
        await asyncio.to_thread(Path(path).unlink)
    return _Normalized(data_url, auto_detail), sha256


async def _with_one_retry(operation: Any, *, event: str, data: dict[str, Any]) -> Any:
    """Run ``operation`` and retry a storage or database error once; the second failure propagates."""
    for attempt in range(1, _LOAD_ATTEMPTS + 1):
        try:
            return await operation()
        except _LOAD_ERRORS:
            logger.warning(
                "Attachment image load failed", event=event, data={**data, "attempt": attempt}, exc_info=True
            )
            if attempt == _LOAD_ATTEMPTS:
                raise
    raise AssertionError("unreachable")


async def _metadata_by_file_id(
    file_ids: Sequence[str], *, session: AsyncSession | None = None
) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    async with tenant_session_scope(session) as scoped:
        for start in range(0, len(file_ids), MAX_ATTACHMENT_FILE_COUNT):
            found.update(
                await attachment_ingestion.get_attachment_metadata_by_ids(
                    list(file_ids[start : start + MAX_ATTACHMENT_FILE_COUNT]), session=scoped
                )
            )
    return found


async def _load_image(ref: AttachmentImageRef, metadata: dict[str, Any], *, tenant: str) -> _Normalized:
    if not is_ready_vision_file({"metadata": metadata}):
        raise _not_supplied(ref, "it is not a ready image attachment", code="not_ready")
    file_size = metadata.get("file_size")
    if isinstance(file_size, int) and file_size > MAX_IMAGE_SIZE:
        raise _not_supplied(ref, f"it is larger than the {MAX_IMAGE_SIZE:,}-byte upload limit", code="too_large")
    s3_key = metadata.get("s3_key")
    if not isinstance(s3_key, str) or not s3_key:
        raise _not_supplied(ref, "its original is not retained", code="original_missing")
    content_hash = metadata.get("content_hash")
    if isinstance(content_hash, str):
        cached = _normalized_images.get((tenant, s3_key, content_hash))
        if cached is not None:
            return cached

    storage = s3_service.get_s3_service(tenant)
    try:
        path = await _with_one_retry(
            lambda: storage.download_file(s3_key),
            event="attachment_image.download_failed",
            data={"file_id": ref.file_id},
        )
    except _LOAD_ERRORS as exc:
        raise _temporarily_unavailable(ref) from exc
    try:
        normalized, sha256 = await _normalize_download(path)
    except ValueError as exc:
        raise _not_supplied(ref, "it is malformed or exceeds the vision pixel limits", code="invalid_pixels") from exc
    except OSError as exc:
        raise _temporarily_unavailable(ref) from exc
    if content_hash is None:
        await attachment_ingestion.record_attachment_content_hash(ref.file_id, sha256)
    elif content_hash != sha256:
        raise _not_supplied(ref, "its stored original does not match its recorded checksum", code="checksum")
    _normalized_images.put((tenant, s3_key, sha256), normalized)
    return normalized


def _image_budget(model: str) -> ProviderImageBudget:
    provider = get_model_provider(model)
    budget = PROVIDER_IMAGE_BUDGETS.get(provider)
    if budget is None:
        raise ValueError(f"No image budget is defined for vision provider {provider!r}")
    return budget


async def _resolve_refs_newest_first(refs: list[AttachmentImageRef], *, model: str) -> dict[str, dict[str, Any]]:
    """The part that replaces each referenced file, keyed by file id; ``refs`` are unique and newest first."""
    budget = _image_budget(model)
    tenant = get_tenant_id()
    if not tenant:
        raise ValueError("Tenant context is required to load attachment images")
    candidates = refs[: budget.max_images]
    parts: dict[str, dict[str, Any]] = {ref.file_id: _over_budget_part(ref) for ref in refs[budget.max_images :]}

    try:
        metadata = await _with_one_retry(
            lambda: _metadata_by_file_id([ref.file_id for ref in candidates]),
            event="attachment_image.metadata_failed",
            data={"count": len(candidates)},
        )
        readable = await attachment_resolve.readable_attachment_ids(metadata)
    except _LOAD_ERRORS:
        return {**parts, **{ref.file_id: _text_part(_temporarily_unavailable(ref).note) for ref in candidates}}

    async def _load(ref: AttachmentImageRef) -> _Normalized | ImageUnavailable:
        found = metadata.get(ref.file_id)
        if found is None:
            return _deleted(ref)
        if ref.file_id not in readable:
            return _not_supplied(ref, "the current user cannot read this attachment", code="access_denied")
        try:
            return await _load_image(ref, found, tenant=tenant)
        except ImageUnavailable as exc:
            return exc

    loaded = await bounded_gather(*(_load(ref) for ref in candidates), max_concurrent=DEFAULT_CONCURRENCY_LIMIT)
    spent = 0
    for ref, outcome in zip(candidates, loaded, strict=True):
        if isinstance(outcome, ImageUnavailable):
            logger.warning(
                "Attachment image not supplied to the model",
                event="attachment_image.unavailable",
                data={"file_id": ref.file_id, "reason": outcome.reason},
            )
            parts[ref.file_id] = _text_part(outcome.note)
            continue
        if spent + len(outcome.data_url) > budget.max_encoded_bytes:
            parts[ref.file_id] = _over_budget_part(ref)
            continue
        spent += len(outcome.data_url)
        detail = outcome.auto_detail if ref.detail == "auto" else ref.detail
        parts[ref.file_id] = {"type": "image_url", "image_url": {"url": outcome.data_url, "detail": detail}}
    return parts


def _shown_later_part(ref: AttachmentImageRef) -> dict[str, str]:
    return _text_part(f"Image {ref.label} is attached again later in this conversation and shown there.")


async def resolve_attachment_images(messages: list[dict[str, Any]], *, model: str) -> list[dict[str, Any]]:
    """Replace every image reference with pixels for ``model``, or with an explicit text part.

    Each file's pixels are sent once, at its newest occurrence; an earlier occurrence of the same file says it is
    shown later. The newest files within the provider's budget are sent; an older file, one the caller cannot read,
    a deleted or temporarily unreachable one, and a malformed reference each become a text note. A model that cannot
    view images gets a note for each. Returns ``messages`` itself when it holds no reference.
    """
    if not any(attachment_image_parts(message.get("content")) for message in messages):
        return messages
    newest_first: dict[str, AttachmentImageRef] = {}
    newest_position: dict[str, tuple[int, int]] = {}
    for message_index in reversed(range(len(messages))):
        content = messages[message_index].get("content")
        if not isinstance(content, list):
            continue
        for part_index in reversed(range(len(content))):
            part = content[part_index]
            ref = _parsed_ref(part) if is_attachment_image_part(part) else None
            if ref is not None and ref.file_id not in newest_first:
                newest_first[ref.file_id] = ref
                newest_position[ref.file_id] = (message_index, part_index)
    if not supports_vision(model):
        by_file_id = {file_id: _cannot_view_part(ref) for file_id, ref in newest_first.items()}
    else:
        by_file_id = await _resolve_refs_newest_first(list(newest_first.values()), model=model)
    _remember_references({newest_first[file_id]: part for file_id, part in by_file_id.items()})

    def _resolve(message_index: int, part_index: int, part: Any) -> Any:
        if not is_attachment_image_part(part):
            return part
        ref = _parsed_ref(part)
        if ref is None:
            return _MALFORMED_PART
        resolved = by_file_id[ref.file_id]
        if resolved["type"] == "image_url" and newest_position[ref.file_id] != (message_index, part_index):
            return _shown_later_part(ref)
        return resolved

    return [
        {
            **message,
            "content": [
                _resolve(message_index, part_index, part) for part_index, part in enumerate(message["content"])
            ],
        }
        if attachment_image_parts(message.get("content"))
        else message
        for message_index, message in enumerate(messages)
    ]


# Image parts this execution context resolved, keyed by the SHA-256 of their data URL, so a record of the request
# (request snapshots) can name the attachment instead of carrying its pixels.
_references_by_url_digest: ContextVar[Mapping[str, dict[str, str]]] = ContextVar(
    "attachment_image_references_by_url_digest", default=MappingProxyType({})
)


def _url_digest(url: str) -> str:
    return hashlib.sha256(url.encode("ascii")).hexdigest()


def _remember_references(resolved: Mapping[AttachmentImageRef, dict[str, Any]]) -> None:
    known = dict(_references_by_url_digest.get())
    for ref, part in resolved.items():
        if part["type"] == "image_url":
            known[_url_digest(part["image_url"]["url"])] = ref.as_part()
    _references_by_url_digest.set(MappingProxyType(known))


def image_references_digest() -> bytes:
    """SHA-256 of the attachment references this context resolved: the only context ``image_parts_as_references`` reads.

    Two calls of ``image_parts_as_references`` on equal values return equal results whenever this digest is equal, so
    a cache of its output keys on the digest together with the input.
    """
    known = _references_by_url_digest.get()
    return hashlib.sha256(
        json.dumps(sorted(known.items()), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    ).digest()


def _data_url(part: Mapping[str, Any]) -> str | None:
    image_url = part.get("image_url")
    url = image_url.get("url") if isinstance(image_url, Mapping) else image_url
    return url if isinstance(url, str) and url.startswith("data:") else None


def image_parts_as_references(value: Any) -> Any:
    """``value`` with every inline image replaced by its attachment reference, for records of a request.

    An image this context resolved from an attachment becomes that ``attachment_image`` reference, exactly as history
    stores it. Any other inline image (a rendered page, an artifact capture) becomes
    ``{"type": "image_omitted", "sha256", "media_type"}``; a bare ``data:image/...`` string becomes
    ``"[image sha256=...]"``. Pixels are never kept.
    """
    if isinstance(value, Mapping):
        url = _data_url(value) if value.get("type") in ("image_url", "input_image") else None
        source = value.get("source")
        if (
            value.get("type") == "image"
            and isinstance(source, Mapping)
            and source.get("type") == "base64"
            and isinstance(source.get("media_type"), str)
            and isinstance(source.get("data"), str)
        ):
            url = f"data:{source['media_type']};base64,{source['data']}"
        image = value.get("image")
        if isinstance(image, Mapping) and isinstance(image.get("source"), Mapping):
            data = image["source"].get("bytes")
            if isinstance(image.get("format"), str) and isinstance(data, str):
                url = f"data:image/{image['format']};base64,{data}"
        if url is not None:
            digest = _url_digest(url)
            reference = _references_by_url_digest.get().get(digest)
            if reference is not None:
                return dict(reference)
            return {
                "type": "image_omitted",
                "sha256": digest,
                "media_type": url[len("data:") :].split(",", 1)[0].split(";", 1)[0],
            }
        return {key: image_parts_as_references(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [image_parts_as_references(item) for item in value]
    if isinstance(value, str) and value.startswith("data:image/"):
        return f"[image sha256={_url_digest(value)}]"
    return value


def render_summarized_images(images: Sequence[Mapping[str, str]]) -> str:
    """The note that names images whose turns compaction summarized, so the model can reload them with view_file."""
    lines = [
        f"- {json.dumps(image['filename'], ensure_ascii=False)}: view_file(source={image['file_id']})"
        for image in images
    ]
    return "Images attached in the summarized turns are no longer shown. View one again with view_file:\n" + "\n".join(
        lines
    )


__all__ = [
    "IMAGE_TOKEN_ESTIMATE",
    "AttachmentImageRef",
    "ImageDetail",
    "attachment_image_part",
    "attachment_image_parts",
    "content_image_refs",
    "count_attachment_images",
    "image_parts_as_references",
    "image_references_digest",
    "image_placeholder_text",
    "is_attachment_image_part",
    "render_summarized_images",
    "resolve_attachment_images",
    "without_attachment_images",
]
