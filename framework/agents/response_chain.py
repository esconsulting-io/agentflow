# pyright: reportOptionalMemberAccess=false
"""
ResponseChainManager — owns all response_id lifecycle decisions for
cross-turn chaining on native Responses API models (OpenAI, xAI).

Extracted from Agent._do() and Agent.chat() to keep orchestration code
focused on its own concerns.
"""

import asyncio
from collections.abc import Mapping
import contextlib
from functools import cached_property
from typing import Any

from framework.llm.utils import RESPONSE_CHAINING_PROVIDERS, extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import ExecutionContext
from framework.services.conversation_service import ConversationService, validate_last_response_model
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()

_LAST_RESPONSE_ID_METRIC = "last_response_id"
_LAST_RESPONSE_PROVIDER_METRIC = "last_response_provider"
_LAST_RESPONSE_MODEL_METRIC = "last_response_model"
_SCOPED_LAST_RESPONSE_ID_METRIC_PREFIX = "scoped_last_response_id"
_SCOPED_LAST_RESPONSE_PROVIDER_METRIC_PREFIX = "scoped_last_response_provider"
_SCOPED_LAST_RESPONSE_MODEL_METRIC_PREFIX = "scoped_last_response_model"
# Chained→full-rebuild fallbacks are degradation events: the next request
# replays the whole history instead of continuing server-side state.
_CHAIN_FALLBACK_COUNT_METRIC = "response_chain_fallback_count"
_CHAIN_FALLBACK_REASON_METRIC = "response_chain_fallback_reason"


def _resolve_provider(model: str | None) -> str | None:
    """Extract the provider prefix from a model string.

    Returns the provider name if it supports response chaining, else None.
    """
    if not isinstance(model, str):
        return None
    provider = extract_provider(model)
    return provider if provider in RESPONSE_CHAINING_PROVIDERS else None


class ResponseChainManager:
    """Manages response_id loading, preparation, recording, and error recovery.

    Created once per ``Agent._do()`` invocation and used across chat turns.
    """

    def __init__(
        self,
        context: ExecutionContext,
        provider: str | None,
        scope_key: str | None = None,
        *,
        model: str,
    ):
        self._context = context
        self._provider = provider
        self._model = validate_last_response_model(model)
        self._scope_key = scope_key
        self._persist_task: asyncio.Task[Any] | None = None
        # True once we know the persisted row holds no response_id (either
        # load() proved its absence without a query, or we already cleared
        # it). Lets record() skip a redundant clearing UPDATE per turn for
        # non-chaining providers, whose row almost never has an id to clear.
        self._persisted_id_known_absent = False

    @cached_property
    def _is_root(self) -> bool:
        return bool(self._context.conversation_id and not self._context.parent_call_id)

    @cached_property
    def _is_scoped(self) -> bool:
        return bool(self._context.conversation_id and self._context.parent_call_id and self._scope_key)

    @cached_property
    def _can_persist(self) -> bool:
        return self._is_root or self._is_scoped

    def _log_data(self) -> dict[str, Any]:
        data: dict[str, Any] = {"conversation_id": self._context.conversation_id}
        if self._scope_key:
            data["response_chain_scope"] = self._scope_key
        return data

    @cached_property
    def _response_metric_keys(self) -> tuple[str, str, str]:
        if self._is_scoped and self._scope_key:
            return (
                f"{_SCOPED_LAST_RESPONSE_ID_METRIC_PREFIX}:{self._scope_key}",
                f"{_SCOPED_LAST_RESPONSE_PROVIDER_METRIC_PREFIX}:{self._scope_key}",
                f"{_SCOPED_LAST_RESPONSE_MODEL_METRIC_PREFIX}:{self._scope_key}",
            )
        return _LAST_RESPONSE_ID_METRIC, _LAST_RESPONSE_PROVIDER_METRIC, _LAST_RESPONSE_MODEL_METRIC

    def _set_response_metrics(self, response_id: str) -> None:
        id_key, provider_key, model_key = self._response_metric_keys
        self._context.add_custom_metric(id_key, response_id)
        self._context.add_custom_metric(provider_key, self._provider)
        self._context.add_custom_metric(model_key, self._model)

    def _clear_response_metrics(self) -> None:
        id_key, provider_key, model_key = self._response_metric_keys
        self._context.custom_metrics.pop(id_key, None)
        self._context.custom_metrics.pop(provider_key, None)
        self._context.custom_metrics.pop(model_key, None)

    def _record_chain_fallback(self, reason: str) -> None:
        ctx = self._context
        prior_count = ctx.custom_metrics.get(_CHAIN_FALLBACK_COUNT_METRIC)
        ctx.add_custom_metric(
            _CHAIN_FALLBACK_COUNT_METRIC,
            (prior_count if isinstance(prior_count, int) else 0) + 1,
        )
        ctx.add_custom_metric(_CHAIN_FALLBACK_REASON_METRIC, reason)

    @staticmethod
    def _response_id_from_metadata(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError("response_id must be a non-empty string")
        if value != value.strip():
            raise ValueError("response_id cannot include leading or trailing whitespace")
        return value

    async def _get_persisted_id(self) -> str | None:
        provider = self._provider
        if not self._context.conversation_id or provider is None:
            return None
        scope_key = self._scope_key
        if self._is_scoped and scope_key:
            return await ConversationService.get_scoped_last_response_id(
                self._context.conversation_id,
                scope_key,
                provider=provider,
                model=self._model,
            )
        return await ConversationService.get_last_response_id(
            self._context.conversation_id,
            provider=provider,
            model=self._model,
        )

    async def _set_persisted_id(self, response_id: str) -> None:
        if not self._context.conversation_id or not self._provider:
            return
        scope_key = self._scope_key
        if self._is_scoped and scope_key:
            await ConversationService.set_scoped_last_response_id(
                self._context.conversation_id,
                scope_key,
                response_id,
                self._provider,
                self._model,
            )
            return
        await ConversationService.set_last_response_id(
            self._context.conversation_id,
            response_id,
            self._provider,
            self._model,
        )

    async def _clear_persisted_id(self) -> None:
        if not self._context.conversation_id:
            return
        scope_key = self._scope_key
        if self._is_scoped and scope_key:
            await ConversationService.clear_scoped_last_response_id(
                self._context.conversation_id,
                scope_key,
            )
            return
        await ConversationService.clear_last_response_id(self._context.conversation_id)

    def _schedule_persisted_id_update(self, response_id: str | None) -> None:
        previous_task = self._persist_task

        async def _persist() -> None:
            if previous_task is not None:
                with contextlib.suppress(Exception):
                    await previous_task
            try:
                if response_id is None:
                    await self._clear_persisted_id()
                else:
                    await self._set_persisted_id(response_id)
            except (ConnectionError, RuntimeError, OSError) as exc:
                action = "clear" if response_id is None else "persist"
                logger.warning(
                    f"Failed to {action} last_response_id",
                    data={**self._log_data(), "error": str(exc)},
                )

        self._persist_task = fire_and_forget(_persist(), description="response-chain metadata persistence")

    async def drain_persistence(self) -> None:
        """Await any in-flight ``record()`` persist before a direct clear.

        ``record()`` persists the response id via an unawaited ``fire_and_forget``
        task; ``load()``'s interrupted-turn recovery and ``handle_stale_id_error``
        clear the persisted id directly. Without serialization a prior turn's
        in-flight ``set(X)`` could land AFTER the clear and re-persist a stale id.
        Draining the pending task first guarantees the clear is the last write.
        """
        task = self._persist_task
        if task is None:
            return
        with contextlib.suppress(Exception):
            await task
        self._persist_task = None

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
                ``context.custom_metrics["last_response_id"]``,
                ``["last_response_provider"]``, and
                ``["last_response_model"]`` from it (or confirmed there is
                nothing to seed). When set, this method skips the
                ``ConversationService.get_last_response_id`` round-trip,
                saving one DB query on the critical path — the endpoint
                layer has already loaded the conversation row for checkpoint
                windowing and can pass the cached value through.
        """
        if not self._can_persist:
            return

        ctx = self._context
        id_key, provider_key, model_key = self._response_metric_keys
        existing_id = ctx.custom_metrics.get(id_key)

        if not self._provider:
            # Non-chaining provider (e.g. Anthropic): nothing to chain. When the
            # endpoint already inspected the row (prechecked) for a root scope,
            # the absence of a seeded id proves the persisted row holds none, so
            # record() can skip its per-turn clearing UPDATE entirely.
            if prechecked and self._is_root and not (isinstance(existing_id, str) and existing_id):
                self._persisted_id_known_absent = True
            return

        existing_provider = ctx.custom_metrics.get(provider_key)
        existing_model = ctx.custom_metrics.get(model_key)
        has_match = (
            isinstance(existing_id, str)
            and bool(existing_id)
            and existing_provider == self._provider
            and existing_model == self._model
        )
        if has_match and existing_id != existing_id.strip():
            raise ValueError("last_response_id cannot include leading or trailing whitespace")

        if not has_match and not (prechecked and self._is_root):
            try:
                persisted_id = await self._get_persisted_id()
                if persisted_id:
                    self._set_response_metrics(persisted_id)
                    has_match = True
            except (ConnectionError, RuntimeError, OSError) as e:
                logger.warning(
                    "Failed to load last_response_id",
                    data={**self._log_data(), "error": str(e)},
                )

        if not has_match and isinstance(existing_id, str) and existing_id:
            # An id seeded for a different provider/model is inert: every read
            # path demands an exact provider+model match, and ``record()``
            # overwrites the persisted row at the end of this turn either way.
            # Dropping it from ``custom_metrics`` is the whole correction — the
            # prechecked path used to also spend a drain plus a clearing UPDATE
            # on the critical path, which the DB path never did for the same
            # state, so the two disagreed about what "no usable id" means.
            self._clear_response_metrics()

        if has_match and history_has_interrupted_turn:
            logger.warning(
                "Response chain fallback: clearing previous_response_id before starting a new user turn because "
                "history contains an interrupted tool turn — next request rebuilds full history",
                data={**self._log_data(), "reason": "interrupted_turn"},
            )
            self._record_chain_fallback("interrupted_turn")
            self._clear_response_metrics()
            try:
                await self.drain_persistence()
                await self._clear_persisted_id()
            except (ConnectionError, RuntimeError, OSError) as e:
                logger.warning(
                    "Failed to clear interrupted last_response_id",
                    data={**self._log_data(), "error": str(e)},
                )

    # -- Prepare ---------------------------------------------------------------

    def prepare_metadata(self) -> dict[str, Any]:
        """Return response_metadata dict to pass into the LLM call.

        Only sets ``previous_response_id`` when the provider, model, and stored ID match.
        """
        metadata: dict[str, Any] = {}
        if not self._provider:
            return metadata

        ctx = self._context
        id_key, provider_key, model_key = self._response_metric_keys
        last_id = ctx.custom_metrics.get(id_key)
        last_provider = ctx.custom_metrics.get(provider_key)
        last_model = ctx.custom_metrics.get(model_key)
        if last_provider == self._provider and last_model == self._model and isinstance(last_id, str) and last_id:
            if last_id != last_id.strip():
                raise ValueError("last_response_id cannot include leading or trailing whitespace")
            metadata["previous_response_id"] = last_id
        return metadata

    # -- Record ----------------------------------------------------------------

    async def record(self, response_metadata: Mapping[str, Any]) -> None:
        """Persist (or clear) the response_id returned by the LLM."""
        if not self._provider:
            self._clear_response_metrics()
            if self._can_persist and not self._persisted_id_known_absent:
                try:
                    await self._clear_persisted_id()
                    self._persisted_id_known_absent = True
                except (ConnectionError, RuntimeError, OSError) as e:
                    logger.warning(
                        "Failed to clear last_response_id for non-chainable provider",
                        data={**self._log_data(), "error": str(e)},
                    )
            return

        resp_id = self._response_id_from_metadata(response_metadata.get("response_id"))

        if resp_id is not None:
            self._set_response_metrics(resp_id)
            if self._can_persist:
                self._schedule_persisted_id_update(resp_id)
                await asyncio.sleep(0)
        else:
            self._clear_response_metrics()
            if self._can_persist:
                self._schedule_persisted_id_update(None)
                await asyncio.sleep(0)

    # -- Error recovery --------------------------------------------------------

    async def handle_stale_id_error(self, error: Any) -> None:
        """Clear stale response_id after an InvalidPreviousResponseIdError."""
        ctx = self._context
        logger.warning(
            "Response chain fallback: clearing stale previous_response_id before retrying with full history",
            data={
                "previous_response_id": getattr(error, "previous_response_id", "?"),
                "conversation_id": ctx.conversation_id,
                "response_chain_scope": self._scope_key,
                "model": getattr(error, "model", "?"),
                "reason": "stale_previous_response_id",
            },
        )
        self._record_chain_fallback("stale_previous_response_id")
        self._clear_response_metrics()
        if self._can_persist:
            try:
                await self.drain_persistence()
                await self._clear_persisted_id()
            except (ConnectionError, RuntimeError, OSError) as clear_error:
                logger.warning(
                    "Failed to clear stale last_response_id",
                    data={**self._log_data(), "error": str(clear_error)},
                )

    async def invalidate_for_prompt_change(self) -> None:
        """Drop provider-side continuation state after the prompt changes.

        A ``previous_response_id`` continuation includes the provider's prior
        system prompt. If live memory changes that prompt during a tool loop,
        continuing the chain would silently send the model stale instructions.
        The next call must rebuild from the current conversation and prompt.
        """
        if self._provider is None:
            return
        self._record_chain_fallback("prompt_changed")
        self._clear_response_metrics()
        if not self._can_persist:
            return
        try:
            await self.drain_persistence()
            await self._clear_persisted_id()
        except (ConnectionError, RuntimeError, OSError) as exc:
            logger.warning(
                "Failed to clear last_response_id after prompt change",
                data={**self._log_data(), "error": str(exc), "reason": "prompt_changed"},
            )
