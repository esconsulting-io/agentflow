import pytest

from framework.exceptions import ToolError

pytestmark = pytest.mark.unit


def test_tool_error_info_redacts_message_and_context_secrets():
    secret = "sk-" + "testsecretvalue123456789"
    error = ToolError(
        message=f"provider rejected {secret}",
        tool_name="sensitive_tool",
        details={"api_key": secret},
        inputs={"authorization": f"Bearer {secret}"},
    )

    error_info = error.to_error_info()

    assert secret not in error_info.error_message
    assert secret not in str(error_info.details)
    assert secret not in str(error_info.inputs)
    assert "[REDACTED]" in error_info.error_message


def test_redact_value_does_not_redact_llm_token_metrics():
    """``input_tokens`` / ``max_tokens`` / etc. are observability fields,
    not secrets — ``SENSITIVE_KEY_RE`` must not eat them via a bare
    ``token`` substring match. Regression test for the bugbot finding:
    without ``\\b`` boundaries, every key containing the substring
    "token" got replaced with ``[REDACTED]``, silently degrading
    tool-error and logger diagnostics that flow through ``redact_value``.
    """
    from framework.security.redaction import redact_value

    redacted = redact_value(
        {
            "input_tokens": 1234,
            "output_tokens": 567,
            "max_tokens": 4096,
            "total_tokens": 1801,
            "token_count": 42,
            "prompt_tokens": 1234,
            "tokenizer": "gpt-4",
        }
    )

    assert redacted == {
        "input_tokens": 1234,
        "output_tokens": 567,
        "max_tokens": 4096,
        "total_tokens": 1801,
        "token_count": 42,
        "prompt_tokens": 1234,
        "tokenizer": "gpt-4",
    }


def test_redact_value_still_redacts_secret_keys():
    """Sanity check: the bare ``token`` alternation, the prefixed token
    alternations, and the other secret keys keep redacting after the
    ``\\b`` tightening."""
    from framework.security.redaction import redact_value

    secret = "very-secret-jwt-payload-12345"
    redacted = redact_value(
        {
            "token": secret,
            "access_token": secret,
            "refresh_token": secret,
            "id_token": secret,
            "auth_token": secret,
            "bearer_token": secret,
            "api_key": secret,
            "cookie": secret,
            "private_key": secret,
            "secret": secret,
            "password": secret,
        }
    )

    for key, value in redacted.items():
        assert value == "[REDACTED]", f"{key!r} should have been redacted, got {value!r}"
