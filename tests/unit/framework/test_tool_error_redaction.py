import re

import pytest

from agentflow_core.exceptions import ToolError

_TRUNCATION_MARKER = re.compile(r"\.\.\.<truncated (\d+) chars>$")


@pytest.mark.parametrize("key", ["ſecret", "authorızatıon", "authorİzatİon", "appıd", "Key", "cooKie"])
def test_redact_text_preserves_case_insensitive_unicode_secret_matching(key):
    from agentflow_core.security.redaction import redact_text

    assert redact_text(f"{key}:sensitive-value") == f"{key}:[REDACTED]"


@pytest.mark.protected_behavior("security-0501")
def test_tool_error_info_redacts_message_and_context_secrets():
    secret = "sk-" + "testsecretvalue123456789"
    pages = [
        {"url": f"https://example.com/{index}", "error_message": "x" * 600, "is_retryable": False} for index in range(3)
    ]
    error = ToolError(
        message=f"provider rejected {secret}",
        tool_name="sensitive_tool",
        details={"api_key": secret, "pages": pages, "provider": {"api_key": "short-private-key"}},
        inputs={"authorization": f"Bearer {secret}"},
    )

    error_info = error.to_error_info()

    assert secret not in error_info.error_message
    assert secret not in str(error_info.details)
    assert secret not in str(error_info.inputs)
    assert "[REDACTED]" in error_info.error_message
    assert error_info.details["provider"] == {"api_key": "[REDACTED]"}
    bounded_pages = error_info.details["pages"]
    assert [{"url": page["url"], "is_retryable": page["is_retryable"]} for page in bounded_pages] == [
        {"url": page["url"], "is_retryable": False} for page in pages
    ]
    for page in bounded_pages:
        assert len(page["error_message"]) <= 500
        assert _TRUNCATION_MARKER.search(page["error_message"]) is not None


@pytest.mark.protected_behavior("security-0498")
def test_redact_value_does_not_redact_llm_token_metrics():
    """``input_tokens`` / ``max_tokens`` / etc. are observability fields,
    not secrets. Regression test for the bugbot finding: broad
    substring matching of "token" replaced every metric with
    ``[REDACTED]``, silently degrading diagnostics that flow through
    ``redact_value``.
    """
    from agentflow_core.security.redaction import redact_value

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


@pytest.mark.protected_behavior("security-0500")
def test_redact_value_still_redacts_secret_keys():
    """Sanity check: exact and suffix-shaped secret keys keep redacting."""
    from agentflow_core.security.redaction import redact_value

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


@pytest.mark.protected_behavior("security-0499")
def test_redact_value_redacts_secret_keys_inside_read_only_mappings():
    from types import MappingProxyType

    from agentflow_core.security.redaction import redact_value
    from agentflow_core.tools.runtime_context import ToolClientContext

    redacted = redact_value(
        ToolClientContext(tool_approval_policies=MappingProxyType({"password": ("hunter2",), "always": ("x",)}))
    )

    assert redacted["tool_approval_policies"]["password"] == "[REDACTED]"
    assert redacted["tool_approval_policies"]["always"] != "[REDACTED]"


def test_provider_credentials_in_diagnostic_text_are_redacted():
    from agentflow_core.security.redaction import redact_text

    for token in (
        "xoxb-test-987654321",
        "xai-abcdefghijklmnopqrst",
        "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIn0.test",
        "sk_live_abcdefghijklmnop",  # pragma: allowlist secret
        "ya29.a0-example",
    ):
        assert redact_text(f"upstream echoed {token}") == "upstream echoed [REDACTED]"
    assert redact_text("https://name:pass@example.com/a") == "https://[REDACTED]@example.com/a"
    assert redact_text("Cookie: a=one; b=two\nnext") == "Cookie: [REDACTED]\nnext"


@pytest.mark.protected_behavior("security-0489")
def test_redact_text_masks_inline_secret_pairs():
    """Regression: provider diagnostics flatten secrets into free text as
    ``key=value`` / ``key: value`` pairs or credential-shaped ``Bearer`` tokens.
    ``SENSITIVE_VALUE_PATTERNS`` only matched well-formed token shapes, so
    these leaked. Shared ``redact_text`` must now cover them so the tool-side
    fork is unnecessary."""
    from agentflow_core.security.redaction import redact_text

    # raw diagnostic -> (expected redacted fragment, secret that must be gone)
    cases = {
        "provider failed api_key=secret-value": ("api_key=[REDACTED]", "secret-value"),
        "connect https://api.x.com/v2?api-key=plainshortkey&q=acme": ("api-key=[REDACTED]", "plainshortkey"),
        "authorization: Bearer secret-token": ("authorization: [REDACTED]", "secret-token"),
        "Proxy-Authorization: Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ==": (
            "Proxy-Authorization: [REDACTED]",
            "QWxhZGRpbjpvcGVuIHNlc2FtZQ==",
        ),
        "auth header authorization=Token sshhh": ("authorization=[REDACTED]", "sshhh"),
        "Bearer secret-token-value": ("Bearer [REDACTED]", "secret-token-value"),
        "token=plainsessionvalue leaked": ("token=[REDACTED]", "plainsessionvalue"),
    }

    for raw, (expected_fragment, secret) in cases.items():
        redacted = redact_text(raw)
        assert expected_fragment in redacted, f"{raw!r} -> {redacted!r}"
        assert secret not in redacted, f"{secret!r} leaked from {raw!r}"


@pytest.mark.protected_behavior("security-0488")
def test_redact_text_keeps_observability_counters():
    """The inline secret-pair patterns must not eat LLM token counters that
    appear as ``key=value`` in free-text diagnostics."""
    from agentflow_core.security.redaction import redact_text

    text = "usage total_tokens=1801 input_tokens=1234 output_tokens=567 cost=0.5 retries=3"

    assert redact_text(text) == text


@pytest.mark.protected_behavior("security-0487")
def test_redact_text_does_not_treat_auth_schemes_as_prose_secrets():
    """Auth schemes are only meaningful in auth-header context.

    Free-floating scheme words appear in ordinary prompt/tool text; treating
    them as credentials corrupts request snapshots and diagnostics.
    """
    from agentflow_core.security.redaction import redact_text

    cases = [
        "Performs basic calculations with two numbers",
        "basic calculations",
        "The bearer of this message is not an authorization header",
        "Bearer calculations should remain readable outside an auth header",
    ]

    for text in cases:
        assert redact_text(text) == text


@pytest.mark.protected_behavior("security-0491")
def test_redact_text_redacts_authorization_bearer_and_basic_headers():
    from agentflow_core.security.redaction import redact_text

    cases = {
        "Authorization: Bearer abcdefghijklmnop": "Authorization: [REDACTED]",
        "Authorization: Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ==": "Authorization: [REDACTED]",
        "Proxy-Authorization=Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ==": "Proxy-Authorization=[REDACTED]",
        "Bearer abcdefghijklmnop": "Bearer [REDACTED]",
    }

    for raw, expected in cases.items():
        assert redact_text(raw) == expected


@pytest.mark.protected_behavior("security-0494")
def test_redact_text_redacts_quoted_multi_word_secret_values():
    """A quoted secret value that contains spaces must be redacted in full.
    The unquoted single-token capture stops at the first space, so a quoted
    ``key: "a b c"`` would otherwise leak everything after the first word."""
    from agentflow_core.security.redaction import redact_text

    # raw diagnostic -> (expected redacted output, secret tail that must be gone)
    cases = {
        'password: "hunter2 long phrase" end': ("password: [REDACTED] end", "long phrase"),
        "api_key='multi word secret' trailing": ("api_key=[REDACTED] trailing", "word secret"),
        'token: "quoted token value" tail': ("token: [REDACTED] tail", "token value"),
    }

    for raw, (expected, tail) in cases.items():
        redacted = redact_text(raw)
        assert redacted == expected, f"{raw!r} -> {redacted!r}"
        assert tail not in redacted, f"{tail!r} leaked from {raw!r}"


@pytest.mark.protected_behavior("security-0493")
def test_redact_text_redacts_quoted_and_multi_word_authorization_values():
    """The ``authorization:`` header value class is ``[^,;&]+`` (greedy to the
    next delimiter), which does not exclude quotes or whitespace. A quoted,
    multi-word, or scheme-prefixed authorization value is therefore captured and
    redacted in full, with no trailing secret characters left behind."""
    from agentflow_core.security.redaction import redact_text

    # raw diagnostic -> secret substrings that must be absent from the output
    cases = {
        'authorization: "my secret"': ("my secret", '"', "secret"),
        "authorization: 'multi word secret'": ("multi word secret", "word", "secret"),
        "authorization: Bearer my token here": ("my token here", "token here", "here"),
        "Authorization=Token quoted phrase value": ("quoted phrase value", "phrase value"),
    }

    for raw, leaks in cases.items():
        redacted = redact_text(raw)
        assert "[REDACTED]" in redacted, f"no redaction marker in {redacted!r} for {raw!r}"
        for leak in leaks:
            assert leak not in redacted, f"{leak!r} leaked from {raw!r} -> {redacted!r}"


@pytest.mark.protected_behavior("security-0497")
def test_redact_text_unquoted_secret_does_not_over_redact_following_prose():
    """An unquoted secret value is one token; the words after it are prose,
    not part of the secret, and must survive. Guards against the inline
    capture swallowing the rest of a diagnostic line."""
    from agentflow_core.security.redaction import redact_text

    cases = {
        "token=plainsessionvalue leaked here": "token=[REDACTED] leaked here",
        "api_key=shortkey then the request failed": "api_key=[REDACTED] then the request failed",
        "password: hunter2 then retried": "password: [REDACTED] then retried",
    }

    for raw, expected in cases.items():
        assert redact_text(raw) == expected, f"{raw!r} -> {redact_text(raw)!r}"


@pytest.mark.protected_behavior("security-0490")
def test_redact_text_masks_query_param_credentials():
    """Provider URLs carry credentials in query params that are neither an
    ``api_key`` nor an ``Authorization`` header: OpenWeather uses ``appid`` and
    the YouTube Data API uses a bare ``key``. ``redact_text`` must mask both so a
    flattened URL in a diagnostic does not leak the secret."""
    from agentflow_core.security.redaction import redact_text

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


@pytest.mark.protected_behavior("security-0485")
def test_error_payload_from_exception_redacts_exception_messages():
    from agentflow_core.security.redaction import error_payload_from_exception

    payload = error_payload_from_exception(RuntimeError('request failed with api_key="secret-value"'))

    assert payload == {
        "error_type": "RuntimeError",
        "error_message": "request failed with api_key=[REDACTED]",
    }


@pytest.mark.protected_behavior("security-0495")
def test_redact_text_returns_text_at_the_bound_unchanged():
    from agentflow_core.security.redaction import redact_text

    text = "a" * 4096

    assert redact_text(text) == text


@pytest.mark.protected_behavior("security-0496")
@pytest.mark.parametrize(
    ("length", "max_chars"),
    [
        (4097, 4096),  # one past the default bound
        (100_001, 100_000),  # marker room is sized from the length, not the smaller omitted count
        (99, 50),  # two-digit length
        (100, 50),  # three-digit length: the marker grows
        (100, 25),  # room for one kept character
        (203, 128),  # 99 omitted
        (204, 128),  # 100 omitted: the count grows a digit
        (1974, 1000),  # 999 omitted
        (1975, 1000),  # 1000 omitted
    ],
)
def test_redact_text_truncation_fits_max_chars_and_counts_what_was_cut(length, max_chars):
    from agentflow_core.security.redaction import redact_text

    text = "a" * length
    bounded = redact_text(text, max_chars=max_chars)

    marker = _TRUNCATION_MARKER.search(bounded)
    assert marker is not None, bounded
    kept = bounded[: marker.start()]
    assert len(bounded) <= max_chars
    assert text.startswith(kept)
    assert int(marker.group(1)) == length - len(kept)


@pytest.mark.protected_behavior("security-0486")
@pytest.mark.parametrize("max_chars", [0, 1, 20, 24])
def test_redact_text_bound_too_small_for_the_marker_keeps_a_plain_prefix(max_chars):
    """``...<truncated 100 chars>`` is 24 characters; smaller bounds still cap the output."""
    from agentflow_core.security.redaction import redact_text

    text = "abcdefghij" * 10

    assert redact_text(text, max_chars=max_chars) == text[:max_chars]


@pytest.mark.protected_behavior("security-0492")
def test_redact_text_redacts_before_truncating_and_counts_the_redacted_text():
    """Cutting first would keep ``sk-AAAAAAA``, too short for the key pattern to redact."""
    from agentflow_core.security.redaction import redact_text

    text = "a" * 29 + " sk-" + "A" * 40 + " " + "b" * 200

    assert redact_text(text, max_chars=64) == "a" * 29 + " [REDACTED]...<truncated 201 chars>"
