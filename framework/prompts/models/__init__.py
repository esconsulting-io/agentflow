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


class BlockInfo(BaseModel):
    """Information about a prompt block."""

    id: str = Field(..., description="Block identifier")
    name: str = Field(..., description="Display name")
    description: str = Field("", description="Block description")
    category: str = Field("core", description="Block category")
    content: str = Field("", description="Block content")
    is_dynamic: bool = Field(False, description="Whether content is generated at runtime")
    block_type: str = Field("static", description="Block type: static or dynamic")
    tags: list[str] = Field(default_factory=list, description="Tags for filtering")
    generator_function: str | None = Field(None, description="Generator function name")

    model_config = ConfigDict(extra="allow")


class PromptBlock(BaseModel):
    """Prompt block configuration."""

    id: str = Field(..., description="Block identifier")
    name: str = Field(..., description="Human-readable name")
    category: str = Field("core", description="Block category")
    block_type: str = Field("static", description="Block type")
    content: str | None = Field(None, description="Static content")
    generator: str | None = Field(None, description="Generator function name")
    description: str | None = Field(None, description="Block description")
    tags: list[str] = Field(default_factory=list, description="Tags")
    priority: int = Field(0, description="Priority for ordering")
    enabled: bool = Field(True, description="Whether enabled")

    model_config = ConfigDict(extra="allow")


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
    "BlockInfo",
    "PromptBlock",
    "PromptContext",
    "UserContext",
]
