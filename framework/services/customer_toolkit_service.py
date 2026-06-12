"""Import tenant-owned toolkits as DB-backed custom tools."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator, model_validator
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import MAIN_AGENT_NAME
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.s3_service import get_s3_service
from framework.services.tool_service import ToolData, ToolService

logger = get_logger()

CUSTOMER_TOOLKIT_ORIGIN = "customer_toolkit"
CUSTOMER_TOOLKIT_TOOL_TYPE = "customer_toolkit"
CUSTOMER_TOOLKIT_MANIFEST_MAX_BYTES = 250_000
CUSTOMER_TOOLKIT_MAX_TOOLS = 50
CUSTOMER_TOOLKIT_FUNCTION_CODE_MAX_CHARS = 50_000
CUSTOMER_TOOLKIT_SCHEMA_MAX_BYTES = 50_000
CUSTOMER_TOOLKIT_LIST_PAGE_SIZE = 1000
CUSTOMER_TOOLKIT_TOOLKIT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
CUSTOMER_TOOLKIT_TOOL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
CUSTOMER_TOOLKIT_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CUSTOMER_TOOLKIT_CREDENTIAL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_ALLOWED_IMPORT_ROOTS = {"json", "math", "statistics", "datetime"}
_RESERVED_PUBLIC_PARAM_NAMES = {"blocking"}
_BLOCKED_CALL_NAMES = {
    "__import__",
    "breakpoint",
    "compile",
    "delattr",
    "dir",
    "eval",
    "exec",
    "getattr",
    "globals",
    "input",
    "locals",
    "open",
    "setattr",
    "vars",
}
_BLOCKED_NAMES = {
    "__builtins__",
    "asyncio",
    "boto3",
    "httpx",
    "os",
    "pathlib",
    "requests",
    "shutil",
    "socket",
    "subprocess",
    "sys",
    "tempfile",
    "urllib",
}


class CustomerToolkitError(ValueError):
    """Raised when a customer toolkit manifest cannot be imported safely."""


class CustomerToolkitToolSpec(BaseModel):
    """One tool declared inside a customer toolkit manifest."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., max_length=128)
    description: str = Field(..., max_length=4000)
    function_code: str = Field(..., max_length=CUSTOMER_TOOLKIT_FUNCTION_CODE_MAX_CHARS)
    args_schema: dict[str, Any] | None = None
    param_descriptions: dict[str, str] | None = None
    tags: list[str] = Field(default_factory=list, max_length=25)
    group: str | None = Field(default=None, max_length=128)
    icon: str | None = Field(default=None, max_length=128)
    icon_type: str | None = Field(default=None, max_length=64)
    icon_color: str | None = Field(default=None, max_length=64)
    icon_variant: str | None = Field(default=None, max_length=64)
    animation_type: str | None = Field(default=None, max_length=64)
    show_in_timeline: StrictBool = True
    show_in_panel: StrictBool = False
    require_approval: StrictBool = False
    auth: Literal["user", "service", "internal"] | None = None
    supports_async: StrictBool = False
    execution_timeout: Annotated[float, Field(strict=True, ge=1, le=300)] | None = None
    credential_requirements: list[str] = Field(default_factory=list, max_length=25)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not CUSTOMER_TOOLKIT_TOOL_NAME_RE.fullmatch(value):
            raise ValueError("tool name must be a Python identifier with 1-128 characters")
        return value

    @field_validator("function_code")
    @classmethod
    def validate_function_code_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("function_code cannot be blank")
        return value

    @field_validator("args_schema", "param_descriptions")
    @classmethod
    def validate_json_size(cls, value: dict[str, Any] | None, info):
        if value is None:
            return None
        _assert_json_object_size(value, info.field_name)
        return value

    @field_validator("tags", "credential_requirements")
    @classmethod
    def validate_name_lists(cls, value: list[str], info) -> list[str]:
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str) or not raw or raw != raw.strip():
                raise ValueError(f"{info.field_name} entries must be non-empty strings")
            if info.field_name == "credential_requirements" and not CUSTOMER_TOOLKIT_CREDENTIAL_RE.fullmatch(raw):
                raise ValueError("credential requirement names must be identifiers with 1-64 characters")
            if raw in seen:
                raise ValueError(f"{info.field_name} entries must be unique")
            seen.add(raw)
        return value


class CustomerToolkitManifest(BaseModel):
    """Strict customer toolkit manifest contract."""

    model_config = ConfigDict(extra="forbid")

    toolkit_id: str = Field(..., max_length=63)
    name: str | None = Field(default=None, max_length=128)
    version: str = Field(..., max_length=64)
    description: str | None = Field(default=None, max_length=4000)
    tools: list[CustomerToolkitToolSpec] = Field(..., min_length=1, max_length=CUSTOMER_TOOLKIT_MAX_TOOLS)

    @field_validator("toolkit_id")
    @classmethod
    def validate_toolkit_id(cls, value: str) -> str:
        if not CUSTOMER_TOOLKIT_TOOLKIT_ID_RE.fullmatch(value):
            raise ValueError(
                "toolkit_id must be lowercase alphanumeric, underscore, or hyphen, and start with a letter"
            )
        return value

    @field_validator("version")
    @classmethod
    def validate_version(cls, value: str) -> str:
        if not CUSTOMER_TOOLKIT_VERSION_RE.fullmatch(value):
            raise ValueError("version must be 1-64 characters of letters, numbers, dot, underscore, or hyphen")
        return value

    @model_validator(mode="after")
    def validate_unique_tools(self) -> CustomerToolkitManifest:
        seen: set[str] = set()
        for tool in self.tools:
            if tool.name in seen:
                raise ValueError(f"duplicate tool name in toolkit manifest: {tool.name}")
            seen.add(tool.name)
        return self


@dataclass(frozen=True)
class ImportedToolkitTool:
    name: str
    tool_id: str
    status: Literal["created", "updated"]
    assigned_agent_ids: list[str]
    revision: int


@dataclass(frozen=True)
class CustomerToolkitImportResult:
    toolkit_id: str
    toolkit_name: str | None
    toolkit_version: str
    sha256: str
    s3_key: str
    tools: list[ImportedToolkitTool] = field(default_factory=list)


@dataclass(frozen=True)
class CustomerToolkitUninstallResult:
    toolkit_id: str
    removed_tools: list[str]


def _assert_json_object_size(value: dict[str, Any], field_name: str) -> None:
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be JSON-serializable") from exc
    if len(encoded.encode("utf-8")) > CUSTOMER_TOOLKIT_SCHEMA_MAX_BYTES:
        raise ValueError(f"{field_name} exceeds {CUSTOMER_TOOLKIT_SCHEMA_MAX_BYTES} bytes")


def parse_customer_toolkit_manifest(payload: dict[str, Any]) -> CustomerToolkitManifest:
    """Parse and validate a customer toolkit manifest dict."""
    canonical = _canonical_manifest_bytes(payload)
    if len(canonical) > CUSTOMER_TOOLKIT_MANIFEST_MAX_BYTES:
        raise CustomerToolkitError(f"Toolkit manifest exceeds {CUSTOMER_TOOLKIT_MANIFEST_MAX_BYTES} bytes")
    try:
        manifest = CustomerToolkitManifest.model_validate(payload)
    except (ValidationError, ValueError) as exc:
        raise CustomerToolkitError(str(exc)) from exc
    for tool in manifest.tools:
        _validate_tool_function_code(tool)
    return manifest


def preview_customer_toolkit_manifest(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a UI-friendly manifest preview without touching S3 or the DB."""
    manifest = parse_customer_toolkit_manifest(payload)
    return {
        "toolkit_id": manifest.toolkit_id,
        "name": manifest.name,
        "version": manifest.version,
        "description": manifest.description,
        "tools": [
            {
                "name": tool.name,
                "description": tool.description,
                "credential_requirements": tool.credential_requirements,
                "requires_approval": tool.require_approval,
            }
            for tool in manifest.tools
        ],
    }


async def import_customer_toolkit(
    *,
    tenant_id: str,
    user_id: str,
    manifest_payload: dict[str, Any],
    target_agent_ids: list[str] | None = None,
    credentials_by_tool: Any | None = None,
) -> CustomerToolkitImportResult:
    """Validate, archive, and import a customer toolkit into the current tenant DB."""
    manifest = parse_customer_toolkit_manifest(manifest_payload)
    credentials_payload = {} if credentials_by_tool is None else credentials_by_tool
    _validate_credentials_by_tool_keys(manifest, credentials_payload)

    agent_ids = await _resolve_target_agent_ids(target_agent_ids)
    # Fail validation/collision/credential errors before archiving; the plan is rebuilt under locks before DB writes.
    await _build_tool_import_plan(manifest, credentials_payload)

    canonical_manifest = _canonical_manifest_bytes(manifest.model_dump(mode="json", exclude_none=True))
    digest = hashlib.sha256(canonical_manifest).hexdigest()
    s3_key = await _archive_manifest(tenant_id=tenant_id, manifest=manifest, digest=digest, content=canonical_manifest)

    imported: list[ImportedToolkitTool] = []
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await _lock_tool_names_for_import(session, [tool.name for tool in manifest.tools])
        existing_by_name, credentials_patch_by_name = await _build_tool_import_plan(
            manifest,
            credentials_payload,
            session=session,
        )

        for tool_spec in manifest.tools:
            existing = existing_by_name[tool_spec.name]
            credentials_patch = credentials_patch_by_name[tool_spec.name]
            if existing is not None:
                try:
                    tool_data = await ToolService.update_tool(
                        existing.id,
                        description=tool_spec.description,
                        function_code=tool_spec.function_code,
                        configuration_patch=_configuration_for_tool(tool_spec, credentials_patch=credentials_patch),
                        metadata_patch=_metadata_for_tool(
                            manifest=manifest,
                            digest=digest,
                            s3_key=s3_key,
                            imported_by=user_id,
                        ),
                        session=session,
                    )
                except (PermissionError, ValueError, RuntimeError) as exc:
                    raise CustomerToolkitError(f"Tool '{tool_spec.name}' could not be prepared: {exc}") from exc
                if tool_data is None:
                    raise CustomerToolkitError(f"Tool disappeared during update: {tool_spec.name}")
                status: Literal["created", "updated"] = "updated"
            else:
                create_kwargs = _create_tool_kwargs(
                    manifest=manifest,
                    tool_spec=tool_spec,
                    user_id=user_id,
                    agent_id=agent_ids[0],
                    digest=digest,
                    s3_key=s3_key,
                    credentials=credentials_patch if isinstance(credentials_patch, dict) else None,
                )
                try:
                    tool_data = await ToolService.create_tool(**create_kwargs, session=session)
                except (PermissionError, ValueError, RuntimeError) as exc:
                    raise CustomerToolkitError(f"Tool '{tool_spec.name}' could not be prepared: {exc}") from exc
                status = "created"

            assigned_agent_ids = await _assign_tool_to_agents(agent_ids, tool_spec.name, session=session)
            imported.append(
                ImportedToolkitTool(
                    name=tool_data.name,
                    tool_id=tool_data.id,
                    status=status,
                    assigned_agent_ids=assigned_agent_ids,
                    revision=int((tool_data.metadata or {}).get("version") or 1),
                )
            )

    return CustomerToolkitImportResult(
        toolkit_id=manifest.toolkit_id,
        toolkit_name=manifest.name,
        toolkit_version=manifest.version,
        sha256=digest,
        s3_key=s3_key,
        tools=imported,
    )


async def list_customer_toolkits() -> list[dict[str, Any]]:
    """List active customer toolkit imports inferred from tool metadata."""
    rows: list[ToolData] = []
    offset = 0
    while True:
        page = await ToolService.list_tools(
            include_system=False,
            limit=CUSTOMER_TOOLKIT_LIST_PAGE_SIZE,
            offset=offset,
        )
        rows.extend(page)
        if len(page) < CUSTOMER_TOOLKIT_LIST_PAGE_SIZE:
            break
        offset += CUSTOMER_TOOLKIT_LIST_PAGE_SIZE

    toolkits: dict[tuple[str, str], dict[str, Any]] = {}
    for tool in rows:
        metadata = tool.metadata or {}
        if metadata.get("origin") != CUSTOMER_TOOLKIT_ORIGIN and tool.tool_type != CUSTOMER_TOOLKIT_TOOL_TYPE:
            continue
        toolkit_id = str(metadata.get("toolkit_id") or "")
        version = str(metadata.get("toolkit_version") or "")
        if not toolkit_id or not version:
            continue
        key = (toolkit_id, version)
        entry = toolkits.setdefault(
            key,
            {
                "toolkit_id": toolkit_id,
                "name": metadata.get("toolkit_name"),
                "version": version,
                "sha256": metadata.get("toolkit_sha256"),
                "s3_key": metadata.get("toolkit_s3_key"),
                "tools": [],
            },
        )
        entry["tools"].append({"name": tool.name, "id": tool.id, "revision": int(metadata.get("version") or 1)})
    return sorted(toolkits.values(), key=lambda item: (item["toolkit_id"], item["version"]))


async def export_customer_toolkit(toolkit_id: str) -> dict[str, Any]:
    """Serialize an installed customer toolkit back to manifest shape."""
    if not CUSTOMER_TOOLKIT_TOOLKIT_ID_RE.fullmatch(toolkit_id):
        raise CustomerToolkitError("toolkit_id is invalid")
    tools = await _load_toolkit_tools(toolkit_id)
    if not tools:
        raise CustomerToolkitError(f"Toolkit '{toolkit_id}' is not installed")

    first_metadata = tools[0].metadata or {}
    manifest = {
        "toolkit_id": toolkit_id,
        "name": first_metadata.get("toolkit_name"),
        "version": first_metadata.get("toolkit_version"),
        "description": None,
        "tools": [_manifest_tool_from_data(tool) for tool in tools],
    }
    return parse_customer_toolkit_manifest(manifest).model_dump(mode="json", exclude_none=True)


async def uninstall_customer_toolkit(toolkit_id: str) -> CustomerToolkitUninstallResult:
    """Hard-delete all active tools imported by a customer toolkit."""
    if not CUSTOMER_TOOLKIT_TOOLKIT_ID_RE.fullmatch(toolkit_id):
        raise CustomerToolkitError("toolkit_id is invalid")

    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        tools = await _load_toolkit_tools(toolkit_id, session=session)
        if not tools:
            raise CustomerToolkitError(f"Toolkit '{toolkit_id}' is not installed")
        for tool in tools:
            await session.execute(
                sa.text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"tool:{tool.name}"},
            )

        tool_names = [tool.name for tool in tools]
        tool_ids = [tool.id for tool in tools]
        await session.execute(
            sa.text("DELETE FROM agent_tools WHERE tool_name IN :tool_names").bindparams(
                sa.bindparam("tool_names", expanding=True)
            ),
            {"tool_names": tool_names},
        )
        await session.execute(
            sa.text("DELETE FROM tools WHERE id IN :tool_ids AND is_system_tool = false").bindparams(
                sa.bindparam("tool_ids", expanding=True)
            ),
            {"tool_ids": tool_ids},
        )
    return CustomerToolkitUninstallResult(toolkit_id=toolkit_id, removed_tools=tool_names)


async def _load_toolkit_tools(
    toolkit_id: str,
    *,
    session: AsyncSession | None = None,
) -> list[ToolData]:
    query = sa.text(
        """
        SELECT *
        FROM tools
        WHERE is_active = true
          AND is_system_tool = false
          AND (
            extra_metadata->>'origin' = :origin
            OR tool_type = :tool_type
          )
          AND extra_metadata->>'toolkit_id' = :toolkit_id
        ORDER BY name ASC
        """
    )
    params = {
        "origin": CUSTOMER_TOOLKIT_ORIGIN,
        "tool_type": CUSTOMER_TOOLKIT_TOOL_TYPE,
        "toolkit_id": toolkit_id,
    }
    if session is not None:
        result = await session.execute(query, params)
        return [ToolService._row_to_tool_data(row) for row in result.fetchall()]

    async with (await get_database()).async_session_factory() as raw_session:
        result = await raw_session.execute(query, params)
        return [ToolService._row_to_tool_data(row) for row in result.fetchall()]


def _manifest_tool_from_data(tool: ToolData) -> dict[str, Any]:
    config = dict(tool.configuration or {})
    return {
        "name": tool.name,
        "description": tool.description or "",
        "function_code": tool.function_code or "",
        "args_schema": config.get("args_schema"),
        "param_descriptions": config.get("param_descriptions"),
        "tags": config.get("tags") or [],
        "group": config.get("group"),
        "icon": config.get("icon"),
        "icon_type": config.get("icon_type"),
        "icon_color": config.get("icon_color"),
        "icon_variant": config.get("icon_variant"),
        "animation_type": config.get("animation_type"),
        "show_in_timeline": bool(config.get("show_in_timeline", True)),
        "show_in_panel": bool(config.get("show_in_panel", False)),
        "require_approval": bool(config.get("require_approval", False)),
        "auth": config.get("auth"),
        "supports_async": bool(config.get("supports_async", False)),
        "execution_timeout": config.get("execution_timeout"),
        "credential_requirements": config.get("credential_requirements") or [],
    }


def _canonical_manifest_bytes(payload: dict[str, Any]) -> bytes:
    try:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise CustomerToolkitError("Toolkit manifest must be JSON-serializable") from exc


async def _archive_manifest(
    *,
    tenant_id: str,
    manifest: CustomerToolkitManifest,
    digest: str,
    content: bytes,
) -> str:
    s3_service = get_s3_service(tenant_id)
    return await s3_service.upload_bytes(
        content,
        "toolkits",
        manifest.toolkit_id,
        manifest.version,
        f"{digest}.json",
        metadata={
            "toolkit_id": manifest.toolkit_id,
            "toolkit_version": manifest.version,
            "sha256": digest,
        },
        content_type="application/json",
    )


async def _resolve_target_agent_ids(target_agent_ids: list[str] | None) -> list[str]:
    if target_agent_ids is None:
        requested = [MAIN_AGENT_NAME]
    elif not target_agent_ids:
        raise CustomerToolkitError("target_agent_ids cannot be empty when provided")
    else:
        requested = target_agent_ids
    cleaned = []
    seen = set()
    for raw in requested:
        if not isinstance(raw, str) or not raw or raw != raw.strip():
            raise CustomerToolkitError("target_agent_ids entries must be non-empty strings")
        if raw not in seen:
            cleaned.append(raw)
            seen.add(raw)
    db = await get_database()
    resolved: list[str] = []
    for requested_id in cleaned:
        agent = await db.get_agent(requested_id)
        if agent is None and hasattr(db, "get_agent_by_name"):
            agent = await db.get_agent_by_name(requested_id)
        if agent is None:
            raise CustomerToolkitError(f"Target agent not found: {requested_id}")
        agent_id = getattr(agent, "id", None)
        if not isinstance(agent_id, str) or not agent_id:
            raise CustomerToolkitError(f"Target agent has invalid id: {requested_id}")
        resolved.append(agent_id)
    return resolved


async def _build_tool_import_plan(
    manifest: CustomerToolkitManifest,
    credentials_payload: dict[str, dict[str, Any]],
    *,
    session: AsyncSession | None = None,
) -> tuple[dict[str, ToolData | None], dict[str, dict[str, Any] | None | object]]:
    existing_by_name: dict[str, ToolData | None] = {}
    credentials_patch_by_name: dict[str, dict[str, Any] | None | object] = {}
    for tool_spec in manifest.tools:
        existing = await ToolService.get_tool_by_name(tool_spec.name, session=session)
        if existing is not None:
            _ensure_existing_tool_can_be_updated(existing, manifest.toolkit_id)
        existing_by_name[tool_spec.name] = existing
        credentials_patch_by_name[tool_spec.name] = _resolve_credentials_patch(
            tool_spec,
            existing,
            credentials_payload,
        )
    return existing_by_name, credentials_patch_by_name


async def _lock_tool_names_for_import(session: AsyncSession, tool_names: list[str]) -> None:
    for tool_name in sorted(set(tool_names)):
        await session.execute(
            sa.text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": f"tool:{tool_name}"},
        )


async def _assign_tool_to_agents(
    agent_ids: list[str],
    tool_name: str,
    *,
    session: AsyncSession | None = None,
) -> list[str]:
    if session is not None:
        assigned: list[str] = []
        config_json = json.dumps({})
        for agent_id in agent_ids:
            await session.execute(
                sa.text("""
                    INSERT INTO agent_tools (agent_id, tool_name, config, is_active)
                    VALUES (:agent_id, :tool_name, CAST(:config AS jsonb), true)
                    ON CONFLICT (agent_id, tool_name) DO UPDATE SET
                        config = CASE
                            WHEN :preserve_existing_config THEN agent_tools.config
                            ELSE CAST(:config AS jsonb)
                        END,
                        is_active = true,
                        updated_at = CURRENT_TIMESTAMP
                """),
                {
                    "agent_id": agent_id,
                    "tool_name": tool_name,
                    "config": config_json,
                    "preserve_existing_config": True,
                },
            )
            assigned.append(agent_id)
        return assigned

    db = await get_database()
    assigned: list[str] = []
    for agent_id in agent_ids:
        await db.assign_tool_to_agent(agent_id, tool_name)
        assigned.append(agent_id)
    return assigned


def _configuration_for_tool(tool_spec: CustomerToolkitToolSpec, *, credentials_patch: Any) -> dict[str, Any]:
    config = _tool_configuration_fields(tool_spec)
    if credentials_patch is not _UNCHANGED_CREDENTIALS:
        config["credentials"] = credentials_patch
    return config


def _tool_configuration_fields(tool_spec: CustomerToolkitToolSpec) -> dict[str, Any]:
    return {
        "parameters": {},
        "tags": tool_spec.tags,
        "group": tool_spec.group,
        "icon": tool_spec.icon,
        "icon_type": tool_spec.icon_type,
        "icon_color": tool_spec.icon_color,
        "icon_variant": tool_spec.icon_variant,
        "animation_type": tool_spec.animation_type,
        "source_type": CUSTOMER_TOOLKIT_ORIGIN,
        "show_in_timeline": tool_spec.show_in_timeline,
        "show_in_panel": tool_spec.show_in_panel,
        "args_schema": _schema_for_tool(tool_spec),
        "param_descriptions": tool_spec.param_descriptions,
        "secure_execution": True,
        "sandbox_mode": "wasm",
        "execution_timeout": tool_spec.execution_timeout,
        "credential_requirements": tool_spec.credential_requirements,
        "client_dependencies": [],
        "require_approval": tool_spec.require_approval,
        "evictable": False,
        "auth": tool_spec.auth,
        "supports_async": tool_spec.supports_async,
    }


def _create_tool_kwargs(
    *,
    manifest: CustomerToolkitManifest,
    tool_spec: CustomerToolkitToolSpec,
    user_id: str,
    agent_id: str,
    digest: str,
    s3_key: str,
    credentials: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "agent_id": agent_id,
        "user_id": user_id,
        "name": tool_spec.name,
        "description": tool_spec.description,
        "function_code": tool_spec.function_code,
        **_tool_configuration_fields(tool_spec),
        "credentials": credentials,
        "tool_type": CUSTOMER_TOOLKIT_TOOL_TYPE,
        "metadata": _metadata_for_tool(
            manifest=manifest,
            digest=digest,
            s3_key=s3_key,
            imported_by=user_id,
        ),
    }


def _metadata_for_tool(
    *,
    manifest: CustomerToolkitManifest,
    digest: str,
    s3_key: str,
    imported_by: str,
) -> dict[str, Any]:
    return {
        "origin": CUSTOMER_TOOLKIT_ORIGIN,
        "created_via": CUSTOMER_TOOLKIT_ORIGIN,
        "ui_created": False,
        "toolkit_id": manifest.toolkit_id,
        "toolkit_name": manifest.name,
        "toolkit_version": manifest.version,
        "toolkit_sha256": digest,
        "toolkit_s3_key": s3_key,
        "imported_by_user_id": imported_by,
    }


def _ensure_existing_tool_can_be_updated(existing: ToolData, toolkit_id: str) -> None:
    if existing.is_system_tool:
        raise CustomerToolkitError(f"Cannot overwrite system tool '{existing.name}'")
    existing_toolkit_id = (existing.metadata or {}).get("toolkit_id")
    if existing_toolkit_id != toolkit_id:
        raise CustomerToolkitError(
            f"Tool name '{existing.name}' already exists and is not owned by toolkit '{toolkit_id}'"
        )


_UNCHANGED_CREDENTIALS = object()


def _validate_credentials_by_tool_keys(
    manifest: CustomerToolkitManifest,
    credentials_by_tool: Any,
) -> None:
    if not isinstance(credentials_by_tool, dict):
        raise CustomerToolkitError("credentials_by_tool must be an object")
    manifest_tool_names = {tool.name for tool in manifest.tools}
    for tool_name, credentials in credentials_by_tool.items():
        if not isinstance(tool_name, str) or not tool_name:
            raise CustomerToolkitError("credentials_by_tool keys must be non-empty tool names")
        if tool_name not in manifest_tool_names:
            raise CustomerToolkitError(f"credentials_by_tool includes unknown tool '{tool_name}'")
        if not isinstance(credentials, dict):
            raise CustomerToolkitError(f"credentials_by_tool.{tool_name} must be an object")
        _assert_json_object_size(credentials, f"credentials_by_tool.{tool_name}")


def _resolve_credentials_patch(
    tool_spec: CustomerToolkitToolSpec,
    existing: ToolData | None,
    credentials_by_tool: dict[str, dict[str, Any]],
) -> dict[str, Any] | None | object:
    requirements = set(tool_spec.credential_requirements)
    supplied = credentials_by_tool.get(tool_spec.name)
    if supplied is not None:
        supplied_keys = set(supplied)
        unknown = supplied_keys - requirements
        missing = requirements - supplied_keys
        if unknown:
            raise CustomerToolkitError(
                f"credentials_by_tool.{tool_spec.name} includes undeclared credential(s): {', '.join(sorted(unknown))}"
            )
        if missing:
            raise CustomerToolkitError(
                f"credentials_by_tool.{tool_spec.name} is missing credential(s): {', '.join(sorted(missing))}"
            )
        return supplied
    if not requirements:
        return None
    if existing is not None and (existing.configuration or {}).get("credentials") is not None:
        return _UNCHANGED_CREDENTIALS
    raise CustomerToolkitError(f"Tool '{tool_spec.name}' requires credential(s): {', '.join(sorted(requirements))}")


def _validate_tool_function_code(tool_spec: CustomerToolkitToolSpec) -> None:
    try:
        tree = ast.parse(tool_spec.function_code)
    except SyntaxError as exc:
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' function_code is not valid Python: {exc.msg}") from exc

    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]
    if len(functions) != 1:
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' function_code must define exactly one top-level function")
    function = functions[0]
    if function.name != tool_spec.name:
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' function_code must define function '{tool_spec.name}', not '{function.name}'"
        )
    if function.decorator_list:
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' function_code must not use decorators")
    for node in tree.body:
        if node is function:
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' function_code may only contain a module docstring and one function"
        )

    if tool_spec.credential_requirements and not _function_accepts_credentials(function):
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' declares credential_requirements but does not accept a credentials parameter"
        )
    _validate_tool_schema_matches_function(tool_spec, function)

    validator = _ToolkitCodeValidator(tool_spec.name)
    validator.visit(function)
    if validator.errors:
        raise CustomerToolkitError("; ".join(validator.errors))


def _function_accepts_credentials(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    explicit_params = [*function.args.args, *function.args.kwonlyargs]
    return any(arg.arg == "credentials" for arg in explicit_params)


def _schema_for_tool(tool_spec: CustomerToolkitToolSpec) -> dict[str, Any] | None:
    return tool_spec.args_schema


def _validate_tool_schema_matches_function(
    tool_spec: CustomerToolkitToolSpec,
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> None:
    if function.args.vararg is not None or function.args.kwarg is not None:
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' function_code must use explicit parameters")
    if function.args.posonlyargs:
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' function_code must not use positional-only parameters")

    schema = _schema_for_tool(tool_spec)
    public_params = [
        arg.arg
        for arg in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
        if arg.arg != "credentials"
    ]
    has_credentials_param = any(
        arg.arg == "credentials" for arg in [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    )
    if has_credentials_param and not tool_spec.credential_requirements:
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' accepts credentials but does not declare credential_requirements"
        )
    reserved_params = set(public_params) & _RESERVED_PUBLIC_PARAM_NAMES
    if reserved_params:
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' uses reserved parameter(s): {', '.join(sorted(reserved_params))}"
        )
    if public_params and schema is None:
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' must declare args_schema for its public parameters")
    if schema is None:
        return

    if schema.get("type") != "object":
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' args_schema type must be 'object'")
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' args_schema must contain an object properties map")
    if "credentials" in properties:
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' args_schema must not expose credentials")
    for param_name, property_schema in properties.items():
        if not isinstance(param_name, str) or not param_name:
            raise CustomerToolkitError(f"Tool '{tool_spec.name}' args_schema properties must use non-empty names")
        if not isinstance(property_schema, dict):
            raise CustomerToolkitError(f"Tool '{tool_spec.name}' args_schema property '{param_name}' must be an object")

    public_param_names = set(public_params)
    schema_param_names = set(properties)
    missing = public_param_names - schema_param_names
    extra = schema_param_names - public_param_names
    if missing:
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' args_schema is missing parameter(s): {', '.join(sorted(missing))}"
        )
    if extra:
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' args_schema includes unknown parameter(s): {', '.join(sorted(extra))}"
        )

    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' args_schema required must be a list of strings")
    if len(required) != len(set(required)):
        raise CustomerToolkitError(f"Tool '{tool_spec.name}' args_schema required entries must be unique")
    schema_required = set(required)
    unknown_required = schema_required - public_param_names
    if unknown_required:
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' args_schema requires unknown parameter(s): {', '.join(sorted(unknown_required))}"
        )
    missing_required = _required_public_param_names(function) - schema_required
    if missing_required:
        raise CustomerToolkitError(
            f"Tool '{tool_spec.name}' args_schema must mark required parameter(s): "
            f"{', '.join(sorted(missing_required))}"
        )
    if tool_spec.param_descriptions:
        description_names = set(tool_spec.param_descriptions)
        unknown_descriptions = description_names - public_param_names
        if unknown_descriptions:
            raise CustomerToolkitError(
                f"Tool '{tool_spec.name}' param_descriptions includes unknown parameter(s): "
                f"{', '.join(sorted(unknown_descriptions))}"
            )


def _required_public_param_names(function: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    required: set[str] = set()

    positional_params = [*function.args.posonlyargs, *function.args.args]
    positional_defaults = [None] * (len(positional_params) - len(function.args.defaults)) + list(function.args.defaults)
    for arg, default in zip(positional_params, positional_defaults, strict=True):
        if arg.arg != "credentials" and default is None:
            required.add(arg.arg)

    for arg, default in zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True):
        if arg.arg != "credentials" and default is None:
            required.add(arg.arg)

    return required


class _ToolkitCodeValidator(ast.NodeVisitor):
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.errors: list[str] = []

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            root = alias.name.split(".", 1)[0]
            if root not in _ALLOWED_IMPORT_ROOTS:
                self.errors.append(f"Tool '{self.tool_name}' import '{alias.name}' is not allowed")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        root = (node.module or "").split(".", 1)[0]
        if node.level != 0 or root not in _ALLOWED_IMPORT_ROOTS:
            self.errors.append(f"Tool '{self.tool_name}' import from '{node.module or ''}' is not allowed")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and node.func.id in _BLOCKED_CALL_NAMES:
            self.errors.append(f"Tool '{self.tool_name}' call to '{node.func.id}' is not allowed")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("__"):
            self.errors.append(f"Tool '{self.tool_name}' dunder attribute access is not allowed")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in _BLOCKED_NAMES:
            self.errors.append(f"Tool '{self.tool_name}' name '{node.id}' is not allowed")
