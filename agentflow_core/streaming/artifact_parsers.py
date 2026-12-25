"""
Artifact parsers for converting XML content to structured data.

Uses generic XML-to-dict parsing for all artifact types.

``ARTIFACT_TYPES`` and ``STREAMING_ARTIFACT_TYPES`` are derived from the
framework artifact defaults (and any cache-ref tools that have registered
themselves into the defaults list). Use the ``get_*`` helpers to access them
lazily so import ordering does not matter.
"""

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Iterator
import json
import re
import time
from typing import TYPE_CHECKING, Any, TypeVar, cast
from xml.parsers.expat import ExpatError

import asyncpg
import jiter
import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
import xmltodict

from agentflow_core.artifacts.data_views import _NUMBER_SPEC_KEYS, _literal_number, _tag_attributes
from agentflow_core.artifacts.defaults import get_artifact_default, load_artifact_defaults
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contributed_resources import contributed_resources
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()


# Bounded LRU caps memory growth at MAX_TENANT_CACHE_ENTRIES distinct tenants.
MAX_TENANT_CACHE_ENTRIES = 512
TENANT_ARTIFACT_TYPES_REFRESH_TTL_SECONDS = 60.0
TENANT_ARTIFACT_TYPES_PRIME_TIMEOUT_SECONDS = 1.0

_T = TypeVar("_T")


class ArtifactVocabulary:
    """Owns every cache of the artifact-type vocabulary, so one invalidation path drops them together.

    - ``defaults``: the code-default ``{name: supports_streaming}`` map, built lazily on first read. Same across
      tenants, so no tenant key.
    - ``tenants``: the per-tenant overlay ``{name: supports_streaming}`` with the time it was read, primed
      asynchronously by ``refresh_tenant_artifact_types`` at request start. One entry gives both the full set and the
      streaming subset. Sync callers (streaming middleware) read whichever entry matches ``resolved_tenant_name()``
      and fall back to the defaults until the tenant is primed. Bounded LRU at ``MAX_TENANT_CACHE_ENTRIES``.
    - ``refresh_locks``: per-tenant locks so concurrent refreshes of one tenant do not double-query the DB.
    - derived values (the middleware's buffered tag set and tag-opener pattern) keyed by vocabulary (tenant, or None
      for the defaults); dropped whenever that tenant's overlay changes or is evicted.

    Every mutation is synchronous on the event loop; there is no await between a read and the write it guards.
    """

    __slots__ = ("_derived", "defaults", "refresh_locks", "tenants")

    def __init__(self) -> None:
        self.defaults: dict[str, bool] | None = None
        self.tenants: OrderedDict[str, tuple[dict[str, bool], float]] = OrderedDict()
        self.refresh_locks: dict[str, asyncio.Lock] = {}
        self._derived: dict[tuple[str, str | None], object] = {}

    def derived(self, name: str, tenant: str | None, build: Callable[[], _T]) -> _T:
        """The value ``build`` derives from ``tenant``'s vocabulary, built once until that vocabulary changes."""
        key = (name, tenant)
        if key not in self._derived:
            self._derived[key] = build()
        return cast(_T, self._derived[key])

    def store_tenant(self, tenant_id: str, types: dict[str, bool]) -> None:
        """Insert or refresh a tenant's overlay as most recently used; evicted tenants lose everything derived."""
        if tenant_id in self.tenants:
            self.tenants.move_to_end(tenant_id)
        self.tenants[tenant_id] = (types, time.monotonic())
        self._drop_derived(tenant_id)
        while len(self.tenants) > MAX_TENANT_CACHE_ENTRIES:
            evicted, _ = self.tenants.popitem(last=False)
            self._drop_derived(evicted)
            self.refresh_locks.pop(evicted, None)

    def drop_tenant(self, tenant_id: str) -> None:
        self.tenants.pop(tenant_id, None)
        self._drop_derived(tenant_id)

    def clear(self) -> None:
        self.defaults = None
        self.tenants.clear()
        self.refresh_locks.clear()
        self._derived.clear()

    def _drop_derived(self, tenant: str) -> None:
        for key in [key for key in self._derived if key[1] == tenant]:
            del self._derived[key]


artifact_vocabulary = ArtifactVocabulary()


def _load_defaults() -> dict[str, bool]:
    if artifact_vocabulary.defaults is None:
        artifact_vocabulary.defaults = {d.name: d.supports_streaming for d in load_artifact_defaults()}
    return artifact_vocabulary.defaults


def primed_artifact_tenant() -> str | None:
    """Unprimed streams use the global vocabulary until their tenant overlay arrives."""
    tenant = resolved_tenant_name()
    return tenant if tenant in artifact_vocabulary.tenants else None


def _merged_types(streaming_only: bool) -> set[str]:
    """Return default + current-tenant artifact names, filtered by streaming flag."""
    defaults = _load_defaults()
    tenant_id = resolved_tenant_name()
    cache_entry = artifact_vocabulary.tenants.get(tenant_id) if tenant_id else None
    tenant_types = cache_entry[0] if cache_entry else None
    merged = {**defaults, **tenant_types} if tenant_types else defaults
    if streaming_only:
        return {name for name, streaming in merged.items() if streaming}
    return set(merged.keys())


def get_artifact_types() -> set[str]:
    """All artifact type names known to the framework + current tenant."""
    return _merged_types(streaming_only=False)


def get_streaming_artifact_types() -> set[str]:
    """Artifact types that emit partial markers during streaming."""
    return _merged_types(streaming_only=True)


async def refresh_tenant_artifact_types(tenant_id: str, *, session: "AsyncSession | None" = None) -> None:
    """Query the DB for ``tenant_id``'s artifact rows and prime the cache.

    Per-tenant lock guards against concurrent siblings double-querying the DB.
    Bounded LRU caps memory growth at ``MAX_TENANT_CACHE_ENTRIES``. Defaults
    stay available even if this fails — sync callers fall back to them.
    """
    if resolved_tenant_name() != tenant_id:
        raise ValueError("Artifact cache refresh requires the matching database tenant")
    lock = artifact_vocabulary.refresh_locks.setdefault(tenant_id, asyncio.Lock())
    async with lock:
        async with session_scope(await get_database(), session) as scoped:
            result = await scoped.execute(
                sa.text("SELECT name, supports_streaming FROM artifacts WHERE archived_at IS NULL")
            )
            rows = result.all()

        artifact_vocabulary.store_tenant(tenant_id, {row.name: bool(row.supports_streaming) for row in rows})


async def _refresh_tenant_artifact_types_best_effort(tenant_id: str) -> None:
    try:
        async with asyncio.timeout(TENANT_ARTIFACT_TYPES_PRIME_TIMEOUT_SECONDS):
            await refresh_tenant_artifact_types(tenant_id)
    except (TimeoutError, RuntimeError, OSError, asyncpg.PostgresError, SQLAlchemyError) as exc:
        logger.warning(
            "Failed to prime artifact-type cache for tenant",
            event="artifact.type_cache.prime_failed",
            data={"tenant_id": tenant_id, **exception_log_data(exc)},
        )


async def prime_tenant_artifact_types_best_effort(tenant_id: str) -> None:
    """Warm tenant artifact tags without making request execution depend on it.

    Expected DB/config/connectivity failures and owner timeouts degrade to code
    defaults. Caller cancellation and programming errors remain visible on the
    cold path; stale refreshes run in the background and report through the
    background-task owner.
    """
    cache_entry = artifact_vocabulary.tenants.get(tenant_id)
    if cache_entry is not None:
        artifact_vocabulary.tenants.move_to_end(tenant_id)
        if time.monotonic() - cache_entry[1] > TENANT_ARTIFACT_TYPES_REFRESH_TTL_SECONDS:
            fire_and_forget(
                _refresh_tenant_artifact_types_best_effort(tenant_id),
                description="tenant artifact type cache refresh",
            )
        return
    await _refresh_tenant_artifact_types_best_effort(tenant_id)


def invalidate_tenant_artifact_type_cache(tenant_id: str) -> None:
    """Drop a tenant's cache. Call from /artifact-types CRUD so the next
    request re-primes from DB."""
    artifact_vocabulary.drop_tenant(tenant_id)


def invalidate_artifact_type_caches() -> None:
    """Clear EVERY cache (defaults + all tenants). For dynamic registration + tests."""
    artifact_vocabulary.clear()


# Core UI component tags that need buffering but NOT database storage.
# Adding a tag here means the middleware:
#   1. Holds back partial fragments (`<carouse`) so they never leak as raw text.
#   2. For open/close tags, buffers content until the closing tag arrives.
#   3. For self-closing tags (also listed in SELF_CLOSING_TAGS), emits the
#      complete `<tag .../>` atomically — SELF_CLOSING_PATTERN runs first.
# Extension-owned tags are added at runtime through
# ``register_streaming_tags``. Core stays unaware of the concrete
# renderer vocabulary.
INLINE_VISUAL_ARTIFACT_TYPES = frozenset(
    {
        "table",
        "metric",
        "chart",
        "sparkline",
        "timeline",
        "map",
        "quiz",
        "kpi_card",
        "word_cloud",
        "youtube_video",
    }
)

UI_COMPONENT_TAGS: set[str] = {
    "highlight",
    "code",
    "json",
    "badge",
    "cta",
    "cite",
    "task_list",
    "mention",
    "carousel",
    "split",
    "gallery",
}

# Core UI component tags that should stream through raw text immediately.
UNBUFFERED_UI_COMPONENT_TAGS: set[str] = set()

SELF_CLOSING_TAGS: set[str] = {
    "badge",
    "cite",
    "mention",
}


def get_all_buffered_tags() -> set[str]:
    """Return artifact tags and all buffered core/extension UI tags."""

    extension_buffered: set[str] = set()
    extension_unbuffered: set[str] = set()
    for contribution in contributed_resources.streaming_tags():
        extension_buffered.update(contribution.buffered_tags)
        extension_unbuffered.update(contribution.unbuffered_tags)

    artifact_types = get_artifact_types()
    # Startup rejects code-owned collisions; keep this request-time check for
    # tenant-scoped artifact types so invalid contracts remain visible.
    collisions = sorted(
        (artifact_types | UI_COMPONENT_TAGS | UNBUFFERED_UI_COMPONENT_TAGS)
        & (extension_buffered | extension_unbuffered)
    )
    if collisions:
        raise ValueError(f"Extension streaming tags collide with reserved tags: {collisions}")
    return (artifact_types | UI_COMPONENT_TAGS | extension_buffered) - (
        UNBUFFERED_UI_COMPONENT_TAGS | extension_unbuffered
    )


def get_all_unbuffered_tags() -> set[str]:
    """Return core and extension UI tags that stream through unbuffered."""

    unbuffered = set(UNBUFFERED_UI_COMPONENT_TAGS)
    for contribution in contributed_resources.streaming_tags():
        unbuffered.update(contribution.unbuffered_tags)
    return unbuffered


_XML_TAG_START_RE = re.compile(r"<!\[CDATA\[|<!--|<\?|<!|</?([A-Za-z_][A-Za-z0-9_.:-]*)")
_XML_FIELD_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_XML_ATTRIBUTE_NAME_RE = re.compile(r"[A-Za-z_][\w.:-]*")
_XML_LITERAL_TERMINATORS = {"<![CDATA[": "]]>", "<!--": "-->", "<?": "?>"}


def _iter_xml_tags(
    content: str, *, start: int = 0, include_self_closing: bool = False
) -> Iterator[tuple[str, bool, int, int]]:
    """Frame tags once, keeping quoted values and literal blocks opaque."""
    position = start
    while match := _XML_TAG_START_RE.search(content, position):
        marker = match.group(0)
        terminator = _XML_LITERAL_TERMINATORS.get(marker)
        if terminator is not None:
            end = content.find(terminator, match.end())
            if end < 0:
                return
            position = end + len(terminator)
            continue

        name = match.group(1)
        declaration = name is None
        quote = None
        subset_depth = 0
        index = match.end()
        while index < len(content):
            char = content[index]
            if quote is not None:
                if char == quote:
                    quote = None
            elif char in ("'", '"'):
                quote = char
            elif declaration and char == "[":
                subset_depth += 1
            elif declaration and char == "]":
                subset_depth = max(0, subset_depth - 1)
            elif (char == ">" and not subset_depth) or (char == "<" and not declaration):
                break
            index += 1
        if index == len(content):
            return
        if content[index] == "<":
            # Resume at the next opener, never rescan this malformed suffix.
            position = index
            continue
        position = index + 1
        if name is None:
            continue
        closing = content[match.start() + 1] == "/"
        suffix = content[match.end() : index]
        if closing:
            if suffix:
                continue
        else:
            self_closing = suffix.rstrip().endswith("/")
            if self_closing and not include_self_closing:
                continue
            attributes = suffix.rstrip()[:-1] if self_closing else suffix
            if attributes and not attributes[0].isspace():
                continue
        yield name, closing, match.start(), position


def _find_xml_opening_tag(
    artifact_type: str, xml_content: str, *, include_self_closing: bool = False
) -> tuple[int, int] | None:
    expected_name = artifact_type.lower()
    for name, closing, start, end in _iter_xml_tags(xml_content, include_self_closing=include_self_closing):
        if not closing and name.lower() == expected_name:
            return start, end
    return None


def _xml_opening_attributes(artifact_type: str, xml_content: str) -> dict[str, str]:
    opening = _find_xml_opening_tag(artifact_type, xml_content)
    if opening is None:
        return {}
    start, end = opening
    attributes = xml_content[start + 1 + len(artifact_type) : end - 1]
    result: dict[str, str] = {}
    position = 0
    while position < len(attributes):
        if not attributes[position].isspace():
            return {}
        position += 1
        if position == len(attributes) or attributes[position].isspace():
            continue
        name = _XML_ATTRIBUTE_NAME_RE.match(attributes, position)
        if name is None:
            return {}
        position = name.end()
        while position < len(attributes) and attributes[position].isspace():
            position += 1
        if position == len(attributes) or attributes[position] != "=":
            return {}
        position += 1
        while position < len(attributes) and attributes[position].isspace():
            position += 1
        if position == len(attributes) or attributes[position] not in ("'", '"'):
            return {}
        end = attributes.find(attributes[position], position + 1)
        if end < 0:
            return {}
        result[name.group(0)] = _decode_xml_text_field(attributes[position + 1 : end])
        position = end + 1
    return result


def _extract_inner_content_from_artifact_xml(
    artifact_type: str,
    xml_content: str,
    *,
    partial: bool = False,
) -> str | None:
    """Extract inner content from <artifact_type ...>...</artifact_type>.

    When ``partial`` is True and the closing tag has not arrived yet, return
    everything after the opening tag so an in-flight artifact body can still be
    shaped — the streaming caller relies on this tolerance.
    """
    if not isinstance(xml_content, str) or not artifact_type:
        return None

    opening = _find_xml_opening_tag(artifact_type, xml_content)
    if opening is None:
        return None

    body_start = opening[1]
    while body_start < len(xml_content) and xml_content[body_start].isspace():
        body_start += 1
    if xml_content.startswith(("{", "[", "```", ">"), body_start):
        # JSON values can contain unfinished XML-looking strings. Keep the
        # existing opaque JSON/fence extraction instead of lexing those values.
        closing = re.search(rf"</{re.escape(artifact_type)}>", xml_content[opening[1] :], re.IGNORECASE)
        if closing is not None:
            return xml_content[opening[1] : opening[1] + closing.start()]
        return xml_content[opening[1] :] if partial else None

    expected_name = artifact_type.lower()
    for name, closing, start, _end in _iter_xml_tags(xml_content, start=opening[1]):
        if closing and name.lower() == expected_name:
            return xml_content[opening[1] : start]
    return xml_content[opening[1] :] if partial else None


_FENCED_JSON_RE = re.compile(
    r"^\s*```(?:json|JSON)?\s*\n([\s\S]*?)\n```\s*$",
    re.MULTILINE,
)


def _strip_markdown_artifacts_from_json_payload(raw_payload: str) -> str:
    """Normalize common LLM decorations around an artifact JSON body.

    Models often wrap the payload in a markdown fence or prefix every line with
    a blockquote ``>`` marker. Both break ``json.loads`` and previously caused
    the draft renderer to be parsed as incidental XML (``Column``, …) and then
    discarded.
    """
    stripped = raw_payload.strip()
    fenced = _FENCED_JSON_RE.match(stripped)
    if fenced is not None:
        stripped = fenced.group(1).strip()

    lines = stripped.splitlines()
    if lines and all(line.startswith(">") for line in lines):
        stripped = "\n".join(line[1:].lstrip() for line in lines).strip()

    return stripped


def _merge_declared_content_attrs(
    artifact_type: str, parsed_payload: dict[str, Any], xml_content: str
) -> dict[str, Any]:
    """Copy an artifact's declared XML attributes into its parsed content."""
    artifact_default = get_artifact_default(artifact_type)
    if artifact_default is None or not artifact_default.content_attributes:
        return parsed_payload

    attrs = _xml_opening_attributes(artifact_type, xml_content)
    for key in artifact_default.content_attributes:
        if key in attrs and key not in parsed_payload:
            parsed_payload[key] = attrs[key]
    return parsed_payload


def _balance_partial_json_object(trimmed: str) -> dict[str, Any] | None:
    """Recover the largest complete prefix of an unterminated JSON object.

    Walks top-level structure to find offsets where the object would be valid
    if closed (a balanced ``}`` or a depth-1 comma that drops a half-written
    trailing field), then returns the first such prefix that parses to a dict.
    """
    candidate_positions: list[tuple[int, bool]] = []
    depth = 0
    in_string = False
    escape_next = False

    for idx, char in enumerate(trimmed):
        if escape_next:
            escape_next = False
            continue
        if char == "\\":
            escape_next = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue

        if char == "{":
            depth += 1
            continue
        if char == "}":
            depth -= 1
            if depth == 0:
                candidate_positions.append((idx + 1, False))
            continue
        if char == "," and depth == 1:
            candidate_positions.append((idx, True))

    for end_idx, requires_closing_brace in reversed(candidate_positions):
        if end_idx <= 1:
            continue
        candidate = trimmed[:end_idx]
        if requires_closing_brace:
            candidate = candidate.rstrip()
            if candidate.endswith(","):
                candidate = candidate[:-1]
            candidate = f"{candidate}}}"
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _loads_json_payload(stripped_payload: str, *, partial: bool) -> Any | None:
    """Decode a JSON object/array string, tolerating truncation when ``partial``.

    Strict mode (``partial=False``) is a plain ``json.loads``. Partial mode lets
    a mid-stream artifact body shape into the same structure it will have once
    complete: ``jiter`` completes trailing strings, and an object that ``jiter``
    cannot recover falls back to prefix balancing.
    """
    if not partial:
        try:
            return json.loads(stripped_payload)
        except json.JSONDecodeError:
            return None

    try:
        parsed = jiter.from_json(stripped_payload.encode("utf-8"), partial_mode="trailing-strings")
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, (dict, list)):
        return parsed

    if stripped_payload.startswith("{"):
        return _balance_partial_json_object(stripped_payload)
    return None


def _parse_json_payload(raw_payload: str, *, partial: bool = False) -> dict[str, Any] | None:
    """
    Parse a JSON object/array payload from artifact inner text.

    Returns:
      - dict payloads as-is
      - list payloads wrapped as {"items": [...]}
      - scalar payloads wrapped as {"value": ...}
      - None when payload is not JSON-shaped or invalid JSON

    When ``partial`` is True, truncated input is tolerated (see
    ``_loads_json_payload``) so a streamed body shapes identically to its
    completed form.
    """
    if not isinstance(raw_payload, str):
        return None

    stripped_payload = _strip_markdown_artifacts_from_json_payload(raw_payload)
    if not stripped_payload:
        return None

    if not (stripped_payload.startswith("{") or stripped_payload.startswith("[")):
        return None

    parsed_payload = _loads_json_payload(stripped_payload, partial=partial)
    if parsed_payload is None:
        return None

    if isinstance(parsed_payload, dict):
        return parsed_payload
    if isinstance(parsed_payload, list):
        return {"items": parsed_payload}
    return {"value": parsed_payload}


_XML_CHARACTER_REFERENCE_RE = re.compile(r"&(?:(amp|lt|gt|apos|quot)|#(x[0-9A-Fa-f]+|[0-9]+));")
_XML_NAMED_CHARACTERS = {"amp": "&", "lt": "<", "gt": ">", "apos": "'", "quot": '"'}
_INLINE_MARKUP_TAGS = frozenset({"cite", "mention", "badge"})


def _decode_xml_text_field(raw: str) -> str:
    """Decode one XML text layer; keep raw HTML and CDATA contents literal."""
    parts: list[str] = []
    position = 0
    while (start := raw.find("<![CDATA[", position)) >= 0:
        end = raw.find("]]>", start + 9)
        if end < 0:
            break
        parts.extend((raw[position:start], raw[start + 9 : end]))
        position = end + 3
    parts.append(raw[position:])
    if any("<" in part for part in parts[::2]):
        # Embedded markup owns its own entity encoding and attribute quoting.
        return raw

    def decode_reference(match: re.Match[str]) -> str:
        name, number = match.groups()
        if name is not None:
            return _XML_NAMED_CHARACTERS[name]
        digits = number[1:] if number.startswith("x") else number
        digits = digits.lstrip("0") or "0"
        if len(digits) > 7:
            return match.group(0)
        codepoint = int(digits, 16 if number.startswith("x") else 10)
        if codepoint in (9, 10, 13) or 0x20 <= codepoint <= 0xD7FF or 0xE000 <= codepoint <= 0xFFFD:
            return chr(codepoint)
        if 0x10000 <= codepoint <= 0x10FFFF:
            return chr(codepoint)
        return match.group(0)

    return "".join(
        part if index % 2 else _XML_CHARACTER_REFERENCE_RE.sub(decode_reference, part)
        for index, part in enumerate(parts)
    )


def _looks_like_email_body(text: str) -> bool:
    """Return True when text looks like a sendable email, not internal notes."""
    stripped = text.lstrip()
    if stripped.startswith(("- ", "* ", "• ")):
        return False
    lower = stripped.lower()
    return lower.startswith(("hi ", "hello ", "hey ", "dear ", "hi,", "hello,", "hey,", "dear,")) or (
        "\nbest" in lower or "\nthanks" in lower
    )


def _parse_xml_text_fields(inner_content: str) -> dict[str, Any] | None:
    """Extract <key>value</key> pairs as strings, decoding one XML text layer.

    Unlike xmltodict, this does not recursively parse inner XML — values
    are kept as plain strings so numeric-looking fields (e.g. thread_ts)
    and boolean-looking fields retain their original string type.

    Inline UI markup (``cite``, ``mention``, ``badge``) is not a field.
    Duplicate keys are last-wins, except ``body`` keeps a sendable email
    over a later notes stub.
    """
    closing_tags: dict[str, list[tuple[int, int]]] = {}
    for key, closing, start, end in _iter_xml_tags(inner_content):
        if closing and _XML_FIELD_NAME_RE.fullmatch(key):
            closing_tags.setdefault(key, []).append((start, end))

    fields: dict[str, Any] = {}
    offsets: dict[str, int] = {}
    position = 0
    body_is_sendable = False
    for key, closing, start, end in _iter_xml_tags(inner_content):
        if closing or start < position or not _XML_FIELD_NAME_RE.fullmatch(key):
            continue
        boundaries = closing_tags.get(key)
        if not boundaries:
            continue
        offset = offsets.get(key, 0)
        while offset < len(boundaries) and boundaries[offset][0] < end:
            offset += 1
        if offset == len(boundaries):
            offsets[key] = offset
            continue
        offsets[key] = offset + 1
        boundary_start, position = boundaries[offset]
        if key in _INLINE_MARKUP_TAGS:
            continue
        raw = _decode_xml_text_field(inner_content[end:boundary_start])
        if not raw.strip():
            continue
        if key == "body":
            new_body_is_sendable = _looks_like_email_body(raw)
            if body_is_sendable and not new_body_is_sendable:
                continue
            body_is_sendable = new_body_is_sendable
        fields[key] = raw
    return fields or None


def _parse_magazine_content(xml_content: str) -> dict[str, Any]:
    """Treat magazine HTML as opaque artifact content.

    Generic XML parsing is a poor fit here because a magazine is a complete
    HTML document wrapped in ``<magazine>``. Preserve the full inner document
    and only extract a lightweight title preview.
    """
    inner_content = _extract_inner_content_from_artifact_xml("magazine", xml_content)
    html_content = (inner_content if inner_content is not None else xml_content).strip()
    content: dict[str, Any] = {"html": html_content}

    title_match = re.search(r"<title(?:\s+[^>]*)?>([\s\S]*?)</title>", html_content, re.IGNORECASE)
    if title_match:
        title = re.sub(r"<[^>]+>", " ", title_match.group(1))
        title = re.sub(r"\s+", " ", title).strip()
        if title:
            content["title"] = title

    return content


def _extract_opening_tag_attrs(artifact_type: str, xml_content: str) -> dict[str, str]:
    """Return decoded XML attributes without rescanning malformed suffixes."""
    return _xml_opening_attributes(artifact_type, xml_content)


_DRAFT_EMAIL_FIELD_KEYS = (
    "to",
    "subject",
    "body",
    "cc",
    "bcc",
    "attachments",
    "reply_to_email_id",
    "reply_all",
)

_DRAFT_EMAIL_ATTR_ALIASES = {
    "@to": "to",
    "@subject": "subject",
    "@cc": "cc",
    "@bcc": "bcc",
    "@reply_to_email_id": "reply_to_email_id",
    "@reply_all": "reply_all",
}

# XML carries every field as text; only the exact boolean literals become a bool,
# so any other ``reply_all`` text still fails the strict content schema.
_DRAFT_EMAIL_BOOL_LITERALS = {"true": True, "false": False}


def _normalize_draft_email_content(data: Any, xml_content: str) -> dict[str, Any]:
    """Map xmltodict shapes (``@attr``, ``#text``, bare string bodies) to draft fields."""
    if isinstance(data, str):
        stripped = data.strip()
        result: dict[str, Any] = {"body": stripped} if stripped else {}
    elif isinstance(data, dict):
        result = {}
        for src, dst in _DRAFT_EMAIL_ATTR_ALIASES.items():
            value = data.get(src)
            if value not in (None, ""):
                result[dst] = value
        for key in _DRAFT_EMAIL_FIELD_KEYS:
            value = data.get(key)
            if value in (None, ""):
                continue
            if isinstance(value, dict):
                text = value.get("#text")
                if isinstance(text, list):
                    text = "".join(part for part in text if isinstance(part, str))
                if isinstance(text, str) and text.strip():
                    result[key] = text.strip()
                continue
            result[key] = value
        text = data.get("#text")
        if isinstance(text, str) and text.strip() and not result.get("body"):
            result["body"] = text.strip()
    else:
        result = {}

    opening_attrs = _extract_opening_tag_attrs("draft_email", xml_content)
    for key in _DRAFT_EMAIL_FIELD_KEYS:
        if key in result:
            continue
        value = opening_attrs.get(key)
        if value not in (None, ""):
            result[key] = value
    reply_all = result.get("reply_all")
    if isinstance(reply_all, str) and reply_all in _DRAFT_EMAIL_BOOL_LITERALS:
        result["reply_all"] = _DRAFT_EMAIL_BOOL_LITERALS[reply_all]
    return result


def _parse_inline_visual_xml(artifact_type: str, xml_content: str) -> dict[str, Any]:

    opening = _find_xml_opening_tag(artifact_type, xml_content, include_self_closing=True)
    if opening is None:
        raise ValueError("A complete visual opening tag is required")
    start, end = opening
    attribute_text = xml_content[start + len(artifact_type) + 1 : end - 1]
    self_closing = attribute_text.endswith("/")
    attributes = _tag_attributes(attribute_text[:-1] if self_closing else attribute_text)
    content: dict[str, Any] = {}
    json_fields = {"rows", "series", "columns", "bands", "members", "annotations", "data"}
    boolean_fields = {"stacked", "horizontal", "show_values", "sortable", "searchable", "showLegend"}
    for key, value in attributes.items():
        if key in {"id", "supersedes"}:
            continue
        if key in json_fields:
            try:
                content[key] = json.loads(value)
            except json.JSONDecodeError as exc:
                shape = "object" if key == "data" else "array"
                raise ValueError(f"{key} must be a complete JSON {shape}: {exc.msg}") from exc
        elif key in boolean_fields:
            if value not in {"true", "false"}:
                raise ValueError(f"{key} must be true or false")
            content[key] = value == "true"
        elif key in _NUMBER_SPEC_KEYS:
            content[key] = _literal_number(key, value)
        else:
            content[key] = value
    if not self_closing:
        inner = _extract_inner_content_from_artifact_xml(artifact_type, xml_content)
        if inner is None:
            raise ValueError("A complete visual closing tag is required")
        if inner.strip():
            body = json.loads(inner)
            if not isinstance(body, dict):
                raise ValueError("Visual content must be one JSON object")
            if content.keys() & body.keys():
                raise ValueError("Visual fields must not be repeated in attributes and body")
            content.update(body)
    if artifact_type == "chart" and "data" in content:
        if content.keys() != {"data"} or not isinstance(content["data"], dict):
            raise ValueError("chart data must be the sole content object")
        return content["data"]
    return content


def new_artifact_xml_type(xml: str) -> str:
    """Require exactly one complete new document for an export or review."""
    first = next(_iter_xml_tags(xml, include_self_closing=True), None)
    if first is None or first[1] or first[2] != 0 or xml[: first[3]].endswith("/>"):
        raise ValueError("Supply one complete artifact XML tag.")
    name = first[0]
    closing = f"</{name}>"
    if not xml.endswith(closing) or xml.count(closing) != 1:
        raise ValueError("Supply one complete artifact XML tag.")
    if {"id", "ref", "supersedes"} & _xml_opening_attributes(name, xml).keys():
        raise ValueError("Pass an existing reference separately. New XML must omit IDs and references.")
    return name


def parse_artifact_xml(artifact_type: str, xml_content: str, *, partial: bool = False) -> dict[str, Any]:
    """Parse artifact XML into structured dict using generic XML parsing.

    Args:
        artifact_type: The type of artifact (e.g., "draft_email")
        xml_content: The full XML content including tags
        partial: When True, shape an in-flight (unterminated) artifact body
            using the exact same field/JSON rules as the completed parse. The
            inner-content and JSON extractors tolerate truncation, while the
            xmltodict fallback is skipped because partial XML is not well-formed
            — a not-yet-renderable draft simply yields ``{}``. This guarantees a
            field's shape (int vs string, list vs last-wins, inline markup) does
            not change when the artifact settles from streaming to final.

    Returns:
        Structured artifact content as a dict
    """
    if artifact_type == "magazine":
        # A magazine is one complete HTML document; partial fragments are not
        # useful to render or persist, so nothing settles mid-stream.
        return {} if partial else _parse_magazine_content(xml_content)

    try:
        if artifact_type in INLINE_VISUAL_ARTIFACT_TYPES:
            return {} if partial else _parse_inline_visual_xml(artifact_type, xml_content)
        # Fast path: many artifacts embed raw JSON inside the tag body.
        # Parsing that directly avoids XML parser failures when message text
        # contains angle brackets (e.g. Slack links like <https://...>).
        inner_content = _extract_inner_content_from_artifact_xml(
            artifact_type,
            xml_content,
            partial=partial,
        )
        if inner_content is not None:
            parsed_json_payload = _parse_json_payload(inner_content, partial=partial)
            if parsed_json_payload is not None:
                return _merge_declared_content_attrs(artifact_type, parsed_json_payload, xml_content)

            # Mid path: extract <key>value</key> pairs as raw text.
            # Avoids xmltodict turning HTML/XML-like content (e.g. markdown
            # with tables or inline HTML) into nested dicts.
            parsed_fields = _parse_xml_text_fields(inner_content)
            if parsed_fields is not None:
                if artifact_type == "draft_email":
                    return _normalize_draft_email_content(parsed_fields, xml_content)
                return parsed_fields

            if artifact_type == "draft_email":
                stripped_inner = inner_content.strip()
                if stripped_inner:
                    return _normalize_draft_email_content(
                        {"#text": _decode_xml_text_field(stripped_inner)}, xml_content
                    )

        if partial:
            if artifact_type == "draft_email":
                return _normalize_draft_email_content({}, xml_content)
            return {}

        # Parse XML to dict
        parsed = xmltodict.parse(xml_content)

        # Extract the artifact content (removes the outer tag)
        data = parsed.get(artifact_type, {})

        if artifact_type == "draft_email":
            return _normalize_draft_email_content(data, xml_content)

        # Remove any XML attributes (prefixed with @)
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not k.startswith("@")}

        if isinstance(data, list):
            return {"items": data}

        if isinstance(data, str):
            stripped = data.strip()
            if not stripped:
                return {}

            try:
                parsed_json = json.loads(stripped)
            except json.JSONDecodeError:
                return {"value": stripped}

            if isinstance(parsed_json, dict):
                return parsed_json
            if isinstance(parsed_json, list):
                return {"items": parsed_json}
            return {"value": parsed_json}

        if data is None:
            return {}

        return {"value": data}

    except (ExpatError, OSError, ValueError) as e:
        logger.error(
            "Failed to parse artifact",
            event="artifact.parse_failed",
            data={"artifact_type": artifact_type, **exception_log_data(e)},
        )
        # Return raw content on parse error
        return {"raw_xml": xml_content, "parse_error": str(e)}
