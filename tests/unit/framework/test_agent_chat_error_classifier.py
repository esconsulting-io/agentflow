from framework.services.agent_chat_error_classifier import classify_agent_chat_error, enrich_error_info


def _exception_named(name: str, message: str) -> BaseException:
    exc_type = type(name, (Exception,), {})
    return exc_type(message)


def test_classifies_litellm_provider_rate_limit_with_provider_metadata() -> None:
    exc = _exception_named("RateLimitError", "provider quota exceeded")
    exc.llm_provider = "openai"
    exc.model = "openai/gpt-5"

    result = classify_agent_chat_error(exc=exc, request_id="root_call_123")

    assert result == {
        "error_source": "provider",
        "error_category": "provider_rate_limit",
        "retryable": True,
        "provider": "openai",
        "model": "openai/gpt-5",
        "request_id": "root_call_123",
    }


def test_classifies_provider_timeout_unavailable_auth_rejected_and_safety() -> None:
    assert classify_agent_chat_error(exc=_exception_named("Timeout", "timed out"))["error_category"] == (
        "provider_timeout"
    )
    assert classify_agent_chat_error(exc=_exception_named("ServiceUnavailableError", "5xx"))["error_category"] == (
        "provider_unavailable"
    )
    assert classify_agent_chat_error(exc=_exception_named("AuthenticationError", "bad API key"))["error_category"] == (
        "provider_auth"
    )
    assert (
        classify_agent_chat_error(exc=_exception_named("ContextWindowExceededError", "too many tokens"))[
            "error_category"
        ]
        == "provider_rejected_request"
    )
    assert (
        classify_agent_chat_error(error_type="BadRequestError", error_message="content_policy blocked")[
            "error_category"
        ]
        == "provider_safety_policy"
    )


def test_classifies_agentflow_budget_rate_limit_model_policy_and_history_budget() -> None:
    assert classify_agent_chat_error(error_type="TenantBudgetExceeded") == {
        "error_source": "agentflow",
        "error_category": "tenant_budget",
        "retryable": False,
    }
    assert classify_agent_chat_error(error_type="UserBudgetExceeded")["error_category"] == "user_budget"
    rate_limit = classify_agent_chat_error(
        error_type="LLMRateLimitExceeded",
        retry_after_seconds=12,
    )
    assert rate_limit["error_category"] == "agent_rate_limit"
    assert rate_limit["retryable"] is True
    assert rate_limit["retry_after_seconds"] == 12
    assert classify_agent_chat_error(error_type="TenantModelPolicyError")["error_category"] == "model_policy"
    assert classify_agent_chat_error(error_type="HistoryBudgetExceeded")["error_category"] == "request_too_large"


def test_approval_terminal_errors_are_non_retryable_tool_approval_errors() -> None:
    result = classify_agent_chat_error(error_type="APPROVAL_TIMEOUT")

    assert result["error_source"] == "tool"
    assert result["error_category"] == "tool_approval"
    assert result["retryable"] is False
    assert result["user_message"] == (
        "The tool approval request timed out. Ask the approver to respond, then try again."
    )


def test_classifies_auth_access_and_unknown_errors() -> None:
    assert classify_agent_chat_error(status_code=401)["error_category"] == "session_expired"
    assert classify_agent_chat_error(status_code=403)["error_category"] == "access_denied"
    assert classify_agent_chat_error(status_code=404)["error_category"] == "not_found"
    assert classify_agent_chat_error(status_code=413)["error_category"] == "request_too_large"

    unknown = classify_agent_chat_error(error_type="RuntimeError", error_message="database unavailable")
    assert unknown["error_source"] == "agentflow"
    assert unknown["error_category"] == "internal_error"
    assert unknown["retryable"] is True


def test_provider_message_words_do_not_reclassify_first_party_errors() -> None:
    result = classify_agent_chat_error(
        error_type="RuntimeError",
        error_message="internal quota check timed out while loading provider api_key settings",
    )
    builtin_timeout = classify_agent_chat_error(
        error_type="TimeoutError",
        error_message="database operation timed out",
    )

    assert result["error_source"] == "agentflow"
    assert result["error_category"] == "internal_error"
    assert builtin_timeout["error_category"] == "internal_error"


def test_provider_safety_heuristic_is_limited_to_provider_error_types() -> None:
    internal = classify_agent_chat_error(
        error_type="RuntimeError",
        error_message="internal policy_violation marker while validating a workspace rule",
    )
    provider = classify_agent_chat_error(
        error_type="BadRequestError",
        error_message="content_policy blocked this request",
    )

    assert internal["error_category"] == "internal_error"
    assert provider["error_category"] == "provider_safety_policy"


def test_enrich_error_info_preserves_stable_error_contract() -> None:
    result = enrich_error_info(
        {"error_type": "PermissionDeniedError", "error_message": "provider unauthorized"},
        request_id="req_456",
    )

    assert result["error_type"] == "PermissionDeniedError"
    assert result["error_message"] == "provider unauthorized"
    assert result["error_category"] == "provider_auth"
    assert result["error_source"] == "provider"
    assert result["request_id"] == "req_456"


def test_enrich_error_info_preserves_explicit_retryable_flag() -> None:
    result = enrich_error_info(
        {"error_type": "APPROVAL_UNAVAILABLE", "error_message": "approval unavailable", "retryable": False},
        request_id="approval_call",
    )

    assert result["error_type"] == "APPROVAL_UNAVAILABLE"
    assert result["retryable"] is False
    assert result["request_id"] == "approval_call"


def test_enrich_error_info_preserves_explicit_non_retryable_payload() -> None:
    result = enrich_error_info(
        {
            "error_type": "ToolExecutionError",
            "error_message": "Approval request timed out for tool 'calculator'",
            "retryable": False,
            "error_category": "internal_error",
            "error_source": "agentflow",
        }
    )

    assert result["error_category"] == "tool_failure"
    assert result["error_source"] == "tool"
    assert result["retryable"] is False


def test_first_party_http_status_can_override_providerish_message() -> None:
    result = enrich_error_info(
        {"error_type": "HTTPException", "error_message": "Unauthorized provider configuration"},
        status_code=403,
        prefer_status_code=True,
    )

    assert result["error_category"] == "access_denied"
    assert result["error_source"] == "auth"


def test_provider_heuristics_still_win_without_status_first_preference() -> None:
    result = classify_agent_chat_error(
        error_type="RateLimitError",
        error_message="provider quota exhausted",
        status_code=429,
    )

    assert result["error_category"] == "provider_rate_limit"
    assert result["error_source"] == "provider"


def test_structured_error_types_are_not_repaired() -> None:
    result = classify_agent_chat_error(error_type=" tenantbudgetexceeded ")

    assert result["error_category"] == "internal_error"
    assert result["error_source"] == "agentflow"


_EXPECTED_CONTEXT_WINDOW_MESSAGE = (
    "The conversation is too large for the model's context window. "
    "Try a smaller query, add a row limit, or use a model with a larger context window."
)


def test_context_window_errors_carry_an_actionable_user_message() -> None:
    """Item 6: both the agent's own ``HistoryBudgetExceeded`` and a
    post-recovery provider ``ContextWindowExceededError`` get the same
    actionable guidance, removing the asymmetry where only the former had a
    friendly message.
    """
    history_budget = classify_agent_chat_error(error_type="HistoryBudgetExceeded")
    context_window = classify_agent_chat_error(
        exc=_exception_named("ContextWindowExceededError", "this model's maximum context length is 8192 tokens")
    )

    assert history_budget["user_message"] == _EXPECTED_CONTEXT_WINDOW_MESSAGE
    assert context_window["user_message"] == _EXPECTED_CONTEXT_WINDOW_MESSAGE


def test_non_context_window_errors_have_no_user_message() -> None:
    assert "user_message" not in classify_agent_chat_error(exc=_exception_named("RateLimitError", "quota"))
    assert "user_message" not in classify_agent_chat_error(error_type="TenantBudgetExceeded")


def test_enrich_error_info_folds_user_message_into_error_message_without_leaking_key() -> None:
    """Item 6: ``enrich_error_info`` surfaces the actionable wording as the
    ``error_message`` (one source of truth) and never leaks a separate
    ``user_message`` field downstream.
    """
    result = enrich_error_info(
        {
            "error_type": "ContextWindowExceededError",
            "error_message": "litellm.ContextWindowExceededError: max context length exceeded",
        },
        request_id="req_ctx",
    )

    assert result["error_message"] == _EXPECTED_CONTEXT_WINDOW_MESSAGE
    assert "user_message" not in result
    assert result["error_type"] == "ContextWindowExceededError"
