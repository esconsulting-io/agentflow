import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import ipaddress
import os
import ssl
from uuid import uuid4

from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import httpx
from redis.asyncio import Redis
from sqlalchemy import text

from framework.database.connection import get_database
from framework.mcp import token_refresh
from framework.mcp.service import McpService
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.encryption import get_encryption_service

_REDIS_URL = os.getenv("OAUTH_TEST_REDIS_URL") or os.getenv("REDIS_URL")


@dataclass(frozen=True)
class RefreshObservation:
    dispatches: int
    waiter_blocked: bool
    protected_during_persistence: bool
    status: str
    fresh_token: bool
    second_rejected: bool


@asynccontextmanager
async def credential_endpoint(monkeypatch, handler, tmp_path):
    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "oauth.pem", tmp_path / "oauth-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    app = web.Application()
    app.router.add_post("/token", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=context)
    await site.start()
    endpoint = f"https://127.0.0.1:{runner.addresses[0][1]}/token"

    async def allow_fixture_endpoint(url):
        assert url == "https://auth.example.com/token"
        return endpoint

    monkeypatch.setattr(token_refresh, "assert_url_fetch_allowed", allow_fixture_endpoint)

    # Destination policy has its own transport tests. Permit only this owned loopback socket here, retaining
    # the production transport, real TLS handshake and verification against the fixture's SSL_CERT_FILE root.
    async def fixture_addresses(host, port):
        assert host == "127.0.0.1" and port == runner.addresses[0][1]
        return ("127.0.0.1",)

    monkeypatch.setattr("framework.security.public_http.resolve_public_addresses", fixture_addresses)
    try:
        server = await McpService.create_server(
            name=f"rotation_{uuid4().hex}",
            display_name="Rotation",
            endpoint_url="https://mcp.example.com/mcp",
            auth_type="oauth",
            allowed_credential_scopes=("user",),
            default_credential_scope="user",
        )
        payload = {
            "tokens": {
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "token_type": "Bearer",
                "expires_at": (utc_now_aware() - timedelta(seconds=10)).isoformat(),
            },
            "client_info": {
                "client_id": "fixture",
                "redirect_uris": ["https://app.example.com/cb"],
                "token_endpoint_auth_method": "none",
            },
            "authorization_server": "https://auth.example.com",
            "resource": "https://mcp.example.com/mcp",
            "token_endpoint": "https://auth.example.com/token",
            "grant_types_supported": ["authorization_code", "refresh_token"],
        }
        credential = await McpService.upsert_credential(
            server_id=server.id,
            credential_scope="user",
            user_id="rotation-user",
            auth_type="oauth",
            payload=payload,
            refreshable=True,
        )
        yield server, credential
    finally:
        await runner.cleanup()
        get_encryption_service.cache_clear()


async def observe_expired_refresh_lease(monkeypatch, refresh, tmp_path):
    assert _REDIS_URL, "Set OAUTH_TEST_REDIS_URL or REDIS_URL to run real Redis ownership checks"
    redis = Redis.from_url(_REDIS_URL, decode_responses=True)

    async def get_redis():
        return redis

    monkeypatch.setattr(token_refresh, "_get_redis", get_redis)
    first_entered, second_entered = asyncio.Event(), asyncio.Event()
    first_release, second_release = asyncio.Event(), asyncio.Event()
    calls = []

    async def exchange(request):
        form = await request.post()
        assert form["grant_type"] == "refresh_token"
        assert form["refresh_token"] == "old-refresh"
        calls.append(True)
        if len(calls) == 1:
            first_entered.set()
            await first_release.wait()
            return web.json_response(
                {
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                }
            )
        second_entered.set()
        await second_release.wait()
        return web.json_response({"error": "invalid_grant"}, status=400)

    tasks = []

    async def stop_workers():
        first_release.set()
        second_release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    try:
        async with AsyncExitStack() as stack:
            server, credential = await stack.enter_async_context(credential_endpoint(monkeypatch, exchange, tmp_path))
            stack.push_async_callback(stop_workers)
            database = await get_database()
            pids = asyncio.Queue()

            async def worker(http):
                async with database.async_session_factory() as session:
                    await pids.put(await session.scalar(text("SELECT pg_backend_pid()")))
                    try:
                        result = await refresh(
                            server=server, credential=credential, reason="lease-probe", http=http, session=session
                        )
                    except token_refresh.McpReauthRequiredError:
                        await session.commit()
                        raise
                    await session.commit()
                    return result

            async with (
                httpx.AsyncClient() as http,
                asyncio.timeout(10),
                database.async_session_factory() as blocker,
            ):
                blocker_pid = await blocker.scalar(text("SELECT pg_backend_pid()"))
                await blocker.execute(
                    text("SELECT id FROM mcp_credentials WHERE id = :id FOR UPDATE"), {"id": credential.id}
                )
                first = asyncio.create_task(worker(http))
                tasks.append(first)
                first_pid = await pids.get()
                await first_entered.wait()
                key = token_refresh._refresh_lock_key(credential)
                assert await redis.pexpire(key, 1)
                while await redis.exists(key):
                    await asyncio.sleep(0)
                second = asyncio.create_task(worker(http))
                tasks.append(second)
                second_pid = await pids.get()
                blocked = False
                async with database.async_session_factory() as observer:
                    while not second_entered.is_set():
                        blocked = bool(
                            await observer.scalar(
                                text("SELECT CAST(:holder AS integer) = ANY(pg_blocking_pids(:waiter))"),
                                {"holder": first_pid, "waiter": second_pid},
                            )
                        )
                        await observer.commit()
                        if blocked:
                            break
                        await asyncio.sleep(0)
                first_release.set()
                async with database.async_session_factory() as observer:
                    while not await observer.scalar(
                        text("SELECT CAST(:holder AS integer) = ANY(pg_blocking_pids(:waiter))"),
                        {"holder": blocker_pid, "waiter": first_pid},
                    ):
                        await observer.commit()
                        await asyncio.sleep(0)
                    await observer.commit()
                    protected_during_persistence = bool(
                        await observer.scalar(
                            text("SELECT CAST(:holder AS integer) = ANY(pg_blocking_pids(:waiter))"),
                            {"holder": first_pid, "waiter": second_pid},
                        )
                    )
                await blocker.commit()
                assert (await first).status == "active"
                second_release.set()
                second_rejected = False
                try:
                    await second
                except token_refresh.McpReauthRequiredError:
                    second_rejected = True
                stored = await McpService.get_runtime_credential(
                    server_id=server.id, credential_scope="user", user_id="rotation-user"
                )
                assert stored is not None
                return RefreshObservation(
                    len(calls),
                    blocked,
                    protected_during_persistence,
                    stored.status,
                    stored.plaintext_payload()["tokens"]["access_token"] == "new-access",
                    second_rejected,
                )
    finally:
        await redis.aclose()
