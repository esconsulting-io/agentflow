"""Namespaced root clients: `AgentFlow` (sync) and `AsyncAgentFlow` (async).

Both share the same resource implementations (defined under
`agentflow.resources`). The sync facade wraps the async client through
`agentflow._sync._SyncBridge`.

One client = one tenant = one principal. Switching tenants means a new client.
"""

from __future__ import annotations

from copy import copy
import os
from pathlib import Path
from typing import Any, Self

import httpx

from agentflow._auth import (
    AuthStrategy,
    Profile,
    load_profile,
    resolve_strategy,
)
from agentflow._sync import _SyncBridge, _SyncProxy
from agentflow._transport import DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT, AsyncTransport
from agentflow.resources import (
    AsyncAgentsResource,
    AsyncApprovalsResource,
    AsyncArtifactsResource,
    AsyncAttachmentsResource,
    AsyncBatchesResource,
    AsyncCancellationsResource,
    AsyncConversationsResource,
    AsyncKnowledgeBasesResource,
    AsyncModelsResource,
    AsyncSystemResource,
)
from agentflow.runs import RunOptions


class AsyncAgentFlow:
    """Async namespaced root client for the AgentFlow tenant API."""

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        api_key: str | None = None,
        refresh_token: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        tenant: str | None = None,
        on_behalf_of: str | None = None,
        dev: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        extra_headers: dict[str, str] | None = None,
        strategy: AuthStrategy | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        resolved_endpoint = endpoint or os.environ.get("AGENTFLOW_ENDPOINT")
        if not resolved_endpoint:
            raise ValueError("endpoint is required (pass `endpoint=...` or set AGENTFLOW_ENDPOINT)")
        if strategy is None:
            strategy = resolve_strategy(
                api_key=api_key or os.environ.get("AGENTFLOW_API_KEY"),
                refresh_token=refresh_token or os.environ.get("AGENTFLOW_REFRESH_TOKEN"),
                client_id=client_id or os.environ.get("AGENTFLOW_CLIENT_ID"),
                client_secret=client_secret or os.environ.get("AGENTFLOW_CLIENT_SECRET"),
                tenant=tenant or os.environ.get("AGENTFLOW_TENANT"),
                on_behalf_of=on_behalf_of or os.environ.get("AGENTFLOW_ON_BEHALF_OF"),
                dev=dev or os.environ.get("AGENTFLOW_DEV") in ("1", "true", "TRUE"),
            )
        self._transport = AsyncTransport(
            endpoint=resolved_endpoint,
            strategy=strategy,
            timeout=timeout,
            extra_headers=extra_headers,
            max_retries=max_retries,
            http_client=http_client,
        )
        self.defaults: RunOptions | None = None
        self._mount_resources()

    @classmethod
    def from_profile(cls, name: str, *, path: Path | None = None) -> AsyncAgentFlow:
        profile = load_profile(name, path=path)
        return cls(endpoint=profile.endpoint, strategy=profile.strategy)

    def _mount_resources(self) -> None:
        self.agents = AsyncAgentsResource(self._transport, client=self)
        self.conversations = AsyncConversationsResource(self._transport, client=self)
        self.knowledge_bases = AsyncKnowledgeBasesResource(self._transport)
        self.approvals = AsyncApprovalsResource(self._transport)
        self.artifacts = AsyncArtifactsResource(self._transport)
        self.batches = AsyncBatchesResource(self._transport)
        self.attachments = AsyncAttachmentsResource(self._transport)
        self.cancellations = AsyncCancellationsResource(self._transport)
        self.models = AsyncModelsResource(self._transport)
        self.system = AsyncSystemResource(self._transport)

    def with_options(
        self,
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> AsyncAgentFlow:
        """Return a shallow copy with per-call overrides; auth + endpoint shared."""
        clone = copy(self)
        clone._transport = AsyncTransport(
            endpoint=self._transport.endpoint,
            strategy=self._transport.strategy,
            timeout=timeout if timeout is not None else self._transport.timeout,
            extra_headers={**self._transport.extra_headers, **(extra_headers or {})},
            max_retries=max_retries if max_retries is not None else self._transport.max_retries,
            http_client=self._transport._client if not self._transport._owns_client else None,
        )
        clone._mount_resources()
        return clone

    @property
    def endpoint(self) -> str:
        return self._transport.endpoint

    @property
    def auth(self) -> AuthStrategy:
        return self._transport.strategy

    async def aclose(self) -> None:
        await self._transport.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()


class AgentFlow:
    """Sync namespaced root client.

    Constructs an `AsyncAgentFlow` and proxies every async call through a
    background event loop owned by the client. One client = one tenant =
    one principal.
    """

    def __init__(
        self,
        *,
        endpoint: str | None = None,
        api_key: str | None = None,
        refresh_token: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        tenant: str | None = None,
        on_behalf_of: str | None = None,
        dev: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        extra_headers: dict[str, str] | None = None,
        strategy: AuthStrategy | None = None,
    ) -> None:
        self._async = AsyncAgentFlow(
            endpoint=endpoint,
            api_key=api_key,
            refresh_token=refresh_token,
            client_id=client_id,
            client_secret=client_secret,
            tenant=tenant,
            on_behalf_of=on_behalf_of,
            dev=dev,
            timeout=timeout,
            max_retries=max_retries,
            extra_headers=extra_headers,
            strategy=strategy,
        )
        self._bridge = _SyncBridge()
        self._owns_bridge = True
        self._mount_proxies()

    @classmethod
    def from_profile(cls, name: str, *, path: Path | None = None) -> AgentFlow:
        profile = load_profile(name, path=path)
        return cls(endpoint=profile.endpoint, strategy=profile.strategy)

    @classmethod
    def from_async(cls, async_client: AsyncAgentFlow, *, bridge: _SyncBridge | None = None) -> AgentFlow:
        """Wrap an existing async client. If `bridge` is provided, the new sync
        client shares it (and will not close it on `close()`).
        """
        instance = cls.__new__(cls)
        instance._async = async_client
        instance._bridge = bridge or _SyncBridge()
        instance._owns_bridge = bridge is None
        instance._mount_proxies()
        return instance

    def _mount_proxies(self) -> None:
        self.agents = _SyncProxy(self._async.agents, self._bridge)
        self.conversations = _SyncProxy(self._async.conversations, self._bridge)
        self.knowledge_bases = _SyncProxy(self._async.knowledge_bases, self._bridge)
        self.approvals = _SyncProxy(self._async.approvals, self._bridge)
        self.artifacts = _SyncProxy(self._async.artifacts, self._bridge)
        self.batches = _SyncProxy(self._async.batches, self._bridge)
        self.attachments = _SyncProxy(self._async.attachments, self._bridge)
        self.cancellations = _SyncProxy(self._async.cancellations, self._bridge)
        self.models = _SyncProxy(self._async.models, self._bridge)
        self.system = _SyncProxy(self._async.system, self._bridge)

    def with_options(
        self,
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> AgentFlow:
        return AgentFlow.from_async(
            self._async.with_options(
                timeout=timeout,
                max_retries=max_retries,
                extra_headers=extra_headers,
            ),
            bridge=self._bridge,
        )

    @property
    def endpoint(self) -> str:
        return self._async.endpoint

    @property
    def auth(self) -> AuthStrategy:
        return self._async.auth

    @property
    def defaults(self) -> RunOptions | None:
        return self._async.defaults

    @defaults.setter
    def defaults(self, value: RunOptions | None) -> None:
        self._async.defaults = value

    def close(self) -> None:
        self._bridge.run(self._async.aclose())
        if self._owns_bridge:
            self._bridge.close()

    def __enter__(self) -> AgentFlow:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


__all__ = ["AgentFlow", "AsyncAgentFlow", "Profile"]
