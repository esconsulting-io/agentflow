from tenacity import AsyncRetrying, retry

from agentflow_core.llm.retry_manager import RetryManager


async def build(e, texts, config):
    return await RetryManager.execute_with_retry(e.embed_documents, config)  # expect: QRY-3/whole-run-embedding-retry


async def build_lambda(e, t, c):
    return await RetryManager.execute_with_retry(lambda: e.embed_documents(t), c)  # expect: QRY-3/whole-run-embedding-retry


@retry(reraise=True)
async def build_decorated(embedder, texts):  # expect: QRY-3/whole-run-embedding-retry
    return await embedder.embed_documents(texts)


async def build_loop(embedder, texts):
    async for attempt in AsyncRetrying():  # expect: QRY-3/whole-run-embedding-retry
        with attempt:
            return await embedder.embed_documents(texts)
