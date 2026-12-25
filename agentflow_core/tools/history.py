"""Private authored tool definitions; runtime grants and credentials remain live resources."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from agentflow_core.models.tool_data import ToolData

TOOL_DEFINITION_FIELDS = (
    "description",
    "function_code",
    "parameters",
    "tags",
    "group",
    "icon",
    "icon_color",
    "icon_variant",
    "animation_type",
    "args_schema",
    "param_descriptions",
    "sandbox_mode",
    "export_name",
    "param_names",
    "network_allowlist",
    "integration_dependencies",
    "execution_timeout",
    "evictable",
    "auth",
    "supports_async",
    "llm_usage",
    "client_dependencies",
)
TOOL_CONFIGURATION_DEFINITION_FIELDS = frozenset(TOOL_DEFINITION_FIELDS) - {"description", "function_code"}
MAX_TOOL_DEFINITION_REVISION = 2_147_483_647


class ToolDefinitionProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    source_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    module_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    configuration_sha256: str = Field(
        pattern=r"^[a-f0-9]{64}$",
        description=(
            "Digest of the complete physical configuration; live policy values are excluded from the saved definition."
        ),
    )


class ToolDefinitionDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str
    source: Literal["custom"] = "custom"
    description: str | None
    function_code: str | None
    configuration: dict[str, JsonValue]
    provenance: ToolDefinitionProvenance

    @model_validator(mode="after")
    def definition_only(self) -> ToolDefinitionDocument:
        if self.configuration.keys() - TOOL_CONFIGURATION_DEFINITION_FIELDS:
            raise ValueError("History cannot contain live policy or credential settings")
        expected_source = (
            hashlib.sha256(self.function_code.encode()).hexdigest() if self.function_code is not None else None
        )
        if self.provenance.source_sha256 != expected_source:
            raise ValueError("The retained physical source does not match its digest")
        return self


def tool_definition_document(tool: ToolData) -> ToolDefinitionDocument:
    if tool.source != "custom":
        raise ValueError("Only custom tools have authored definition history")
    return ToolDefinitionDocument(
        name=tool.name,
        source=tool.source,
        description=tool.description,
        function_code=tool.function_code,
        configuration={
            key: value for key, value in tool.configuration.items() if key in TOOL_CONFIGURATION_DEFINITION_FIELDS
        },
        provenance=ToolDefinitionProvenance(
            source_sha256=hashlib.sha256(tool.function_code.encode()).hexdigest()
            if tool.function_code is not None
            else None,
            module_sha256=tool.metadata.get("module_sha256"),
            configuration_sha256=hashlib.sha256(
                json.dumps(tool.configuration, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest(),
        ),
    )


async def archive_tool_definition(session: AsyncSession, tool: ToolData, actor_user_id: str | None) -> None:
    """Called after the version-checked UPDATE acquired its row lock, before the same transaction commits."""
    if tool.source != "custom" or tool.metadata.get("created_via") == "custom_api_integration":
        return
    await session.execute(
        text("""
        INSERT INTO tool_definition_versions (tool_id, revision, document, superseded_by_user_id)
        VALUES (CAST(:id AS uuid), :revision, CAST(:document AS jsonb), :actor)
    """),
        {
            "id": tool.id,
            "revision": int(tool.metadata.get("version") or 1),
            "document": tool_definition_document(tool).model_dump_json(),
            "actor": actor_user_id,
        },
    )
