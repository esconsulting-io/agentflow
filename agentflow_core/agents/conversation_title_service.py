"""
Conversation title generation service with database integration.
"""

import asyncio
from dataclasses import dataclass
import hashlib

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.database import conversation_title_store
from agentflow_core.database.connection import require_resolved_tenant_name, tenant_context
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.litellm_service import LiteLLMService, get_llm_service
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.llm.service_tier import get_background_service_tier
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service

logger = get_logger()

TITLE_MAX_TOKENS = 100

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
    claim_token: str | None


class ConversationTitleService:
    """Service for generating conversation titles."""

    def __init__(self, llm_service: LiteLLMService | None = None):
        self.llm_service = llm_service
        self._inflight: dict[tuple[str, str], _InflightGeneration] = {}

    @staticmethod
    def _current_tenant() -> str:
        return require_resolved_tenant_name()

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
            if existing.claim_token == claim_token and (not force or (existing.force and existing.message == message)):
                return await asyncio.shield(existing.task)
            await asyncio.shield(existing.task)
            if self._inflight.get(inflight_key) is existing:
                self._inflight.pop(inflight_key, None)

        # Reserve before any await; callers share the database lookup and model
        # request without serializing unrelated conversations behind a lock.
        async def generate_in_tenant() -> str | None:
            async with tenant_context(tenant):
                return await self._do_generate_title(
                    message,
                    conversation_id,
                    max_length,
                    tenant_id=tenant,
                    force=force,
                    user_seq=user_seq,
                    claim_token=claim_token,
                )

        generation = _InflightGeneration(
            task=asyncio.create_task(generate_in_tenant()),
            force=force,
            message=message,
            claim_token=claim_token,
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
        # Initial jobs claimed a placeholder atomically. Refresh jobs replace an
        # existing automatic title. Both publish through the durable token CAS.
        if not force and claim_token is None:
            existing_title = await self.get_title(conversation_id)
            if existing_title and existing_title != _DEFAULT_CONVERSATION_TITLE:
                return existing_title

        truncated_message = message[:6000] + "...(truncated)" if len(message) > 6000 else message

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
            llm_service = self.llm_service if self.llm_service is not None else get_llm_service()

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

            logger.debug(f"Using title service config: model={resolved_model.model}, max_tokens={TITLE_MAX_TOKENS}")

            # Title generation is a background / non-interactive LLM call,
            # so use the cheaper ``flex`` service tier when configured.
            title_event_seed = message if user_seq is None else f"{user_seq}:{message}"
            response = await llm_service.create_chat_completion(
                messages=messages,
                model=resolved_model.model,
                max_tokens=TITLE_MAX_TOKENS,
                stream=False,
                tools=None,
                tool_choice="auto",
                # Pin background reasoning explicitly: titles should always use
                # the cheapest/fastest reasoning path and never inherit a
                # chat-path default. Computed against the resolved helper model
                # so models without reasoning controls (e.g. Bedrock inference
                # profiles) get no reasoning control instead of a rejection.
                reasoning=background_reasoning_for_model(resolved_model.model),
                tenant_id=tenant_id,
                service_tier=get_background_service_tier(),
                # The conversation owns by-agent rollup; the synthetic call id names
                # one title-generation EVENT on its usage row. Conversations are
                # re-titled repeatedly (titleRegenerationInterval), so the id includes
                # the human-message sequence; retries of the same event keep it.
                # Title generation runs outside any turn, so it records no request snapshot.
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
                "Error generating conversation title",
                exc_info=True,
                event="conversation_title_generation_failed",
                data={"conversation_id": conversation_id, **exception_log_data(e)},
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
