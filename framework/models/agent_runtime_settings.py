"""Per-run agent behavior settings that do not choose the model or its reasoning."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from pydantic.json_schema import SkipJsonSchema

from framework.knowledge.retrieval_mode import RetrievalMode
from framework.llm.response_formats import ResponseFormat, validate_response_format
from framework.models.memory_policy import MemoryPolicy


class AgentRuntimeSettings(BaseModel):
    """Sampling, output, memory and retrieval settings one run may override on its agent."""

    model_config = ConfigDict(protected_namespaces=(), extra="forbid")

    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1)
    top_p: float | None = Field(default=None, ge=0, le=1)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: StrictBool | None = None
    reasoning_summary: Literal["auto", "concise", "detailed"] | None = None
    memory_policy: MemoryPolicy | None = None
    retrieval_mode: RetrievalMode | SkipJsonSchema[None] = None

    response_format: ResponseFormat | None = None

    @field_validator("response_format")
    @classmethod
    def validate_response_format(cls, value: ResponseFormat | None) -> ResponseFormat | None:
        if value is None:
            return None
        return validate_response_format(value)
