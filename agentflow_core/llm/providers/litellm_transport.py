"""LiteLLM transports for chat completions, Responses and reranking."""

from collections.abc import AsyncIterable, AsyncIterator
from typing import Any, Literal, cast

import litellm
from litellm.exceptions import APIConnectionError, BadRequestError, MidStreamFallbackError
from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper

from agentflow_core.config.settings import LITELLM_DEBUG, LITELLM_TIMEOUT
from agentflow_core.llm.http_client import (
    install_shared_http_client,
    install_shared_responses_client,
)
from agentflow_core.llm.model_registry import extract_provider
from agentflow_core.llm.providers.chat import ChatOutput, ChatRequest, ChatStream, project_chat_output
from agentflow_core.llm.providers.errors import ProviderStreamGenerationError
from agentflow_core.llm.providers.gemini import normalize_litellm_gemini_output
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID
from agentflow_core.security.redaction import redact_text

logger = get_logger()
_SHARED_CHAT_HTTP_HANDLER_PROVIDERS = frozenset({"anthropic", "gemini", "vertex_ai", "xai", OPENROUTER_PROVIDER_ID})


def _remove_stream_finalizer() -> None:
    """Stop an abandoned LiteLLM stream from setting ContextVars while the garbage collector frees it.

    ``CustomStreamWrapper.__del__`` restores LiteLLM's ``trace_id``/``session_id`` ContextVars. On CPython 3.11
    the cyclic collector can run inside the node allocation of another ``ContextVar.set``; a finalizer that sets
    a variable in that same Context then replaces and frees the HAMT the outer ``set`` is still walking. The
    result is memory corruption in whichever request happened to trigger the collection: a segfault,
    ``TypeError: unhashable type: 'hamt_bitmap_node'``, ``MemoryError``, or a ``LookupError`` on a variable that
    was set. The restore only feeds LiteLLM's own log correlation, which AgentFlow does not read.
    """
    # CPython 3.11 HAMT use-after-free when a GC finalizer sets a ContextVar mid-set; remove when runtime >= 3.12.
    if "__del__" in vars(CustomStreamWrapper):
        delattr(CustomStreamWrapper, "__del__")


_remove_stream_finalizer()


def configure_transport() -> None:
    """Configure the SDK while the shared HTTP module owns pools and lifecycle.

    Leave modify_params off: transcript repair and parameter clamping would
    hide malformed input and alter reviewed provider cache/cost dimensions.
    """
    sdk = cast(Any, litellm)  # Runtime settings are absent from the SDK type exports.
    sdk.request_timeout = LITELLM_TIMEOUT
    sdk.suppress_debug_info = True
    sdk.set_verbose = LITELLM_DEBUG
    install_shared_http_client(litellm)


def shared_request_client(
    *,
    path: Literal["chat_completion", "responses_api"],
    model: str | None = None,
) -> Any | None:
    """Install/heal the shared HTTP client and return the client *this*
    request will actually use, or ``None`` if it will fall back to one of
    LiteLLM's own.

    The two call paths reach the pool differently. OpenAI-compatible chat
    handlers read ``litellm.aclient_session``; generic HTTP-backed chat
    handlers and the Responses API require the ``AsyncHTTPHandler`` passed as
    ``client=``.
    """
    if path == "responses_api":
        request_client = install_shared_responses_client(litellm)
        if request_client is None:
            # ``client=None`` is not "use the default we configured" — the
            # Responses handler falls back to its own per-provider pool,
            # which is the exact condition this whole path exists to fix,
            # so it must not degrade quietly. Warned rather than raised:
            # the only way to get here is LiteLLM moving AsyncHTTPHandler,
            # and failing every request over an internal layout change
            # turns a degradation into an outage.
            logger.warning(
                "Responses API request is running on LiteLLM's own HTTP client — "
                "the shared pool's connection limits, timeouts, HTTP/2 setting and prewarm do not apply",
                event="llm.responses_shared_client_unavailable",
            )
    else:
        install_shared_http_client(litellm)
        provider = extract_provider(model, default="openai") if model is not None else None
        if provider in _SHARED_CHAT_HTTP_HANDLER_PROVIDERS:
            # LiteLLM's generic provider handlers do not consult
            # ``aclient_session``. They accept an AsyncHTTPHandler instead,
            # so pass the adapter bound to the same shared httpx pool.
            request_client = install_shared_responses_client(litellm)
            if request_client is None:
                logger.warning(
                    "Chat completion is running on LiteLLM's own HTTP client for a generic provider",
                    event="llm.chat_shared_client_unavailable",
                    data={"provider": provider},
                )
        else:
            # OpenAI-compatible handlers expect AsyncOpenAI, not an
            # AsyncHTTPHandler. They continue to resolve the shared raw
            # ``aclient_session`` through LiteLLM's OpenAI path.
            request_client = None
    return request_client


async def responses_events(stream: AsyncIterable[Any]) -> AsyncIterator[Any]:
    """Translate the SDK's clean EOF signal so the Responses parser can classify missing terminal output."""
    try:
        async for event in stream:
            yield event
    except BadRequestError as exc:
        # LiteLLM maps in-stream error events to the same exception as an HTTP rejection.
        code = redact_text(exc.code, max_chars=80) if isinstance(exc.code, str) else None
        detail = f" ({code})" if code else ""
        raise ProviderStreamGenerationError(f"The provider reported an error during generation{detail}.") from exc
    except (APIConnectionError, MidStreamFallbackError) as exc:
        original = exc.original_exception if isinstance(exc, MidStreamFallbackError) else exc
        expected = (
            f"litellm.APIConnectionError: {getattr(original, 'llm_provider', None) or 'provider'} "
            "closed the responses stream before any terminal event "
            "(response.completed, response.incomplete or response.failed)"
        )
        if not isinstance(original, APIConnectionError) or original.message != expected:
            raise


async def send_response(parameters: dict[str, Any], *, client: Any, compact: bool = False) -> Any:
    """Send one prepared Responses request under AgentFlow's retry policy."""
    configure_transport()
    # The pinned SDK exposes compact at runtime but omits its public type export.
    send = cast(Any, litellm).acompact_responses if compact else litellm.aresponses
    return await send(**parameters, client=client, num_retries=0)


async def send_rerank(parameters: dict[str, Any]) -> Any:
    """Submit one rerank attempt under the caller's existing admission."""
    configure_transport()
    return await litellm.arerank(
        **parameters,
        client=install_shared_responses_client(litellm),
        custom_llm_provider=parameters["model"].split("/", 1)[0],
        num_retries=0,
        cache={"no-cache": True, "no-store": True},
    )


class _ProjectedChatStream:
    def __init__(self, stream: Any, model: str):
        self._stream = stream
        self._model = model
        self._iterator = stream.__aiter__()

    def __aiter__(self) -> AsyncIterator[ChatOutput]:
        return self

    async def __anext__(self) -> ChatOutput:
        return normalize_litellm_gemini_output(project_chat_output(await anext(self._iterator)), self._model)

    async def aclose(self) -> None:
        close = getattr(self._stream, "aclose", None)
        if close is not None:
            await close()


class LiteLLMChatAdapter:
    """The LiteLLM transport translates its SDK output once at this boundary."""

    native_wire = False

    @staticmethod
    def request_client(model: str) -> Any:
        return shared_request_client(path="chat_completion", model=model)

    async def _dispatch(self, request: ChatRequest, *, stream: bool) -> Any:
        configure_transport()
        parameters = dict(request.parameters)
        parameters["stream"] = stream
        parameters["num_retries"] = 0
        parameters["drop_params"] = False
        if request.client is not None:
            parameters["client"] = request.client
        return await litellm.acompletion(**parameters)

    async def complete(self, request: ChatRequest) -> ChatOutput:
        return normalize_litellm_gemini_output(
            project_chat_output(await self._dispatch(request, stream=False)), request.model
        )

    async def open_stream(self, request: ChatRequest) -> ChatStream:
        return _ProjectedChatStream(await self._dispatch(request, stream=True), request.model)
