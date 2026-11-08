"""Shared components for agent endpoints."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
import json
import re
from typing import Annotated, Any, Literal, Self, cast
from urllib.parse import urlparse
import uuid

from fastapi import HTTPException, status
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from pydantic_core import InitErrorDetails

from app.endpoints.principal_guards import (
    MACHINE_PROMPT_BLOCK_SYSTEM_SCOPE,
    is_tenant_admin_principal,
    principal_has_scope,
)
from app.endpoints.sse_event_shapes import conversation_recovery_stream_url
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from app.schemas.knowledge_bases import RetrievalOptions
from config import settings as settings_module
from framework.agent_request_options import (
    AGENT_REQUEST_MESSAGE_MAX_CHARS,
    AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
    SELECTED_TOOLS_FIELD_DESCRIPTION,
    ToolApprovalPoliciesRequest,
    validate_exact_non_empty_string,
    validate_selected_tools as _validate_selected_tools,
    validate_tool_approval_policy_selection as _validate_tool_approval_policy_selection,
    validate_tool_approval_policy_size as _validate_tool_approval_policy_size,
)
from framework.agents import shared_registry as agent_registry_provider
from framework.agents.agent import Agent
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.sub_agent import SubAgent
from framework.artifacts.custom_renderer import CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY, CustomArtifactAuthoringContext
from framework.artifacts.markers import artifact_marker_ids
from framework.artifacts.summarizers import artifact_title
from framework.attachments.policy import MAX_ATTACHMENT_FILE_COUNT, validate_attachment_file_id
from framework.citations.egress import expand_visible_citation_parts
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_GRANT_ACCESS_ORDER,
    CONVERSATION_ORIGIN_ID_MAX_CHARS,
    CONVERSATION_ORIGIN_TYPE_MAX_CHARS,
    CONVERSATION_ORIGIN_TYPES,
    CONVERSATION_RUN_TERMINAL_STATUSES,
    EXPERIMENT_ORIGIN_TYPE,
    ConversationPartData,
    ConversationRunData,
    validate_conversation_grant_values,
)
from framework.database.connection import get_current_tenant
from framework.execution.runtime_context import AgentInvocationMode
from framework.knowledge.retrieval_mode import RetrievalMode
from framework.llm.model_registry import (
    ImageGenerationModelId,
    JsonSchemaModelId,
    ReasoningConfig,
    ReasoningEffortValue,
    SupportedModelId,
    validate_llm_config_update,
    validate_model_response_format,
)
from framework.llm.response_formats import ResponseFormat, validate_response_format
from framework.logging.enhanced_logger import get_logger
from framework.memory.recall import (
    ArchivalRecallMatch,
    build_archival_memory_block,
    build_archival_recall_items,
    build_archival_recall_metadata,
)
from framework.mentions.models import MENTION_KEY_PATTERN
from framework.models.agent_models import (
    AGENT_TOOL_COUNT_DESCRIPTION,
    ReflectionAttemptCount,
    ReflectionCriteria,
)
from framework.models.inline_prompt_block import (
    PROMPT_BLOCK_BODY_MAX_CHARS,
    PROMPT_BLOCK_NAME_MAX_CHARS,
    InlinePromptBlock,
)
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.models.prompt_chips import (
    PROMPT_CHIP_MAX_ITEMS,
    PromptChip,
    PromptChipSource,
)
from framework.personalization import validate_style, validate_timezone, validate_verbosity, validate_voice
from framework.prompts.block_registry import (
    invalidate_tenant_prompt_block_cache,
    validate_prompt_block_name,
    validate_prompt_block_placement,
    validate_prompt_tags,
)
from framework.prompts.catalog import PromptBlockCatalogItem, PromptTemplateInput
from framework.prompts.configuration import validate_prompt_block_ids
from framework.registry import GlobalToolRegistry, tool_registry
from framework.security.redaction import redact_text
from framework.services.agent_chat_error_classifier import (
    classification_from_error_info,
    enrich_error_info,
    error_part_extra_metadata,
)
from framework.services.agent_chat_runtime import terminal_error_response_flags
from framework.services.agent_resource_tool_requirements import (
    AgentResourceType,
    attach_agent_resource_with_required_tools as attach_agent_resource_with_required_tools_in_transaction,
)
from framework.services.agent_tool_requirements import RequiredResourceError
from framework.services.artifact_service import INTERNAL_ARTIFACT_TYPES, ArtifactService
from framework.services.budget_warning_service import get_for_turn
from framework.services.conversation_service import ConversationService, is_stale_conversation_run
from framework.services.execution_service import ExecutionService
from framework.services.knowledge_base_assignments import KnowledgeBaseAssignmentAuthorizer
from framework.services.tool_pre_authorization import ToolPreAuthorization
from framework.tools.integration_dependencies import (
    integration_dependencies_to_dicts,
    normalize_tool_integration_dependencies,
)
from framework.tools.sandbox.network_allowlist import validate_sandbox_network_allowlist
from framework.workflow_output import materialize_workflow_output

logger = get_logger()

# Grant sources are lifecycle owners for rows in ``conversation_grants``. The
# conversation_access policy sync is allowed to reconcile only rows tagged with
# these sources, preserving owner grants and manual direct shares.
CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE = "conversation_access_visibility"
CONVERSATION_ACCESS_SHARE_GRANT_SOURCE = "conversation_access_share"
CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES = frozenset(
    {
        CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
        CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    }
)

# One machine-readable conflict vocabulary shared across the agent endpoints.
# Every distinguishable 409 carries its code in the ``X-AgentFlow-Error-Code``
# header AND — when the detail is a JSON object — in an ``error_code`` field, so
# both header-reading and JSON/SSE clients branch on the same token instead of
# brittle prose matching.
AGENTFLOW_ERROR_CODE_HEADER = "X-AgentFlow-Error-Code"
ERROR_CODE_SEQ_RESERVATION_EXHAUSTED = "conversation_seq_reservation_exhausted"
ERROR_CODE_DUPLICATE_IN_FLIGHT = "duplicate_in_flight"
ERROR_CODE_ALREADY_PROCESSED = "already_processed"
ERROR_CODE_CONVERSATION_AGENT_MISMATCH = "conversation_agent_mismatch"
ERROR_CODE_READ_ONLY_CONVERSATION = "read_only_conversation"
ERROR_CODE_TURN_IN_FLIGHT = "turn_in_flight"
ERROR_CODE_ROOT_TURN_BUSY = "root_turn_busy"


def conflict_error(
    *,
    error_code: str,
    message: str,
    extra: dict[str, Any] | None = None,
) -> HTTPException:
    """Build a 409 carrying ``error_code`` in both the header and JSON detail.

    The JSON ``detail`` is an object so SSE/JSON clients read ``error_code``
    (and any ``extra`` fields, e.g. an active run reference) directly, while
    header-only clients read ``X-AgentFlow-Error-Code`` — one token, two
    surfaces.
    """
    detail: dict[str, Any] = {"error_code": error_code, "message": message}
    if extra:
        detail.update(extra)
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=detail,
        headers={AGENTFLOW_ERROR_CODE_HEADER: error_code},
    )


REQUEST_ID_LIST_MAX_ITEMS = 50
AGENT_MENTION_TYPE_KEYS_METADATA_KEY = "mention_type_keys"
MENTION_TYPE_KEYS_MAX_ITEMS = 100
MENTION_KEY_RE = re.compile(MENTION_KEY_PATTERN)
CALL_ID_MAX_LENGTH = 200
CALL_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]+$")
CONTEXT_REFS_MAX_ITEMS = 25
CONTEXT_REF_MAX_FIELDS = 12
CONTEXT_REF_SHORT_FIELD_MAX_CHARS = 64
CONTEXT_REF_FIELD_MAX_CHARS = 255
SESSION_CONTEXT_MAX_BYTES = 20_000
SESSION_CONTEXT_MAX_DEPTH = 6
SESSION_CONTEXT_MAX_ITEMS = 100
SESSION_CONTEXT_MAX_STRING_CHARS = 4_000
SESSION_CONTEXT_MAX_KEY_CHARS = 128
PROMPT_BLOCK_MAX_ITEMS = 25
PROMPT_BLOCK_TOTAL_MAX_BYTES = 320_000
ORIGIN_METADATA_MAX_BYTES = 20_000
TOOL_ARGUMENTS_MAX_BYTES = 50_000
# Floor on the per-run HMAC key. Not a strength estimate — callers are expected
# to send high-entropy random values — but short enough secrets usually mean a
# placeholder or a fixed string shared across runs, and both defeat the point of
# signing per run.
CALLBACK_SECRET_MIN_CHARS = 32
TOOL_SCHEMA_MAX_BYTES = 50_000
TOOL_FUNCTION_CODE_MAX_CHARS = 50_000
TOOL_TEXT_MAX_CHARS = 4_000
JSON_MAX_DEPTH = 6
JSON_MAX_ITEMS = 200
JSON_MAX_STRING_CHARS = 8_000
REASONING_SUMMARY_VALUES = frozenset({"auto", "concise", "detailed"})


# Reusable Pydantic field type: required string that auto-strips whitespace and
# rejects empty / whitespace-only values. Used across artifact-action request
# models and the email mutation base.
NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def extract_graphql_result(data: Any, key: str) -> Any:
    """Return ``data[key]`` when ``data`` is a dict, else ``None``.

    Shared by the email and AI-drafting endpoints, which both treat a missing
    operation result as a "no rows" outcome (returning ``None`` / empty list)
    rather than an error.
    """
    if not isinstance(data, dict):
        return None
    return data.get(key)


def _validate_session_context_value(value: Any, *, depth: int = 0, path: str = "session_context") -> None:
    if depth > SESSION_CONTEXT_MAX_DEPTH:
        raise ValueError(f"'{path}' cannot be nested deeper than {SESSION_CONTEXT_MAX_DEPTH} levels")
    if isinstance(value, dict):
        if len(value) > SESSION_CONTEXT_MAX_ITEMS:
            raise ValueError(f"'{path}' cannot contain more than {SESSION_CONTEXT_MAX_ITEMS} keys")
        for raw_key, child in value.items():
            if not isinstance(raw_key, str):
                raise ValueError(f"'{path}' keys must be strings")
            if not raw_key:
                raise ValueError(f"'{path}' cannot contain empty keys")
            if raw_key != raw_key.strip():
                raise ValueError(f"'{path}' keys cannot include leading or trailing whitespace")
            if len(raw_key) > SESSION_CONTEXT_MAX_KEY_CHARS:
                raise ValueError(f"'{path}' keys cannot exceed {SESSION_CONTEXT_MAX_KEY_CHARS} characters")
            _validate_session_context_value(child, depth=depth + 1, path=f"{path}.{raw_key}")
        return
    if isinstance(value, list):
        if len(value) > SESSION_CONTEXT_MAX_ITEMS:
            raise ValueError(f"'{path}' cannot contain more than {SESSION_CONTEXT_MAX_ITEMS} items")
        for index, child in enumerate(value):
            _validate_session_context_value(child, depth=depth + 1, path=f"{path}[{index}]")
        return
    if isinstance(value, str):
        if len(value) > SESSION_CONTEXT_MAX_STRING_CHARS:
            raise ValueError(f"'{path}' strings cannot exceed {SESSION_CONTEXT_MAX_STRING_CHARS} characters")
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    raise ValueError(f"'{path}' values must be JSON primitives, objects, or arrays")


def _validate_optional_id_list(
    v: list[str] | None,
    field_name: str,
    *,
    max_items: int = REQUEST_ID_LIST_MAX_ITEMS,
) -> list[str] | None:
    if v is None:
        return None
    if len(v) > max_items:
        raise ValueError(f"'{field_name}' cannot contain more than {max_items} entries")
    validated: list[str] = []
    seen: set[str] = set()
    for raw in v:
        if not isinstance(raw, str):
            raise ValueError(f"'{field_name}' entries must be strings")
        if not raw:
            raise ValueError(f"'{field_name}' cannot contain empty values")
        if raw != raw.strip():
            raise ValueError(f"'{field_name}' entries cannot include leading or trailing whitespace")
        if len(raw) > CONTEXT_REF_FIELD_MAX_CHARS:
            raise ValueError(f"'{field_name}' entries cannot exceed {CONTEXT_REF_FIELD_MAX_CHARS} characters")
        if raw in seen:
            raise ValueError(f"'{field_name}' contains duplicate value {raw!r}")
        seen.add(raw)
        validated.append(raw)
    return validated


def _validate_attachment_id_list(v: list[str] | None) -> list[str] | None:
    """Apply the single user-visible attachment quota to every request surface."""
    validated = _validate_optional_id_list(v, "attachment_ids", max_items=MAX_ATTACHMENT_FILE_COUNT)
    for attachment_id in validated or []:
        try:
            validate_attachment_file_id(attachment_id)
        except ValueError as exc:
            raise ValueError("'attachment_ids' entries must be canonical UUIDs") from exc
    return validated


def validate_resource_uuid_ids(
    value: list[str] | None,
    field_name: str,
    *,
    max_items: int = REQUEST_ID_LIST_MAX_ITEMS,
) -> list[str] | None:
    """Validate an exact list of canonical, unique resource UUIDs."""
    validated = _validate_optional_id_list(value, field_name, max_items=max_items)
    for resource_id in validated or []:
        try:
            parsed = uuid.UUID(resource_id)
        except ValueError as exc:
            raise ValueError(f"'{field_name}' entries must be canonical UUIDs") from exc
        if resource_id != str(parsed):
            raise ValueError(f"'{field_name}' entries must be canonical UUIDs")
    return validated


def validate_mention_type_keys(
    value: list[str] | None,
    field_name: str = AGENT_MENTION_TYPE_KEYS_METADATA_KEY,
) -> list[str] | None:
    if value is None:
        return None
    if len(value) > MENTION_TYPE_KEYS_MAX_ITEMS:
        raise ValueError(f"'{field_name}' cannot contain more than {MENTION_TYPE_KEYS_MAX_ITEMS} entries")

    validated: list[str] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, str):
            raise ValueError(f"'{field_name}' entries must be strings")
        if not raw:
            raise ValueError(f"'{field_name}' cannot contain empty values")
        if raw != raw.strip():
            raise ValueError(f"'{field_name}' entries cannot include leading or trailing whitespace")
        if not MENTION_KEY_RE.fullmatch(raw):
            raise ValueError(f"'{field_name}' entries must match {MENTION_KEY_PATTERN}")
        if raw in seen:
            raise ValueError(f"'{field_name}' contains duplicate value {raw!r}")
        seen.add(raw)
        validated.append(raw)
    return validated


def mention_type_keys_from_metadata(metadata: dict[str, Any] | None) -> list[str] | None:
    value = (metadata or {}).get(AGENT_MENTION_TYPE_KEYS_METADATA_KEY)
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"agents.metadata.{AGENT_MENTION_TYPE_KEYS_METADATA_KEY} must be a list")
    return validate_mention_type_keys(value, f"agents.metadata.{AGENT_MENTION_TYPE_KEYS_METADATA_KEY}")


def _validate_network_allowlist(v: list[str] | None, field_name: str) -> list[str] | None:
    if v is None:
        return None
    return validate_sandbox_network_allowlist(v, field_name=field_name)


def _validate_callback_url(url: str) -> None:
    """Reject a callback destination that cannot work, at the boundary.

    Delivery rejects a non-public host and treats that rejection as terminal —
    the outbox row is dropped, the receiver is never told, and the caller waits
    out its deadline hours later. The most likely misconfiguration is also the
    quietest one: an internal load balancer or service-discovery name, which
    resolves to a private address. Catching the shape here turns a silent,
    delayed, total failure into a 422 on the request that configured it.

    Scheme is restricted to https because the body carries conversation and run
    identifiers; plaintext http is allowed only where explicitly enabled for
    local development.

    The flag is read off the settings module at call time rather than bound at
    import, so a deployment that changes it does not need this module reloaded
    and tests can exercise both schemes without process-level env mutation.
    """
    parsed = urlparse(url)
    if not parsed.hostname:
        raise ValueError("'callback_url' must be an absolute URL with a host")
    allowed_schemes = {"https", "http"} if settings_module.AGENTFLOW_ALLOW_INSECURE_CALLBACK_URL else {"https"}
    if parsed.scheme not in allowed_schemes:
        raise ValueError(f"'callback_url' scheme must be one of: {', '.join(sorted(allowed_schemes))}")
    if parsed.username or parsed.password:
        raise ValueError("'callback_url' must not embed credentials")


def _validate_optional_call_id(value: str | None) -> str | None:
    value = validate_exact_non_empty_string(value, "call_id", required=False)
    if value is None:
        return None
    if len(value) > CALL_ID_MAX_LENGTH:
        raise ValueError(f"'call_id' cannot exceed {CALL_ID_MAX_LENGTH} characters")
    if not CALL_ID_PATTERN.fullmatch(value):
        raise ValueError("'call_id' may only contain letters, numbers, underscores, hyphens, periods, and colons")
    return value


def _validate_context_refs(v: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if v is None:
        return None
    if len(v) > CONTEXT_REFS_MAX_ITEMS:
        raise ValueError(f"'context_refs' cannot contain more than {CONTEXT_REFS_MAX_ITEMS} entries")

    validated: list[dict[str, Any]] = []
    required_keys = {"ref_system", "ref_type", "ref_id"}
    optional_keys = {"relationship", "label", "metadata"}
    allowed_keys = required_keys | optional_keys
    for index, ref in enumerate(v):
        if not isinstance(ref, dict):
            raise ValueError("'context_refs' entries must be objects")
        if len(ref) > CONTEXT_REF_MAX_FIELDS:
            raise ValueError(f"'context_refs[{index}]' cannot contain more than {CONTEXT_REF_MAX_FIELDS} fields")
        unknown = set(ref) - allowed_keys
        if unknown:
            raise ValueError(f"'context_refs[{index}]' contains unsupported keys: {sorted(unknown)}")
        missing = required_keys - set(ref)
        if missing:
            raise ValueError(f"'context_refs[{index}]' is missing required keys: {sorted(missing)}")

        validated_ref: dict[str, Any] = {
            "ref_system": _validate_context_ref_string(ref["ref_system"], "ref_system"),
            "ref_type": _validate_context_ref_string(ref["ref_type"], "ref_type"),
            "ref_id": _validate_context_ref_string(ref["ref_id"], "ref_id"),
        }

        metadata = _validate_json_object(ref.get("metadata"), f"context_refs[{index}].metadata", 4_000) or {}
        for key in ("relationship", "label"):
            if key in ref:
                validated_ref[key] = _validate_context_ref_string(ref[key], key)
        if metadata:
            validated_ref["metadata"] = metadata
        validated.append(validated_ref)
    return validated


def _validate_context_ref_string(value: Any, key: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"'context_refs.{key}' must be a string")
    if not value:
        raise ValueError(f"'context_refs.{key}' cannot be empty")
    if value != value.strip():
        raise ValueError(f"'context_refs.{key}' cannot include leading or trailing whitespace")
    max_chars = (
        CONTEXT_REF_SHORT_FIELD_MAX_CHARS
        if key in {"ref_system", "ref_type", "relationship"}
        else CONTEXT_REF_FIELD_MAX_CHARS
    )
    if len(value) > max_chars:
        raise ValueError(f"'context_refs.{key}' cannot exceed {max_chars} characters")
    return value


def _validate_origin_string(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"'{field_name}' must be a string")
    if not value:
        raise ValueError(f"'{field_name}' cannot be empty")
    if value != value.strip():
        raise ValueError(f"'{field_name}' cannot include leading or trailing whitespace")
    max_chars = CONVERSATION_ORIGIN_TYPE_MAX_CHARS if field_name == "origin_type" else CONVERSATION_ORIGIN_ID_MAX_CHARS
    if len(value) > max_chars:
        raise ValueError(f"'{field_name}' cannot exceed {max_chars} characters")
    return value


class ConversationAccessShare(BaseModel):
    """High-level direct user share accepted from workflow/API callers.

    Owner is intentionally absent here: ownership is created with the
    conversation and used for access checks, but callers may only share viewer
    or editor access.
    """

    model_config = ConfigDict(extra="forbid")

    user_id: str
    access_level: Literal["viewer", "editor"]

    @field_validator("user_id")
    @classmethod
    def validate_user_id(cls, v: str) -> str:
        _, grantee_id, _ = validate_conversation_grant_values("user", v, "viewer")
        return grantee_id


class ConversationAccessPolicy(BaseModel):
    """High-level conversation visibility policy translated into grants at the API boundary."""

    model_config = ConfigDict(extra="forbid")

    visibility: Literal["private", "tenant"] = "private"
    shares: list[ConversationAccessShare] = Field(default_factory=list)

    @field_validator("shares")
    @classmethod
    def validate_shares(cls, v: list[ConversationAccessShare]) -> list[ConversationAccessShare]:
        if len(v) > CONTEXT_REFS_MAX_ITEMS:
            raise ValueError(f"'conversation_access.shares' cannot contain more than {CONTEXT_REFS_MAX_ITEMS} entries")
        return v


def conversation_access_policy_to_grants(
    policy: ConversationAccessPolicy | None,
    *,
    tenant_grant_source: str,
    share_grant_source: str,
) -> list[dict[str, str]]:
    """Translate high-level visibility/shares into canonical conversation grant rows."""
    if policy is None:
        return []

    grants: list[dict[str, str]] = []
    if policy.visibility == "tenant":
        grants.append(
            {
                "grantee_type": "tenant",
                "grantee_id": "*",
                "access_level": "viewer",
                "grant_source": tenant_grant_source,
            }
        )

    user_shares: dict[str, str] = {}
    for share in policy.shares:
        existing_level = user_shares.get(share.user_id)
        if (
            existing_level is None
            or CONVERSATION_GRANT_ACCESS_ORDER[share.access_level] > CONVERSATION_GRANT_ACCESS_ORDER[existing_level]
        ):
            user_shares[share.user_id] = share.access_level

    for user_id, access_level in user_shares.items():
        grants.append(
            {
                "grantee_type": "user",
                "grantee_id": user_id,
                "access_level": access_level,
                "grant_source": share_grant_source,
            }
        )

    return grants


def _validate_session_context(v: dict[str, Any] | None) -> dict[str, Any] | None:
    if v is None:
        return None
    _validate_session_context_value(v)
    try:
        encoded = json.dumps(v, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("'session_context' must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > SESSION_CONTEXT_MAX_BYTES:
        raise ValueError(f"'session_context' cannot exceed {SESSION_CONTEXT_MAX_BYTES} bytes")
    return v


def _validate_json_payload_value(value: Any, *, path: str, depth: int = 0) -> None:
    if depth > JSON_MAX_DEPTH:
        raise ValueError(f"'{path}' cannot be nested deeper than {JSON_MAX_DEPTH} levels")
    if isinstance(value, dict):
        if len(value) > JSON_MAX_ITEMS:
            raise ValueError(f"'{path}' cannot contain more than {JSON_MAX_ITEMS} keys")
        for raw_key, child in value.items():
            if not isinstance(raw_key, str):
                raise ValueError(f"'{path}' keys must be strings")
            if not raw_key:
                raise ValueError(f"'{path}' cannot contain empty keys")
            if raw_key != raw_key.strip():
                raise ValueError(f"'{path}' keys cannot include leading or trailing whitespace")
            if len(raw_key) > SESSION_CONTEXT_MAX_KEY_CHARS:
                raise ValueError(f"'{path}' keys cannot exceed {SESSION_CONTEXT_MAX_KEY_CHARS} characters")
            _validate_json_payload_value(child, path=f"{path}.{raw_key}", depth=depth + 1)
        return
    if isinstance(value, list):
        if len(value) > JSON_MAX_ITEMS:
            raise ValueError(f"'{path}' cannot contain more than {JSON_MAX_ITEMS} items")
        for index, child in enumerate(value):
            _validate_json_payload_value(child, path=f"{path}[{index}]", depth=depth + 1)
        return
    if isinstance(value, str):
        if len(value) > JSON_MAX_STRING_CHARS:
            raise ValueError(f"'{path}' strings cannot exceed {JSON_MAX_STRING_CHARS} characters")
        return
    if value is None or isinstance(value, (bool, int, float)):
        return
    raise ValueError(f"'{path}' values must be JSON primitives, objects, or arrays")


def _validate_json_object(v: dict[str, Any] | None, field_name: str, max_bytes: int) -> dict[str, Any] | None:
    if v is None:
        return None
    if not isinstance(v, dict):
        raise ValueError(f"'{field_name}' must be an object")
    return _validate_json_payload(v, field_name, max_bytes)


def _validate_origin_metadata(v: dict[str, Any] | None) -> dict[str, Any] | None:
    value = _validate_json_object(v, "origin_metadata", ORIGIN_METADATA_MAX_BYTES)
    if value is not None and CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY in value:
        try:
            CustomArtifactAuthoringContext.model_validate(value[CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY])
        except ValidationError as exc:
            line_errors: list[InitErrorDetails] = []
            for error in exc.errors():
                details = InitErrorDetails(
                    type=error["type"],
                    loc=(CUSTOM_ARTIFACT_AUTHORING_CONTEXT_KEY, *error["loc"]),
                    input=error["input"],
                )
                if "ctx" in error:
                    details["ctx"] = error["ctx"]
                line_errors.append(details)
            raise ValidationError.from_exception_data(exc.title, line_errors) from exc
    return value


def _validate_prompt_blocks_payload(v: list[Any] | None) -> list[Any] | None:
    if v is None:
        return None
    if len(v) > PROMPT_BLOCK_MAX_ITEMS:
        raise ValueError(f"'prompt_blocks' cannot contain more than {PROMPT_BLOCK_MAX_ITEMS} entries")
    try:
        encoded = json.dumps(
            [block.model_dump() for block in v],
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("'prompt_blocks' must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > PROMPT_BLOCK_TOTAL_MAX_BYTES:
        raise ValueError(f"'prompt_blocks' cannot exceed {PROMPT_BLOCK_TOTAL_MAX_BYTES} bytes")
    return v


def _validate_json_payload(v: Any, field_name: str, max_bytes: int) -> Any:
    if v is None:
        return None
    _validate_json_payload_value(v, path=field_name)
    try:
        encoded = json.dumps(v, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"'{field_name}' must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > max_bytes:
        raise ValueError(f"'{field_name}' cannot exceed {max_bytes} bytes")
    return v


def _validate_integration_dependencies(
    v: list[dict[str, Any]] | None,
    field_name: str,
) -> list[dict[str, Any]] | None:
    if v is None:
        return None
    if not isinstance(v, list):
        raise ValueError(f"'{field_name}' must be a list")
    _validate_json_payload(v, field_name, TOOL_SCHEMA_MAX_BYTES)
    try:
        normalized = normalize_tool_integration_dependencies(v, owner_label=f"'{field_name}'")
    except (TypeError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    return integration_dependencies_to_dicts(normalized, include_runtime_only=True)


def _normalize_request_integration_dependencies(
    value: list[dict[str, Any]] | None,
    *,
    field_name: str,
) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not value:
        return []
    coerced: list[dict[str, Any]] = []
    for entry in value:
        if isinstance(entry, dict):
            coerced.append(entry)
        else:
            model_dump = getattr(entry, "model_dump", None)
            if callable(model_dump):
                coerced.append(model_dump())
            else:
                raise ValueError(f"'{field_name}' entries must be objects")
    first = coerced[0]
    if "integration_id" in first:
        return [IntegrationDependencyRequest.model_validate(entry).model_dump() for entry in coerced]
    return _validate_integration_dependencies(coerced, field_name)


def _uses_toolkit_integration_dependencies(deps: list[dict[str, Any]] | None) -> bool:
    if not deps:
        return False
    first = deps[0]
    return isinstance(first, dict) and "integration_id" in first


# =============================================================================
# PYDANTIC MODELS
# =============================================================================


# -- Common response models --------------------------------------------------


class MessageResponse(BaseModel):
    """Response containing a simple message string."""

    message: str


class SuccessResponse(BaseModel):
    """Response confirming a boolean success status."""

    success: bool


class DeleteResponse(BaseModel):
    """Response confirming deletion of a resource by id."""

    deleted: bool
    id: str


# -- Domain models -----------------------------------------------------------


class ToolIntegrationDependencyFieldAvailabilityInfo(BaseModel):
    """Non-secret configuration state for one integration credential field."""

    field_id: str
    required: bool
    configured: bool
    source: Literal["tenant", "platform", "default", "shared", "none"]


class ToolIntegrationDependencyAvailabilityInfo(BaseModel):
    """Non-secret availability state for one tool integration dependency."""

    provider_id: str
    required: bool
    visibility: Literal["catalog", "runtime"]
    configured: bool
    available: bool
    source: Literal["tenant", "platform", "default", "shared", "mixed", "none"]
    missing_fields: list[str] = Field(default_factory=list)
    missing_capabilities: list[str] = Field(default_factory=list)
    fields: list[ToolIntegrationDependencyFieldAvailabilityInfo] = Field(default_factory=list)
    capability: str | None = None
    reason_code: str | None = None
    reason: str | None = None


class ToolIntegrationAvailabilityInfo(BaseModel):
    """Non-secret availability state for a tool's catalog-visible integration dependencies."""

    tool_name: str
    available: bool
    missing_required_provider_ids: list[str] = Field(default_factory=list)
    dependencies: list[ToolIntegrationDependencyAvailabilityInfo] = Field(default_factory=list)


class ToolAgentInfo(BaseModel):
    """Agent with an active direct assignment to a tool."""

    id: str
    name: str


class ToolInfo(BaseModel):
    """Tool information response model.

    ``display_name`` is server-resolved (decorator label → humanized
    snake_case → Title Case). No tenant override for tools today. See
    :mod:`framework.agents.display_name`.
    """

    id: str
    name: str
    display_name: str
    description: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    parameter_type_hints: dict[str, str] = Field(default_factory=dict)
    group: str | None = None
    tags: list[str] = Field(default_factory=list)
    icon: str | None = None
    icon_type: str | None = None
    icon_url: str | None = None
    icon_display: str | None = None
    icon_variant: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    timeline_source: str | None = None
    show_in_timeline: bool = True
    show_in_panel: bool = False
    runtime_visibility: Literal["always", "goal_mode", "direct_only"] = "always"
    examples: list[dict[str, Any]] = Field(default_factory=list)
    requires_approval: bool | None = None
    execution_timeout: float | None = None
    execution_timeout_overridden: bool = False
    enabled: bool
    # Per-agent tool listings set ``assignment_enabled`` to the ``agent_tools`` row's
    # ``is_active`` (the per-agent selection), so the client can tell a per-agent
    # disabled assignment apart from a catalog-disabled tool. ``enabled`` stays the
    # conflated ``assignment.is_active AND tool.is_active``. Global catalog surfaces,
    # which have no per-agent assignment, leave this None.
    assignment_enabled: bool | None = None
    # Per-agent listings can include persisted assignments that are intentionally
    # retained for settings but are absent from the agent's current runtime.
    runtime_available: bool = True
    auth: Literal["user", "service", "internal"] | None = None
    supports_async: StrictBool = False
    client_dependencies: list[str] = Field(default_factory=list)
    integration_dependencies: list[dict[str, Any]] = Field(default_factory=list)
    integration_availability: ToolIntegrationAvailabilityInfo | None = None
    has_credentials: bool = False
    source: Literal["system", "mcp_server", "toolkit", "custom"]
    # Auth0 user ID of the creator for ``source == "custom"`` tools (null for
    # system/MCP/toolkit tools). The SPA uses this plus ``source`` to decide
    # whether to offer the delete affordance (creator or tenant admin only).
    created_by_user_id: str | None = None
    default_for_new_agent: bool = False
    required_for: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    required_skills: list[str] = Field(default_factory=list)
    required_artifacts: list[str] = Field(default_factory=list)
    available_during: list[str] = Field(default_factory=list)
    required_by: list[str] = Field(default_factory=list)
    automatically_attached: bool = False
    agents: list[ToolAgentInfo] = Field(default_factory=list)
    # For ``source == "mcp_server"`` tools: which connected MCP server the tool came from.
    # ``mcp_server_id`` is the ``mcp_servers`` UUID (stable, for grouping/filtering);
    # ``mcp_server_name`` is its resolved display name (e.g. "Linear") for the UI.
    # Both are null for non-MCP tools.
    mcp_server_id: str | None = None
    mcp_server_name: str | None = None
    revision: int = 1
    version: int = 1
    updated_at: str | None = None


class ToolSummary(BaseModel):
    """Settings index metadata; executable schemas and examples belong to detail.

    Deliberately not a base class of ``ToolInfo``: pydantic emits inherited
    fields first, which would reorder every existing ``ToolInfo`` response.
    Each field here must exist on ``ToolInfo`` with the same type.
    """

    id: str
    name: str
    display_name: str
    description: str | None = None
    group: str | None = None
    tags: list[str] = Field(default_factory=list)
    icon: str | None = None
    icon_variant: str | None = None
    icon_color: str | None = None
    requires_approval: bool | None = None
    enabled: bool
    source: Literal["system", "mcp_server", "toolkit", "custom"]
    created_by_user_id: str | None = None
    default_for_new_agent: bool = False
    required_for: list[str] = Field(default_factory=list)
    agents: list[ToolAgentInfo] = Field(default_factory=list)
    mcp_server_id: str | None = None
    mcp_server_name: str | None = None


class ResourceAvailabilityUpdate(BaseModel):
    """Shared body for setting catalog or relationship availability.

    The endpoint path owns the scope: tenant catalog rows for global resource
    routes, agent-resource relationships for per-agent routes.
    """

    enabled: StrictBool


def _resolve_agent_db_id(agent: Any, fallback_id: str) -> str:
    """Resolve an agent's DB id, falling back to the URL path id when missing.

    Sub-agents loaded via ``require_sub_agent`` typically have ``_db_agent_id``
    populated; in-memory test fixtures may not. The fallback keeps recall and
    persistence keys stable for fixtures that omit a DB id.
    """
    db_agent_id = getattr(agent, "_db_agent_id", None)
    if db_agent_id is None:
        return fallback_id
    if not isinstance(db_agent_id, str) or not db_agent_id or db_agent_id != db_agent_id.strip():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Agent database id must be a non-empty canonical string.",
        )
    return db_agent_id


def require_conversation_agent_scope(conversation: Any, expected_agent_id: str) -> None:
    """Require an existing conversation to belong to the expected agent."""
    conversation_agent_id = getattr(conversation, "agent_id", None)
    if not isinstance(conversation_agent_id, str) or not conversation_agent_id:
        raise conflict_error(
            error_code=ERROR_CODE_CONVERSATION_AGENT_MISMATCH,
            message=f"Conversation {conversation.id} is not associated with an agent",
            extra={"conversation_id": conversation.id, "expected_agent_id": expected_agent_id},
        )
    if conversation_agent_id == expected_agent_id:
        return
    raise conflict_error(
        error_code=ERROR_CODE_CONVERSATION_AGENT_MISMATCH,
        message=f"Conversation {conversation.id} belongs to agent {conversation_agent_id}",
        extra={
            "conversation_id": conversation.id,
            "expected_agent_id": expected_agent_id,
            "actual_agent_id": conversation_agent_id,
        },
    )


def _add_memory_recall_to_turn(
    archival_matches: list[ArchivalRecallMatch] | None,
    conversation_recall_body: str | None,
    prompt_reminders: list[str],
    user_turn_metadata: dict[str, Any] | None,
    *,
    recall_owner_user_id: str,
) -> dict[str, Any] | None:
    """Add recalled memory to the agent prompt and persisted user-turn metadata.

    The conversation count comes from the rendered prompt body rather than the
    larger candidate set fetched before history reconstruction.
    """
    # Local imports avoid potential cycles between app.endpoints.shared and
    # the framework/tools modules during application bootstrap.
    from framework.prompts.system_context import data_provenance_disclosure, named_context_block
    from tools.conversations._render import count_rendered_conversations

    if archival_matches:
        recall_items = build_archival_recall_items(archival_matches)
        archival_memory_block = build_archival_memory_block(recall_items)
        assert archival_memory_block is not None
        prompt_reminders.append(archival_memory_block)
        if user_turn_metadata is None:
            user_turn_metadata = {}
        archival_recall_metadata = build_archival_recall_metadata(
            recall_items,
            owner_user_id=recall_owner_user_id,
        )
        assert archival_recall_metadata is not None
        user_turn_metadata.update(archival_recall_metadata)
    if conversation_recall_body:
        prompt_reminders.append(
            named_context_block(
                "past_conversations",
                data_provenance_disclosure(conversation_recall_body, source="recalled conversation content"),
            )
        )
        if user_turn_metadata is None:
            user_turn_metadata = {}
        user_turn_metadata["conversation_recall"] = {"count": count_rendered_conversations(conversation_recall_body)}
    return user_turn_metadata


async def _principal_can_submit_system_prompt_blocks(current_principal: AuthenticatedPrincipal) -> bool:
    if principal_has_scope(current_principal, MACHINE_PROMPT_BLOCK_SYSTEM_SCOPE):
        return True
    return await is_tenant_admin_principal(
        current_principal,
        detail="Tenant admin permission required to submit system prompt blocks.",
    )


async def prompt_block_payloads_for_principal(
    blocks: list[InlinePromptBlock] | None,
    *,
    current_principal: AuthenticatedPrincipal,
) -> list[dict[str, Any]]:
    """Render request-time prompt blocks with safe system-role downgrading."""
    if not blocks:
        return []
    allow_system = await _principal_can_submit_system_prompt_blocks(current_principal)
    payloads: list[dict[str, Any]] = []
    for block in blocks:
        payload = block.model_dump()
        if not allow_system and payload.get("message") == "system":
            tags = list(payload.get("tags") or [])
            if "untrusted_request" not in tags:
                tags.append("untrusted_request")
            payload.update({"message": "user", "scope": "turn", "mode": "real_time", "tags": tags})
        payloads.append(payload)
    return payloads


class ModelChatConfigurationChangeRequest(BaseModel):
    """One exact model/reasoning configuration transition applied by a turn."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["model"]
    from_id: SupportedModelId
    to_id: SupportedModelId
    # Canonical targets. A change record may express its reasoning transition
    # with either the ReasoningConfig pair or the legacy effort pair, never a
    # mixture — the legacy pair is only reachable by a client that also sends
    # the request's legacy ``reasoning_effort`` field, and both retire together.
    # Only the ReasoningConfig pair can express an enable or a token budget.
    from_reasoning: ReasoningConfig | None = None
    to_reasoning: ReasoningConfig | None = None
    from_reasoning_effort: ReasoningEffortValue | None = None
    to_reasoning_effort: ReasoningEffortValue | None = None

    @property
    def resolved_from_reasoning(self) -> ReasoningConfig:
        if self.from_reasoning is not None:
            return self.from_reasoning
        if self.from_reasoning_effort is not None:
            return ReasoningConfig.from_legacy(self.from_reasoning_effort)
        return ReasoningConfig(mode="omitted")

    @property
    def resolved_to_reasoning(self) -> ReasoningConfig:
        if self.to_reasoning is not None:
            return self.to_reasoning
        if self.to_reasoning_effort is not None:
            return ReasoningConfig.from_legacy(self.to_reasoning_effort)
        return ReasoningConfig(mode="omitted")

    @model_validator(mode="after")
    def validate_changed_configuration(self) -> "ModelChatConfigurationChangeRequest":
        canonical_fields = (self.from_reasoning, self.to_reasoning)
        legacy_fields = (self.from_reasoning_effort, self.to_reasoning_effort)
        canonical_supplied = bool({"from_reasoning", "to_reasoning"} & self.model_fields_set)
        legacy_supplied = bool({"from_reasoning_effort", "to_reasoning_effort"} & self.model_fields_set)
        canonical = all(value is not None for value in canonical_fields)
        legacy = all(value is not None for value in legacy_fields)
        if canonical_supplied and legacy_supplied:
            raise ValueError("reasoning and legacy reasoning_effort change targets cannot both be supplied")
        if (canonical_supplied and not canonical) or (legacy_supplied and not legacy):
            raise ValueError("model chat configuration change requires a complete from/to reasoning pair")
        if self.from_id == self.to_id and self.resolved_from_reasoning == self.resolved_to_reasoning:
            raise ValueError("model chat configuration change must change model or reasoning effort")
        return self


class RootAgentChatConfigurationChangeRequest(BaseModel):
    """One exact root-agent transition applied by a turn."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["root_agent"]
    from_id: str
    to_id: str

    @field_validator("from_id", "to_id")
    @classmethod
    def validate_exact_ids(cls, value: str, info: ValidationInfo) -> str:
        validated = validate_exact_non_empty_string(
            value,
            info.field_name or "chat_configuration_change_id",
            required=True,
        )
        assert validated is not None
        return validated

    @model_validator(mode="after")
    def validate_distinct_targets(self) -> "RootAgentChatConfigurationChangeRequest":
        if self.from_id == self.to_id:
            raise ValueError("'from_id' and 'to_id' must differ")
        return self


ChatConfigurationChangeRequest = Annotated[
    ModelChatConfigurationChangeRequest | RootAgentChatConfigurationChangeRequest,
    Field(discriminator="kind"),
]


class AgentRuntimeOverrides(BaseModel):
    """Per-run agent behavior that any chat surface may override."""

    model_config = ConfigDict(protected_namespaces=(), extra="forbid")

    model: SupportedModelId | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1)
    top_p: float | None = Field(default=None, ge=0, le=1)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    reasoning: ReasoningConfig | None = None
    reasoning_effort: ReasoningEffortValue | None = None
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: StrictBool | None = None
    reasoning_summary: Literal["auto", "concise", "detailed"] | None = None
    enable_reflection: StrictBool | None = None
    memory_policy: MemoryPolicy | None = None
    retrieval_mode: RetrievalMode | SkipJsonSchema[None] = None

    response_format: ResponseFormat | None = None

    @field_validator("response_format")
    @classmethod
    def validate_response_format(cls, value: ResponseFormat | None) -> ResponseFormat | None:
        if value is None:
            return None
        return validate_response_format(value)

    @model_validator(mode="after")
    def validate_model_capabilities(self) -> Self:
        if self.reasoning is not None and self.reasoning_effort is not None:
            raise ValueError("reasoning and legacy reasoning_effort cannot both be supplied")
        if self.model is not None:
            validate_model_response_format(self.model, self.response_format)
        return self


class ChatResponseVariant(BaseModel):
    """One variant of a multi-response (compare) turn.

    A variant overrides only what makes it distinct; anything left unset falls
    back to the turn's own overrides and then the agent default. An empty
    object is therefore a legitimate "same as the turn" variant, which is what
    a compare picker left untouched should send — never an empty-string model.
    Reasoning is chosen per model, so a variant on a different model states its
    own ``reasoning`` rather than taking the turn's.
    """

    model_config = ConfigDict(protected_namespaces=(), extra="forbid")

    model: SupportedModelId | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    reasoning: ReasoningConfig | None = None


def _validate_client_session_context(value: dict[str, Any]) -> dict[str, Any]:
    if "artifact_viewer_id" in value:
        viewer_id = value["artifact_viewer_id"]
        if not isinstance(viewer_id, str) or str(uuid.UUID(viewer_id)) != viewer_id:
            raise ValueError("artifact_viewer_id must be an exact UUID")
    return value


def _validate_client_timezone(value: str) -> str:
    return validate_timezone(value, field_name="client_timezone")


ClientSessionContext = Annotated[dict[str, Any], AfterValidator(_validate_client_session_context)]
ClientTimezone = Annotated[StrictStr, AfterValidator(_validate_client_timezone)]


class BaseAgentRequest(AgentRuntimeOverrides):
    """Clean request model with file attachment support."""

    # Hard-breaking: reject unknown fields at the API boundary.
    model_config = ConfigDict(protected_namespaces=(), extra="forbid")

    @field_validator("retrieval_mode", mode="before")
    @classmethod
    def reject_null_retrieval_mode(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("retrieval_mode cannot be null; omit it to use the agent setting")
        return value

    message: str = Field(..., max_length=AGENT_REQUEST_MESSAGE_MAX_CHARS)
    title: str | None = Field(default=None, max_length=255)
    # Continuation token: when present the server looks up the existing row
    # (404 if missing) and never treats this as a create. Omit for new threads;
    # the server returns the generated id in the response.
    conversation_id: str | None = None
    message_id: str
    call_id: str | None = None
    # Explicit protocol opt-in. Ordinary informational call_id traffic does
    # not consult the durable cancellation ledger.
    durable_cancellation: StrictBool = False
    durable_cancellation_scope_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    # Conversation origin columns. These are promoted out of metadata JSON so
    # the UI/API can filter, share, and back-link chats without custom DB logic.
    origin_type: str | None = None
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    conversation_access: ConversationAccessPolicy | None = None

    # Per-turn provenance: True when this turn was machine-initiated (an
    # autonomous workflow-node kickoff or a scheduled task) rather than typed
    # by a human. Drives sleep-time memory-write suppression for this turn
    # only; it does not affect auto-titling or conversation visibility, which
    # key off the conversation's origin type. When unset, the server falls
    # back to inferring it from the origin type (see execution.py).
    automated: bool | None = None

    # Where to deliver this turn's terminal outcome, for callers that do not
    # hold the request open. Without it an automated caller has to poll the
    # dedup replay to find out whether the run finished, which means choosing a
    # polling budget and treating its expiry as an outcome. With it the caller
    # can stop watching the clock entirely.
    #
    # ``callback_secret`` keys the HMAC over the delivered body so the receiver
    # can prove the callback came from this run rather than from anyone who
    # learned the URL. Both are write-only: they are never echoed in a response
    # or persisted anywhere a conversation reader can reach.
    callback_url: str | None = None
    callback_secret: str | None = None

    # File attachments
    attachment_ids: list[str] | None = None  # List of file IDs from upload

    # Knowledge base integration
    knowledge_bases: list[str] | None = None  # KB scope for tools and opt-in automatic search
    retrieval_options: RetrievalOptions | None = None  # Optional per-run KB search tuning

    # Skills override (allowlist; narrows agent's effective skill catalog for this run)
    skills: list[str] | None = None

    # Artifacts override (allowlist; narrows agent's effective artifact catalog for this run)
    artifacts: list[str] | None = None

    # Request-time prompt context supplied by SDK/client. These persist as
    # hidden model input with the turn, separate from visible chat content.
    prompt_blocks: list[InlinePromptBlock] | None = None
    prompt_block_removals: list[str] | None = None

    # Unified context references (CRM records, Slack channels/users, future sources)
    # Example: [{"ref_system": "crm", "ref_type": "account", "ref_id": "001xxx"},
    #           {"ref_system": "slack", "ref_type": "public_channel", "ref_id": "C0123..."}]
    context_refs: list[dict[str, Any]] | None = None

    # Execution control
    stream: bool = True
    verbose: bool = False
    # Opt into detailed debug capture for this turn: phase-trace rows and durable
    # LLM request snapshots (as-sent system prompt + tool schema + params). Off by
    # default so normal traffic persists no debug telemetry; the trace-view
    # endpoints only have data for debug turns.
    debug: StrictBool = False
    mcp_use_user_credential: StrictBool = False

    # Selector changes applied by this turn. These are persisted as durable,
    # timeline-visible system events but are explicitly excluded from LLM
    # history. The backend validates each target against the actual turn.
    chat_configuration_changes: list[ChatConfigurationChangeRequest] | None = Field(
        default=None,
        max_length=2,
    )

    # Compare variants. When set, the turn runs one completion per entry from
    # one prepared history — same user part, same checkpoint — each with its own
    # root_call_id and variant_index. Entries carry their own model/temperature
    # so the variants can actually differ; that per-variant override is the
    # point of compare, not an extra. ``None`` means the ordinary single
    # completion. The length bound is enforced rather than clamped: each entry
    # multiplies both token spend and tool side effects, so an out-of-range
    # list is a client bug and must not be repaired into a billable run.
    response_variants: list[ChatResponseVariant] | None = Field(default=None, min_length=2, max_length=3)

    # Fine-grained generation overrides
    max_turns: int | None = None
    voice: str | None = None
    style: str | None = None
    verbosity: str | None = None

    # Vision options
    image_detail: Literal["low", "high", "auto"] = "auto"

    # Conversation-aware KB query rewriting (off by default — costs one
    # extra LLM call per KB search). When True and there's prior
    # conversation history, the rewriter resolves pronouns/ellipsis
    # against the last few turns before the vector search.
    enable_query_rewrite: bool = False

    # Reasoning parameters (for GPT-5, o1, etc.)
    tool_choice: Literal["auto", "required"] | dict[str, Any] | None = None

    selected_tools: list[str] | None = Field(default=None, description=SELECTED_TOOLS_FIELD_DESCRIPTION)
    tool_approval_policies: ToolApprovalPoliciesRequest | None = None
    # Automation owner's grants for approval-gated tools (trusted workflow runs only).
    tool_pre_authorizations: list[ToolPreAuthorization] | None = None

    # Client context
    client_timezone: ClientTimezone | None = None  # IANA timezone, e.g. "America/New_York"
    session_context: ClientSessionContext | None = None  # Namespaced client context (page, selection, etc.)

    # Regenerate marker. When set to a persisted user-message part id, the
    # chat endpoint marks every active conversation part at or above that
    # message's seq as ``replaced_at = NOW()`` before persisting the new
    # turn. Active-view readers filter out replaced rows so the UI shows
    # only the newest attempt; cost / metric data is unaffected.
    regenerate_after_user_part_id: str | None = None
    # Failed-turn retry (ES-443). Re-runs the caller's latest failed root turn
    # under its original ``conversation_id``/``message_id``: the persisted user
    # message is reused, the failed run stays failed, and a new run answers it.
    # Explicit execution inputs must equal the accepted request; current authorized
    # server configuration may change. Transport fields may differ. Completed
    # turns reject explicit retry with 409; ordinary deduplication still replays.
    retry_failed_turn: StrictBool = False

    @field_validator("message")
    @classmethod
    def validate_required_message_string(cls, v: str) -> str:
        """Preserve substantive source text; keep context-only messages empty."""
        return v if v.strip() else ""

    @field_validator("message_id")
    @classmethod
    def validate_required_client_id(cls, v: str, info):
        """Reject malformed required client-owned IDs without repairing them."""
        return validate_exact_non_empty_string(v, info.field_name, required=True)

    @field_validator("title")
    @classmethod
    def validate_optional_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str):
            raise ValueError("'title' must be a string")
        normalized = v.strip()
        return normalized or None

    @field_validator("conversation_id")
    @classmethod
    def validate_optional_conversation_id(cls, v: str | None):
        """Reject malformed conversation_id while allowing None for new threads."""
        return validate_exact_non_empty_string(v, "conversation_id", required=False)

    @field_validator("call_id")
    @classmethod
    def validate_optional_call_id(cls, v: str | None):
        return _validate_optional_call_id(v)

    @model_validator(mode="after")
    def validate_durable_cancellation(self) -> "BaseAgentRequest":
        if self.durable_cancellation:
            if self.call_id is None:
                raise ValueError("durable_cancellation requires an exact call_id")
            if self.durable_cancellation_scope_id is None:
                raise ValueError("durable_cancellation requires its prepared server scope_id")
            if self.response_variants is not None:
                raise ValueError("durable_cancellation requires one root execution; response_variants is unsupported")
        elif self.durable_cancellation_scope_id is not None:
            raise ValueError("durable_cancellation_scope_id requires durable_cancellation=true")
        return self

    @field_validator("regenerate_after_user_part_id")
    @classmethod
    def validate_regenerate_after_user_part_id(cls, v: str | None):
        return validate_exact_non_empty_string(v, "regenerate_after_user_part_id", required=False)

    @field_validator("origin_type", "origin_id")
    @classmethod
    def validate_optional_origin_strings(cls, v: str | None, info):
        """Validate optional origin identifiers while rejecting blanks."""
        return _validate_origin_string(v, info.field_name)

    @field_validator("origin_type")
    @classmethod
    def validate_origin_type(cls, v: str | None):
        if v is not None and v not in CONVERSATION_ORIGIN_TYPES:
            raise ValueError(f"'origin_type' must be one of: {', '.join(sorted(CONVERSATION_ORIGIN_TYPES))}")
        if v == EXPERIMENT_ORIGIN_TYPE:
            raise ValueError("'experiment' origin is reserved for internal experiments.")
        return v

    @field_validator("origin_metadata")
    @classmethod
    def validate_origin_metadata(cls, v: dict[str, Any] | None):
        return _validate_origin_metadata(v)

    @field_validator("attachment_ids", "knowledge_bases", "skills", "artifacts", "prompt_block_removals")
    @classmethod
    def validate_optional_id_lists(cls, v: list[str] | None, info):
        """Validate optional ID lists to avoid blank values crossing boundaries."""
        if info.field_name == "attachment_ids":
            return _validate_attachment_id_list(v)
        return _validate_optional_id_list(v, info.field_name)

    @field_validator("chat_configuration_changes")
    @classmethod
    def validate_chat_configuration_change_kinds(
        cls,
        value: list[ChatConfigurationChangeRequest] | None,
    ) -> list[ChatConfigurationChangeRequest] | None:
        if value is None:
            return None
        kinds = [change.kind for change in value]
        if len(kinds) != len(set(kinds)):
            raise ValueError("'chat_configuration_changes' cannot contain duplicate kinds")
        return value

    @field_validator("selected_tools")
    @classmethod
    def validate_tool_filter_lists(cls, v: list[str] | None, info):
        return _validate_selected_tools(v, info.field_name)

    @field_validator("tool_approval_policies")
    @classmethod
    def validate_tool_approval_policy_size(cls, v: ToolApprovalPoliciesRequest | None):
        return _validate_tool_approval_policy_size(v)

    @field_validator("context_refs")
    @classmethod
    def validate_context_refs(cls, v: list[dict[str, Any]] | None):
        """Bound per-turn entity resolution fan-out and prompt-visible field sizes."""
        return _validate_context_refs(v)

    @field_validator("prompt_blocks")
    @classmethod
    def validate_prompt_blocks(cls, v: list[InlinePromptBlock] | None):
        return _validate_prompt_blocks_payload(v)

    @field_validator("session_context")
    @classmethod
    def validate_session_context(cls, v: dict[str, Any] | None):
        """Keep client-provided page/selection context bounded before prompt rendering."""
        return _validate_session_context(v)

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity_override(cls, value: str | None) -> str | None:
        return validate_verbosity(value) if value is not None else None

    @field_validator("voice")
    @classmethod
    def validate_voice_override(cls, value: str | None) -> str | None:
        return validate_voice(value) if value is not None else None

    @field_validator("style")
    @classmethod
    def validate_style_override(cls, value: str | None) -> str | None:
        return validate_style(value) if value is not None else None

    @field_validator("reasoning_summary")
    @classmethod
    def validate_reasoning_summary_override(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in REASONING_SUMMARY_VALUES:
            raise ValueError(f"'reasoning_summary' must be one of: {', '.join(sorted(REASONING_SUMMARY_VALUES))}")
        return value

    @field_validator("tool_choice")
    @classmethod
    def validate_tool_choice_override(
        cls, value: Literal["auto", "required"] | dict[str, Any] | None
    ) -> Literal["auto", "required"] | dict[str, Any] | None:
        if value is None or (isinstance(value, str) and value in {"auto", "required"}):
            return value
        if not isinstance(value, dict):
            raise ValueError("'tool_choice' must be 'auto', 'required', or a function choice object")
        function = value.get("function")
        if value.get("type") != "function" or not isinstance(function, dict):
            raise ValueError("'tool_choice' function choice must use {'type':'function','function':{'name': ...}}")
        name = function.get("name")
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("'tool_choice.function.name' must be a non-empty exact string")
        return value

    @model_validator(mode="after")
    def validate_failed_turn_retry(self) -> "BaseAgentRequest":
        if not self.retry_failed_turn:
            return self
        if self.conversation_id is None:
            raise ValueError("'retry_failed_turn' requires the failed turn's 'conversation_id'")
        if self.regenerate_after_user_part_id is not None:
            raise ValueError("'retry_failed_turn' cannot be combined with 'regenerate_after_user_part_id'")
        if self.response_variants is not None:
            raise ValueError("'retry_failed_turn' cannot be combined with 'response_variants'")
        return self

    @model_validator(mode="after")
    def validate_message_or_context_present(self) -> "BaseAgentRequest":
        if self.message:
            return self
        if self.attachment_ids or self.knowledge_bases or self.context_refs:
            return self
        raise ValueError("'message' cannot be empty without attachments, knowledge bases, or context references")

    @model_validator(mode="after")
    def validate_tool_approval_policies_match_selected_tools(self) -> "BaseAgentRequest":
        _validate_tool_approval_policy_selection(
            selected_tools=self.selected_tools,
            tool_approval_policies=self.tool_approval_policies,
        )
        return self

    @model_validator(mode="after")
    def validate_completion_callback(self) -> "BaseAgentRequest":
        """Reject a half-configured callback rather than silently downgrading it.

        A URL without a secret would be delivered unsigned, leaving the receiver
        no way to distinguish a real completion from anyone who guessed the
        endpoint — and a caller that parks on an unauthenticated callback is
        exactly the caller that cannot afford to be woken by a forgery. A secret
        without a URL is a caller that believes it configured delivery and will
        wait for something that is never sent. Both are better discovered here
        than hours later.
        """
        if (self.callback_url is None) != (self.callback_secret is None):
            raise ValueError("'callback_url' and 'callback_secret' must be provided together")
        if self.callback_url is None:
            return self
        for field_name in ("callback_url", "callback_secret"):
            validate_exact_non_empty_string(getattr(self, field_name), field_name, required=True)
        if len(self.callback_secret) < CALLBACK_SECRET_MIN_CHARS:
            raise ValueError(f"'callback_secret' must be at least {CALLBACK_SECRET_MIN_CHARS} characters")
        # Only the buffered path registers a callback. Accepting the field on a
        # surface that silently drops it is the worst outcome available: the
        # caller believes delivery is configured and waits out its whole
        # deadline for something that was never going to be sent.
        if self.stream:
            raise ValueError("'callback_url' is only supported on non-streaming requests")
        _validate_callback_url(self.callback_url)
        return self


class ToolCallRequest(BaseModel):
    """Request model for calling tools directly."""

    model_config = ConfigDict(extra="forbid")

    arguments: dict[str, Any]
    conversation_id: str | None = None
    message_id: str | None = None
    idempotency_key: str | None = None
    origin_type: str | None = None
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    automated: bool | None = None
    tool_approval_policies: ToolApprovalPoliciesRequest | None = None
    stream: bool = True
    # Opt into detailed debug capture for this turn: phase-trace rows and durable
    # LLM request snapshots. Off by default so normal direct-tool traffic
    # persists no debug telemetry.
    debug: StrictBool = False
    mcp_use_user_credential: StrictBool = False

    @field_validator("conversation_id", "message_id", "idempotency_key")
    @classmethod
    def validate_optional_ids(cls, v: str | None, info):
        """Reject malformed IDs while allowing direct one-shot calls."""
        return validate_exact_non_empty_string(v, info.field_name, required=False)

    @field_validator("arguments")
    @classmethod
    def validate_arguments(cls, v: dict[str, Any]):
        normalized = _validate_json_object(v, "arguments", TOOL_ARGUMENTS_MAX_BYTES)
        return normalized or {}

    @field_validator("origin_type", "origin_id")
    @classmethod
    def validate_optional_origin_strings(cls, v: str | None, info):
        return _validate_origin_string(v, info.field_name)

    @field_validator("origin_type")
    @classmethod
    def validate_origin_type(cls, v: str | None):
        if v is not None and v not in CONVERSATION_ORIGIN_TYPES:
            raise ValueError(f"'origin_type' must be one of: {', '.join(sorted(CONVERSATION_ORIGIN_TYPES))}")
        if v == EXPERIMENT_ORIGIN_TYPE:
            raise ValueError("'experiment' origin is reserved for internal experiments.")
        return v

    @field_validator("origin_metadata")
    @classmethod
    def validate_origin_metadata(cls, v: dict[str, Any] | None):
        return _validate_origin_metadata(v)

    @field_validator("tool_approval_policies")
    @classmethod
    def validate_tool_approval_policy_size(cls, v: ToolApprovalPoliciesRequest | None):
        return _validate_tool_approval_policy_size(v)


class SubAgentCallRequest(BaseAgentRequest):
    """Request model for calling sub-agents directly."""

    # Hard-breaking: reject unknown fields like `additional_context`
    model_config = ConfigDict(protected_namespaces=(), extra="forbid")

    # Per-run response preference overrides for this sub-agent call. These do
    # not come from user chat settings; they layer over the sub-agent's own
    # configured defaults for this invocation only.
    voice: str | None = None
    style: str | None = None

    @field_validator("voice")
    @classmethod
    def validate_voice_override(cls, value: str | None) -> str | None:
        return validate_voice(value) if value is not None else None

    @field_validator("style")
    @classmethod
    def validate_style_override(cls, value: str | None) -> str | None:
        return validate_style(value) if value is not None else None

    @field_validator("response_variants")
    @classmethod
    def reject_response_variants(cls, value: list[ChatResponseVariant] | None) -> None:
        """Compare variants are a chat-surface feature.

        A direct sub-agent call returns exactly one result to its caller, so
        there is nowhere to put variants 2..N. Reject rather than silently
        ignoring the field, which would bill one completion while the client
        believes it asked for several.
        """
        if value is not None:
            raise ValueError("'response_variants' is not supported for sub-agent calls")
        return None

    @field_validator("callback_url", "callback_secret")
    @classmethod
    def reject_completion_callback(cls, value: str | None, info: ValidationInfo) -> None:
        """Completion callbacks are wired on the chat surface only.

        These fields are inherited from ``BaseAgentRequest``, and this endpoint
        never registers them — it would accept the pair, validate it, start a
        run, and deliver nothing, leaving a caller that parked on the callback
        waiting out its whole deadline. That silent drop is strictly worse than
        a 422, so reject here until the surface actually registers one.
        """
        if value is not None:
            raise ValueError(f"'{info.field_name}' is not supported for sub-agent calls")
        return None


class ReflectionCapabilityRequest(BaseModel):
    """Request model for the reflection capability endpoint.

    Legacy ``query`` and retrieval-planning fields are intentionally rejected:
    reflection is the only remaining direct capability endpoint.
    """

    model_config = ConfigDict(extra="forbid")

    original_query: str
    response: str
    call_id: str | None = None
    conversation_id: str | None = None

    @field_validator("original_query", "response")
    @classmethod
    def validate_reflection_text(cls, value: str, info: ValidationInfo) -> str:
        return cast(str, validate_exact_non_empty_string(value, info.field_name, required=True))

    @field_validator("conversation_id")
    @classmethod
    def validate_optional_conversation_id(cls, v: str | None):
        return validate_exact_non_empty_string(v, "conversation_id", required=False)

    @field_validator("call_id")
    @classmethod
    def validate_optional_call_id(cls, v: str | None):
        return _validate_optional_call_id(v)


class IntegrationDependencyRequest(BaseModel):
    """Integration dependency declared for a customer tool."""

    model_config = ConfigDict(extra="forbid")

    integration_id: str = Field(..., min_length=1, max_length=128)
    mode: Literal["required", "optional", "runtime_only"]


class ToolRegistrationRequest(BaseModel):
    """Request model for registering tools."""

    model_config = ConfigDict(extra="forbid")

    assign_to_agent: StrictBool = Field(default=True, description="Assign the created tool to the target agent")

    name: str = Field(..., max_length=128)
    description: str = Field(..., max_length=TOOL_TEXT_MAX_CHARS)
    function_code: str = Field(
        ...,
        max_length=TOOL_FUNCTION_CODE_MAX_CHARS,
        description="JavaScript/TypeScript source for the Deno sandbox",
    )
    parameters: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    group: str | None = Field(default=None, max_length=128)
    # UI/visual metadata
    icon: str | None = Field(default=None, max_length=128)
    icon_type: str | None = Field(default=None, max_length=64)
    icon_color: str | None = Field(default=None, max_length=64)
    icon_variant: str | None = Field(default=None, max_length=64)
    animation_type: str | None = Field(default=None, max_length=64)
    timeline_source: str | None = Field(default=None, max_length=64)
    show_in_timeline: bool = True
    show_in_panel: bool = False
    require_approval: bool = False
    evictable: bool = False
    auth: Literal["user", "service", "internal"] | None = None
    supports_async: StrictBool = False
    # Schema/UX
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    # Security/runtime
    secure_execution: bool = True
    sandbox_mode: Literal["deno"] = "deno"
    export_name: str | None = Field(default=None, max_length=128)
    param_names: list[str] | None = None
    network_allowlist: list[str] = Field(default_factory=list)
    integration_dependencies: list[dict[str, Any]] | None = None
    execution_timeout: float | None = Field(default=None, ge=1, le=300)
    # Optional LLM usage inside the tool
    llm_usage: dict[str, Any] | None = None
    # Optional client credentials toggles/config
    credentials: dict[str, Any] | None = None
    client_dependencies: list[str] = Field(default_factory=list)

    @field_validator("parameters", "args_schema", "param_descriptions", "llm_usage", "credentials")
    @classmethod
    def validate_json_configs(cls, v: dict[str, Any] | None, info):
        return _validate_json_object(v, info.field_name, TOOL_SCHEMA_MAX_BYTES)

    @field_validator("client_dependencies")
    @classmethod
    def validate_client_dependencies(cls, v: list[str] | None, info):
        return _validate_optional_id_list(v, info.field_name) or []

    @field_validator("param_names")
    @classmethod
    def validate_param_names(cls, v: list[str] | None, info):
        return _validate_optional_id_list(v, info.field_name)

    @field_validator("network_allowlist")
    @classmethod
    def validate_network_allowlist(cls, v: list[str] | None, info):
        return _validate_network_allowlist(v, info.field_name)

    @field_validator("integration_dependencies", mode="before")
    @classmethod
    def validate_integration_dependencies(cls, value: list[dict[str, Any]] | None):
        return _normalize_request_integration_dependencies(value, field_name="integration_dependencies")


class ToolUpdateRequest(BaseModel):
    """Request model for updating persistent user-created tools."""

    model_config = ConfigDict(extra="forbid")

    description: str | None = Field(default=None, max_length=TOOL_TEXT_MAX_CHARS)
    function_code: str | None = Field(default=None, max_length=TOOL_FUNCTION_CODE_MAX_CHARS)
    parameters: dict[str, Any] | None = None
    tags: list[str] | None = None
    group: str | None = Field(default=None, max_length=128)
    icon: str | None = Field(default=None, max_length=128)
    icon_type: str | None = Field(default=None, max_length=64)
    icon_color: str | None = Field(default=None, max_length=64)
    icon_variant: str | None = Field(default=None, max_length=64)
    animation_type: str | None = Field(default=None, max_length=64)
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    secure_execution: bool | None = None
    sandbox_mode: Literal["deno"] | None = None
    export_name: str | None = Field(default=None, max_length=128)
    param_names: list[str] | None = None
    network_allowlist: list[str] | None = None
    integration_dependencies: list[dict[str, Any]] | None = None
    execution_timeout: float | None = Field(default=None, ge=1, le=300)
    require_approval: bool | None = None
    evictable: bool | None = None
    auth: Literal["user", "service", "internal"] | None = None
    supports_async: StrictBool | None = None
    llm_usage: dict[str, Any] | None = None
    credentials: dict[str, Any] | None = None
    client_dependencies: list[str] | None = None
    expected_revision: int | None = Field(default=None, ge=1)

    @field_validator("parameters", "args_schema", "param_descriptions", "llm_usage", "credentials")
    @classmethod
    def validate_json_configs(cls, v: dict[str, Any] | None, info):
        return _validate_json_object(v, info.field_name, TOOL_SCHEMA_MAX_BYTES)

    @field_validator("client_dependencies")
    @classmethod
    def validate_client_dependencies(cls, v: list[str] | None, info):
        return _validate_optional_id_list(v, info.field_name)

    @field_validator("param_names")
    @classmethod
    def validate_param_names(cls, v: list[str] | None, info):
        return _validate_optional_id_list(v, info.field_name)

    @field_validator("network_allowlist")
    @classmethod
    def validate_network_allowlist(cls, v: list[str] | None, info):
        return _validate_network_allowlist(v, info.field_name)

    @field_validator("integration_dependencies", mode="before")
    @classmethod
    def validate_update_integration_dependencies(cls, value: list[dict[str, Any]] | None):
        return _normalize_request_integration_dependencies(value, field_name="integration_dependencies")


class ToolGenerationRequest(BaseModel):
    """Request model to generate tool function code via LLM."""

    model_config = ConfigDict(protected_namespaces=(), extra="forbid")

    specification: str = Field(..., max_length=TOOL_TEXT_MAX_CHARS)
    # Optional structured inputs definition from UI
    inputs: list[dict[str, Any]] | None = None  # [{name, type, required, description}]
    output_structure: dict[str, Any] | None = None
    system_prompt: str | None = Field(default=None, max_length=TOOL_TEXT_MAX_CHARS)
    model: SupportedModelId | None = None
    temperature: float | None = None
    # Visual/behavior cues
    name: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=TOOL_TEXT_MAX_CHARS)
    icon: str | None = None
    tags: list[str] | None = None
    group: str | None = None
    # Authoring context
    attachment_ids: list[str] | None = None
    knowledge_bases: list[str] | None = None

    @field_validator("attachment_ids")
    @classmethod
    def validate_attachment_ids(cls, v: list[str] | None):
        return _validate_attachment_id_list(v)

    @field_validator("inputs")
    @classmethod
    def validate_inputs(cls, v: list[dict[str, Any]] | None):
        return _validate_json_payload(v, "inputs", TOOL_SCHEMA_MAX_BYTES)

    @field_validator("output_structure")
    @classmethod
    def validate_output_structure(cls, v: dict[str, Any] | None):
        return _validate_json_object(v, "output_structure", TOOL_SCHEMA_MAX_BYTES)


class ToolGenerationResponse(BaseModel):
    """Generated tool code and the authoring metadata that accompanies it."""

    model_config = ConfigDict(extra="forbid")

    function_code: str
    name: str | None
    description: str | None
    icon: str | None
    tags: list[str]
    group: str | None
    args_schema: dict[str, Any]
    export_name: str


class ToolDryRunRequest(BaseModel):
    """Request model to dry-run tool code in sandbox with mock/user inputs."""

    model_config = ConfigDict(extra="forbid")

    function_code: str = Field(..., max_length=TOOL_FUNCTION_CODE_MAX_CHARS)
    arguments: dict[str, Any] = Field(default_factory=dict)
    # Optional hints
    args_schema: dict[str, Any] | None = None
    sandbox_mode: Literal["deno"] = "deno"
    export_name: str | None = Field(default=None, max_length=128)
    param_names: list[str] | None = None
    network_allowlist: list[str] = Field(default_factory=list)
    execution_timeout: float | None = Field(default=None, ge=1, le=300)
    auth: Literal["user", "service", "internal"] | None = None
    supports_async: StrictBool = False
    # Context
    attachment_ids: list[str] | None = None
    knowledge_bases: list[str] | None = None
    # Optional LLM usage in sandbox (Phase 2 for proxying; accepted now for forward-compat)
    llm_usage: dict[str, Any] | None = None

    @field_validator("attachment_ids")
    @classmethod
    def validate_attachment_ids(cls, v: list[str] | None):
        return _validate_attachment_id_list(v)

    @field_validator("arguments")
    @classmethod
    def validate_arguments(cls, v: dict[str, Any] | None):
        # Match ToolCallRequest.validate_arguments — direct-call and dry-run
        # share the argument-payload semantic, so they must share the cap.
        return _validate_json_object(v, "arguments", TOOL_ARGUMENTS_MAX_BYTES) or {}

    @field_validator("args_schema", "llm_usage")
    @classmethod
    def validate_schema_configs(cls, v: dict[str, Any] | None, info):
        return _validate_json_object(v, info.field_name, TOOL_SCHEMA_MAX_BYTES)

    @field_validator("param_names")
    @classmethod
    def validate_param_names(cls, v: list[str] | None, info):
        return _validate_optional_id_list(v, info.field_name)

    @field_validator("network_allowlist")
    @classmethod
    def validate_network_allowlist(cls, v: list[str] | None, info):
        return _validate_network_allowlist(v, info.field_name)


class AgentConfigResponse(BaseModel):
    """Response model for agent configuration."""

    name: str
    description: str | None
    icon: str | None
    icon_color: str | None = None
    llm_config: dict[str, Any]
    memory_policy: MemoryPolicy
    retrieval_mode: RetrievalMode = "both"
    additional_context: dict[str, Any] | None
    max_turns: int
    voice: str
    style: str
    verbosity: str
    prompt_chips: list[PromptChip]
    prompt_chips_source: PromptChipSource
    default_prompt_chips: list[PromptChip]
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    enable_reflection: bool
    max_reflection_attempts: int
    # Stored value: null for an inheriting agent, a concrete id when pinned.
    reflection_model: JsonSchemaModelId | None
    image_generation_model: ImageGenerationModelId | None
    reflection_criteria: str | None = None
    tenant_configurable_llm: bool
    tool_ids: list[str]
    kb_ids: list[str]
    skill_ids: list[str]
    artifact_ids: list[str]
    guardrail_ids: list[str]
    mention_type_keys: list[str] | None = None
    tool_count: int = Field(description=AGENT_TOOL_COUNT_DESCRIPTION)
    sub_agent_count: int


class AgentConfigUpdate(BaseModel):
    """Request model for updating agent configuration."""

    model_config = ConfigDict(extra="forbid")

    description: str | SkipJsonSchema[None] = None
    icon: str | SkipJsonSchema[None] = None
    icon_type: str | SkipJsonSchema[None] = None
    icon_color: str | SkipJsonSchema[None] = None
    llm_config: dict[str, Any] | SkipJsonSchema[None] = None
    memory_policy: MemoryPolicy | SkipJsonSchema[None] = None
    retrieval_mode: RetrievalMode | SkipJsonSchema[None] = None
    additional_context: dict[str, Any] | SkipJsonSchema[None] = None
    max_turns: int | SkipJsonSchema[None] = None
    voice: str | SkipJsonSchema[None] = None
    style: str | SkipJsonSchema[None] = None
    verbosity: str | SkipJsonSchema[None] = None
    prompt_chips: list[PromptChip] | None = Field(default=None, max_length=PROMPT_CHIP_MAX_ITEMS)
    kb_retrieval_options: KBRetrievalOptions | SkipJsonSchema[None] = None
    enable_reflection: bool | SkipJsonSchema[None] = None
    max_reflection_attempts: ReflectionAttemptCount | SkipJsonSchema[None] = None
    # Null is a MEANINGFUL update: switch the agent to inherit the tenant/global
    # judge. Exempted from the null-guard below.
    reflection_model: JsonSchemaModelId | None = None
    image_generation_model: ImageGenerationModelId | None = None
    reflection_criteria: ReflectionCriteria | SkipJsonSchema[None] = None
    tool_ids: list[str] | SkipJsonSchema[None] = None
    kb_ids: list[str] | SkipJsonSchema[None] = None
    skill_ids: list[str] | SkipJsonSchema[None] = None
    artifact_ids: list[str] | SkipJsonSchema[None] = None
    guardrail_ids: list[str] | SkipJsonSchema[None] = None
    tool_approval_overrides: dict[str, StrictBool] | SkipJsonSchema[None] = None
    mention_type_keys: list[str] | None = None

    @model_validator(mode="after")
    def reject_ambiguous_null_updates(self) -> Self:
        """Keep omission distinct from the explicit reset operations.

        ``reflection_model`` is exempt: null is a real value (switch to inherit
        the tenant/global judge), not "leave unchanged". ``reflection_criteria``
        is exempt too: null clears the rubric addendum.
        """
        nullable_fields = {
            "prompt_chips",
            "mention_type_keys",
            "reflection_model",
            "image_generation_model",
            "reflection_criteria",
        }
        invalid_fields = sorted(
            field_name for field_name in self.model_fields_set - nullable_fields if getattr(self, field_name) is None
        )
        if invalid_fields:
            raise ValueError(
                f"Fields cannot be null; omit them to preserve existing values: {', '.join(invalid_fields)}"
            )
        return self

    @field_validator("tool_ids")
    @classmethod
    def validate_tool_ids(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        return cls.validate_resource_ids(
            value,
            info,
            max_items=AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
        )

    @field_validator("kb_ids", "skill_ids", "artifact_ids")
    @classmethod
    def validate_resource_ids(
        cls,
        value: list[str] | None,
        info: ValidationInfo,
        *,
        max_items: int = REQUEST_ID_LIST_MAX_ITEMS,
    ) -> list[str] | None:
        if value is None:
            raise ValueError(f"'{info.field_name}' cannot be null; omit it or send a list")
        max_items = (
            AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS if info.field_name == "tool_ids" else REQUEST_ID_LIST_MAX_ITEMS
        )
        return validate_resource_uuid_ids(value, info.field_name, max_items=max_items)

    @field_validator("guardrail_ids")
    @classmethod
    def validate_guardrail_ids(cls, value: list[str] | None, info: ValidationInfo) -> list[str] | None:
        return _validate_optional_id_list(value, info.field_name)

    @field_validator("voice")
    @classmethod
    def validate_voice_setting(cls, value: str | None) -> str | None:
        return validate_voice(value) if value is not None else None

    @field_validator("style")
    @classmethod
    def validate_style_setting(cls, value: str | None) -> str | None:
        return validate_style(value) if value is not None else None

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity_setting(cls, value: str | None) -> str | None:
        return validate_verbosity(value) if value is not None else None

    @field_validator("mention_type_keys")
    @classmethod
    def validate_mention_type_key_selection(cls, value: list[str] | None) -> list[str] | None:
        return validate_mention_type_keys(value)

    @field_validator("llm_config")
    @classmethod
    def validate_llm_config_setting(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_llm_config_update(value) if value is not None else None


# =============================================================================
# PROMPT CONFIGURATION MODELS
# =============================================================================


class PromptBlockCreateMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["create"]
    block_id: str = Field(max_length=PROMPT_BLOCK_NAME_MAX_CHARS)
    block_type: Literal["static", "dynamic"]
    body: str = Field(max_length=PROMPT_BLOCK_BODY_MAX_CHARS)
    description: str = Field(max_length=1024)
    message: Literal["system", "user"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None = Field(default=None, strict=True)
    enabled: bool = True

    @field_validator("block_id")
    @classmethod
    def validate_block_id(cls, value: str) -> str:
        return validate_prompt_block_name(value)

    @field_validator("body")
    @classmethod
    def validate_mutation_body(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Prompt block body cannot be blank")
        return value

    @field_validator("tags")
    @classmethod
    def validate_mutation_tags(cls, value: list[str]) -> list[str]:
        return validate_prompt_tags(value)

    @model_validator(mode="after")
    def validate_mutation_placement(self) -> "PromptBlockCreateMutation":
        validate_prompt_block_placement(scope=self.scope, message=self.message, block_name=self.block_id)
        if self.block_type == "static" and self.message != "system":
            raise ValueError("Static literal blocks must use the system message lane")
        if self.block_type == "static" and self.scope != "conversation":
            raise ValueError("Static literal blocks must use conversation scope")
        return self


class PromptBlockUpdateMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["update"]
    block_id: str = Field(max_length=PROMPT_BLOCK_NAME_MAX_CHARS)
    expected_revision: int | None = Field(default=None, ge=1, strict=True)
    body: str | None = Field(default=None, max_length=PROMPT_BLOCK_BODY_MAX_CHARS)
    description: str | None = Field(default=None, max_length=1024)
    message: Literal["system", "user"] | None = None
    mode: Literal["cached", "real_time"] | None = None
    scope: Literal["conversation", "turn"] | None = None
    tags: list[str] | None = None
    order: int | None = Field(default=None, strict=True)
    enabled: bool | None = None

    @field_validator("block_id")
    @classmethod
    def validate_block_id(cls, value: str) -> str:
        return validate_prompt_block_name(value)

    @field_validator("body")
    @classmethod
    def validate_optional_mutation_body(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Prompt block body cannot be blank")
        return value

    @field_validator("tags")
    @classmethod
    def validate_mutation_tags(cls, value: list[str] | None) -> list[str] | None:
        return validate_prompt_tags(value) if value is not None else None

    @model_validator(mode="after")
    def validate_mutation_placement(self) -> "PromptBlockUpdateMutation":
        if all(
            value is None
            for value in (
                self.body,
                self.description,
                self.message,
                self.mode,
                self.scope,
                self.tags,
                self.order,
                self.enabled,
            )
        ):
            raise ValueError("Prompt block update must change at least one field")
        if self.scope is not None or self.message is not None:
            if self.scope is None or self.message is None:
                raise ValueError("Prompt block update must provide scope and message together")
            validate_prompt_block_placement(scope=self.scope, message=self.message, block_name=self.block_id)
        return self


class PromptBlockResetMutation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["reset"]
    block_id: str = Field(max_length=PROMPT_BLOCK_NAME_MAX_CHARS)
    expected_revision: int = Field(ge=1, strict=True)

    @field_validator("block_id")
    @classmethod
    def validate_block_id(cls, value: str) -> str:
        return validate_prompt_block_name(value)


PromptBlockMutation = Annotated[
    PromptBlockCreateMutation | PromptBlockUpdateMutation | PromptBlockResetMutation,
    Field(discriminator="action"),
]


class PromptConfigurationDraft(BaseModel):
    """Unpublished Prompt Builder composition and block mutations."""

    model_config = ConfigDict(extra="forbid")

    block_ids: list[str] = Field(max_length=PROMPT_BLOCK_MAX_ITEMS)
    block_mutations: list[PromptBlockMutation] = Field(default_factory=list, max_length=PROMPT_BLOCK_MAX_ITEMS)

    @field_validator("block_ids", mode="before")
    @classmethod
    def validate_block_ids(cls, value: Any, info: ValidationInfo) -> list[str]:
        return validate_prompt_block_ids(value, field_name=info.field_name)

    @field_validator("block_mutations")
    @classmethod
    def validate_unique_block_mutations(cls, value: list[PromptBlockMutation]) -> list[PromptBlockMutation]:
        block_ids = [mutation.block_id for mutation in value]
        if len(block_ids) != len(set(block_ids)):
            raise ValueError("block_mutations contains duplicate block ids")
        return value


class PromptConfigurationRequest(PromptConfigurationDraft):
    """Atomic publish request with composition and catalog optimistic locks."""

    expected_revision: int = Field(ge=1, strict=True)
    expected_catalog_revision: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class PromptConfigurationResponse(BaseModel):
    """Response model for prompt configuration."""

    agent_name: str
    block_ids: list[str]
    effective_block_ids: list[str]
    last_updated: str
    scope: Literal["tenant_default"]
    configuration_source: Literal["system", "user"]
    revision: int = Field(ge=1)
    catalog_revision: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")

    @field_validator("block_ids", mode="before")
    @classmethod
    def validate_block_ids(cls, value: Any, info: ValidationInfo) -> list[str]:
        return validate_prompt_block_ids(value, field_name=info.field_name)


class AgentPromptPreviewDefinition(BaseModel):
    """Exact editor definition used only for a read-only prompt preview."""

    model_config = ConfigDict(extra="forbid")

    agent_type: Literal["agent", "sub_agent"] = "agent"
    name: str = Field(max_length=255)
    description: str
    voice: str
    style: str
    verbosity: str
    retrieval_mode: RetrievalMode = "both"
    memory_policy: MemoryPolicy = Field(default_factory=MemoryPolicy)
    kb_retrieval_options: KBRetrievalOptions = Field(default_factory=KBRetrievalOptions)
    tool_ids: list[str] = Field(default_factory=list)
    kb_ids: list[str] = Field(default_factory=list)
    skill_ids: list[str] = Field(default_factory=list)
    artifact_ids: list[str] = Field(default_factory=list)

    @field_validator("voice")
    @classmethod
    def validate_voice_setting(cls, value: str) -> str:
        return validate_voice(value)

    @field_validator("style")
    @classmethod
    def validate_style_setting(cls, value: str) -> str:
        return validate_style(value)

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity_setting(cls, value: str) -> str:
        return validate_verbosity(value)

    @field_validator("tool_ids")
    @classmethod
    def validate_tool_ids(cls, value: list[str]) -> list[str]:
        return (
            validate_resource_uuid_ids(
                value,
                "tool_ids",
                max_items=AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
            )
            or []
        )

    @field_validator("kb_ids", "skill_ids", "artifact_ids")
    @classmethod
    def validate_resource_ids(cls, value: list[str], info: ValidationInfo) -> list[str]:
        return validate_resource_uuid_ids(value, info.field_name) or []


class SystemPromptPreviewRequest(BaseModel):
    """Request model for previewing the full system prompt."""

    model_config = ConfigDict(extra="forbid")

    agent_draft: AgentPromptPreviewDefinition | None = None
    message: str | None = Field(default="", max_length=AGENT_REQUEST_MESSAGE_MAX_CHARS)
    attachment_ids: list[str] | None = None
    knowledge_bases: list[str] | None = None
    skills: list[str] | None = None
    artifacts: list[str] | None = None
    context_refs: list[dict[str, Any]] | None = None
    model: SupportedModelId | None = None
    image_detail: Literal["low", "high", "auto"] = "auto"
    client_timezone: ClientTimezone | None = None
    session_context: ClientSessionContext | None = None
    memory_policy: MemoryPolicy | None = None
    prompt_blocks: list[InlinePromptBlock] | None = None
    prompt_config: PromptConfigurationDraft | None = None
    invocation_mode: AgentInvocationMode = AgentInvocationMode.DIRECT

    @field_validator("attachment_ids", "knowledge_bases", "skills", "artifacts")
    @classmethod
    def validate_optional_id_lists(cls, v: list[str] | None, info):
        if info.field_name == "attachment_ids":
            return _validate_attachment_id_list(v)
        return _validate_optional_id_list(v, info.field_name)

    @field_validator("context_refs")
    @classmethod
    def validate_context_refs(cls, v: list[dict[str, Any]] | None):
        return _validate_context_refs(v)

    @field_validator("prompt_blocks")
    @classmethod
    def validate_prompt_blocks(cls, v: list[InlinePromptBlock] | None):
        return _validate_prompt_blocks_payload(v)

    @field_validator("session_context")
    @classmethod
    def validate_session_context(cls, v: dict[str, Any] | None):
        return _validate_session_context(v)


class ProspectiveSystemPromptPreviewRequest(AgentPromptPreviewDefinition):
    """Full prompt preview for a not-yet-persisted agent definition."""

    invocation_mode: AgentInvocationMode
    prompt_config: PromptConfigurationDraft
    message: str | None = Field(default="", max_length=AGENT_REQUEST_MESSAGE_MAX_CHARS)
    client_timezone: ClientTimezone | None = None

    @model_validator(mode="after")
    def validate_create_only_mutations(self) -> "ProspectiveSystemPromptPreviewRequest":
        if any(mutation.action != "create" for mutation in self.prompt_config.block_mutations):
            raise ValueError("Prospective prompt preview accepts create mutations only")
        return self


class RenderedPromptBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    body: str


class AssignedPromptBlock(BaseModel):
    model_config = ConfigDict(extra="forbid")

    block_id: str
    label: str


class UnavailablePromptSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    section: Literal["tools", "skills", "artifacts", "knowledge_bases", "sub_agents"]
    reason: str


class SystemPromptPreviewResponse(BaseModel):
    """Response model for the outbound LLM prompt preview."""

    system_prompt: str
    messages: list[dict[str, Any]]
    tokens_estimated: int
    assigned_blocks: list[AssignedPromptBlock]
    rendered_blocks: list[RenderedPromptBlock]
    invocation_mode: AgentInvocationMode
    unavailable_sections: list[UnavailablePromptSection]


class PromptBlocksResponse(BaseModel):
    """Response model for listing prompt blocks."""

    model_config = ConfigDict(extra="forbid")

    blocks: list[PromptBlockCatalogItem]
    block_ids: list[str]
    available_categories: list[str]
    catalog_revision: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")
    available_inputs: list[PromptTemplateInput]


class PromptEditorStateResponse(BaseModel):
    """One consistent catalog and saved configuration for Prompt Builder."""

    model_config = ConfigDict(extra="forbid")

    catalog: PromptBlocksResponse
    configuration: PromptConfigurationResponse


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def set_agent_registry(registry):
    """Set the agent registry reference. Called during application startup."""
    agent_registry_provider.set_agent_registry(registry)


def get_agent_registry():
    """Get the agent registry."""
    return agent_registry_provider.get_agent_registry()


async def invalidate_runtime_caches_after_commit(
    *agent_ids: str,
    tools: bool,
    operation: str,
    tool_state: GlobalToolRegistry,
    registry_factory: Callable[[], DatabaseBackedRegistry],
) -> None:
    """Best-effort cache invalidation after an irreversible database commit."""
    unique_agent_ids = list(dict.fromkeys(agent_ids))

    def warn(action: str, cache: str, exc: Exception, agent_id: str | None = None) -> None:
        data = {"operation": operation, "agent_ids": unique_agent_ids, "cache": cache}
        if agent_id is not None:
            data["agent_id"] = agent_id
        logger.warning(
            f"Failed to {action} after committed {operation}: {redact_text(str(exc))}",
            event="agent.cache_invalidation_failed",
            data=data,
        )

    tenant_id = get_current_tenant()
    if tenant_id is not None:
        try:
            # Complete the existing broadcast before the next worker reads the
            # independently cached resource disclosures.
            invalidation = invalidate_tenant_prompt_block_cache(tenant_id)
            if invalidation is not None:
                await invalidation
        except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
            warn("invalidate prompt blocks", "prompt_blocks", exc)

    if tools:
        try:
            tool_state.invalidate_tenant_state()
        except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
            warn("invalidate tenant tool state", "tools", exc)

    try:
        registry = registry_factory()
    except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
        warn("acquire agent registry", "agent_registry", exc)
        return

    cache_ids: tuple[str | None, ...] = tuple(unique_agent_ids) or (None,)
    for agent_id in cache_ids:
        try:
            await registry.invalidate_cache(agent_id)
        except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
            warn("invalidate agent cache", "agent", exc, agent_id)


async def invalidate_agent_resource_runtime_cache(
    agent_id: str,
    *,
    tools: bool,
    operation: str,
) -> None:
    """Invalidate the agent tree and tenant tool state after resource changes."""
    await invalidate_runtime_caches_after_commit(
        agent_id,
        tools=tools,
        operation=operation,
        tool_state=tool_registry,
        registry_factory=get_agent_registry,
    )


async def invalidate_tenant_runtime_caches(*, tools: bool, operation: str) -> None:
    """Best-effort invalidation of every cached agent tree (and optionally tenant tool state)
    after a committed tenant-wide catalog mutation."""
    await invalidate_runtime_caches_after_commit(
        tools=tools,
        operation=operation,
        tool_state=tool_registry,
        registry_factory=get_agent_registry,
    )


async def attach_agent_resource_with_required_tools(
    db: Any,
    agent_db_id: str,
    *,
    operation: str,
    resource_type: AgentResourceType,
    resource_id: str,
    authorize_kb_assignment: KnowledgeBaseAssignmentAuthorizer | None = None,
) -> None:
    """Attach one agent resource transactionally and invalidate runtime state."""
    try:
        authorization_kwargs = (
            {"authorize_kb_assignment": authorize_kb_assignment} if authorize_kb_assignment is not None else {}
        )
        await attach_agent_resource_with_required_tools_in_transaction(
            db,
            agent_db_id,
            resource_type=resource_type,
            resource_id=resource_id,
            **authorization_kwargs,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await invalidate_agent_resource_runtime_cache(agent_db_id, tools=True, operation=operation)


async def detach_agent_resource(
    agent_db_id: str,
    *,
    operation: str,
    unassign: Callable[[], Awaitable[bool]],
    not_assigned_detail: str,
) -> None:
    """Detach or disable one agent resource and invalidate its runtime tree.

    A resource another selection still includes is protected: the removal rolls
    back and returns HTTP 409 naming the owners.
    """
    try:
        removed = await unassign()
    except RequiredResourceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=not_assigned_detail)
    await invalidate_agent_resource_runtime_cache(agent_db_id, tools=False, operation=operation)


async def invalidate_agent_runtime_cache(
    operation: str,
    *,
    registry_factory: Callable[[], Any] | None = None,
    raise_on_failure: bool = True,
) -> None:
    """Invalidate cached agent trees after an integration mutation."""
    try:
        registry = (registry_factory or get_agent_registry)()
        await registry.invalidate_cache()
    except Exception as exc:  # noqa: BLE001 - the mutation already committed; expose a safe failure.
        logger_method = logger.error if raise_on_failure else logger.warning
        logger_method(
            f"Integration mutation committed but agent cache invalidation failed after {operation}: "
            f"{redact_text(str(exc), max_chars=500)}",
            event="integration.agent_cache_invalidation_failed",
            data={"operation": operation},
            exc_info=True,
        )
        if not raise_on_failure:
            return
        raise HTTPException(
            status_code=500,
            detail="Integration mutation committed but agent cache invalidation failed",
        ) from exc


async def get_agent_by_id(agent_id: str) -> Agent:
    """Get agent by ID or raise HTTPException."""
    try:
        validated_agent_id = validate_exact_non_empty_string(agent_id, "agent_id", required=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Agent ID is required") from None
    assert validated_agent_id is not None

    registry = get_agent_registry()

    agent = await registry.get_agent_by_id(validated_agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail=f"Agent with ID '{validated_agent_id}' not found")
    from framework.agents.access import agent_is_accessible
    from framework.context.tool_context import get_auth_principal

    if not agent_is_accessible(agent.name, get_auth_principal()):
        raise HTTPException(status_code=403, detail="Tenant admin permission required for this agent.")
    return agent


async def require_main_agent(*, detail: str = "MainAgent not available") -> Agent:
    """Resolve the configured MainAgent from the registry or 503.

    Endpoints that funnel a request through MainAgent (chat preload, email
    drafting) share the same lookup. The ``detail`` override lets callers
    surface a feature-specific message (e.g. "Email drafting agent not
    available") without duplicating the registry lookup + guard pair.
    """
    from config.settings import MAIN_AGENT_NAME

    agent = await get_agent_registry().get_agent_by_name(MAIN_AGENT_NAME)
    if not agent:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)
    return agent


async def get_artifact_lock(
    artifact_id: str,
    *,
    locks: dict[str, asyncio.Lock],
    guard: asyncio.Lock,
) -> asyncio.Lock:
    """Get-or-create a process-local per-artifact lock, serialized by ``guard``.

    Each artifact-side-effect endpoint (task creation, meeting scheduling,
    automation creation) keeps its own ``locks`` dict + ``guard`` so that
    overlapping requests for the same artifact_id serialize without blocking
    unrelated artifacts. The lookup-or-insert is guarded so two concurrent
    callers cannot each install a separate lock for the same artifact.
    """
    async with guard:
        existing = locks.get(artifact_id)
        if existing is not None:
            return existing
        new = asyncio.Lock()
        locks[artifact_id] = new
        return new


async def release_artifact_lock(
    artifact_id: str,
    artifact_lock: asyncio.Lock,
    *,
    locks: dict[str, asyncio.Lock],
    guard: asyncio.Lock,
) -> None:
    """Drop a process-local per-artifact lock when no other waiter holds it.

    Pairs with :func:`get_artifact_lock`: only the exact lock instance the
    caller installed is removed, and only when it is currently unheld. This
    keeps unrelated waiters that are mid-acquire from losing their slot if
    the original owner's ``finally`` fires after a different request
    re-entered the map under the same id.
    """
    async with guard:
        current = locks.get(artifact_id)
        if current is artifact_lock and not artifact_lock.locked():
            locks.pop(artifact_id, None)


async def get_sub_agent_by_id(agent: Agent, subagent_id: str):
    """
    Get sub-agent by ID from parent agent, returning None if missing.

    Use this when the caller needs to branch on existence (e.g. "assign
    tool if the sub-agent exists"). For endpoints that must 404 on a
    missing sub-agent, use `require_sub_agent` instead.

    Args:
        agent: Parent agent instance
        subagent_id: Sub-agent ID (UUID) or name

    Returns:
        Sub-agent instance or None if not found
    """
    try:
        validated_subagent_id = validate_exact_non_empty_string(subagent_id, "subagent_id", required=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Sub-agent ID is required") from None
    assert validated_subagent_id is not None

    # Database-driven architecture: use async lazy loading
    return await agent.get_sub_agent(validated_subagent_id)


async def require_sub_agent(agent: Agent, subagent_id: str) -> SubAgent:
    """
    Get sub-agent by ID from parent agent, raising HTTP 404 if missing.

    Canonical helper for sub-agent endpoints that must fail with a
    consistent 404 response when the sub-agent cannot be resolved.

    Args:
        agent: Parent agent instance
        subagent_id: Sub-agent ID (UUID) or name

    Returns:
        Sub-agent instance.

    Raises:
        HTTPException(400) if `subagent_id` is empty/whitespace.
        HTTPException(404) if no sub-agent matches.
    """
    sub_agent = await get_sub_agent_by_id(agent, subagent_id)
    if sub_agent is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sub-agent '{subagent_id}' not found",
        )
    return cast(SubAgent, sub_agent)


def config_to_dict(config_obj: object) -> dict:
    """Convert a config object to a plain dict, handling both dict and object types."""
    if isinstance(config_obj, dict):
        return config_obj
    if hasattr(config_obj, "__dict__"):
        return {k: v for k, v in config_obj.__dict__.items() if not k.startswith("_")}
    return {}


async def _agent_text_response_payload(conversation_id: str, root_call_id: str | None) -> dict[str, Any]:
    if not root_call_id:
        return {}
    parts = await ConversationService.get_conversation_parts(
        conversation_id,
        part_type=AGENT_TEXT_PART_TYPE,
        root_call_id=root_call_id,
    )
    assistant_parts = [
        part
        for part in sorted(parts, key=lambda p: p.seq)
        if part.part_type == AGENT_TEXT_PART_TYPE and part.call_id == root_call_id
    ]
    assistant_parts = await expand_visible_citation_parts(assistant_parts, surface="agent_response")
    assistant_message = "\n\n".join((part.content or "").strip() for part in assistant_parts if part.content).strip()
    if not assistant_message:
        return {}
    final_response_parts = [
        part
        for part in assistant_parts
        if isinstance(getattr(part, "extra_metadata", None), dict) and part.extra_metadata.get("final_response") is True
    ]
    final_response_part = final_response_parts[-1] if final_response_parts else assistant_parts[-1]
    return {
        "assistant_message": assistant_message,
        "assistant_part_id": assistant_parts[-1].id if assistant_parts else None,
        "_workflow_output": materialize_workflow_output(
            assistant_message=assistant_message,
            final_response_content=final_response_part.content or "",
            final_response_metadata=getattr(final_response_part, "extra_metadata", None),
        ),
    }


async def _presented_artifacts_payload(conversation_id: str, assistant_message: str | None) -> dict[str, Any]:
    """Top-level artifacts explicitly presented by the root agent."""
    if not assistant_message:
        return {}
    artifacts = await ArtifactService.presented_artifact_descriptors(
        conversation_id,
        artifact_marker_ids(assistant_message),
    )
    if not artifacts:
        return {}
    return {"artifacts": artifacts}


# Grace window for a persisted user message that has no run row yet. The user
# message is persisted before the run row is created, so a dedup replay can
# momentarily observe a partless message for a turn that is genuinely still
# spinning up. Within this window we report it as ``running`` (the run row is
# about to appear); past it, the gap means the run row was never created — a
# crash between message persistence and run creation — so we report a
# non-running ``unknown`` status instead of wedging the message_id at
# ``in_progress: true`` forever, letting the client recover/resubmit. Sized to
# comfortably cover normal run-row creation latency without stranding a
# crashed turn for long.
NO_RUN_ROW_RUNNING_GRACE_SEC = 90


def _no_run_row_replay_status(existing_part: ConversationPartData) -> tuple[str, bool]:
    """Status for a persisted user message that has no run row yet.

    Returns ``("running", True)`` while the part is young enough that the run
    row is plausibly still being created (the message is persisted before the
    run row), and ``("unknown", False)`` once it is older than
    ``NO_RUN_ROW_RUNNING_GRACE_SEC`` — at that age the absent run row means
    the turn crashed between message persistence and run creation, so reporting
    a non-running status lets the client recover/resubmit instead of replaying
    ``in_progress: true`` forever.
    """
    started_at = existing_part.started_at
    if started_at is None:
        return "unknown", False
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    age_sec = (datetime.now(timezone.utc) - started_at).total_seconds()
    if age_sec <= NO_RUN_ROW_RUNNING_GRACE_SEC:
        return "running", True
    return "unknown", False


async def _recover_stale_replay_run(
    conversation_id: str,
    message_id: str,
    run: ConversationRunData,
) -> ConversationRunData:
    """Terminalise an abandoned run before a dedup replay reports it as in-flight.

    Without this, a run whose owning process died replays ``in_progress: true``
    on every poll forever: the status column never advances on its own, and the
    only other stale-run recovery runs inside the conversation stream, which an
    unattended caller never reads. An automated client polling this endpoint
    would then wait out its own retry budget against a run that is never coming
    back — the same wedge ``_no_run_row_replay_status`` prevents for the
    sibling case where no run row was ever created.

    Recovery is a compare-and-set on the exact revision observed, so a run that
    legitimately finishes between the read and the write keeps its own terminal
    outcome; a lost CAS re-reads rather than reporting the stale snapshot.
    """
    if not is_stale_conversation_run(run):
        return run

    recovered = await ConversationService.reap_orphaned_run(run)
    if recovered is not None:
        logger.warning(
            f"Recovered stale conversation run {run.id} during dedup replay",
            data={
                "conversation_id": conversation_id,
                "message_id": message_id,
                "run_id": run.id,
                "observed_status": run.status,
            },
        )
        return recovered

    refreshed = await ConversationService.list_runs(conversation_id, message_id=message_id, limit=1)
    return refreshed[0] if refreshed else run


def _workflow_node_key_from_origin_metadata(origin_metadata: dict[str, Any] | None) -> str | None:
    if not isinstance(origin_metadata, dict):
        return None
    node_key = origin_metadata.get("node_key")
    if not isinstance(node_key, str) or not node_key or node_key != node_key.strip():
        return None
    return node_key


def _is_exact_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _has_optional_exact_str(handle: dict[str, Any], key: str) -> bool:
    return key not in handle or _is_exact_non_empty_str(handle.get(key))


def _compact_action_handle(handle: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in handle.items() if value is not None}


def _workflow_action_handle_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    action_handle = payload.get("action_handle")
    if not isinstance(action_handle, dict):
        return None

    origin = action_handle.get("origin", "agent")
    if origin is None:
        origin = "agent"
    if not _is_exact_non_empty_str(origin):
        return None

    handle = _compact_action_handle({**action_handle, "origin": origin})
    kind = handle.get("kind")
    if kind == "email_message":
        if not _is_exact_non_empty_str(handle.get("message_id")):
            return None
        if not _has_optional_exact_str(handle, "provider") or not _has_optional_exact_str(handle, "thread_id"):
            return None
        return _compact_action_handle(
            {
                "kind": kind,
                "origin": origin,
                "provider": handle.get("provider"),
                "message_id": handle.get("message_id"),
                "thread_id": handle.get("thread_id"),
            }
        )
    if not _is_exact_non_empty_str(handle.get("provider")):
        return None
    if kind == "slack_message":
        if not (
            _has_optional_exact_str(handle, "ts")
            and _has_optional_exact_str(handle, "thread_ts")
            and _has_optional_exact_str(handle, "scheduled_message_id")
        ):
            return None
        has_message_ts = "ts" in handle
        has_scheduled_id = "scheduled_message_id" in handle
        if not _is_exact_non_empty_str(handle.get("conversation_id")) or not (has_message_ts or has_scheduled_id):
            return None
        if has_message_ts and not isinstance(handle.get("thread_ts"), str):
            handle["thread_ts"] = handle["ts"]
        return _compact_action_handle(
            {
                "kind": kind,
                "origin": origin,
                "provider": handle.get("provider"),
                "conversation_id": handle.get("conversation_id"),
                "ts": handle.get("ts"),
                "thread_ts": handle.get("thread_ts"),
                "scheduled": handle.get("scheduled"),
                "scheduled_message_id": handle.get("scheduled_message_id"),
                "scheduled_at": handle.get("scheduled_at"),
            }
        )

    return None


def _workflow_action_handles_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    handles: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for event in events:
        payload = event.get("content")
        if event.get("type") == "end" and isinstance(payload, dict):
            payload = payload.get("result")
        if not isinstance(payload, dict):
            continue
        handle = _workflow_action_handle_from_payload(payload)
        if not handle:
            continue
        signature = (
            handle.get("kind"),
            handle.get("provider"),
            handle.get("message_id"),
            handle.get("thread_id"),
            handle.get("conversation_id"),
            handle.get("ts"),
            handle.get("scheduled_message_id"),
        )
        if signature in seen:
            continue
        seen.add(signature)
        handles.append(handle)
    return handles


def _workflow_updated_context_from_events(
    *,
    events: list[dict[str, Any]],
    origin_metadata: dict[str, Any] | None,
    assistant_payload: dict[str, Any],
    run_status: str = "completed",
) -> dict[str, Any]:
    node_key = _workflow_node_key_from_origin_metadata(origin_metadata)
    if not node_key or run_status != "completed":
        return {}

    action_handles = _workflow_action_handles_from_events(events)
    step_output: dict[str, Any] = {}
    if "_workflow_output" in assistant_payload:
        step_output["output"] = assistant_payload["_workflow_output"]
    else:
        assistant_message = assistant_payload.get("assistant_message")
        if isinstance(assistant_message, str) and assistant_message:
            step_output["output"] = assistant_message

    if action_handles:
        step_output.update(action_handles[0])
        step_output["action"] = action_handles[0]
        step_output["actions"] = action_handles
    if not step_output:
        return {}
    return {"steps": {node_key: step_output}}


_WORKFLOW_RUN_CALL_PART_TYPES = frozenset({"tool_request", "tool_response", "sub_agent_request", "sub_agent_response"})


def _workflow_run_tool_calls(parts: list[Any]) -> list[dict[str, Any]]:
    """Every tool and sub-agent call of the run in call order, each with how it ended."""
    calls: dict[str, dict[str, Any]] = {}
    for part in sorted(parts, key=lambda part: part.seq):
        if not part.call_id or not part.tool_name:
            continue
        call = calls.setdefault(part.call_id, {"name": part.tool_name, "status": part.status})
        if part.part_type.endswith("_response") and part.status:
            call["status"] = part.status
    return list(calls.values())


async def _workflow_run_record_payload(
    conversation_id: str,
    origin_metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    """For a workflow run: what it did, so the workflow engine can record it on the run step.

    - ``tool_calls``: every tool and sub-agent call, in order, with its status;
    - ``artifacts_created``: the artifacts the run created;
    - ``approval_requests``: every approval it asked the owner for and how each ended, so a denied or expired
      approval is a visible outcome rather than something only the transcript shows.
    """
    if not _workflow_node_key_from_origin_metadata(origin_metadata):
        return {}
    requests, call_parts, artifacts = await asyncio.gather(
        ArtifactService.list_approval_requests(conversation_id),
        ConversationService.get_conversation_parts(conversation_id, part_types=_WORKFLOW_RUN_CALL_PART_TYPES),
        ArtifactService.get_artifacts_by_conversation(conversation_id),
    )
    payload: dict[str, Any] = {
        "tool_calls": _workflow_run_tool_calls(call_parts),
        "artifacts_created": [
            {
                "artifact_id": artifact.id,
                "artifact_type": artifact.artifact_type,
                **({"title": title} if (title := artifact_title(artifact.content)) is not None else {}),
            }
            for artifact in artifacts
            if artifact.artifact_type not in INTERNAL_ARTIFACT_TYPES
        ],
    }
    if requests:
        payload["approval_requests"] = [
            {
                "approval_request_id": request.id,
                "tool_name": request.tool_name,
                "status": request.status.value,
            }
            for request in sorted(requests, key=lambda request: request.timestamp)
        ]
    return payload


def _public_agent_text_response_payload(assistant_payload: dict[str, Any]) -> dict[str, Any]:
    return {
        key: assistant_payload[key] for key in ("assistant_message", "assistant_part_id") if key in assistant_payload
    }


async def _existing_chat_response_payload(
    conversation_id: str,
    message_id: str,
    *,
    user_id: str | None = None,
) -> dict[str, Any] | None:
    existing_part = await ConversationService.get_conversation_part(message_id)
    if existing_part is None or existing_part.conversation_id != conversation_id:
        return None

    conversation, runs = await asyncio.gather(
        ConversationService.get_conversation(conversation_id),
        ConversationService.list_runs(conversation_id, message_id=message_id, limit=1),
    )
    run = runs[0] if runs else None
    if run is not None:
        run = await _recover_stale_replay_run(conversation_id, message_id, run)
        run_status = run.status
        in_progress = run_status not in CONVERSATION_RUN_TERMINAL_STATUSES
        root_call_id = run.root_call_id
        error_info = run.error_info if run.error_info else None
    else:
        run_status, in_progress = _no_run_row_replay_status(existing_part)
        root_call_id = None
        error_info = None
    assistant_payload = await _agent_text_response_payload(conversation_id, root_call_id)
    artifacts_payload = await _presented_artifacts_payload(
        conversation_id,
        assistant_payload.get("assistant_message"),
    )
    budget_warning = await get_for_turn(conversation_id, user_id, root_call_id) if user_id and root_call_id else None
    response = {
        "success": True,
        "events": [],
        "conversation_id": conversation_id,
        "message_id": message_id,
        "already_processed": True,
        "in_progress": in_progress,
        "run_status": run_status,
        "error": error_info,
        **terminal_error_response_flags(error_info),
        **_public_agent_text_response_payload(assistant_payload),
        **artifacts_payload,
        **await _workflow_run_record_payload(conversation_id, getattr(conversation, "origin_metadata", None)),
    }
    if budget_warning is not None:
        response["budget_warning"] = budget_warning
    if not in_progress:
        updated_context = _workflow_updated_context_from_events(
            events=[],
            origin_metadata=getattr(conversation, "origin_metadata", None),
            assistant_payload=assistant_payload,
            run_status=run_status,
        )
        if updated_context:
            response["updatedContext"] = updated_context
    return response


def _existing_chat_stream_event(existing_response: dict[str, Any]) -> dict[str, Any]:
    """Build a terminal SSE event for a retry of an already accepted chat turn."""
    conversation_id = existing_response["conversation_id"]
    message_id = existing_response["message_id"]
    content: dict[str, Any] = {
        "terminal": True,
        "conversation_id": conversation_id,
        "message_id": message_id,
        "recovery_stream": conversation_recovery_stream_url(conversation_id),
        "already_processed": True,
        "in_progress": existing_response.get("in_progress", False),
        "run_status": existing_response.get("run_status"),
        "message": "Message has already been accepted. Use the conversation stream to recover the current state.",
    }
    for key in ("assistant_message", "assistant_part_id", "error", "budget_warning"):
        if key in existing_response:
            content[key] = existing_response[key]
    return {
        "type": "stream_recovery",
        "content": content,
    }


async def _persist_error_assistant_message(
    conversation_id: str,
    error_type: str,
    error_message: str,
    error_info: dict[str, Any] | None = None,
    *,
    root_call_id: str,
) -> None:
    """Persist an error assistant message so it survives page refresh."""
    safe_error_type = redact_text(error_type, max_chars=256)
    safe_error_message = redact_text(error_message)
    classified_error_info = error_info or enrich_error_info(
        {
            "error_type": safe_error_type,
            "error_message": safe_error_message,
        }
    )
    try:
        error_seq = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=1)
        await ExecutionService.record_agent_text_segment(
            conversation_id=conversation_id,
            call_id=root_call_id,
            parent_call_id=None,
            root_call_id=root_call_id,
            content="**Error**: Agent run failed.",
            seq=error_seq,
            # Root endpoint failures carry no structured extras beyond the
            # top-level diagnostics, so no nested ``error_info`` is persisted.
            extra_metadata=error_part_extra_metadata(
                error_type=safe_error_type,
                error_message=safe_error_message,
                classification=classification_from_error_info(classified_error_info),
            ),
        )
    except Exception as e:  # noqa: BLE001 — must not mask original endpoint failure
        logger.error(f"Failed to persist error for conversation_id={conversation_id}: {e}")
