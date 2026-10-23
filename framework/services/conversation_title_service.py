"""
Conversation title generation service with database integration.
"""

import asyncio
from collections import OrderedDict
import hashlib
import time

from framework.context.tool_context import get_tenant_id
from framework.database.connection import get_current_tenant
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.litellm_service import LiteLLMService
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import LLMUsageContext
from framework.services.service_registry import ServiceRegistry

logger = get_logger()

_WRAPPING_QUOTE_PAIRS = {'"': '"', "'": "'", "\u201c": "\u201d", "\u2018": "\u2019"}


def _strip_wrapping_quotes(title: str) -> str:
    """Remove one pair of quotes wrapping the whole title, if present."""
    if len(title) >= 2 and _WRAPPING_QUOTE_PAIRS.get(title[0]) == title[-1]:
        return title[1:-1].strip()
    return title


_TITLE_CACHE_MAX_ENTRIES = 512
_TITLE_CACHE_TTL_SECONDS = 300
_DEFAULT_CONVERSATION_TITLE = "New Conversation"


class ConversationTitleService:
    """Service for generating conversation titles."""

    def __init__(self, llm_service: LiteLLMService | None = None):
        self.llm_service = llm_service
        self._inflight: dict[tuple[str, str], asyncio.Task[str | None]] = {}
        self._inflight_lock = asyncio.Lock()
        self._conversation_titles: OrderedDict[tuple[str, str], tuple[str, float]] = OrderedDict()

    @staticmethod
    def _current_cache_tenant() -> str:
        return get_tenant_id() or get_current_tenant() or ""

    def _title_cache_key(self, conversation_id: str, *, tenant: str | None = None) -> tuple[str, str]:
        tenant = self._current_cache_tenant() if tenant is None else tenant
        return tenant, conversation_id

    def _get_cached_title(self, conversation_id: str, *, tenant: str | None = None) -> str | None:
        key = self._title_cache_key(conversation_id, tenant=tenant)
        cached = self._conversation_titles.get(key)
        if cached is None:
            return None
        title, cached_at = cached
        if time.monotonic() - cached_at > _TITLE_CACHE_TTL_SECONDS:
            self._conversation_titles.pop(key, None)
            return None
        self._conversation_titles.move_to_end(key)
        return title

    def _cache_title(self, conversation_id: str, title: str, *, tenant: str | None = None) -> None:
        key = self._title_cache_key(conversation_id, tenant=tenant)
        if not title or title == _DEFAULT_CONVERSATION_TITLE:
            self._conversation_titles.pop(key, None)
            return
        self._conversation_titles[key] = (title, time.monotonic())
        self._conversation_titles.move_to_end(key)
        while len(self._conversation_titles) > _TITLE_CACHE_MAX_ENTRIES:
            self._conversation_titles.popitem(last=False)

    async def generate_title(
        self, message: str, conversation_id: str, max_length: int = 50, *, force: bool = False
    ) -> str | None:
        """Generate a concise title, replacing an existing title when forced."""
        if not message or not message.strip():
            return None

        tenant = self._current_cache_tenant()
        inflight_key = self._title_cache_key(conversation_id, tenant=tenant)

        # Reserve the inflight slot under the lock so two concurrent first-message
        # calls cannot both pass the dedup check and spawn duplicate title tasks.
        # The DB round-trip in get_title() must stay inside the critical section:
        # if it ran before the check, the second caller could observe no title and
        # no inflight task and start a redundant run.
        while True:
            async with self._inflight_lock:
                existing_task = self._inflight.get(inflight_key)
                if existing_task is None:
                    if not force:
                        existing_title = await self.get_title(conversation_id)
                        if existing_title and existing_title != _DEFAULT_CONVERSATION_TITLE:
                            return existing_title
                    task = asyncio.ensure_future(
                        self._do_generate_title(message, conversation_id, max_length, cache_tenant=tenant)
                    )
                    self._inflight[inflight_key] = task
                    break

            if not force:
                return await asyncio.shield(existing_task)

            await asyncio.shield(existing_task)
            async with self._inflight_lock:
                if self._inflight.get(inflight_key) is existing_task:
                    self._inflight.pop(inflight_key, None)

        try:
            return await task
        finally:
            async with self._inflight_lock:
                if self._inflight.get(inflight_key) is task:
                    self._inflight.pop(inflight_key, None)

    async def _do_generate_title(
        self,
        message: str,
        conversation_id: str,
        max_length: int,
        *,
        cache_tenant: str | None = None,
    ) -> str | None:
        truncated_message = message[:1000] + "...(truncated)" if len(message) > 1000 else message
        tenant_id = cache_tenant or self._current_cache_tenant()
        from framework.services.tenant_llm_service import get_tenant_llm_service

        resolved_model = (
            await get_tenant_llm_service().resolve_helper_model(
                tenant_id,
                AgentFlowLLMHelper.CONVERSATION_TITLE,
            )
            if tenant_id
            else None
        )
        if resolved_model is None:
            fallback_title = self.get_fallback_title(message, max_length)
            await self._persist_title_to_database(conversation_id, fallback_title, tenant=cache_tenant)
            return fallback_title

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
                        "with AI agents. Given a user message (which may be truncated), generate a concise, "
                        "descriptive title for the conversation. Return only the title, with no additional text, "
                        "quotes, or explanations."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Generate a title (maximum {max_length} characters) for a conversation "
                        f"that starts with this message:\n\n{truncated_message}"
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
                # the earlier ones on the join. Hashing the triggering message makes
                # the key unique per distinct re-title while staying deterministic,
                # so a retried title-gen for the same message dedups instead of
                # spawning a spurious snapshot row.
                context=LLMUsageContext(
                    conversation_id=conversation_id,
                    call_id=f"title_{conversation_id}_{hashlib.sha256(message.encode()).hexdigest()[:12]}",
                ),
                _resolved_model=resolved_model,
            )

            # Extract title from response
            if hasattr(response, "choices") and response.choices:
                title = response.choices[0].message.content.strip()
            else:
                # Handle different response formats
                title = str(response).strip()

            # Some models (e.g. Amazon Nova) wrap the title in quotes despite
            # the prompt; drop one wrapping pair so it is not shown verbatim.
            title = _strip_wrapping_quotes(title)

            # Ensure the title isn't too long
            if len(title) > max_length:
                title = title[: max_length - 3] + "..."

            # Persist title to database
            await self._persist_title_to_database(conversation_id, title, tenant=cache_tenant)

            logger.info(f"Generated and persisted title for conversation {conversation_id}: {title}")
            return title

        except Exception as e:
            logger.error(
                f"Error generating conversation title for {conversation_id}: {e}",
                exc_info=True,
            )
            # Generate fallback title
            fallback_title = self.get_fallback_title(message, max_length)

            # Persist fallback title to database
            try:
                await self._persist_title_to_database(conversation_id, fallback_title, tenant=cache_tenant)
            except (ValueError, TypeError, RuntimeError) as persist_error:
                logger.error(f"Failed to persist fallback title to database: {persist_error}")

            logger.info(f"Using fallback title for conversation {conversation_id}: {fallback_title}")
            return fallback_title

    def _auto_initialize_llm_service(self, model: str) -> LiteLLMService:
        """Auto-initialize LLM service using title-specific configuration (supports 100+ providers via LiteLLM)."""
        # Create LiteLLM service with title-specific defaults
        llm_service = LiteLLMService(default_model=model)

        # Register it in ServiceRegistry for future use
        ServiceRegistry.register("llm_service", llm_service)
        logger.info(f"Auto-initialized LiteLLM service for title generation with model: {model}")

        return llm_service

    async def _persist_title_to_database(self, conversation_id: str, title: str, *, tenant: str | None = None) -> None:
        """Persist conversation title to database."""
        try:
            from framework.services.conversation_service import ConversationService

            await ConversationService.update_conversation(conversation_id, title=title)
            self._cache_title(conversation_id, title, tenant=tenant)
            logger.debug(f"Persisted title to database for conversation {conversation_id}: {title}")
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Could not persist title to database for conversation {conversation_id}: {e}")

    def get_fallback_title(self, message: str, max_length: int = 50) -> str:
        """Generate a fallback title when LLM generation fails."""
        message = message.strip()
        title = message[: max_length - 3] if len(message) > max_length - 3 else message
        if len(message) > max_length - 3:
            title += "..."
        return title or _DEFAULT_CONVERSATION_TITLE

    async def get_title(self, conversation_id: str) -> str | None:
        """Get the title for a conversation from database."""
        tenant = self._current_cache_tenant()
        cached_title = self._get_cached_title(conversation_id, tenant=tenant)
        if cached_title is not None:
            return cached_title

        try:
            from framework.services.conversation_service import ConversationService

            conversation = await ConversationService.get_conversation(conversation_id)
            if conversation and conversation.title:
                self._cache_title(conversation_id, conversation.title, tenant=tenant)
                logger.debug(f"Retrieved title '{conversation.title}' from database for conversation {conversation_id}")
                return conversation.title

        except (ValueError, TypeError, RuntimeError) as e:
            logger.debug(f"Could not retrieve title from database for conversation {conversation_id}: {e}")

        return None

    async def set_title(self, conversation_id: str, title: str) -> None:
        """Manually set a title for a conversation (database-backed)."""
        # Persist to database
        await self._persist_title_to_database(conversation_id, title)
