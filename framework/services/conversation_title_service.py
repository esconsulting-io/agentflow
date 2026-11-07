"""
Conversation title generation service with database integration.
"""

import asyncio
from dataclasses import dataclass
import hashlib

from framework.context.tool_context import get_auth_principal, get_tenant_id
from framework.database.connection import get_current_tenant
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import LLMUsageContext
from framework.services import conversation_title_store
from framework.services.service_registry import ServiceRegistry

logger = get_logger()

_WRAPPING_QUOTE_PAIRS = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019"}


def _strip_wrapping_quotes(title: str) -> str:
    """Remove one pair of quotes wrapping the whole title, if present."""
    if len(title) >= 2 and _WRAPPING_QUOTE_PAIRS.get(title[0]) == title[-1]:
        return title[1:-1].strip()
    return title


_DEFAULT_CONVERSATION_TITLE = conversation_title_store.DEFAULT_TITLE


@dataclass(frozen=True)
class _InflightGeneration:
    task: asyncio.Task[str | None]
    force: bool
    message: str


class ConversationTitleService:
    """Service for generating conversation titles."""

    def __init__(self, llm_service: LiteLLMService | None = None):
        self.llm_service = llm_service
        self._inflight: dict[tuple[str, str], _InflightGeneration] = {}

    @staticmethod
    def _current_tenant() -> str:
        return get_tenant_id() or get_current_tenant() or ""

    async def generate_title(
        self,
        message: str,
        conversation_id: str,
        max_length: int = 50,
        *,
        force: bool = False,
        user_seq: int | None = None,
        claim_token: str | None = None,
    ) -> str | None:
        """Generate a concise title for a conversation."""
        if not message or not message.strip():
            return None

        tenant = self._current_tenant()
        inflight_key = (tenant, conversation_id)

        # An unforced call shares the generation already in flight, as does a forced
        # call that would regenerate from the same seed the in-flight forced run uses.
        # Any other forced refresh waits for that generation and then replaces its title.
        while (existing := self._inflight.get(inflight_key)) is not None:
            if not force or (existing.force and existing.message == message):
                return await asyncio.shield(existing.task)
            await asyncio.shield(existing.task)
            if self._inflight.get(inflight_key) is existing:
                self._inflight.pop(inflight_key, None)

        # Reserve before any await; callers share the database lookup and model
        # request without serializing unrelated conversations behind a lock.
        generation = _InflightGeneration(
            task=asyncio.create_task(
                self._do_generate_title(
                    message,
                    conversation_id,
                    max_length,
                    tenant_id=tenant,
                    force=force,
                    user_seq=user_seq,
                    claim_token=claim_token,
                )
            ),
            force=force,
            message=message,
        )
        self._inflight[inflight_key] = generation
        try:
            return await generation.task
        finally:
            if self._inflight.get(inflight_key) is generation:
                self._inflight.pop(inflight_key, None)

    async def _do_generate_title(
        self,
        message: str,
        conversation_id: str,
        max_length: int,
        *,
        tenant_id: str,
        force: bool = False,
        user_seq: int | None = None,
        claim_token: str | None = None,
    ) -> str | None:
        existing_title = await self.get_title(conversation_id)
        if not force and existing_title and existing_title != _DEFAULT_CONVERSATION_TITLE:
            return existing_title

        truncated_message = message[:6000] + "...(truncated)" if len(message) > 6000 else message
        from framework.services.tenant_llm_service import get_tenant_llm_service

        resolved_model = (
            await get_tenant_llm_service().resolve_helper_model(
                tenant_id,
                AgentFlowLLMHelper.CONVERSATION_TITLE,
                principal=get_auth_principal(),
            )
            if tenant_id
            else None
        )
        if resolved_model is None:
            if force:
                return None
            fallback_title = self.get_fallback_title(message, max_length)
            changed = await conversation_title_store.write_generated_title(
                conversation_id, fallback_title, user_seq=user_seq, claim_token=claim_token
            )
            return fallback_title if changed else None

        try:
            if not self.llm_service:
                try:
                    self.llm_service = ServiceRegistry.get("llm_service", LiteLLMService)
                except ValueError:
                    self.llm_service = self._auto_initialize_llm_service(resolved_model.model)

            # Create a simple prompt for the LLM to generate a title
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a helpful assistant that generates concise, descriptive titles for conversations "
                        "with AI agents. Given user messages (which may be truncated), name the current topic with a "
                        "concise, descriptive title for the conversation. Return only the title, "
                        "with no additional text, quotes, or explanations."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Generate a title (maximum {max_length} characters) for a conversation "
                        f"based on these messages:\n\n{truncated_message}"
                    ),
                },
            ]

            logger.debug(
                f"Generating title for conversation {conversation_id} using message: {truncated_message[:100]}..."
            )

            # Use title-specific configuration for optimal cost/performance
            from config.settings import (
                DEFAULT_TITLE_LLM_TEMPERATURE,
                DEFAULT_TITLE_MAX_TOKENS,
            )

            logger.debug(
                f"Using title service config: model={resolved_model.model}, "
                f"temperature={DEFAULT_TITLE_LLM_TEMPERATURE}, max_tokens={DEFAULT_TITLE_MAX_TOKENS}"
            )

            # Title generation is a background / non-interactive LLM call,
            # so use the cheaper ``flex`` service tier when configured.
            from framework.llm.service_tier import get_background_service_tier

            title_event_seed = message if user_seq is None else f"{user_seq}:{message}"
            response = await self.llm_service.create_chat_completion(
                messages=messages,
                model=resolved_model.model,
                temperature=DEFAULT_TITLE_LLM_TEMPERATURE,
                max_tokens=DEFAULT_TITLE_MAX_TOKENS,
                stream=False,
                tools=None,
                tool_choice="auto",
                # Pin background reasoning explicitly: titles should always use
                # the cheapest/fastest reasoning path and never inherit a
                # chat-path default. Computed against the resolved helper model
                # so models without reasoning controls (e.g. Xplor's Bedrock
                # profiles) get no reasoning control instead of a rejection.
                reasoning=background_reasoning_for_model(resolved_model.model),
                tenant_id=tenant_id,
                service_tier=get_background_service_tier(),
                # The conversation owns by-agent rollup; the synthetic call id
                # gives title generation a request-snapshot join key. It must be
                # unique per title-generation EVENT, not per conversation:
                # conversations are re-titled repeatedly (titleRegenerationInterval),
                # and the snapshot read path returns the most recent snapshot for a
                # call_id, so a per-conversation key would let every re-title shadow
                # earlier ones on the join. Include the human-message sequence so
                # repeated identical messages remain distinct generation events;
                # retries of the same event retain the same snapshot key.
                context=LLMUsageContext(
                    conversation_id=conversation_id,
                    call_id=f"title_{conversation_id}_{hashlib.sha256(title_event_seed.encode()).hexdigest()[:12]}",
                ),
                _resolved_model=resolved_model,
            )

            title = response.choices[0].message.content.strip()

            # Some models (e.g. Amazon Nova) wrap the title in quotes despite
            # the prompt; drop one wrapping pair so it is not shown verbatim.
            title = _strip_wrapping_quotes(title)

            # Ensure the title isn't too long
            if len(title) > max_length:
                title = title[: max_length - 3] + "..."

            if not title:
                raise ValueError("Title model returned an empty title")

            # Persist title to database
            if not await conversation_title_store.write_generated_title(
                conversation_id, title, user_seq=user_seq, claim_token=claim_token
            ):
                return None

            logger.info(f"Generated and persisted title for conversation {conversation_id}: {title}")
            return title

        except Exception as e:
            logger.error(
                f"Error generating conversation title for {conversation_id}: {e}",
                exc_info=True,
            )
            if force:
                # Failed refreshes retain the title and checkpoint so the next human send can retry.
                return None
            # Generate fallback title
            fallback_title = self.get_fallback_title(message, max_length)

            changed = await conversation_title_store.write_generated_title(
                conversation_id, fallback_title, user_seq=user_seq, claim_token=claim_token
            )
            return fallback_title if changed else None

    def _auto_initialize_llm_service(self, model: str) -> LiteLLMService:
        """Auto-initialize LLM service using title-specific configuration (supports 100+ providers via LiteLLM)."""
        # Create LiteLLM service with title-specific defaults
        llm_service = LiteLLMService(default_model=model)

        # Register it in ServiceRegistry for future use
        ServiceRegistry.register("llm_service", llm_service)
        logger.info(f"Auto-initialized LiteLLM service for title generation with model: {model}")

        return llm_service

    def get_fallback_title(self, message: str, max_length: int = 50) -> str:
        """Generate a fallback title when LLM generation fails."""
        message = message.strip()
        title = message[: max_length - 3] if len(message) > max_length - 3 else message
        if len(message) > max_length - 3:
            title += "..."
        return title or _DEFAULT_CONVERSATION_TITLE

    async def get_title(self, conversation_id: str) -> str | None:
        """Read the current persisted title, including renames from other replicas."""
        current = await conversation_title_store.read_state(conversation_id)
        return current[0] if current is not None else None

    async def set_title(self, conversation_id: str, title: str) -> None:
        """Manually set a title for a conversation (database-backed)."""
        # Persist to database
        from framework.services.conversation_service import ConversationService

        await ConversationService.update_conversation(conversation_id, title=title)
