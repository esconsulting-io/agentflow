"""The shared provider transport over a verified local TLS server: protocol, connection reuse and healing."""

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import ssl
from types import SimpleNamespace

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import DataReceived, RequestReceived, StreamEnded
import h11
from openai import AsyncOpenAI
import pytest

from framework.llm import http_client

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _write_certificate(tmp_path):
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
    cert_path, key_path = tmp_path / "provider.pem", tmp_path / "provider-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return cert_path, key_path


def _reply(connection_number: int, path: str) -> bytes:
    return json.dumps({"connection": connection_number, "path": path}).encode()


async def _serve_h2(reader, writer, connection_number: int) -> None:
    connection = H2Connection(config=H2Configuration(client_side=False, header_encoding="utf-8"))
    connection.initiate_connection()
    writer.write(connection.data_to_send())
    paths: dict[int, str] = {}
    while data := await reader.read(65536):
        for event in connection.receive_data(data):
            if isinstance(event, RequestReceived):
                paths[event.stream_id] = dict(event.headers)[":path"]
            elif isinstance(event, DataReceived):
                connection.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
            elif isinstance(event, StreamEnded):
                payload = _reply(connection_number, paths.pop(event.stream_id))
                connection.send_headers(
                    event.stream_id,
                    [(":status", "200"), ("content-type", "application/json"), ("content-length", str(len(payload)))],
                )
                connection.send_data(event.stream_id, payload, end_stream=True)
        writer.write(connection.data_to_send())
        await writer.drain()


async def _serve_http11(reader, writer, connection_number: int) -> None:
    connection = h11.Connection(h11.SERVER)
    path = ""
    while data := await reader.read(65536):
        connection.receive_data(data)
        while (event := connection.next_event()) is not h11.NEED_DATA:
            if isinstance(event, h11.ConnectionClosed):
                return
            if isinstance(event, h11.Request):
                path = event.target.decode()
            elif isinstance(event, h11.EndOfMessage):
                payload = _reply(connection_number, path)
                headers = [("content-type", "application/json"), ("content-length", str(len(payload)))]
                writer.write(connection.send(h11.Response(status_code=200, headers=headers)))
                writer.write(connection.send(h11.Data(data=payload)))
                writer.write(connection.send(h11.EndOfMessage()))
                await writer.drain()
                connection.start_next_cycle()


@pytest.fixture
async def tls_provider(tmp_path, monkeypatch):
    """Base URL of a loopback TLS server (ALPN h2 + http/1.1) trusted through ``SSL_CERT_FILE``.

    Each JSON reply names the server-side connection that carried the request.
    """
    cert_path, key_path = _write_certificate(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    context.set_alpn_protocols(["h2", "http/1.1"])
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    handlers: set[asyncio.Task] = set()
    writers = []
    errors: list[BaseException] = []

    async def serve(reader, writer):
        handlers.add(asyncio.current_task())
        writers.append(writer)
        try:
            if writer.get_extra_info("ssl_object").selected_alpn_protocol() == "h2":
                await _serve_h2(reader, writer, len(writers))
            else:
                await _serve_http11(reader, writer, len(writers))
        except ConnectionError:
            pass
        except Exception as exc:  # noqa: BLE001 - surfaced after the test
            errors.append(exc)
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            handlers.discard(asyncio.current_task())

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
    await http_client.close_shared_http_client()
    try:
        yield f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        await http_client.close_shared_http_client()
        server.close()
        await server.wait_closed()
        for writer in writers:
            writer.close()
        if handlers:
            async with asyncio.timeout(5):
                await asyncio.gather(*handlers)
        assert not errors, errors


@pytest.mark.parametrize("http2", [True, False])
async def test_chat_and_responses_paths_share_one_negotiated_connection(tls_provider, monkeypatch, http2):
    if not http2:
        monkeypatch.setattr(http_client, "_http2_available", lambda: False)
    litellm_module = SimpleNamespace()
    responses = []
    for index in range(3):
        http_client.install_shared_http_client(litellm_module)
        responses.append(await litellm_module.aclient_session.post(f"{tls_provider}/chat/{index}", json={}))
        handler = http_client.install_shared_responses_client(litellm_module)
        responses.append(await handler.post(f"{tls_provider}/responses/{index}", json={}))

    assert {response.status_code for response in responses} == {200}
    assert {response.http_version for response in responses} == {"HTTP/2" if http2 else "HTTP/1.1"}
    assert len({response.json()["connection"] for response in responses}) == 1
    assert [response.json()["path"] for response in responses] == [
        path for index in range(3) for path in (f"/chat/{index}", f"/responses/{index}")
    ]


@pytest.mark.parametrize("path", ["chat", "responses"])
async def test_pool_closed_by_the_openai_sdk_is_replaced_before_the_next_request(tls_provider, path):
    litellm_module = SimpleNamespace()

    def install():
        if path == "responses":
            return http_client.install_shared_responses_client(litellm_module)
        http_client.install_shared_http_client(litellm_module)
        return litellm_module.aclient_session

    first = await install().post(f"{tls_provider}/first", json={})
    await AsyncOpenAI(api_key="local-test-only", http_client=litellm_module.aclient_session).close()
    second = await install().post(f"{tls_provider}/second", json={})

    assert first.status_code == second.status_code == 200
    assert first.json()["connection"] != second.json()["connection"]
    assert second.json()["path"] == "/second"
