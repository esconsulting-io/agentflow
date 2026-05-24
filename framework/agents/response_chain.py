# pyright: reportOptionalMemberAccess=false
"""
ResponseChainManager — owns all response_id lifecycle decisions for
cross-turn chaining on native Responses API models (OpenAI, xAI).

Extracted from Agent._do() and Agent.chat() to keep orchestration code
focused on its own concerns.
"""

from functools import cached_property
from typing import Any

from framework.llm.utils import extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import ExecutionContext
from framework.services.conversation_service import ConversationService

logger = get_logger()

# Providers that support native response_id chaining.
_CHAINABLE_PROVIDERS = frozenset({"openai", "xai"})


def _resolve_provider(model: str | None) -> str | None:
    """Extract the provider prefix from a model string.

    Returns the provider name if it supports response chaining, else None.
    """
    if not isinstance(model, str):
        return None
    provider = extract_provider(model)
    return provider if provider in _CHAINABLE_PROVIDERS else None


class ResponseChainManager:
    """Manages response_id loading, preparation, recording, and error recovery.

    Created once per ``Agent._do()`` invocation and used across chat turns.
    """

    def __init__(
        self,
        context: ExecutionContext,
        provider: str | None,
    ):
        self._context = context
        self._provider = provider

    @cached_property
    def _is_root(self) -> bool:
        return bool(self._context.conversation_id and not self._context.parent_call_id)

    # -- Load ------------------------------------------------------------------

    async def load(self, history_has_interrupted_turn: bool, *, prechecked: bool = False) -> None:
        """Load or restore the previous response_id for chaining.

        Must be called once before the agent loop starts.

        Args:
            history_has_interrupted_turn: True when rebuilt history still
                contains an interrupted tool turn — forces clearing any
                chained response_id so the next user turn starts clean.
            prechecked: True when the caller already inspected the
                conversation record and has seeded
                ``context.custom_metrics["last_response_id"]`` /
                ``["last_response_provider"]`` from it (or confirmed there
                is nothing to seed). When set, this method skips the
                ``ConversationService.get_last_response_id`` round-trip,
                saving one DB query on the critical path — the endpoint
                layer has already loaded the conversation row for checkpoint
                windowing and can pass the cached value through.
        """
        if not self._provider or not self._is_root:
            return

        ctx = self._context
        existing_id = ctx.custom_metrics.get("last_response_id")
        existing_provider = ctx.custom_metrics.get("last_response_provider")
        has_match = isinstance(existing_id, str) and existing_id.strip() and existing_provider == self._provider

        if not has_match and not prechecked:
            try:
                persisted_id = await ConversationService.get_last_response_id(
                    ctx.conversation_id,
                    provider=self._provider,
                )
                if persisted_id:
                    ctx.add_custom_metric("last_response_id", persisted_id)
                    ctx.add_custom_metric("last_response_provider", self._provider)
                    has_match = True
            except (ConnectionError, RuntimeError, OSError) as e:
                logger.warning(
                    "Failed to load last_response_id",
                    data={"conversation_id": ctx.conversation_id, "error": str(e)},
                )

        if has_match and history_has_interrupted_turn:
            logger.info(
                "Clearing previous_response_id before starting a new user turn because history contains an "
                "interrupted tool turn",
                data={"conversation_id": ctx.conversation_id},
            )
            ctx.custom_metrics.pop("last_response_id", None)
            ctx.custom_metrics.pop("last_response_provider", None)
            try:
                await ConversationService.clear_last_response_id(ctx.conversation_id)
            except (ConnectionError, RuntimeError, OSError) as e:
                logger.warning(
                    "Failed to clear interrupted last_response_id",
                    data={"conversation_id": ctx.conversation_id, "error": str(e)},
                )

    # -- Prepare ---------------------------------------------------------------

    def prepare_metadata(self) -> dict[str, Any]:
        """Return response_metadata dict to pass into the LLM call.

        Only sets ``previous_response_id`` when the provider and stored ID match.
        """
        metadata: dict[str, Any] = {}
        if not self._provider:
            return metadata

        ctx = self._context
        last_id = ctx.custom_metrics.get("last_response_id")
        last_provider = ctx.custom_metrics.get("last_response_provider")
        if last_provider == self._provider and isinstance(last_id, str) and last_id.strip():
            metadata["previous_response_id"] = last_id.strip()
        return metadata

    # -- Record ----------------------------------------------------------------

    async def record(self, response_metadata: dict[str, Any]) -> None:
        """Persist (or clear) the response_id returned by the LLM."""
        if not self._provider:
            return

        ctx = self._context
        resp_id = response_metadata.get("response_id")

        if resp_id:
            ctx.add_custom_metric("last_response_id", resp_id)
            ctx.add_custom_metric("last_response_provider", self._provider)
            if self._is_root:
                try:
                    await ConversationService.set_last_response_id(
                        ctx.conversation_id,
                        resp_id,
                        self._provider,
                    )
                except (ConnectionError, RuntimeError, OSError) as e:
                    logger.warning(
                        "Failed to persist last_response_id",
                        data={"conversation_id": ctx.conversation_id, "error": str(e)},
                    )
        else:
            ctx.custom_metrics.pop("last_response_id", None)
            ctx.custom_metrics.pop("last_response_provider", None)
            if self._is_root:
                try:
                    await ConversationService.clear_last_response_id(ctx.conversation_id)
                except (ConnectionError, RuntimeError, OSError) as e:
                    logger.warning(
                        "Failed to clear last_response_id",
                        data={"conversation_id": ctx.conversation_id, "error": str(e)},
                    )

    # -- Error recovery --------------------------------------------------------

    async def handle_stale_id_error(self, error: Any) -> None:
        """Clear stale response_id after an InvalidPreviousResponseIdError."""
        ctx = self._context
        logger.warning(
            "Clearing stale previous_response_id before retrying with full history",
            data={
                "previous_response_id": getattr(error, "previous_response_id", "?"),
                "conversation_id": ctx.conversation_id,
                "model": getattr(error, "model", "?"),
            },
        )
        ctx.custom_metrics.pop("last_response_id", None)
        ctx.custom_metrics.pop("last_response_provider", None)
        if self._is_root:
            try:
                await ConversationService.clear_last_response_id(ctx.conversation_id)
            except (ConnectionError, RuntimeError, OSError) as clear_error:
                logger.warning(
                    "Failed to clear stale last_response_id",
                    data={"conversation_id": ctx.conversation_id, "error": str(clear_error)},
                )
