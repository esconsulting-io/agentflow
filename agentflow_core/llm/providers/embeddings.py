"""Embedding transports, single-dispatch semantics and exact provider usage receipts."""

from typing import Any

from agentflow_core.llm.billing.provider_receipts import provider_for_model
from agentflow_core.llm.providers.openrouter import request_embeddings


async def aembedding_with_exact_provider_receipt(*, single_attempt: bool, **kwargs: Any) -> Any:
    """Keep ordinary indexing, retrieval and bounded memory calls on one admitted dispatch."""
    provider = provider_for_model(kwargs["model"])
    if provider == "openrouter":
        return await request_embeddings(kwargs)
    import litellm  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only when an embedding request is sent

    from agentflow_core.llm.providers.embedding_clients import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only when an embedding request is sent
        SingleAttemptAsyncHTTPHandler,
        SingleAttemptAsyncOpenAI,
    )
    from agentflow_core.llm.providers.litellm_transport import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only when an embedding request is sent
        configure_transport,
    )

    configure_transport()
    kwargs["num_retries"] = 0
    kwargs["max_retries"] = 0
    kwargs["cache"] = {"no-cache": True, "no-store": True}
    shared = litellm.aclient_session
    if provider == "openai":
        # The SDK reinstates its retry default on an ordinary OpenAI client.
        client = SingleAttemptAsyncOpenAI(
            api_key=kwargs.get("api_key"), base_url=kwargs.get("api_base"), http_client=shared
        )
        try:
            return await litellm.aembedding(client=client, **kwargs)
        finally:
            if shared is None:
                await client.close()
    if provider not in {"bedrock", "cohere"} and not single_attempt:
        # Other transports may require their own provider-specific client type.
        return await litellm.aembedding(**kwargs)
    handler = SingleAttemptAsyncHTTPHandler(shared)
    try:
        return await litellm.aembedding(client=handler, **kwargs)
    finally:
        await handler.close()
