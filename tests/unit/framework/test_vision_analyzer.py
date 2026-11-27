from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from framework.attachments import extracted_text as extracted_text_module, ingestion as ingestion_module
from framework.attachments.parsers import ImageParser
from framework.budget.context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject, budget_context_scope
from framework.budget.contributed_context import attach_budget_guardrail_identity
from framework.context.tool_context import (
    build_service_principal,
    clear_context,
    get_auth_principal,
    set_auth_principal,
    set_tenant_context,
)
from framework.execution.runtime_session_tokens import RUNTIME_SESSION_TOKEN_USE
from framework.extensions import budget_context as extensions
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.vision import analyzer as analyzer_module
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}))


@pytest.fixture(autouse=True)
def image_owner():
    snapshot = extensions.snapshot_budget_contributions()
    extensions.restore_budget_contributions(
        replace(snapshot, primary_context_provider=None, guardrail_identity_contributor=None)
    )
    principal = authenticated_principal_fixture(user_id="image-owner", tenant_name="image-tenant")
    set_tenant_context(principal.tenant_name)
    set_auth_principal(principal)
    with budget_context_scope(None):
        try:
            yield principal
        finally:
            clear_context()
            extensions.restore_budget_contributions(snapshot)


@pytest.fixture
def image_request(tmp_path, monkeypatch):
    path = tmp_path / "owned.png"
    Image.new("RGB", (4, 3), color="red").save(path)
    completion = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="A red rectangle."))])
    )
    monkeypatch.setattr(
        analyzer_module.ServiceRegistry, "get", lambda _name: SimpleNamespace(create_chat_completion=completion)
    )
    return path, completion


def tenant_funding() -> BudgetContext:
    return BudgetContext(
        provider="example",
        funderSubject=BudgetSubject(provider="example", subjectType="tenant", subjectId="image-tenant"),
        policyTemplateId="example-tenant",
        enabledGuardrailKinds=(),
    )


@pytest.mark.asyncio
async def test_analyze_image_from_bytes_uses_tool_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful image analysis must actually send the original pixels."""
    calls: list[dict] = []
    image = BytesIO()
    Image.new("RGB", (4, 3), color="red").save(image, format="PNG")
    image_bytes = image.getvalue()

    class FakeLLMService:
        async def create_chat_completion(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(message=SimpleNamespace(content="A receipt for office supplies.")),
                ]
            )

    monkeypatch.setattr(analyzer_module.ServiceRegistry, "get", lambda _name: FakeLLMService())

    result = await analyzer_module.VisionAnalyzer().analyze_image_from_bytes(
        image_bytes=image_bytes,
        prompt="Describe this image.",
        mime_type="image/png",
    )

    assert result == "A receipt for office supplies."
    assert len(calls) == 1
    assert calls[0]["model"] == "openai/gpt-5.4-mini"
    assert "model_" + "use_case" not in calls[0]
    assert calls[0]["require_vision_model"] is True
    assert calls[0]["stream"] is False
    assert calls[0]["max_tokens"] == analyzer_module.VISION_COMPLETION_MAX_TOKENS
    assert calls[0]["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe this image."},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}",
                        "detail": "high",
                    },
                },
            ],
        }
    ]


@pytest.mark.asyncio
async def test_analyze_image_rejects_text_only_formatter_output(monkeypatch: pytest.MonkeyPatch) -> None:
    completion = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="A false description."))])
    )
    monkeypatch.setattr(
        analyzer_module.ServiceRegistry, "get", lambda _name: SimpleNamespace(create_chat_completion=completion)
    )
    monkeypatch.setattr(analyzer_module, "create_vision_message", lambda **_kwargs: [{"type": "text", "text": "image"}])

    with pytest.raises(analyzer_module.VisionAnalysisError, match="Vision image content is unavailable"):
        await analyzer_module.VisionAnalyzer().analyze_image_from_bytes(b"unused", "Describe this image.")

    completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_image_parser_resolves_configured_tenant_funding_at_paid_boundary(image_request, image_owner):
    path, completion = image_request
    resolutions = []
    context = tenant_funding()

    async def resolve(**kwargs):
        resolutions.append(kwargs)
        return context

    async def guardrail(*, principal, budget_context):
        return BudgetGuardrailIdentity.resolved(
            budget_context.funder_subject, user_id=principal.user_id, source_version="example-identity/v1"
        )

    extensions.register_budget_primary_context_provider(resolve)
    extensions.register_budget_guardrail_identity_contributor(guardrail)
    result = await ImageParser().parse(str(path))

    assert result["structured"]["vision_analysis"] == "A red rectangle."
    assert len(resolutions) == 1
    assert resolutions[0]["tenant_name"] == "image-tenant"
    assert resolutions[0]["scope_path"] is None
    assert resolutions[0]["principal"].user_id == image_owner.user_id
    completion.assert_awaited_once()
    request = completion.await_args.kwargs
    assert request["tenant_id"] == "image-tenant"
    usage = request["context"]
    assert usage.agent_name == "System"
    assert usage.budget_context.funder_subject == context.funder_subject
    assert usage.budget_context.policy_template_id == "example-tenant"
    assert usage.budget_context.actor_subject.subject_id == image_owner.user_id
    assert usage.budget_context.guardrail_identity.source_version == "example-identity/v1"
    assert usage.budget_context.guardrail_identity.user_id == image_owner.user_id
    assert get_auth_principal() is image_owner


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", ["ambient", "sealed", "scoped", "background"])
async def test_image_parser_preserves_trusted_funding_without_resolution(image_request, image_owner, trusted):
    path, completion = image_request
    context = tenant_funding().model_copy(
        update={"funder_subject": BudgetSubject(provider="example", subjectType="hq_pool", subjectId="sealed-hq")}
    )
    context = await attach_budget_guardrail_identity(principal=to_plugin_auth_principal(image_owner), context=context)

    async def unexpected_resolution(**_kwargs):
        raise AssertionError("trusted image funding must not be re-resolved")

    extensions.register_budget_primary_context_provider(unexpected_resolution)
    if trusted == "background":
        principal = build_service_principal(tenant_id="image-tenant")
        context = principal.runtime_budget_context
        set_auth_principal(principal)
    elif trusted != "ambient":
        principal = image_owner.model_copy(
            update={
                "runtime_budget_context": context,
                "token_use": RUNTIME_SESSION_TOKEN_USE if trusted == "sealed" else None,
                "runtime_scope_path": ({"provider": "example", "scope_type": "hq", "scope_id": "sealed-hq"},)
                if trusted == "scoped"
                else (),
            }
        )
        set_auth_principal(principal)
    with budget_context_scope(context if trusted == "ambient" else None):
        await ImageParser().parse(str(path))

    completion.assert_awaited_once()
    assert completion.await_args.kwargs["context"].budget_context is context


@pytest.mark.asyncio
async def test_image_parser_without_extension_keeps_core_tenant_and_actor(image_request, image_owner):
    path, completion = image_request
    await ImageParser().parse(str(path))
    completion.assert_awaited_once()
    context = completion.await_args.kwargs["context"].budget_context
    assert context.funder_subject.identity_key == ("default", "tenant", "image-tenant")
    assert context.policy_template_id == "default"
    assert context.actor_subject.subject_id == image_owner.user_id
    assert context.guardrail_identity.user_id == image_owner.user_id


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["none", "malformed", "unavailable", "invalid", "identity"])
async def test_image_funding_failure_prevents_completion_and_propagates_to_ingestion(image_request, failure):
    path, completion = image_request

    async def resolve(**_kwargs):
        if failure == "none":
            return None
        if failure == "malformed":
            return {"provider": "example"}
        if failure == "unavailable":
            raise ConnectionError("resolver unavailable")
        if failure == "invalid":
            raise ValueError("invalid funding")
        return tenant_funding()

    async def invalid_identity(**_kwargs):
        raise ValueError("invalid guardrail identity")

    extensions.register_budget_primary_context_provider(resolve)
    if failure == "identity":
        extensions.register_budget_guardrail_identity_contributor(invalid_identity)

    with pytest.raises(RuntimeError, match="^Image analysis funding is unavailable\\.$"):
        await ImageParser().parse(str(path))
    completion.assert_not_awaited()


@pytest.fixture
def stored_original(monkeypatch):
    rows = []
    uploaded = []

    class Store:
        async def upload_file(self, path, *_args, **_kwargs):
            uploaded.append(path)
            return "attachments/owned-original"

        async def upload_bytes_if_absent(self, *_args, **_kwargs):
            return True

        async def file_exists(self, _key):
            return True

        async def delete_file(self, *_args, **_kwargs):
            raise AssertionError("the durable original must be retained")

    class Database:
        async def create_attachment(self, row):
            rows.append(row)
            return row

        async def update_attachment_metadata(self, _file_id, metadata):
            rows[-1].metadata = metadata
            return True

    monkeypatch.setattr(ingestion_module, "get_s3_service", lambda _tenant: Store())
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=Database()))
    monkeypatch.setattr(ingestion_module, "count_attachment_tokens", AsyncMock(return_value=1))
    original_get_parser = extracted_text_module.get_parser
    # Exercise the configured helper; startup service-registration timing is a separate boundary.
    monkeypatch.setattr(
        extracted_text_module,
        "get_parser",
        lambda path: ImageParser() if path.endswith(".png") else original_get_parser(path),
    )
    return rows, uploaded


@pytest.mark.asyncio
async def test_image_ingestion_retains_original_as_unavailable_on_funding_failure(image_request, stored_original):
    path, completion = image_request
    rows, uploaded = stored_original
    original_bytes = path.read_bytes()

    async def unavailable(**_kwargs):
        raise ValueError("funding configuration unavailable")

    extensions.register_budget_primary_context_provider(unavailable)
    result = await ingestion_module.ingest_file(
        file_path=str(path),
        original_filename=path.name,
        agent_id="universal",
        tenant="image-tenant",
        conversation_id=None,
    )

    assert uploaded == [str(path)]
    assert path.read_bytes() == original_bytes
    assert len(rows) == 1
    assert rows[0].metadata["s3_key"] == "attachments/owned-original"
    assert result["metadata"]["processing_status"] == "unavailable"
    assert result["metadata"]["processing_error_code"] == "parse_failed"
    assert result["content"]["text"] == ""
    completion.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("unpaid", ["text", "chart_png", "oversize", "invalid_image", "no_service"])
async def test_unpaid_ingestion_does_not_resolve_image_funding(image_request, stored_original, monkeypatch, unpaid):
    path, completion = image_request
    rows, uploaded = stored_original

    async def unexpected_resolution(**_kwargs):
        raise AssertionError("unpaid parsing must not resolve image funding")

    extensions.register_budget_primary_context_provider(unexpected_resolution)
    if unpaid == "text":
        path = path.with_suffix(".txt")
        path.write_text("An unpaid text attachment.")
    elif unpaid == "oversize":
        with path.open("ab") as image:
            image.truncate(ingestion_module.MAX_IMAGE_SIZE + 1)
    elif unpaid == "invalid_image":
        path.write_bytes(b"not an image")
    elif unpaid == "no_service":

        def no_service(_name):
            raise ValueError("LLM service unavailable")

        monkeypatch.setattr(analyzer_module.ServiceRegistry, "get", no_service)
    original_size = path.stat().st_size

    result = await ingestion_module.ingest_file(
        file_path=str(path),
        original_filename=path.name,
        agent_id="universal",
        tenant="image-tenant",
        conversation_id=None,
        source="chart_png" if unpaid == "chart_png" else None,
    )

    assert uploaded == [str(path)]
    assert path.stat().st_size == original_size
    assert len(rows) == 1
    assert result["metadata"]["processing_status"] == (
        "unavailable" if unpaid in {"oversize", "invalid_image"} else "ready"
    )
    assert result["metadata"]["processing_error_code"] == (
        "image_too_large_for_vision" if unpaid == "oversize" else "parse_failed" if unpaid == "invalid_image" else None
    )
    completion.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["principal", "tenant", "missing_tenant", "sealed", "scoped", "ambient"])
async def test_image_analysis_rejects_missing_or_inconsistent_trusted_identity(image_request, image_owner, failure):
    path, completion = image_request
    if failure == "principal":
        set_auth_principal(None)
    elif failure == "tenant":
        set_tenant_context("different-tenant")
    elif failure == "missing_tenant":
        clear_context()
        set_auth_principal(image_owner)
    elif failure == "ambient":
        with (
            budget_context_scope({"invalid": True}),
            pytest.raises(RuntimeError, match="^Image analysis requires trusted tenant funding\\.$"),
        ):
            await ImageParser().parse(str(path))
        completion.assert_not_awaited()
        return
    else:
        set_auth_principal(
            image_owner.model_copy(
                update={
                    "runtime_budget_context": None,
                    "token_use": RUNTIME_SESSION_TOKEN_USE if failure == "sealed" else None,
                    "runtime_scope_path": ({"provider": "example"},) if failure == "scoped" else (),
                }
            )
        )

    with pytest.raises(RuntimeError, match="^Image analysis requires trusted tenant funding\\.$"):
        await ImageParser().parse(str(path))
    completion.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_image_funding_resolution_never_reaches_completion(image_request):
    path, completion = image_request

    async def cancelled(**_kwargs):
        raise asyncio.CancelledError

    extensions.register_budget_primary_context_provider(cancelled)
    with pytest.raises(asyncio.CancelledError):
        await ImageParser().parse(str(path))
    completion.assert_not_awaited()
