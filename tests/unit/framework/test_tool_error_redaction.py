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
    not secrets. Regression test for the bugbot finding: broad
    substring matching of "token" replaced every metric with
    ``[REDACTED]``, silently degrading diagnostics that flow through
    ``redact_value``.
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
    """Sanity check: exact and suffix-shaped secret keys keep redacting."""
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
            "openai_api_key": secret,
            "githubAccessToken": secret,
            "x-api-key": secret,
            "cookie": secret,
            "private_key": secret,
            "secret": secret,
            "password": secret,
        }
    )

    for key, value in redacted.items():
        assert value == "[REDACTED]", f"{key!r} should have been redacted, got {value!r}"


def test_redact_text_redacts_inline_secret_pairs_in_diagnostics():
    """Regression: provider diagnostics flatten secrets into free text as
    ``key=value`` / ``key: value`` pairs or short ``Bearer`` tokens.
    ``SENSITIVE_VALUE_PATTERNS`` only matched well-formed token shapes, so
    these leaked. Shared ``redact_text`` must now cover them so the tool-side
    fork is unnecessary."""
    from framework.security.redaction import redact_text

    # raw diagnostic -> (expected redacted fragment, secret that must be gone)
    cases = {
        "provider failed api_key=secret-value": ("api_key=[REDACTED]", "secret-value"),
        "connect https://api.x.com/v2?api-key=plainshortkey&q=acme": ("api-key=[REDACTED]", "plainshortkey"),
        "authorization: Bearer secret-token": ("authorization: [REDACTED]", "secret-token"),
        "auth header authorization=Token sshhh": ("authorization=[REDACTED]", "sshhh"),
        "Bearer abcdEFGH short": ("Bearer [REDACTED]", "abcdEFGH"),
        "token=plainsessionvalue leaked": ("token=[REDACTED]", "plainsessionvalue"),
    }

    for raw, (expected_fragment, secret) in cases.items():
        redacted = redact_text(raw)
        assert expected_fragment in redacted, f"{raw!r} -> {redacted!r}"
        assert secret not in redacted, f"{secret!r} leaked from {raw!r}"


def test_redact_text_keeps_observability_counters():
    """The inline secret-pair patterns must not eat LLM token counters that
    appear as ``key=value`` in free-text diagnostics."""
    from framework.security.redaction import redact_text

    text = "usage total_tokens=1801 input_tokens=1234 output_tokens=567 cost=0.5 retries=3"

    assert redact_text(text) == text


def test_redact_text_masks_query_param_credentials():
    """Provider URLs carry credentials in query params that are neither an
    ``api_key`` nor an ``Authorization`` header: OpenWeather uses ``appid`` and
    the YouTube Data API uses a bare ``key``. ``redact_text`` must mask both so a
    flattened URL in a diagnostic does not leak the secret."""
    from framework.security.redaction import redact_text

    # raw diagnostic -> (expected redacted fragment, secret that must be gone)
    cases = {
        "weather https://api.openweathermap.org/data/2.5/weather?q=London&appid=SUPERSECRETAPPID": (
            "appid=[REDACTED]",
            "SUPERSECRETAPPID",
        ),
        "youtube https://www.googleapis.com/youtube/v3/i18nLanguages?part=snippet&key=SUPERSECRETYTKEY": (
            "key=[REDACTED]",
            "SUPERSECRETYTKEY",
        ),
    }

    for raw, (expected_fragment, secret) in cases.items():
        redacted = redact_text(raw)
        assert expected_fragment in redacted, f"{raw!r} -> {redacted!r}"
        assert secret not in redacted, f"{secret!r} leaked from {raw!r}"
