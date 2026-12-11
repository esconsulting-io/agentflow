"""OAuth token refresh for the generated clients' native HTTPX auth hook."""

import asyncio
import threading

import httpx2


class RefreshingBearer(httpx2.Auth):
    """Use one instance per client. Replay a rejected request once after refreshing."""

    def __init__(self, *, access_token: str, refresh_token: str, client_id: str, token_url: str):
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.client_id = client_id
        self.token_url = token_url
        self._lock = threading.Lock()
        self._async_lock = asyncio.Lock()
        self._generation = 0

    def _authorize(self, request):
        request.headers["Authorization"] = f"Bearer {self.access_token}"
        return request

    def _refresh_request(self):
        return httpx2.Request(
            "POST",
            self.token_url,
            data={"grant_type": "refresh_token", "client_id": self.client_id, "refresh_token": self.refresh_token},
        )

    def _update(self, response):
        response.raise_for_status()
        tokens = response.json()
        self.access_token = tokens["access_token"]
        self.refresh_token = tokens.get("refresh_token", self.refresh_token)
        self._generation += 1

    def sync_auth_flow(self, request):
        generation = self._generation
        request.read()
        response = yield self._authorize(request)
        if response.status_code == 401:
            with self._lock:
                if self._generation == generation:
                    token = yield self._refresh_request()
                    token.read()
                    self._update(token)
            yield self._authorize(request)

    async def async_auth_flow(self, request):
        generation = self._generation
        await request.aread()
        response = yield self._authorize(request)
        if response.status_code == 401:
            async with self._async_lock:
                if self._generation == generation:
                    token = yield self._refresh_request()
                    await token.aread()
                    self._update(token)
            yield self._authorize(request)
