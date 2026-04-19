"""
AgentFlow SDK Client

Handles API connection for the AgentFlow SDK.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class Client:
    """
    HTTP client for AgentFlow API.

    Initialize once to set the global endpoint, then use Agent/Tool classes directly.

    Example:
        import agentflow as af

        # Initialize the client (sets global state)
        af.Client(endpoint="http://localhost:8000")

        # Or use environment variable AGENTFLOW_ENDPOINT
        # export AGENTFLOW_ENDPOINT=http://localhost:8000

        # Then use classes directly
        agent = await af.Agent.get("MyAgent")
        tools = await af.Tool.list(agent_id="...")
    """

    _instance: Client | None = None
    _endpoint: str = "http://localhost:8000"
    _token: str | None = None
    _timeout: float = 30.0

    def __init__(
        self,
        endpoint: str | None = None,
        token: str | None = None,
        timeout: float = 30.0,
    ):
        """
        Initialize and configure the global AgentFlow client.

        Args:
            endpoint: API endpoint URL (default: http://localhost:8000)
                      Can also be set via AGENTFLOW_ENDPOINT env var
            token: Authentication token (optional, for future use)
                   Can also be set via AGENTFLOW_TOKEN env var
            timeout: Request timeout in seconds (default: 30)

        Example:
            import agentflow as af

            # Local development
            af.Client(endpoint="http://localhost:8000")

            # Production
            af.Client(endpoint="https://your-agentflow-domain.com")
        """
        # Set class-level defaults
        if endpoint:
            Client._endpoint = endpoint
        if token:
            Client._token = token
        if timeout != 30.0:
            Client._timeout = timeout

        # Create instance with resolved values
        self.endpoint = endpoint or os.environ.get("AGENTFLOW_ENDPOINT", Client._endpoint)
        self.token = token or os.environ.get("AGENTFLOW_TOKEN")
        self.timeout = timeout
        self._http_client: httpx.AsyncClient | None = None

        # Set as global instance
        Client._instance = self

        logger.debug(f"AgentFlow client configured: {self.endpoint}")

    @classmethod
    def get_instance(cls) -> Client:
        """Get or create the singleton client instance."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @property
    def headers(self) -> dict[str, str]:
        """Get request headers including auth if configured."""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create the async HTTP client."""
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                base_url=self.endpoint,
                headers=self.headers,
                timeout=self.timeout,
            )
        return self._http_client

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    # The HTTP verb wrappers return whatever shape the server emits — usually
    # a dict, but several endpoints return a list (e.g. /agent/, /skills) and
    # a few return a primitive. Annotating these as ``dict[str, Any]`` was a
    # type lie that callers had to silence with ``# type: ignore[return-value]``
    # at every list-returning site. ``Any`` is the honest annotation.

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """Make a GET request."""
        client = await self._get_client()
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json()

    async def post(self, path: str, data: dict[str, Any] | None = None) -> Any:
        """Make a POST request."""
        client = await self._get_client()
        response = await client.post(path, json=data)
        response.raise_for_status()
        return response.json()

    async def post_multipart(
        self,
        path: str,
        files: list[tuple[str, tuple[str, bytes, str]]],
        data: dict[str, Any] | None = None,
    ) -> Any:
        """POST multipart/form-data — for file uploads.

        ``files`` is a list of (field_name, (filename, content_bytes, content_type))
        tuples. ``data`` is the regular form fields. httpx encodes both into one
        multipart body.
        """
        client = await self._get_client()
        response = await client.post(path, files=files, data=data)
        response.raise_for_status()
        return response.json()

    async def put(self, path: str, data: dict[str, Any] | None = None) -> Any:
        """Make a PUT request."""
        client = await self._get_client()
        response = await client.put(path, json=data)
        response.raise_for_status()
        return response.json()

    async def patch(self, path: str, data: dict[str, Any] | None = None) -> Any:
        """Make a PATCH request."""
        client = await self._get_client()
        response = await client.patch(path, json=data)
        response.raise_for_status()
        return response.json()

    async def delete(self, path: str) -> dict[str, Any]:
        """Make a DELETE request."""
        client = await self._get_client()
        response = await client.delete(path)
        response.raise_for_status()
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    async def get_bytes(self, path: str) -> bytes:
        """Make a GET request and return raw bytes (for file downloads)."""
        client = await self._get_client()
        response = await client.get(path)
        response.raise_for_status()
        return response.content

    async def stream_post(self, path: str, data: dict[str, Any] | None = None):
        """Make a streaming POST request for SSE responses."""
        client = await self._get_client()
        async with client.stream("POST", path, json=data) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    yield line[6:]  # Strip "data: " prefix

    def __repr__(self) -> str:
        return f"Client(endpoint='{self.endpoint}')"


# Keep AgentFlowClient as alias for internal use
AgentFlowClient = Client
