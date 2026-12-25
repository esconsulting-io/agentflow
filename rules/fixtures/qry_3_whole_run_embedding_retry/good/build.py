from tenacity import retry

from agentflow_core.llm.retry_manager import RetryManager


async def build(embedder, texts):
    # The embedder retries each provider batch itself.
    return await embedder.embed_documents(texts)


async def one_batch(embedder, kwargs, config):
    # Retrying a single provider dispatch is the per-batch shape.
    return await RetryManager.execute_with_retry(embedder._dispatch_embedding, config, kwargs)


@retry(reraise=True)
async def enrich(processor, chunk):
    return await processor.process(chunk)
