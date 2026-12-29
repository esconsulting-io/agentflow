import httpx
import pytest

from agentflow_core.agent_chat_error_classifier import (
    classify_agent_chat_error,
    enrich_error_info,
    error_part_content,
    error_part_extra_metadata,
    project_public_error_content,
)
from agentflow_core.artifacts.writer import ArtifactPresentationContractError
from agentflow_core.exceptions import ToolError, ToolExecutionError, ToolNotFoundError
from agentflow_core.llm.litellm_service import LLMProtocolError
from agentflow_core.llm.providers.errors import (
    ProviderAcceptedStreamError,
    ProviderConnectionError,
    ProviderRequestNotSent,
    ProviderTimeoutError,
    ProviderTransportError,
    raise_for_provider_status,
)
from agentflow_core.llm.tenant_model_policy import NoChatModelError


def _exception_named(name: str, message: str) -> BaseException:
    exc_type = type(name, (Exception,), {})
    return exc_type(message)


def _tool_error(error_type: str, message: str, tool_name: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, error_type=error_type)


class _RuntimeErrorWithToolName(RuntimeError):
    tool_name = "get_current_weather"


class _RuntimeErrorWithToolWrapperType(RuntimeError):
    error_type = "ToolError"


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
        "user_message": "The model provider is rate limiting requests. Try again in a moment.",
    }


def test_classifies_responses_provider_credit_failure_from_protocol_metadata() -> None:
    exc = LLMProtocolError(
        "Responses stream ended with provider failure event",
        provider_error_type="insufficient_quota",
        provider_error_code="credit_balance_exhausted",
        model="openai/gpt-5",
    )

    result = classify_agent_chat_error(exc=exc)

    assert result == {
        "error_source": "provider",
        "error_category": "provider_payment_required",
        "retryable": False,
        "provider": "openai",
        "model": "openai/gpt-5",
    }


def test_classifies_provider_timeout_unavailable_auth_rejected_and_safety() -> None:
    missing_model = classify_agent_chat_error(
        exc=_exception_named("NotFoundError", "Provider model is unavailable"), status_code=404
    )
    assert missing_model["error_category"] == "provider_rejected_request"
    assert missing_model["error_source"] == "provider"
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


@pytest.mark.parametrize(
    ("failure", "category", "retryable"),
    [
        (401, "provider_auth", False),
        (403, "provider_auth", False),
        (429, "provider_rate_limit", True),
        (503, "provider_unavailable", True),
        (400, "provider_rejected_request", False),
        (402, "provider_payment_required", False),
        (404, "provider_rejected_request", False),
        (ProviderConnectionError("connection failed"), "provider_unavailable", True),
        (ProviderTimeoutError("request timed out"), "provider_timeout", True),
        (ProviderRequestNotSent("invalid local request"), "provider_rejected_request", False),
        (ProviderAcceptedStreamError("stream interrupted"), "charge_unknown", False),
    ],
)
def test_native_failures_keep_public_category_and_retry_contract_live_and_persisted(failure, category, retryable):
    """Native HTTP rejections and uncertain accepted streams must survive saved-error reclassification."""
    if isinstance(failure, int):
        response = httpx.Response(
            failure,
            headers={"retry-after": "2.5"},
            request=httpx.Request("POST", "https://provider.invalid/messages"),
        )
        with pytest.raises(ProviderTransportError) as raised:
            raise_for_provider_status(response, provider="anthropic")
        failure = raised.value
    live = classify_agent_chat_error(exc=failure)
    saved = enrich_error_info(
        {"error_type": type(failure).__name__, "error_message": str(failure)},
        status_code=getattr(failure, "status_code", None),
    )
    # Saved/event envelopes retain the classification, not the HTTP response or its status.
    replayed = project_public_error_content(
        {"error_type": type(failure).__name__, "error_message": str(failure), **live}
    )
    for result in (live, saved, replayed):
        assert result["error_category"] == category
        assert result["error_source"] == ("agentflow" if category == "charge_unknown" else "provider")
        assert result["retryable"] is retryable
    if category == "provider_rate_limit":
        assert live["retry_after_seconds"] == 3


def test_classifies_agentflow_budget_rate_limit_model_policy_and_history_budget() -> None:
    provider_extensible_budget = classify_agent_chat_error(error_type="BudgetLimitReached")
    assert provider_extensible_budget == {
        "error_source": "agentflow",
        "error_category": "tenant_budget",
        "retryable": False,
        "user_message": ("The monthly AI budget has been reached. Contact an admin to request an increased budget."),
    }
    assert classify_agent_chat_error(error_type="budget_limit_reached") == provider_extensible_budget
    assert classify_agent_chat_error(error_type="user_budget_limit_reached")["error_category"] == "user_budget"
    assert classify_agent_chat_error(error_type="run_budget_reached")["error_category"] == "run_budget"
    rate_limit = classify_agent_chat_error(
        error_type="LLMRateLimitExceeded",
        retry_after_seconds=12,
    )
    assert rate_limit["error_category"] == "agent_rate_limit"
    assert rate_limit["retryable"] is True
    assert rate_limit["retry_after_seconds"] == 12
    assert classify_agent_chat_error(error_type="TenantModelPolicyError")["error_category"] == "model_policy"
    assert classify_agent_chat_error(error_type="HistoryBudgetExceeded")["error_category"] == "request_too_large"


def test_a_missing_chat_model_tells_the_user_where_to_fix_it_live_and_after_a_refresh() -> None:
    classified = classify_agent_chat_error(exc=NoChatModelError("internal detail for tenant 'acme'"))

    assert (classified["error_category"], classified["retryable"]) == ("model_policy", False)
    assert "Model Access" in classified["user_message"]
    assert error_part_content("NoChatModelError") == f"**Error**: {classified['user_message']}"


def _runtime_error_types(base: type) -> list[str]:
    from agentflow_core.llm.billing import errors as billing_errors

    return sorted(
        value.__name__
        for value in vars(billing_errors).values()
        if isinstance(value, type) and issubclass(value, base) and value.__module__ == billing_errors.__name__
    )


def test_pre_dispatch_pricing_refusals_and_post_dispatch_unknown_charges_stay_distinct() -> None:
    """Enumerated from the runtime's own classes, so a new error in either family is classified here.

    Catches a dispatched request whose provider omitted its charge being filed as
    ``model_policy``: evaluations treat that category as "nothing was sent", so
    real provider spend was reported as a failed attempt with $0 known cost.
    """
    from agentflow_core.llm.billing import errors as billing_errors

    refusal_types = _runtime_error_types(billing_errors.ModelPricingMissingError)
    unknown_charge_types = _runtime_error_types(billing_errors.ProviderChargeUnknownError)
    assert refusal_types == ["ModelPricingMissingError"]
    assert unknown_charge_types == [
        "ProviderBillableUsageMissingError",
        "ProviderChargeUnknownError",
        "ProviderCostReceiptMissingError",
        "StreamTokenCountingError",
    ]

    categories = {
        error_type: classify_agent_chat_error(exc=getattr(billing_errors, error_type)("openai/gpt-5.4-mini"))
        for error_type in [*refusal_types, *unknown_charge_types]
        if error_type != "ProviderChargeUnknownError"
    }
    categories["ProviderChargeUnknownError"] = classify_agent_chat_error(
        exc=billing_errors.ProviderChargeUnknownError("openai/gpt-5.4-mini", "served model has no price")
    )
    # A failure persisted before the fix carries only its type name, as does a
    # generic accounting failure that may follow dispatch.
    categories["LLMUsageAccountingError"] = classify_agent_chat_error(
        error_type="LLMUsageAccountingError", model="openai/gpt-5.4-mini"
    )
    assert {
        error_type: (c["error_category"], c["error_source"], c["retryable"], c["model"])
        for error_type, c in categories.items()
    } == {
        "ModelPricingMissingError": ("model_policy", "agentflow", False, "openai/gpt-5.4-mini"),
        "ProviderBillableUsageMissingError": ("charge_unknown", "agentflow", False, "openai/gpt-5.4-mini"),
        "ProviderChargeUnknownError": ("charge_unknown", "agentflow", False, "openai/gpt-5.4-mini"),
        "ProviderCostReceiptMissingError": ("charge_unknown", "agentflow", False, "openai/gpt-5.4-mini"),
        "StreamTokenCountingError": ("charge_unknown", "agentflow", False, "openai/gpt-5.4-mini"),
        "LLMUsageAccountingError": ("charge_unknown", "agentflow", False, "openai/gpt-5.4-mini"),
    }


def test_every_reasoning_rejection_a_user_can_hit_is_model_policy_with_its_message() -> None:
    """Enumerated from the resolver's own rejections, so a new one that raises bare ValueError fails here."""
    from agentflow_core.llm.model_registry import get_code_model_spec
    from agentflow_core.llm.reasoning import (
        ReasoningConfig,
        ReasoningNotSupportedError,
        resolve_reasoning,
    )

    mandatory_spec = get_code_model_spec("anthropic/claude-opus-5")
    no_effort_spec = get_code_model_spec("openai/gpt-5.4-mini")
    rejections = [
        (ReasoningConfig(mode="disabled"), mandatory_spec),
        (ReasoningConfig(mode="effort", effort="minimal"), mandatory_spec),
        (ReasoningConfig(mode="budget", reasoning_budget_tokens=2048), no_effort_spec),
        (ReasoningConfig(mode="enabled"), None),
    ]
    for config, spec in rejections:
        with pytest.raises(ReasoningNotSupportedError) as raised:
            resolve_reasoning(config, spec)
        classification = classify_agent_chat_error(exc=raised.value)
        assert classification["error_category"] == "model_policy", config
        assert classification["error_source"] == "agentflow", config
        assert classification["retryable"] is False, config
        assert classification["user_message"] == str(raised.value), config


def test_reasoning_rejection_is_not_an_internal_error() -> None:
    assert classify_agent_chat_error(error_type="ValueError")["error_category"] == "internal_error"
    assert classify_agent_chat_error(error_type="ReasoningNotSupportedError")["error_category"] == "model_policy"
    budget_fit = classify_agent_chat_error(
        error_type="ReasoningBudgetTooLargeError",
        error_message="max_tokens=4096 must exceed reasoning budget 4096",
    )
    assert budget_fit == {
        "error_source": "agentflow",
        "error_category": "validation_error",
        "retryable": False,
        "user_message": (
            "The reasoning budget leaves no room for the model's answer. "
            "Increase max tokens or lower the reasoning budget."
        ),
    }
    assert classify_agent_chat_error(
        error_type="ResponsesAPIRequiredError",
        error_message="Model 'xai/grok-4.20-multi-agent' must be called through the Responses API",
    ) == {
        "error_source": "agentflow",
        "error_category": "model_policy",
        "retryable": False,
        "user_message": "Model 'xai/grok-4.20-multi-agent' must be called through the Responses API",
    }


def test_approval_terminal_errors_are_non_retryable_tool_approval_errors() -> None:
    result = classify_agent_chat_error(error_type="APPROVAL_TIMEOUT")

    assert result["error_source"] == "tool"
    assert result["error_category"] == "tool_approval"
    assert result["retryable"] is False
    assert result["user_message"] == (
        "The tool approval request timed out with no response. Retrying re-enters the same approval queue "
        "and will wait again — ask the user to approve it, or continue without this tool."
    )
    # The guidance must not push the model back into the same 300 s hold.
    assert "try again" not in result["user_message"].lower()


def test_structured_tool_error_types_drive_tool_categories() -> None:
    config = classify_agent_chat_error(
        exc=_tool_error("CONFIGURATION_ERROR", "Invalid OpenWeatherMap API key.", "get_current_weather")
    )
    assert config["error_source"] == "tool"
    assert config["error_category"] == "tool_configuration"
    assert config["retryable"] is False
    assert "user_message" not in config

    auth = classify_agent_chat_error(
        exc=_tool_error("GRAPHQL_AUTH_ERROR", "Core GraphQL rejected the internal proxy token.", "search_records")
    )
    assert auth["error_category"] == "tool_auth"
    assert auth["retryable"] is False

    rate_limit = classify_agent_chat_error(
        exc=_tool_error("RATE_LIMITED", "Perplexity rate limit exceeded.", "search_web")
    )
    assert rate_limit["error_category"] == "tool_rate_limit"
    assert rate_limit["retryable"] is True

    validation = classify_agent_chat_error(
        exc=_tool_error("VALIDATION_ERROR", "location must be a string", "get_current_weather")
    )
    assert validation["error_category"] == "validation_error"
    assert validation["retryable"] is False


def test_tool_error_type_precedence_prefers_structured_code_over_wrapper_name() -> None:
    exc = _tool_error("CONFIGURATION_ERROR", "Missing OpenWeatherMap API key.", "get_current_weather")

    wrapper_name = classify_agent_chat_error(error_type="ToolError", exc=exc)
    structured = classify_agent_chat_error(exc=exc)

    assert wrapper_name["error_category"] == "tool_configuration"
    assert wrapper_name["retryable"] is False
    assert structured["error_category"] == "tool_configuration"
    assert structured["retryable"] is False


def test_tool_error_retryable_flag_overrides_category_default() -> None:
    retry_exhausted = ToolError(
        "Connection failed after retry attempts",
        tool_name="search_web",
        is_retryable=False,
    )

    result = classify_agent_chat_error(exc=retry_exhausted)

    assert result["error_category"] == "tool_failure"
    assert result["retryable"] is False


def test_tool_timeout_uses_explicit_retryable_flag() -> None:
    timeout = ToolExecutionError(
        "Tool execution timed out",
        tool_name="slow_tool",
        error_type="TIMEOUT",
        is_retryable=False,
    )

    result = classify_agent_chat_error(exc=timeout)

    assert result["error_category"] == "tool_failure"
    assert result["retryable"] is False


def test_tool_wrapper_category_requires_transported_error_type() -> None:
    coincidental_class_name = classify_agent_chat_error(exc=_exception_named("ToolError", "not actually a tool error"))
    coincidental_error_type = classify_agent_chat_error(
        exc=_RuntimeErrorWithToolWrapperType("not actually a tool error")
    )
    transported_error_type = classify_agent_chat_error(error_type="ToolError", error_message="tool failed")

    assert coincidental_class_name["error_category"] == "internal_error"
    assert coincidental_error_type["error_category"] == "internal_error"
    assert transported_error_type["error_category"] == "tool_failure"


def test_tool_not_found_uses_canonical_error_type() -> None:
    structured = classify_agent_chat_error(exc=ToolNotFoundError("No registered tool named weather"))
    transported = classify_agent_chat_error(
        error_type="ToolNotFoundError",
        error_message="No registered tool named weather",
    )
    alias = classify_agent_chat_error(
        error_type="ToolNotFound",
        error_message="No registered tool named weather",
    )
    coincidental_class_name = classify_agent_chat_error(
        exc=_exception_named("ToolNotFoundError", "not actually a tool error")
    )

    assert structured["error_category"] == "tool_unavailable"
    assert structured["retryable"] is False
    assert transported["error_category"] == "tool_unavailable"
    assert transported["retryable"] is False
    assert alias["error_category"] == "internal_error"
    assert coincidental_class_name["error_category"] == "internal_error"


def test_tool_error_messages_do_not_drive_auth_or_config_classification() -> None:
    auth_flavored = classify_agent_chat_error(
        error_type="ToolExecutionError",
        error_message="ToolError(Tool: get_current_weather): Invalid OpenWeatherMap API key.",
    )
    assert auth_flavored["error_category"] == "tool_failure"
    assert auth_flavored["retryable"] is True

    first_party = classify_agent_chat_error(
        error_type="RuntimeError",
        error_message="internal check failed while loading provider api_key settings",
    )
    assert first_party["error_category"] == "internal_error"

    not_found_message = classify_agent_chat_error(
        error_type="RuntimeError",
        error_message="tool_not_found marker appeared in unrelated diagnostics",
    )
    assert not_found_message["error_category"] == "internal_error"


def test_tool_name_alone_does_not_make_a_first_party_error_a_tool_error() -> None:
    exc = _RuntimeErrorWithToolName("configuration reload failed")
    result = classify_agent_chat_error(exc=exc)
    enriched = enrich_error_info(
        {
            "error_type": "CONFIGURATION_ERROR",
            "error_message": "agentflow configuration failed",
            "tool_name": "get_current_weather",
        }
    )

    assert result["error_category"] == "internal_error"
    assert enriched["error_category"] == "internal_error"


def test_validation_errors_are_non_retryable_agentflow_validation_errors() -> None:
    for error_type in ("VALIDATION_ERROR", "ToolValidationError"):
        result = classify_agent_chat_error(error_type=error_type)

        assert result["error_source"] == "agentflow"
        assert result["error_category"] == "validation_error"
        assert result["retryable"] is False


def test_artifact_presentation_contract_violation_is_a_generation_failure() -> None:
    """A model presenting an artifact it never created is a model fault, not an internal error."""
    exc = ArtifactPresentationContractError("Presented artifact 'art_email_draft' does not exist.")

    for result in (
        classify_agent_chat_error(exc=exc),
        classify_agent_chat_error(error_type="ArtifactPresentationContractError", error_message=str(exc)),
    ):
        assert result == {
            "error_source": "agentflow",
            "error_category": "generation_failed",
            "retryable": True,
            "user_message": "I couldn't display a valid artifact. Please try again.",
        }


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
    assert result["user_message"] == "We couldn't complete your request. Please try again."
    assert builtin_timeout["user_message"] == result["user_message"]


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


@pytest.mark.parametrize(
    ("error_type", "message", "category", "source", "retryable"),
    [
        ("PermissionDeniedError", "provider unauthorized", "provider_auth", "provider", False),
        ("ResponseFormatValidationError", "Expected a JSON object", "response_format", "agentflow", True),
    ],
)
def test_enrich_error_info_preserves_stable_error_contract(error_type, message, category, source, retryable) -> None:
    result = enrich_error_info(
        {"error_type": error_type, "error_message": message},
        request_id="req_456",
    )

    assert result["error_type"] == error_type
    assert result["error_message"] == message
    assert result["error_category"] == category
    assert result["error_source"] == source
    assert result["retryable"] is retryable
    assert result["request_id"] == "req_456"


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
    provider ``ContextWindowExceededError`` get the same
    actionable guidance, removing the asymmetry where only the former had a
    friendly message.
    """
    history_budget = classify_agent_chat_error(error_type="HistoryBudgetExceeded")
    context_window = classify_agent_chat_error(
        exc=_exception_named("ContextWindowExceededError", "this model's maximum context length is 8192 tokens")
    )

    assert history_budget["user_message"] == _EXPECTED_CONTEXT_WINDOW_MESSAGE
    assert context_window["user_message"] == _EXPECTED_CONTEXT_WINDOW_MESSAGE


def test_persisted_unknown_errors_do_not_echo_internal_details() -> None:
    assert error_part_content("UnexpectedPrivateProviderError") == "**Error**: Agent run failed."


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


def test_error_part_extra_metadata_carries_each_diagnostic_once() -> None:
    """Persisted error segments share one envelope: diagnostics live once at
    the top level, and ``error_info`` appears only when there are structured
    extras (tool identity/inputs/details) beyond them.
    """
    classification = {
        "error_source": "tool",
        "error_category": "tool_failure",
        "retryable": False,
        "request_id": "call_1",
    }

    with_extras = error_part_extra_metadata(
        error_type="ToolExecutionError",
        error_message="Invalid OpenWeatherMap API key.",
        classification=classification,
        structured_extras={
            "tool_name": "get_current_weather",
            "inputs": {"location": "Chicago"},
            "error_type": "duplicate",
            "error_message": "duplicate",
            "retryable": True,
        },
    )
    assert with_extras == {
        "is_error": True,
        "error_type": "ToolExecutionError",
        "error_message": "Invalid OpenWeatherMap API key.",
        "error_source": "tool",
        "error_category": "tool_failure",
        "retryable": False,
        "request_id": "call_1",
        "error_info": {"tool_name": "get_current_weather", "inputs": {"location": "Chicago"}},
    }

    without_extras = error_part_extra_metadata(
        error_type="HTTPException",
        error_message="Internal error",
        classification=classification,
    )
    assert "error_info" not in without_extras


@pytest.mark.parametrize(
    ("error_type", "expected_message"),
    [
        (
            "GeneratedContentValidationError",
            "I couldn't create a valid result after trying to correct it. Please try again.",
        ),
        ("ArtifactPresentationContractError", "I couldn't display a valid artifact. Please try again."),
    ],
)
def test_repair_exhaustion_and_validation_outage_have_distinct_controlled_messages(
    error_type: str, expected_message: str
) -> None:
    failure = enrich_error_info(
        {
            "error_type": error_type,
            "error_message": "artifact art_private is not reusable in conversation conv_private",
        },
        request_id="call_repair",
    )
    outage = enrich_error_info(
        {"error_type": "ToolDraftValidationUnavailableError", "error_message": "/private/internal/deno unavailable"},
        request_id="call_validation",
    )
    assert failure["error_category"] == "generation_failed"
    assert failure["error_message"] == expected_message
    assert failure["retryable"] is True
    assert failure["request_id"] == "call_repair"
    assert outage["error_category"] == "tool_unavailable"
    assert outage["error_message"] == "The tool validation service is unavailable. Please try again later."
    assert outage["retryable"] is True


def test_classifies_evaluation_run_and_user_cap_refusals() -> None:
    assert classify_agent_chat_error(error_type="RunBudgetReached")["error_category"] == "run_budget"
    for error in ("BudgetLimitReached", "UserBudgetLimitReached", "RunBudgetReached"):
        assert error_part_content(error) == f"**Error**: {classify_agent_chat_error(error_type=error)['user_message']}"
    user_cap = classify_agent_chat_error(error_type="UserBudgetLimitReached")
    assert user_cap["error_category"] == "user_budget"
    assert user_cap["user_message"] == (
        "Your monthly AI budget has been reached. Contact an admin to request an increased budget."
    )


@pytest.mark.parametrize("transported", [False, True])
def test_coordination_unavailability_keeps_retry_delay_and_specific_category(transported):
    from agentflow_core.execution.request_lock import RequestLockUnavailable

    exc = RequestLockUnavailable(retry_after_seconds=60)
    result = classify_agent_chat_error(
        **(
            {"error_type": type(exc).__name__, "error_message": str(exc), "retry_after_seconds": 60}
            if transported
            else {"exc": exc}
        )
    )
    assert result == {
        "error_source": "agentflow",
        "error_category": "request_coordination",
        "retryable": True,
        "user_message": "Request coordination is temporarily unavailable. Retry shortly.",
        "retry_after_seconds": 60,
    }


@pytest.mark.parametrize("transported", [False, True])
def test_platform_credential_failure_is_safe_retryable_before_provider_dispatch(transported):
    from agentflow_core.llm.providers.secrets_manager import PlatformSecretUnavailable

    exc = PlatformSecretUnavailable("private-secret-authority-marker")
    result = classify_agent_chat_error(
        **({"error_type": type(exc).__name__, "error_message": str(exc)} if transported else {"exc": exc})
    )
    assert result == {
        "error_source": "agentflow",
        "error_category": "required_context",
        "retryable": True,
        "user_message": "Platform credentials are temporarily unavailable. Retry shortly.",
        "retry_after_seconds": 30,
    }
