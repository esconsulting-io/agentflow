from __future__ import annotations

import asyncio
from collections.abc import Container
from dataclasses import dataclass
import time
from urllib.parse import urlparse

import httpx

from framework.knowledge.sources.url_safety import (
    URL_MAX_RESPONSE_BYTES,
    UnsafeUrlError,
    assert_url_fetch_allowed,
    is_public_ip,
    parse_http_url,
)
from framework.observability.metrics import safe_histogram, safe_increment


class WebsiteRenderError(RuntimeError):
    """A safe, externally presentable rendered-page failure."""


class WebsiteRendererUnavailableError(WebsiteRenderError):
    """Rendering is required but unavailable or temporarily failing."""


class WebsiteRenderedContentError(WebsiteRenderError):
    """The provider returned a response that cannot be accepted."""


@dataclass(frozen=True)
class RenderedPage:
    html: str
    final_url: str
    target_ip: str
    target_status: int
    duration_seconds: float


_semaphores: dict[int, asyncio.Semaphore] = {}


def _process_semaphore(limit: int) -> asyncio.Semaphore:
    bounded_limit = min(8, max(1, limit))
    semaphore = _semaphores.get(bounded_limit)
    if semaphore is None:
        semaphore = asyncio.Semaphore(bounded_limit)
        _semaphores[bounded_limit] = semaphore
    return semaphore


class BrowserlessRenderer:
    @staticmethod
    def _content_error(outcome: str, message: str) -> WebsiteRenderedContentError:
        safe_increment("knowledge.website.render", tags=[f"outcome:{outcome}"])
        return WebsiteRenderedContentError(message)

    @classmethod
    def from_settings(cls) -> BrowserlessRenderer:
        from config.settings import settings

        return cls(
            enabled=settings.BROWSERLESS_ENABLED,
            base_url=settings.BROWSERLESS_BASE_URL,
            token=settings.BROWSERLESS_TOKEN,
            timeout_seconds=settings.BROWSERLESS_TIMEOUT_SECONDS,
            max_concurrent_renders=settings.BROWSERLESS_MAX_CONCURRENT_RENDERS,
            max_retries=settings.BROWSERLESS_MAX_RETRIES,
        )

    def __init__(
        self,
        *,
        enabled: bool,
        base_url: str,
        token: str | None,
        timeout_seconds: float,
        max_concurrent_renders: int,
        max_retries: int,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        parsed_base = urlparse(base_url)
        if (
            parsed_base.scheme != "https"
            or not parsed_base.netloc
            or parsed_base.path not in {"", "/"}
            or parsed_base.params
            or parsed_base.query
            or parsed_base.fragment
        ):
            raise ValueError("Browserless base URL must be an HTTPS origin")
        self.enabled = enabled
        self.endpoint = f"{base_url.rstrip('/')}/content"
        self.token = token.strip() if token else None
        self.timeout_seconds = min(60.0, max(1.0, timeout_seconds))
        self.max_retries = min(2, max(0, max_retries))
        self._semaphore = _process_semaphore(max_concurrent_renders)
        self._client = client

    async def render(
        self,
        url: str,
        *,
        allowed_hosts: Container[str],
        allowed_netlocs: Container[str],
    ) -> RenderedPage:
        if not self.enabled or not self.token:
            safe_increment("knowledge.website.render", tags=["outcome:unavailable"])
            raise WebsiteRendererUnavailableError("JavaScript rendering is not configured")

        safe_url = await assert_url_fetch_allowed(url)
        try:
            await asyncio.wait_for(self._semaphore.acquire(), timeout=self.timeout_seconds)
        except TimeoutError as exc:
            safe_increment("knowledge.website.render", tags=["outcome:concurrency_timeout"])
            raise WebsiteRendererUnavailableError("Website renderer temporarily unavailable") from exc
        try:
            return await self._render_with_retries(
                safe_url,
                allowed_hosts=allowed_hosts,
                allowed_netlocs=allowed_netlocs,
            )
        finally:
            self._semaphore.release()

    async def _render_with_retries(
        self,
        url: str,
        *,
        allowed_hosts: Container[str],
        allowed_netlocs: Container[str],
    ) -> RenderedPage:
        for attempt in range(self.max_retries + 1):
            try:
                return await self._render_once(url, allowed_hosts=allowed_hosts, allowed_netlocs=allowed_netlocs)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if attempt >= self.max_retries:
                    safe_increment("knowledge.website.render", tags=["outcome:timeout"])
                    raise WebsiteRendererUnavailableError("Website renderer temporarily unavailable") from exc
                await asyncio.sleep(0.1 * (2**attempt))
            except _RetryableProviderStatus as exc:
                if attempt >= self.max_retries:
                    safe_increment("knowledge.website.render", tags=["outcome:provider_error"])
                    raise WebsiteRendererUnavailableError("Website renderer temporarily unavailable") from exc
                await asyncio.sleep(0.1 * (2**attempt))
        raise WebsiteRendererUnavailableError("Website renderer temporarily unavailable")

    async def _render_once(
        self,
        url: str,
        *,
        allowed_hosts: Container[str],
        allowed_netlocs: Container[str],
    ) -> RenderedPage:
        started_at = time.monotonic()
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(follow_redirects=False, timeout=self.timeout_seconds)
        try:
            async with client.stream(
                "POST",
                self.endpoint,
                headers={"Authorization": f"Bearer {self.token}"},
                json={
                    "url": url,
                    "gotoOptions": {"waitUntil": "networkidle2", "timeout": int(self.timeout_seconds * 1000)},
                    "rejectResourceTypes": ["image", "media", "font"],
                },
            ) as response:
                if response.status_code == 429 or response.status_code >= 500:
                    raise _RetryableProviderStatus(response.status_code)
                if response.status_code != 200:
                    raise self._content_error("request_rejected", "Website renderer rejected the request")
                content_type = response.headers.get("content-type", "").lower()
                if "text/html" not in content_type:
                    raise self._content_error(
                        "invalid_response", "Website renderer returned an unsupported content type"
                    )

                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > URL_MAX_RESPONSE_BYTES:
                        raise self._content_error("oversized", "Rendered website response is too large")

                final_url = response.headers.get("x-response-url", "")
                target_ip = response.headers.get("x-response-ip", "")
                raw_target_status = response.headers.get("x-response-code", "")
                if not final_url or not target_ip or not raw_target_status:
                    raise self._content_error(
                        "invalid_response", "Website renderer omitted required target information"
                    )

                try:
                    target_status = int(raw_target_status)
                except ValueError as exc:
                    raise self._content_error(
                        "invalid_response", "Website renderer returned invalid target information"
                    ) from exc
                if target_status < 200 or target_status >= 300:
                    raise self._content_error("target_error", "Rendered website returned a non-success status")
                if not is_public_ip(target_ip):
                    raise self._content_error("unsafe_target", "Rendered website resolved to a non-public address")

                try:
                    safe_final_url = await assert_url_fetch_allowed(final_url)
                    parsed_final = parse_http_url(safe_final_url)
                except UnsafeUrlError as exc:
                    raise self._content_error("unsafe_target", "Rendered website redirected to an unsafe URL") from exc
                if parsed_final.hostname not in allowed_hosts or parsed_final.netloc.lower() not in allowed_netlocs:
                    raise self._content_error("unsafe_target", "Rendered website redirected outside the allowed host")

                duration_seconds = time.monotonic() - started_at
                safe_increment("knowledge.website.render", tags=["outcome:success"])
                safe_histogram("knowledge.website.render.duration_seconds", duration_seconds)
                return RenderedPage(
                    html=bytes(body).decode(response.encoding or "utf-8", errors="replace"),
                    final_url=safe_final_url,
                    target_ip=target_ip,
                    target_status=target_status,
                    duration_seconds=duration_seconds,
                )
        finally:
            if owns_client:
                await client.aclose()


class _RetryableProviderStatus(Exception):
    def __init__(self, status_code: int) -> None:
        super().__init__(f"retryable provider status {status_code}")
