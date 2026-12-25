"""Request and response models for chat, recommendations and autocomplete."""

from typing import Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator

from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.personalization import validate_verbosity

LLMChatHelper: TypeAlias = Literal[
    AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS,
    AgentFlowLLMHelper.WELCOME_INTRO,
]
LLMChatOutcome: TypeAlias = Literal["success", "failure"]


class ChatContentPart(BaseModel):
    """OpenAI-compatible message content part."""

    model_config = ConfigDict(extra="allow")

    type: str
    text: str | None = None
    image_url: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_content_part_shape(self) -> "ChatContentPart":
        if self.type in {"text", "input_text"} and self.text is None:
            raise ValueError("text content parts must include text")
        if self.type == "image_url" and self.image_url is None:
            raise ValueError("image_url content parts must include image_url")
        return self


class ChatToolFunction(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(..., min_length=1)
    arguments: str


class ChatToolCall(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str = Field(..., min_length=1)
    type: Literal["function"]
    function: ChatToolFunction


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant", "tool", "developer", "function"]
    content: str | list[ChatContentPart] | None = None
    # Assistant turns with tool calls carry content=None and a tool_calls list.
    tool_calls: list[ChatToolCall] | None = None
    # Tool/function-result turns reference the originating call.
    tool_call_id: str | None = None
    # Function/tool turns may carry a name.
    name: str | None = None

    @model_validator(mode="after")
    def _validate_provider_message_shape(self) -> "ChatMessage":
        if self.role != "assistant" and self.tool_calls is not None:
            raise ValueError("tool_calls are only valid on assistant messages")
        if self.role != "tool" and self.tool_call_id is not None:
            raise ValueError("tool_call_id is only valid on tool messages")

        if self.role == "assistant":
            if self.tool_calls is not None and not self.tool_calls:
                raise ValueError("assistant tool_calls must not be empty")
            if self.content is None and not self.tool_calls:
                raise ValueError("assistant messages must have content or tool_calls")
            return self

        if self.content is None:
            raise ValueError(f"{self.role} messages must have content")
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("tool messages must include tool_call_id")
        if self.role == "function" and not self.name:
            raise ValueError("function messages must include name")
        return self


class LLMChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage] = Field(..., min_length=1)

    # Agent whose chat surface issued this request; recorded on the usage row.
    agent_id: str | None = None
    # AgentFlow-owned helper whose tenant-admin model assignment should be used.
    helper: LLMChatHelper | None = None

    # Core generation params
    model: str | None = Field(default=None, description="Model id (provider/model). Defaults to config.")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1)
    stream: bool = True

    # Advanced params
    tools: list[dict[str, Any]] | None = None
    tool_choice: Literal["auto", "required", "none"] | None = "auto"
    response_format: dict[str, Any] | None = None
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    verbosity: str | None = None
    stop: list[str] | None = None
    seed: int | None = None

    # Reasoning controls
    reasoning: ReasoningConfig | None = None
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: StrictBool | None = None

    @field_validator("verbosity")
    @classmethod
    def validate_verbosity_setting(cls, value: str | None) -> str | None:
        return validate_verbosity(value) if value is not None else None

    @model_validator(mode="after")
    def validate_helper_model_contract(self) -> "LLMChatRequest":
        if self.helper is not None and self.model is not None:
            raise ValueError("model must be omitted when helper is set")
        return self


class AutocompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    partial_prompt: str = Field(..., description="Current input text to complete")
    max_tokens: int = Field(default=20, ge=1, le=100, description="Max tokens for completion")
    agent_id: str | None = None


class AutocompleteResponse(BaseModel):
    completion: str = Field(..., description="The suggested completion text")
    model: str | None = Field(..., description="Model used for completion, or null when autocomplete is unavailable")


class LLMChatTokenUsage(BaseModel):
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


class LLMChatResponse(BaseModel):
    content: str | None
    model: str | None
    usage: LLMChatTokenUsage | None


# =========================
# Recommendation endpoint
# =========================


class LLMRecommendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_input: str
    candidates: list[str]
    system_prompt: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    agent_id: str | None = None


class RecommendationChoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    index: StrictInt
    reason: str


class LLMRecommendationResponse(RecommendationChoice):
    model: str
