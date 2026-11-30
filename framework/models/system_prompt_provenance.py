"""Content-free receipts for the exact frozen system prompt sent by a run."""

import hashlib
from importlib.metadata import PackageNotFoundError, version
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PromptComponentProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    layer: Literal["registered", "tenant", "invocation", "runtime"]
    revision: int | None = Field(default=None, ge=1)
    source_id: str | None = None
    owner_agent_id: str | None = None
    owner_scope: dict[str, str] | None = None
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class SystemPromptProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["frozen-system-prompt-v1"] = "frozen-system-prompt-v1"
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_preferences_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    memory_access_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    components: tuple[PromptComponentProvenance, ...]
    core_version: str | None
    extensions: dict[str, str]


class SystemPromptUse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope_key: str
    call_id: str
    message_id: str
    agent_id: str
    provenance: SystemPromptProvenance | None


def prompt_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def system_prompt_provenance(
    content: str,
    components: list[PromptComponentProvenance],
    *,
    memory_access_sha256: str | None = None,
    response_preferences_sha256: str | None = None,
) -> SystemPromptProvenance:
    from framework.extensions.registry import extension_registry

    try:
        core_version = version("agentflow-backend")
    except PackageNotFoundError:
        core_version = None
    return SystemPromptProvenance(
        sha256=prompt_sha256(content),
        memory_access_sha256=memory_access_sha256,
        response_preferences_sha256=response_preferences_sha256,
        components=tuple(components),
        core_version=core_version,
        extensions={loaded.descriptor.id: loaded.descriptor.version for loaded in extension_registry.list()},
    )
