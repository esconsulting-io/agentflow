from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from agentflow_core.app.agent_start_service import _error_info, _http_exception_message
from agentflow_core.app.agent_tool_preflight import _resolve_and_validate_tools
from agentflow_core.app.endpoints.direct_runs import _direct_tool_idempotency_key, _direct_tool_runtime_context
from agentflow_core.app.endpoints.shared import BaseAgentRequest, ToolCallRequest
from agentflow_core.context.tool_context import clear_context, get_tools, set_knowledge_base_scope
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection


def _base_agent_request(*, call_id: object = None) -> BaseAgentRequest:
    return BaseAgentRequest(message="hello", message_id="message_1", call_id=call_id)


def test_agent_request_call_id_rejects_invalid_characters():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id="bad call id")


def test_agent_request_call_id_rejects_non_string_values():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id=123)


def test_agent_request_call_id_rejects_overlong_values():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id="x" * 201)


def test_agent_request_call_id_accepts_exact_client_value():
    """Client-supplied call_ids are accepted-with-validation but never used as
    the runtime cancellation handle. Runtime code always generates a server
    call_id with ``build_call_id(...)``."""
    request = _base_agent_request(call_id="client-call_1")
    assert request.call_id == "client-call_1"


def test_agent_request_call_id_rejects_whitespace_repair():
    with pytest.raises(ValidationError):
        _base_agent_request(call_id=" client-call_1 ")


def test_agent_request_call_id_allows_absent_value():
    request = _base_agent_request(call_id=None)
    assert request.call_id is None


def test_direct_tool_idempotency_key_uses_exact_header_value():
    request = ToolCallRequest(arguments={}, stream=False)

    assert _direct_tool_idempotency_key(request, "idem-1") == "idem-1"


def test_direct_tool_idempotency_key_rejects_whitespace_repair():
    request = ToolCallRequest(arguments={}, stream=False)

    with pytest.raises(HTTPException) as exc:
        _direct_tool_idempotency_key(request, " idem-1 ")

    assert exc.value.status_code == 422


def test_direct_tool_runtime_context_flattens_request_approval_policies():
    request = ToolCallRequest(
        arguments={},
        stream=False,
        tool_approval_policies={"never": {"tool_names": ["create_record"]}},
    )

    context = _direct_tool_runtime_context(
        request, origin_type="manual", memory_enabled=True, memory_policy=MemoryPolicy()
    )

    assert context.tool_approval_policies == {"never": ["create_record"]}


def test_direct_tool_runtime_context_carries_kb_authority_without_a_selection_list():
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            (ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown"),)
        )
    )
    set_knowledge_base_scope(projection)
    try:
        context = _direct_tool_runtime_context(
            ToolCallRequest(arguments={}, stream=False),
            origin_type="manual",
            memory_enabled=True,
            memory_policy=MemoryPolicy(),
        )
    finally:
        clear_context()

    assert context.knowledge_bases is None
    assert context.knowledge_base_scope == projection


def test_request_tool_resolution_binds_catalog_before_prompt_snapshot_build():
    request = _base_agent_request()

    class ToolCatalog:
        @staticmethod
        def resolve_selected_tool_names(_selected_tools, **_kwargs):
            return {"load_skill", "search_web"}

    tool_catalog = ToolCatalog()
    clear_context()
    try:
        result = _resolve_and_validate_tools(
            tool_catalog, request, current_user=object(), request_context=RuntimeContext(memory_enabled=True)
        )

        assert result is None
        assert get_tools() == frozenset({"load_skill", "search_web"})
    finally:
        clear_context()


def test_http_exception_message_preserves_explicit_empty_detail():
    exc = HTTPException(status_code=403, detail="")

    assert _http_exception_message(exc) == ""
    error_info = _error_info(exc, request_id="agent_123")
    assert error_info["error_message"] == ""
    assert error_info["error_category"] == "access_denied"
    assert error_info["request_id"] == "agent_123"


def test_execution_error_info_preserves_framework_error_contract():
    exc = ToolError(
        "Invalid record fields: `description` is not a field on accounts",
        tool_name="create_record",
        is_retryable=False,
        error_type="VALIDATION_ERROR",
    )

    error_info = _error_info(exc, request_id="agent_456")

    assert error_info["error_type"] == "VALIDATION_ERROR"
    assert error_info["error_message"] == "Invalid record fields: `description` is not a field on accounts"
    assert error_info["tool_name"] == "create_record"
    assert error_info["retryable"] is False
    assert error_info["error_source"] == "agentflow"
    assert error_info["error_category"] == "validation_error"
    assert error_info["request_id"] == "agent_456"
