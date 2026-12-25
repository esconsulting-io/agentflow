import httpx

from agentflow_core.llm.http_client import get_async_http_client


async def fetch(url: str, client: httpx.AsyncClient | None = None) -> bytes:
    client = client or get_async_http_client()
    return (await client.get(url)).content
