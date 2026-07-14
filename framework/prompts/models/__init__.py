"""
Pydantic models for the prompt system.
"""

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PromptResult(BaseModel):
    """Result of building a prompt."""

    prompt: str = Field(..., description="The assembled prompt text")
    blocks_used: list[str] = Field(default_factory=list, description="IDs of blocks used")
    token_count: int | None = Field(None, description="Estimated token count")
    metadata: dict[str, Any] = Field(default_factory=dict, description="Additional metadata")

    def preview(self, max_length: int = 500) -> str:
        """Get a preview of the prompt."""
        if len(self.prompt) <= max_length:
            return self.prompt
        return self.prompt[:max_length] + "..."


class PromptBlock(BaseModel):
    """Prompt block metadata returned by the API and used by PromptBuilder."""

    id: str = Field(..., description="Block identifier (used as XML tag name)")
    name: str = Field(..., description="Human-readable display name")
    description: str = Field("", description="What this block controls — shown in the prompt config UI")
    category: str = Field("core", description="Block category: core, capabilities, or context")
    content: str = Field("", description="Block content (empty for dynamic blocks)")
    body: str = Field("", description="Prompt block body text (static blocks only)")
    block_type: str = Field("static", description="static or dynamic")
    message: str = Field("system", description="system or user")
    mode: str = Field("cached", description="cached or real_time")
    scope: str = Field("conversation", description="conversation or turn")
    tags: list[str] = Field(default_factory=list)
    order: int | None = None
    ttl: int | None = None
    agents: list[str] = Field(default_factory=list)
    roles: list[str] = Field(default_factory=list)
    enabled: bool = Field(True, description="Whether this block is active in the current configuration")
    origin_key: str | None = Field(None, description="Semantic identity for legacy-imported blocks")

    @property
    def is_dynamic(self) -> bool:
        """Whether this block generates content at runtime."""
        return self.block_type == "dynamic"


class PromptContext(BaseModel):
    """Base context model for prompt injection."""

    name: str | None = Field(None, description="Context name")
    priority: int = Field(0, description="Priority for ordering")

    model_config = ConfigDict(extra="allow")


class UserContext(PromptContext):
    """Context about the current user."""

    name: str = Field(..., description="User's name")
    title: str | None = Field(None, description="User's job title")
    role: str | None = Field(None, description="User's role")
    use_case: str | None = Field(None, description="Primary use case")
    preferences: dict[str, Any] | None = Field(None, description="User preferences")


__all__ = [
    "PromptResult",
    "PromptBlock",
    "PromptContext",
    "UserContext",
]
