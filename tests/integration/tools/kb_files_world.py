"""Shared world for the knowledge-base and attachment tool integration suites.

Every suite runs on a freshly provisioned, migrated and bootstrapped tenant database with the production ingestion,
storage, access-policy and tool code. External services are replaced at their transport boundary and nowhere else:

* S3: the tenant S3 client's botocore ``before-call`` hook stores, serves and deletes objects in memory and counts
  every operation. A create-only put of an existing key and a read of a missing key fail as S3 fails them.
  ``failing`` makes reads fail as an unreachable endpoint does.
* Embeddings (KB suites only): LiteLLM's OpenAI client sends requests through ``litellm.aclient_session``, an
  ``httpx.AsyncClient`` backed by a deterministic bag-of-words provider.
"""

from __future__ import annotations

import base64
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
import re
import struct
from typing import Any
import uuid

from botocore.awsrequest import AWSResponse
from botocore.exceptions import EndpointConnectionError
from botocore.response import StreamingBody
import httpx
import pytest

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.funder_runtime import runtime_authority
from agentflow_core.budget.identity import TenantShardIdentity
from agentflow_core.budget.user_reconciliation import reconcile_users
from agentflow_core.config import settings as config
from agentflow_core.context.tool_context import clear_context, set_conversation_id
from agentflow_core.database.connection import close_database, get_async_session, get_database, tenant_context
from agentflow_core.database.migration_models import Agent
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.executable import Event, EventType
from agentflow_core.storage.s3_service import get_s3_service
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.utils.serialization import safe_json_serialize
from tests.fixtures.principals import set_full_context_fixture
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

# Shaped like a provider key so redaction applies, but shorter than the repository secret-scan pattern.
PROVIDER_KEY = "sk-kbfilestest01234"


class InMemoryS3:
    """Serve the tenant bucket from memory at botocore's ``before-call`` stage, before any request is signed or sent."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.operations: Counter[str] = Counter()
        self.downloaded_bytes = 0
        self.failing = False

    def __call__(self, model: Any, params: dict[str, Any], **_kwargs: Any) -> tuple[AWSResponse, dict[str, Any]]:
        operation = model.name
        self.operations[operation] += 1
        key = params["url_path"]
        if operation == "PutObject":
            if params["headers"].get("If-None-Match") == "*" and key in self.objects:
                return self._error(params, 412, "PreconditionFailed")
            body = params["body"]
            self.objects[key] = body if isinstance(body, bytes) else body.read()
            return AWSResponse(params["url"], 200, {}, None), {"ETag": '"etag"'}
        if operation == "DeleteObject":
            self.objects.pop(key, None)
            return AWSResponse(params["url"], 204, {}, None), {}
        if self.failing and operation in {"GetObject", "HeadObject"}:
            raise EndpointConnectionError(endpoint_url=params["url"])
        if operation in {"GetObject", "HeadObject"} and key not in self.objects:
            return self._error(params, 404, "NoSuchKey" if operation == "GetObject" else "404")
        if operation in {"GetObject", "HeadObject"} and key in self.objects:
            content = self.objects[key]
            parsed: dict[str, Any] = {
                "ContentLength": len(content),
                "ETag": '"etag"',
                "LastModified": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "ContentType": "application/octet-stream",
            }
            if operation == "GetObject":
                self.downloaded_bytes += len(content)
                parsed["Body"] = StreamingBody(io.BytesIO(content), len(content))
            return AWSResponse(params["url"], 200, {}, None), parsed
        raise AssertionError(f"Unexpected S3 {operation} for {key}")

    @staticmethod
    def _error(params: dict[str, Any], status: int, code: str) -> tuple[AWSResponse, dict[str, Any]]:
        return AWSResponse(params["url"], status, {}, None), {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }

    def reads(self) -> int:
        return self.operations["GetObject"] + self.operations["HeadObject"]


class DeterministicEmbeddingProvider:
    """OpenAI-compatible embeddings: one hashed axis per word plus a constant axis, so shared words are close."""

    @staticmethod
    def vector(text: str, dimensions: int) -> list[float]:
        values = [0.0] * dimensions
        values[0] = 0.1
        for word in re.findall(r"[a-z]+", text.lower()):
            values[1 + int(hashlib.sha256(word.encode()).hexdigest(), 16) % (dimensions - 1)] += 1.0
        norm = math.sqrt(sum(value * value for value in values))
        return [value / norm for value in values]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        return embedding_response(body, inputs, self.vector)


def embedding_response(
    body: dict[str, Any], inputs: list[str], vector: Callable[[str, int], list[float]]
) -> httpx.Response:
    """Honor the SDK's base64 request so it decodes float32 buffers instead of parsing thousands of JSON numbers."""

    def encode(text: str) -> str | list[float]:
        values = vector(text, dimensions)
        if body.get("encoding_format") == "base64":
            return base64.b64encode(struct.pack(f"<{dimensions}f", *values)).decode("ascii")
        return values

    dimensions = body.get("dimensions") or 1536
    return httpx.Response(
        200,
        json={
            "object": "list",
            "model": body["model"],
            "data": [
                {"object": "embedding", "index": index, "embedding": encode(text)} for index, text in enumerate(inputs)
            ],
            "usage": {"prompt_tokens": 8 * len(inputs), "total_tokens": 8 * len(inputs)},
        },
    )


def isolated_provider_environment() -> Iterator[None]:
    """Use a test platform key and give boto3 no credentials, so no AWS service is ever reached."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("OPENAI_API_KEY", PROVIDER_KEY)
        patch.setenv("AWS_SHARED_CREDENTIALS_FILE", os.devnull)
        patch.setenv("AWS_CONFIG_FILE", os.devnull)
        patch.setenv("AWS_REGION", "us-east-1")
        for name in (
            "AWS_PROFILE",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "S3_ENDPOINT_URL",
            "AWS_ENDPOINT_URL_S3",
        ):
            patch.delenv(name, raising=False)
        yield


@pytest.fixture(scope="module", autouse=True)
def provider_environment() -> Iterator[None]:
    """Module-wide isolated provider environment for every test module that imports this fixture."""
    yield from isolated_provider_environment()


@asynccontextmanager
async def disposable_tenant(
    prefix: str, *, clone_catalog: Callable[[str], Awaitable[None]] | None = None
) -> AsyncIterator[str]:
    """Provision, migrate and bootstrap a tenant database, and drop it afterwards."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("this suite requires DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    tenant = f"{prefix}{uuid.uuid4().hex[:12]}"
    clone = clone_migrated_tenant if clone_catalog is None else clone_catalog
    await clone(tenant)
    try:
        if clone_catalog is None:
            async with tenant_context(tenant):
                await bootstrap_tenant(await get_database())
        yield tenant
    finally:
        clear_context()
        from agentflow_core.knowledge import kb_registry

        kb_registry.clear(global_clear=True)
        await close_database()
        await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)


_IN_MEMORY_S3_HANDLER_ID = "agentflow-tests-in-memory-s3"


@contextmanager
def in_memory_s3(tenant: str, s3: InMemoryS3 | None = None) -> Iterator[InMemoryS3]:
    """Serve ``tenant``'s cached S3 client from one in-memory bucket for the block, then restore the client.

    The S3 service and its botocore client are cached per tenant for the process, so a handler left registered
    would keep answering (first handler wins) for every later test that shares the tenant, such as the session
    tenant. Registration by a fixed id also replaces any bucket a crashed test left behind.
    """
    bucket = InMemoryS3() if s3 is None else s3
    events = get_s3_service(tenant)._get_s3_client().meta.events
    events.unregister("before-call.s3", unique_id=_IN_MEMORY_S3_HANDLER_ID)
    events.register("before-call.s3", bucket, unique_id=_IN_MEMORY_S3_HANDLER_ID)
    try:
        yield bucket
    finally:
        events.unregister("before-call.s3", unique_id=_IN_MEMORY_S3_HANDLER_ID)


async def publish_user_budget_projection(tenant: str) -> None:
    """Publish the tenant's user budget baseline, as the funder recovery worker does for every tenant."""
    shard = TenantShardIdentity.from_tenant_database(environment=config.settings.ENVIRONMENT, tenant_database=tenant)
    period = datetime.now(timezone.utc).date().replace(day=1)
    assert await reconcile_users(
        get_async_session, runtime_authority(), tenant_id=tenant, shard=shard, period_start=period
    )


async def create_agent(name: str) -> str:
    agent_id = f"agent-{uuid.uuid4().hex[:12]}"
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"{name}-{agent_id[-6:]}", description=f"kb/files test agent {name}"))
        await session.commit()
    return agent_id


async def run_tool(
    tool: Any,
    arguments: dict[str, Any],
    *,
    tenant: str,
    user_id: str,
    agent_id: str | None = None,
    conversation_id: str | None = None,
    request_context: RuntimeContext | None = None,
    auth_principal: AuthenticatedPrincipal | None = None,
) -> list[Event]:
    """Run a registered tool through the production ``Tool.run`` with the request context an agent binds."""
    async with tenant_context(tenant):
        set_full_context_fixture(
            bearer_token=None, tenant_id=tenant, user_id=user_id, agent_id=agent_id, auth_principal=auth_principal
        )
        set_conversation_id(conversation_id)
        try:
            runtime = build_tool_runtime_context(
                call_id=RealTestDataFactory.create_unique_id("kb-files-call"),
                tenant_id=tenant,
                user_id=user_id,
                agent_id=agent_id,
                conversation_id=conversation_id,
                request_context=request_context,
            )
            return [event async for event in tool.get().run(arguments, runtime=runtime)]
        finally:
            clear_context()


def tool_result(events: list[Event]) -> Any:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert errors == []
    [end] = [event for event in events if event.type == EventType.END]
    result = safe_json_serialize(end.content)
    return result["result"] if isinstance(result, dict) and "result" in result else result


def tool_error(events: list[Event]) -> dict[str, Any]:
    errors = [event.content for event in events if event.type == EventType.ERROR]
    assert len(errors) == 1
    return safe_json_serialize(errors[0])


@pytest.fixture
def cleanup_created_knowledge_bases() -> Iterator[None]:
    """The disposable tenant owns every KB row; generic row cleanup must not follow database deletion."""
    yield
