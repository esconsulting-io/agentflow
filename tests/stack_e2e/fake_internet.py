"""Fake public HTTPS host for the per-PR stack E2E suite (tests/stack_e2e).

AgentFlow's SSRF guard only lets MCP endpoints and OAuth issuers be ``https``
hosts that resolve to public IPs, so a loopback server can't stand in for
them. ``scripts/stack_e2e.sh`` therefore starts the API and worker with
``HTTPS_PROXY`` pointing at this process and ``SSL_CERT_FILE`` at a bundle of
certifi plus a per-run test CA:

* the guard still resolves the real public name (``example.net``) and accepts it;
* the CONNECT proxy tunnels that one host to the local TLS server below, whose
  certificate the test CA signed, and passes every other host straight through;
* the TLS server is a Streamable HTTP MCP server (open ``/mcp`` and bearer-protected
  ``/oauth-mcp``) plus the OAuth 2.1 authorization server that issues its tokens;
* it also publishes the JWKS of a per-run AgentFlow auth service (``/.well-known/jwks.json``),
  whose private key it writes to ``auth-service-key.pem`` so tests can sign real user tokens
  (``platform_helpers.signed_user``) for callers the dev bypass can't represent, e.g. non-admins.

Only clients that honour proxy environment variables (httpx, requests) are
redirected. ``GET https://example.net/__e2e/state`` (through the proxy) shows
the OAuth codes and tokens issued so tests can prove the flow ran here, and the
``held_echo`` calls that arrived. That MCP tool answers only after
``POST /__e2e/release/<token>``, so a test decides how long a call stays in flight.

``E2E_FAKE_INTERNET_FORWARD_HOSTS`` (comma-separated, e.g. ``api.openai.com``)
adds hosts that are intercepted the same way and forwarded, path and query
intact, to the plain-HTTP base URL in ``E2E_FAKE_INTERNET_FORWARD_TO`` (e.g. the
scripted provider), so hardcoded provider URLs never leave the host.

Clients built on AgentFlow's public-network transports (the MCP client and the
OAuth protocol client) ignore proxy variables and connect only to a vetted
public address. ``E2E_FAKE_INTERNET_PUBLIC_HOST`` (a globally routable address
bound on this host, see ``E2E_PUBLIC_SITE_HOST`` in ``scripts/stack_e2e.sh``)
makes the same TLS server listen there too; its ``https://<host>:<port>`` origin
is written to ``public-origin`` in the state dir. Every URL a response names
(OAuth metadata, the resource challenge) uses the origin the request came in on.

Run: ``python tests/stack_e2e/fake_internet.py <state dir> <fd of the bound proxy socket>``; it
writes ``ca-bundle.pem`` in the state dir once it is listening.
"""

from __future__ import annotations

import asyncio
import base64
from collections import defaultdict
import contextlib
import datetime
import hashlib
import ipaddress
import os
from pathlib import Path
import secrets
import socket
import sys
import time
from typing import Any
from urllib.parse import urlencode

import certifi
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import NameOID
import httpx
import jwt
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
import uvicorn

HOST = "example.net"
ORIGIN = f"https://{HOST}"
FORWARD_HOSTS = {host.strip().lower() for host in os.environ.get("E2E_FAKE_INTERNET_FORWARD_HOSTS", "").split(",")}
FORWARD_HOSTS.discard("")
PUBLIC_HOST = os.environ.get("E2E_FAKE_INTERNET_PUBLIC_HOST", "").strip()
FORWARD_TO = os.environ.get("E2E_FAKE_INTERNET_FORWARD_TO", "").rstrip("/")
assert not FORWARD_HOSTS or FORWARD_TO, "E2E_FAKE_INTERNET_FORWARD_HOSTS needs E2E_FAKE_INTERNET_FORWARD_TO"
CLIENT_ID = "stack-e2e-client"
RESOURCE_URI = "stackdocs://notes/readme"
RESOURCE_TEXT = "STACK_E2E_MCP_RESOURCE readme"

codes: dict[str, dict[str, Any]] = {}
tokens: dict[str, dict[str, Any]] = {}
log: list[dict[str, Any]] = []
# ``held_echo`` calls that arrived, and the event each token waits for (``POST /__e2e/release/<token>``).
held_calls: list[str] = []
releases: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)


def _origin(headers: Any) -> str:
    """The ``https`` origin a request addressed: ``example.net`` through the proxy, or the public listener."""
    return f"https://{headers.get('host') or HOST}"


# --------------------------------------------------------------------------- MCP servers
def _mcp_server(name: str) -> MCPServer:
    server = MCPServer(name=name)

    @server.tool(description="Return the token prefixed with MCP_ECHO.")
    def echo_token(token: str) -> str:
        return f"MCP_ECHO {token}"

    @server.tool(description="Echo the token once the test releases it.")
    async def held_echo(token: str) -> str:
        held_calls.append(token)
        await releases[token].wait()
        return f"MCP_HELD {token}"

    @server.resource(RESOURCE_URI, name="readme", description="Stack E2E readme", mime_type="text/plain")
    def readme() -> str:
        return RESOURCE_TEXT

    return server


open_mcp = _mcp_server("stack-e2e-open")
oauth_mcp = _mcp_server("stack-e2e-oauth")


class BearerGate:
    """Reject ``/oauth-mcp`` calls without a token this server issued (RFC 9728 challenge)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = Request(scope).headers
            header = headers.get("authorization", "")
            token = header.removeprefix("Bearer ")
            if not header.startswith("Bearer ") or token not in tokens:
                metadata = f"{_origin(headers)}/.well-known/oauth-protected-resource/oauth-mcp"
                challenge = f'Bearer resource_metadata="{metadata}"'
                response = JSONResponse({"error": "invalid_token"}, 401, headers={"WWW-Authenticate": challenge})
                await response(scope, receive, send)
                return
            tokens[token]["uses"] += 1
        await self.app(scope, receive, send)


# --------------------------------------------------------------------------- OAuth authorization server
async def authorization_server_metadata(request: Request) -> Response:
    origin = _origin(request.headers)
    return JSONResponse(
        {
            "issuer": origin,
            "authorization_endpoint": f"{origin}/authorize",
            "token_endpoint": f"{origin}/token",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
            "scopes_supported": ["notes.read"],
        }
    )


async def protected_resource_metadata(request: Request) -> Response:
    origin = _origin(request.headers)
    return JSONResponse({"resource": f"{origin}/oauth-mcp", "authorization_servers": [origin]})


async def authorize(request: Request) -> Response:
    """Auto-consent: redirect straight back with a one-time code bound to the PKCE challenge."""
    params = request.query_params
    code = secrets.token_urlsafe(24)
    codes[code] = {
        "client_id": params["client_id"],
        "redirect_uri": params["redirect_uri"],
        "code_challenge": params["code_challenge"],
        "resource": params.get("resource"),
    }
    log.append({"event": "authorize", "client_id": params["client_id"], "redirect_uri": params["redirect_uri"]})
    return RedirectResponse(f"{params['redirect_uri']}?{urlencode({'code': code, 'state': params['state']})}", 302)


def _client_id(request: Request, form: Any) -> str | None:
    header = request.headers.get("authorization", "")
    if header.startswith("Basic "):
        return base64.b64decode(header.removeprefix("Basic ")).decode().partition(":")[0]
    return form.get("client_id")


async def token(request: Request) -> Response:
    form = await request.form()
    client_id = _client_id(request, form)
    if form.get("grant_type") != "authorization_code":
        return JSONResponse({"error": "unsupported_grant_type"}, 400)
    grant = codes.pop(str(form.get("code")), None)
    verifier = str(form.get("code_verifier", ""))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    if (
        grant is None
        or grant["client_id"] != client_id
        or grant["redirect_uri"] != form.get("redirect_uri")
        or grant["code_challenge"] != challenge
    ):
        log.append({"event": "token_rejected", "client_id": client_id})
        return JSONResponse({"error": "invalid_grant"}, 400)
    access = secrets.token_urlsafe(24)
    tokens[access] = {"client_id": client_id, "uses": 0, "issued_at": time.time()}
    log.append({"event": "token", "client_id": client_id})
    return JSONResponse(
        {"access_token": access, "token_type": "Bearer", "expires_in": 3600, "refresh_token": secrets.token_urlsafe(24)}
    )


AUTH_SERVICE_KID = "stack-e2e"
auth_service_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
login_codes: dict[str, tuple[str, str]] = {}
login_sessions: dict[str, str] = {}


async def login_authorize(request: Request) -> Response:
    """Upstream sign-in for AgentFlow as an OAuth server. The test browser supplies the user."""
    params = request.query_params
    redirect = params["redirect_uri"]
    if (
        params["client_id"] != "stack-mcp"
        or redirect != f"http://127.0.0.1:{os.environ['E2E_WORKER_PORT']}/oauth/callback/oidc"
    ):
        return JSONResponse({"error": "invalid_request"}, status_code=400)
    code = secrets.token_urlsafe(24)
    login_codes[code] = (redirect, request.headers["x-stack-user"])
    return RedirectResponse(f"{redirect}?{urlencode({'code': code, 'state': params['state']})}", 302)


async def login_token(request: Request) -> Response:
    """Exercise real user-token verification and rotation on each current-authority check."""
    form = await request.form()
    if form.get("client_id") != "stack-mcp" or form.get("client_secret") != "stack-fake-login":
        return JSONResponse({"error": "invalid_client"}, status_code=401)
    subject = None
    if form.get("grant_type") == "authorization_code":
        grant = login_codes.pop(str(form.get("code")), None)
        if grant and grant[0] == form.get("redirect_uri"):
            subject = grant[1]
    elif form.get("grant_type") == "refresh_token":
        subject = login_sessions.pop(str(form.get("refresh_token")), None)
    if subject is None:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    now = int(time.time())
    access = jwt.encode(
        {
            "iss": f"{ORIGIN}/login",
            "aud": "stack-api",
            "sub": subject,
            "tenant": os.environ["E2E_TENANT"],
            "iat": now,
            "exp": now + 3600,
        },
        auth_service_key,
        algorithm="RS256",
        headers={"kid": AUTH_SERVICE_KID},
    )
    refresh = secrets.token_urlsafe(24)
    login_sessions[refresh] = subject
    return JSONResponse({"access_token": access, "token_type": "Bearer", "refresh_token": refresh})


async def auth_service_jwks(_request: Request) -> Response:
    public = jwt.algorithms.RSAAlgorithm.to_jwk(auth_service_key.public_key(), as_dict=True)
    return JSONResponse({"keys": [{**public, "kid": AUTH_SERVICE_KID, "use": "sig", "alg": "RS256"}]})


async def state(_request: Request) -> Response:
    return JSONResponse(
        {"log": log, "token_uses": [entry["uses"] for entry in tokens.values()], "held_calls": held_calls}
    )


async def release(request: Request) -> Response:
    releases[request.path_params["token"]].set()
    return Response(status_code=204)


def _streamable_app(server: MCPServer) -> Starlette:
    return server.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


@contextlib.asynccontextmanager
async def lifespan(_app: Starlette):
    async with open_mcp.session_manager.run(), oauth_mcp.session_manager.run():
        yield


mcp_app = Starlette(
    routes=[
        Route("/.well-known/oauth-authorization-server", authorization_server_metadata),
        Route("/.well-known/oauth-protected-resource/oauth-mcp", protected_resource_metadata),
        Route("/authorize", authorize),
        Route("/token", token, methods=["POST"]),
        Route("/login/authorize", login_authorize),
        Route("/login/token", login_token, methods=["POST"]),
        Route("/.well-known/jwks.json", auth_service_jwks),
        Route("/__e2e/state", state),
        Route("/__e2e/release/{token}", release, methods=["POST"]),
        Mount("/mcp", _streamable_app(open_mcp)),
        Mount("/oauth-mcp", BearerGate(_streamable_app(oauth_mcp))),
    ],
    lifespan=lifespan,
)


async def app(scope: dict, receive: Any, send: Any) -> None:
    """Serve example.net here; forward the other intercepted hosts to ``FORWARD_TO``."""
    host = dict(scope.get("headers") or {}).get(b"host", b"").decode().partition(":")[0].lower()
    if scope["type"] != "http" or host not in FORWARD_HOSTS:
        if scope["type"] == "http" and scope["path"] in {"/mcp", "/oauth-mcp"}:
            # Serve the endpoints at their exact URL: AgentFlow's MCP client does not follow the mount's redirect.
            scope = {**scope, "path": scope["path"] + "/", "raw_path": scope["path"].encode() + b"/"}
        await mcp_app(scope, receive, send)
        return
    request = Request(scope, receive)
    headers = {key: value for key, value in request.headers.items() if key.lower() not in {"host", "content-length"}}
    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        upstream = await client.request(
            request.method,
            f"{FORWARD_TO}{request.url.path}",
            params=request.url.query,
            headers=headers,
            content=await request.body(),
        )
    drop = {"content-length", "content-encoding", "transfer-encoding", "connection"}
    response = Response(
        upstream.content,
        upstream.status_code,
        headers={key: value for key, value in upstream.headers.items() if key.lower() not in drop},
    )
    await response(scope, receive, send)


# --------------------------------------------------------------------------- certificates
def _certificates(state_dir: Path) -> tuple[Path, Path]:
    now = datetime.datetime.now(datetime.timezone.utc)
    validity = (now - datetime.timedelta(minutes=5), now + datetime.timedelta(days=2))
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "AgentFlow stack E2E test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(validity[0])
        .not_valid_after(validity[1])
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(validity[0])
        .not_valid_after(validity[1])
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName(name) for name in sorted({HOST, *FORWARD_HOSTS})]
                + ([x509.IPAddress(ipaddress.ip_address(PUBLIC_HOST))] if PUBLIC_HOST else [])
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    cert_path, key_path = state_dir / "fake-internet-cert.pem", state_dir / "fake-internet-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    (state_dir / "ca.pem").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


# --------------------------------------------------------------------------- CONNECT proxy
async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _proxy_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, tls_port: int) -> None:
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        method, target, _version = head.split(b"\r\n", 1)[0].decode().split(" ", 2)
        if method != "CONNECT":
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
            return
        host, _, port = target.rpartition(":")
        intercepted = host.lower() in {HOST, *FORWARD_HOSTS}
        upstream = ("127.0.0.1", tls_port) if intercepted else (host, int(port))
        upstream_reader, upstream_writer = await asyncio.open_connection(*upstream)
        print(f'{{"proxy": "{"intercept" if intercepted else "pass"}", "target": "{target}"}}', flush=True)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_pipe(reader, upstream_writer), _pipe(upstream_reader, writer))
    except (OSError, ValueError, asyncio.IncompleteReadError) as exc:
        print(f'{{"proxy": "error", "detail": "{type(exc).__name__}"}}', flush=True)
        with contextlib.suppress(Exception):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
    finally:
        with contextlib.suppress(Exception):
            writer.close()


def _bound(host: str) -> tuple[socket.socket, int]:
    """A socket already bound to a free port, for a server to take over, so nothing else can claim the port."""
    bound = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET)
    bound.bind((host, 0))
    return bound, bound.getsockname()[1]


async def main(state_dir: Path, proxy_socket: socket.socket) -> None:
    proxy_port = proxy_socket.getsockname()[1]
    cert_path, key_path = _certificates(state_dir)
    (state_dir / "auth-service-key.pem").write_bytes(
        auth_service_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    tls_socket, tls_port = _bound("127.0.0.1")
    config = uvicorn.Config(
        app,
        ssl_certfile=str(cert_path),
        ssl_keyfile=str(key_path),
        log_level="warning",
    )
    tls_server = uvicorn.Server(config)
    tls_task = asyncio.create_task(tls_server.serve(sockets=[tls_socket]))
    while not tls_server.started:
        await asyncio.sleep(0.05)
    servers = [tls_task]
    if PUBLIC_HOST:
        public_socket, public_port = _bound(PUBLIC_HOST)
        public_server = uvicorn.Server(
            uvicorn.Config(
                app,
                ssl_certfile=str(cert_path),
                ssl_keyfile=str(key_path),
                log_level="warning",
                lifespan="off",  # the loopback server already runs the MCP session managers
            )
        )
        servers.append(asyncio.create_task(public_server.serve(sockets=[public_socket])))
        while not public_server.started:
            await asyncio.sleep(0.05)
        host = f"[{PUBLIC_HOST}]" if ":" in PUBLIC_HOST else PUBLIC_HOST
        (state_dir / "public-origin").write_text(f"https://{host}:{public_port}")
    proxy = await asyncio.start_server(lambda r, w: _proxy_client(r, w, tls_port), sock=proxy_socket)
    bundle = Path(certifi.where()).read_bytes() + b"\n" + (state_dir / "ca.pem").read_bytes()
    (state_dir / "ca-bundle.pem").write_bytes(bundle)
    print(f'{{"fake_internet": "listening", "proxy_port": {proxy_port}, "tls_port": {tls_port}}}', flush=True)
    async with proxy:
        await asyncio.gather(proxy.serve_forever(), *servers)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), socket.socket(fileno=int(sys.argv[2]))))
