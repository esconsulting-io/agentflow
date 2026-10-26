from __future__ import annotations

from decimal import Decimal
import hashlib
import json
from pathlib import Path

import pytest

from scripts import verify_provider_pricing as verifier

FIXTURES = Path(__file__).parents[2] / "fixtures" / "provider_verification"


def _fixture(name: str) -> dict:
    return dict(verifier._load_json(FIXTURES / name, name))


def _openrouter_generation_record(*, total_cost: str = "0.001820000000000000123456789") -> bytes:
    return (
        '{"data":{"id":"gen-openrouter-fixture","model":"example/model",'
        '"request_id":"req-openrouter-fixture","total_cost":'
        f'{total_cost},"usage":{total_cost}'
        "}}"
    ).encode()


def test_caller_authored_summary_cannot_certify_actual_cost() -> None:
    summary = {
        "schema_version": "provider-billing-evidence/v1",
        "source": {"type": "provider_billing_export"},
        "provider": "openrouter",
        "model": "openrouter/example/model",
        "total_usd": "0.001820000000000000123456789",
    }

    with pytest.raises(verifier.VerificationInputError, match="OpenRouter generation response"):
        verifier.build_report(
            capture=_fixture("openrouter_capture.json"),
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
            billing_evidence_raw=json.dumps(summary).encode(),
        )


def test_native_evidence_requires_a_generation_id_from_the_original_capture() -> None:
    capture = _fixture("openrouter_capture.json")
    del capture["response"]["id"]
    del capture["response_headers"]["x-generation-id"]

    with pytest.raises(verifier.VerificationInputError, match="generation ID must match"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
            billing_evidence_raw=_openrouter_generation_record(),
        )


def test_native_generation_import_derives_charge_and_preserves_source_identity() -> None:
    raw = _openrouter_generation_record()
    capture = _fixture("openrouter_capture.json")
    del capture["response"]["usage"]["cost"]

    report = verifier.build_report(
        capture=capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        billing_evidence_raw=raw,
        persisted_total_usd=Decimal("0.001820000000000000123456789"),
    )

    assert report["billing_evidence"] == {
        "importer": "openrouter_generation/v1",
        "provider": "openrouter",
        "provider_record_ids": {
            "generation_id": "gen-openrouter-fixture",
            "request_id": "req-openrouter-fixture",
        },
        "raw_source_sha256": hashlib.sha256(raw).hexdigest(),
        "total_usd": "0.001820000000000000123456789",
    }
    assert report["provider_charge_verified"] is True
    assert report["rate_card_reconciled"] is True
    assert report["persistence_reconciled"] is True
    assert report["pass"] is True


def test_stale_rate_card_does_not_invalidate_authoritative_provider_charge() -> None:
    rates = _fixture("rate_card.json")
    rates["models"]["openrouter/example/model"]["cost_per_1k_tokens"]["output"] = "0.003"
    actual = Decimal("0.001820000000000000123456789")

    report = verifier.build_report(
        capture=_fixture("openrouter_capture.json"),
        rate_source=rates,
        rate_source_file="rate_card.json",
        persisted_total_usd=actual,
    )

    assert report["provider_charge_verified"] is True
    assert report["provider_truth_total_usd"] == str(actual)
    assert report["rate_card_reconciled"] is False
    assert report["persistence_reconciled"] is True
    assert report["failed_checks"] == ["rate_card_matches_provider_charge"]
    assert report["pass"] is False


@pytest.mark.parametrize(
    ("fixture_name", "provider", "expected_total"),
    [
        pytest.param("xai_capture.json", "xai", "0.00182", id="xai-exact-ticks"),
        pytest.param(
            "openrouter_capture.json",
            "openrouter",
            "0.001820000000000000123456789",
            id="openrouter",
        ),
    ],
)
def test_response_receipt_provider_capture_replays_exactly(
    fixture_name: str,
    provider: str,
    expected_total: str,
) -> None:
    report = verifier.build_report(
        capture=_fixture(fixture_name),
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )

    assert report["provider"] == provider
    assert report["usage"] == {
        "input_tokens": 800,
        "output_tokens": 500,
        "cached_input_tokens": 200,
        "cache_write_input_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    assert report["expected_rate_card_total_usd"] == expected_total
    assert report["provider_reported_total_usd"] == expected_total
    assert report["provider_truth_total_usd"] == expected_total
    assert report["provider_truth_kind"] == "response_receipt"
    assert report["provider_charge_verified"] is True
    assert report["rate_card_reconciled"] is True
    assert report["failed_checks"] == []
    assert report["pass"] is True


@pytest.mark.parametrize("provider", ["openai", "anthropic", "bedrock", "google"])
def test_response_only_direct_provider_capture_fails_closed_even_with_matching_persisted_total(
    provider: str,
) -> None:
    report = verifier.build_report(
        capture=_fixture(f"{provider}_capture.json"),
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        persisted_total_usd=Decimal("0.00182"),
    )

    assert report["expected_rate_card_total_usd"] == "0.00182"
    assert report["provider_truth_total_usd"] is None
    assert report["persisted_total_usd"] == "0.00182"
    assert report["provider_charge_verified"] is False
    assert report["rate_card_reconciled"] is None
    assert report["persistence_reconciled"] is None
    assert report["failed_checks"] == ["provider_charge_present"]
    assert report["pass"] is False


@pytest.mark.parametrize("provider", ["openai", "anthropic", "bedrock", "google"])
def test_direct_provider_rejects_unsupported_raw_billing_artifact(provider: str) -> None:
    with pytest.raises(verifier.VerificationInputError, match="no request-correlated provider-native billing importer"):
        verifier.build_report(
            capture=_fixture(f"{provider}_capture.json"),
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
            billing_evidence_raw=b'{"data":{}}',
        )


def test_json_loader_preserves_more_than_17_significant_digits() -> None:
    capture = verifier._load_json(FIXTURES / "openrouter_capture.json", "capture")

    cost = capture["response"]["usage"]["cost"]

    assert type(cost) is Decimal
    assert cost == Decimal("0.001820000000000000123456789")


def test_materialized_binary_float_is_rejected() -> None:
    capture = _fixture("openrouter_capture.json")
    capture["response"]["usage"]["cost"] = 0.00182

    with pytest.raises(verifier.VerificationInputError, match="must not be a binary float"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
        )


def test_xai_receipt_requires_exact_integer_ticks() -> None:
    capture = _fixture("xai_capture.json")
    capture["response"]["usage"]["cost_in_usd_ticks"] = "18200000"

    with pytest.raises(verifier.VerificationInputError, match="must be a non-negative integer"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
        )


def test_equal_provider_receipt_and_persisted_totals_pass_with_exact_deltas() -> None:
    report = verifier.build_report(
        capture=_fixture("openrouter_capture.json"),
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        persisted_total_usd=Decimal("0.001820000000000000123456789"),
    )

    assert report["usage"] == {
        "input_tokens": 800,
        "output_tokens": 500,
        "cached_input_tokens": 200,
        "cache_write_input_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    assert report["expected_rate_card_total_usd"] == "0.001820000000000000123456789"
    assert report["provider_reported_total_usd"] == "0.001820000000000000123456789"
    assert report["persisted_total_usd"] == "0.001820000000000000123456789"
    assert report["deltas_usd"] == {
        "expected_vs_provider_reported": "0E-27",
        "expected_vs_billing_evidence": None,
        "expected_vs_provider_truth": "0E-27",
        "expected_vs_persisted": "0E-27",
        "provider_reported_vs_billing_evidence": None,
        "provider_truth_vs_persisted": "0E-27",
    }
    assert report["correlation_ids"] == {
        "response_id": "gen-openrouter-fixture",
        "x_generation_id": "gen-openrouter-fixture",
        "x_request_id": "req-openrouter-fixture",
    }
    assert report["pass"] is True


def test_mismatched_persisted_total_fails_without_changing_provider_truth() -> None:
    report = verifier.build_report(
        capture=_fixture("openrouter_capture.json"),
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        persisted_total_usd=Decimal("0.00200"),
    )

    assert report["deltas_usd"] == {
        "expected_vs_provider_reported": "0E-27",
        "expected_vs_billing_evidence": None,
        "expected_vs_provider_truth": "0E-27",
        "expected_vs_persisted": "-0.000179999999999999876543211",
        "provider_reported_vs_billing_evidence": None,
        "provider_truth_vs_persisted": "-0.000179999999999999876543211",
    }
    assert report["provider_truth_total_usd"] == "0.001820000000000000123456789"
    assert report["provider_charge_verified"] is True
    assert report["persistence_reconciled"] is False
    assert report["failed_checks"] == ["provider_charge_matches_persisted"]
    assert report["pass"] is False


def test_exact_provider_truth_comparisons_do_not_use_rate_card_tolerance() -> None:
    receipt = Decimal("0.001820000000000000123456789")
    persisted = receipt + Decimal("0.0000000000001")
    report = verifier.build_report(
        capture=_fixture("openrouter_capture.json"),
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        persisted_total_usd=persisted,
    )

    assert report["provider_charge_verified"] is True
    assert report["persistence_reconciled"] is False
    assert report["failed_checks"] == ["provider_charge_matches_persisted"]
    assert report["pass"] is False

    report = verifier.build_report(
        capture=_fixture("openrouter_capture.json"),
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        billing_evidence_raw=_openrouter_generation_record(total_cost=str(persisted)),
    )

    assert report["provider_charge_verified"] is False
    assert report["rate_card_reconciled"] is True
    assert report["failed_checks"] == ["provider_receipt_matches_native_evidence"]
    assert report["pass"] is False


@pytest.mark.parametrize(
    ("provider", "receipt_field"),
    [("openrouter", "cost"), ("xai", "cost_in_usd_ticks")],
)
def test_missing_provider_receipt_and_billing_evidence_fails_closed(
    provider: str,
    receipt_field: str,
) -> None:
    capture = _fixture(f"{provider}_capture.json")
    del capture["response"]["usage"][receipt_field]

    report = verifier.build_report(
        capture=capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )

    assert report["provider_reported_total_usd"] is None
    assert report["billing_evidence"] is None
    assert report["provider_truth_total_usd"] is None
    assert report["failed_checks"] == ["provider_charge_present"]
    assert report["pass"] is False


@pytest.mark.parametrize(
    "usage_patch",
    [
        pytest.param({"prompt_tokens": -1}, id="negative"),
        pytest.param({"completion_tokens": "500"}, id="malformed"),
    ],
)
def test_malformed_or_negative_usage_is_rejected(usage_patch: dict) -> None:
    capture = _fixture("openrouter_capture.json")
    capture["response"]["usage"].update(usage_patch)

    with pytest.raises(verifier.VerificationInputError, match="non-negative integer"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
        )


@pytest.mark.parametrize(
    "usage_patch",
    [
        pytest.param({"cache_read_input_tokens": 0}, id="cache-read-zero-vs-detail"),
        pytest.param({"cache_write_input_tokens": 0}, id="cache-write-zero-vs-detail"),
    ],
)
def test_explicit_cache_aliases_must_agree_even_when_one_is_zero(usage_patch: dict) -> None:
    capture = _fixture("openrouter_capture.json")
    if "cache_write_input_tokens" in usage_patch:
        capture["response"]["usage"]["prompt_tokens_details"]["cache_write_tokens"] = 100
    capture["response"]["usage"].update(usage_patch)

    with pytest.raises(verifier.VerificationInputError, match="conflicting cache"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
        )


def test_conflicting_correlation_aliases_are_rejected() -> None:
    capture = _fixture("anthropic_capture.json")
    capture["response"]["request_id"] = "different-request-id"

    with pytest.raises(verifier.VerificationInputError, match="conflicting correlation IDs"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
        )


@pytest.mark.parametrize("provider", ["anthropic", "bedrock"])
def test_one_hour_cache_write_uses_exact_two_times_input_rate(provider: str) -> None:
    capture = _fixture(f"{provider}_capture.json")
    usage = capture["response"]["usage"]
    if provider == "anthropic":
        usage.update(input_tokens=800, cache_read_input_tokens=0, cache_creation_input_tokens=200)
    else:
        usage.update(inputTokens=800, cacheReadInputTokens=0, cacheWriteInputTokens=200)
    capture["cache_write_ttl"] = "1h"
    report = verifier.build_report(
        capture=capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )

    assert report["usage"]["cache_write_input_tokens"] == 200
    assert report["expected_rate_card_total_usd"] == "0.0022"
    assert report["failed_checks"] == ["provider_charge_present"]


def test_long_context_and_explicit_service_tier_rates_are_selected() -> None:
    capture = _fixture("anthropic_capture.json")
    capture["response"]["usage"].update(
        input_tokens=1001,
        output_tokens=500,
        cache_read_input_tokens=0,
    )
    long_context = verifier.build_report(
        capture=capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )

    assert long_context["rate_basis"]["rate_tier"] == "long_context"
    assert long_context["expected_rate_card_total_usd"] == "0.004002"
    assert long_context["provider_charge_verified"] is False

    capture = _fixture("anthropic_capture.json")
    capture["service_tier"] = "priority"
    service_tier = verifier.build_report(
        capture=capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )

    assert service_tier["rate_basis"]["service_tier"] == "priority"
    assert service_tier["expected_rate_card_total_usd"] == "0.00546"
    assert service_tier["failed_checks"] == ["provider_charge_present"]


def test_openrouter_cache_write_tokens_are_not_discarded() -> None:
    capture = _fixture("openrouter_capture.json")
    usage = capture["response"]["usage"]
    usage["prompt_tokens_details"].update(cached_tokens=100, cache_write_tokens=100)
    usage["cost"] = Decimal("0.00191")

    report = verifier.build_report(
        capture=capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )

    assert report["usage"]["cache_write_input_tokens"] == 100
    assert report["expected_rate_card_total_usd"] == "0.001910000000000000123456789"


def test_reasoning_tokens_are_validated_and_billed_in_provider_output_total() -> None:
    openai_capture = _fixture("openai_capture.json")
    openai_capture["response"]["usage"]["output_tokens_details"] = {"reasoning_tokens": 200}
    openai_report = verifier.build_report(
        capture=openai_capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )
    assert openai_report["usage"]["reasoning_output_tokens"] == 200
    assert openai_report["expected_rate_card_total_usd"] == "0.00182"

    google_capture = _fixture("google_capture.json")
    google_capture["response"]["usageMetadata"].update(thoughtsTokenCount=300, totalTokenCount=1800)
    google_report = verifier.build_report(
        capture=google_capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
    )
    assert google_report["usage"]["reasoning_output_tokens"] == 300
    assert google_report["usage"]["output_tokens"] == 800
    assert google_report["expected_rate_card_total_usd"] == "0.00242"


def test_conflicting_or_impossible_reasoning_usage_is_rejected() -> None:
    capture = _fixture("openai_capture.json")
    capture["response"]["usage"]["output_tokens_details"] = {"reasoning_tokens": 501}
    with pytest.raises(verifier.VerificationInputError, match="reasoning tokens must not exceed output tokens"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
        )

    capture = _fixture("google_capture.json")
    capture["response"]["usageMetadata"].update(thoughtsTokenCount=300, totalTokenCount=1799)
    with pytest.raises(verifier.VerificationInputError, match="totalTokenCount conflicts"):
        verifier.build_report(
            capture=capture,
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
        )


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        pytest.param(
            lambda raw: raw.replace(b"gen-openrouter-fixture", b"gen-wrong"),
            "generation ID must match",
            id="id",
        ),
        pytest.param(
            lambda raw: raw.replace(b"example/model", b"other/model"),
            "model must match",
            id="model",
        ),
        pytest.param(
            lambda raw: raw.replace(b"req-openrouter-fixture", b"req-wrong"),
            "request ID must match",
            id="request-id",
        ),
        pytest.param(
            lambda raw: raw.replace(b'"total_cost"', b'"not_total_cost"'),
            "total_cost must be",
            id="missing-total",
        ),
        pytest.param(
            lambda raw: raw.replace(b"0.001820000000000000123456789", b"-0.1", 1),
            "finite non-negative decimal",
            id="negative-total",
        ),
        pytest.param(
            lambda raw: raw.replace(
                b'"total_cost":0.001820000000000000123456789',
                b'"total_cost":"0.001820000000000000123456789"',
            ),
            "must be a JSON number",
            id="normalized-decimal-string",
        ),
        pytest.param(
            lambda raw: raw.replace(
                b'"total_cost":0.001820000000000000123456789',
                b'"total_cost":0.001820000000000000123456789,"total_cost":0.001820000000000000123456789',
            ),
            "contains duplicate field 'total_cost'",
            id="duplicate-total",
        ),
        pytest.param(
            lambda raw: raw.replace(b'"usage":0.001820000000000000123456789', b'"usage":0.002'),
            "conflicting provider charge fields",
            id="conflicting-charge",
        ),
        pytest.param(
            lambda raw: raw[:-1] + b',"summary_total_usd":"0.00182"}',
            "unexpected fields",
            id="summary-field",
        ),
    ],
)
def test_native_billing_importer_rejects_unattributable_or_inexact_records(mutate, message: str) -> None:
    with pytest.raises(verifier.VerificationInputError, match=message):
        verifier.build_report(
            capture=_fixture("openrouter_capture.json"),
            rate_source=_fixture("rate_card.json"),
            rate_source_file="rate_card.json",
            billing_evidence_raw=mutate(_openrouter_generation_record()),
        )


def test_provider_receipt_and_independent_billing_evidence_must_agree() -> None:
    report = verifier.build_report(
        capture=_fixture("openrouter_capture.json"),
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        billing_evidence_raw=_openrouter_generation_record(total_cost="0.002"),
    )

    assert report["provider_charge_verified"] is False
    assert report["rate_card_reconciled"] is False
    assert report["failed_checks"] == [
        "provider_receipt_matches_native_evidence",
        "rate_card_matches_provider_charge",
    ]
    assert report["pass"] is False


def test_cli_response_only_direct_capture_exits_mismatch_not_success(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = verifier.main(
        [
            "--capture",
            str(FIXTURES / "openai_capture.json"),
            "--rate-source",
            str(FIXTURES / "rate_card.json"),
            "--persisted-total-usd",
            "0.00182",
        ]
    )

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert report["provider_charge_verified"] is False
    assert report["failed_checks"] == ["provider_charge_present"]


def test_cli_accepts_billing_evidence_and_reconciles_persisted_total(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    evidence_path = tmp_path / "openrouter-generation.json"
    evidence_path.write_bytes(_openrouter_generation_record())

    exit_code = verifier.main(
        [
            "--capture",
            str(FIXTURES / "openrouter_capture.json"),
            "--rate-source",
            str(FIXTURES / "rate_card.json"),
            "--billing-evidence",
            str(evidence_path),
            "--persisted-total-usd",
            "0.001820000000000000123456789",
        ]
    )

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert report["provider_charge_verified"] is True
    assert report["rate_card_reconciled"] is True
    assert report["persistence_reconciled"] is True
    assert report["pass"] is True


def test_report_does_not_echo_prompts_keys_or_response_content() -> None:
    capture = _fixture("openrouter_capture.json")
    capture["request"] = {
        "messages": [{"role": "user", "content": "SECRET PROMPT CONTENT"}],
        "headers": {"authorization": "Bearer sk-secret-key"},
    }
    capture["response"]["choices"] = [{"message": {"content": "SECRET PROMPT CONTENT"}}]

    evidence = _openrouter_generation_record().replace(
        b'"total_cost"',
        b'"external_user":"SECRET EVIDENCE CONTENT","total_cost"',
    )
    report = verifier.build_report(
        capture=capture,
        rate_source=_fixture("rate_card.json"),
        rate_source_file="rate_card.json",
        billing_evidence_raw=evidence,
    )
    serialized = json.dumps(report, sort_keys=True)

    assert "SECRET PROMPT CONTENT" not in serialized
    assert "SECRET EVIDENCE CONTENT" not in serialized
    assert "sk-secret-key" not in serialized
    assert "authorization" not in serialized.lower()


def test_direct_provider_capture_rejects_openrouter_transport() -> None:
    capture = _fixture("openrouter_capture.json")
    capture.update(provider="openai", model="openai/gpt-5.5")
    capture["route"]["provider"] = "openai"
    rate_source = _fixture("rate_card.json")
    rate_source["models"]["openai/gpt-5.5"] = {
        "provider": "openai",
        "cost_per_1k_tokens": {
            "input": "0.005",
            "output": "0.03",
            "cached": "0.0005",
            "cache_write": "0.005",
        },
    }

    with pytest.raises(verifier.VerificationInputError, match="not an approved direct openai endpoint"):
        verifier.build_report(
            capture=capture,
            rate_source=rate_source,
            rate_source_file="rate_card.json",
        )


def test_agentflow_catalog_snapshot_rates_are_supported() -> None:
    capture = _fixture("openrouter_capture.json")
    capture.update(provider="openai", model="openai/gpt-5.5")
    capture["route"] = {"provider": "openai", "url": "https://api.openai.com/v1/responses"}
    del capture["response"]["usage"]["cost"]
    snapshot = {
        "schema_version": 1,
        "snapshot": {
            "snapshot_id": "catalog:fixture",
            "fetched_at": "2026-08-21T12:00:00Z",
            "source_versions": {"litellm": "fixture-ref"},
            "provenance": {"openai/gpt-5.5": "litellm"},
            "facts": {
                "openai/gpt-5.5": {
                    "cost_per_1k_tokens": {
                        "input": "0.001",
                        "output": "0.002",
                        "cached": "0.0001",
                        "cache_write": "0.001",
                    }
                }
            },
            "discovered": {},
        },
    }

    report = verifier.build_report(
        capture=capture,
        rate_source=snapshot,
        rate_source_file="model_catalog_snapshot.json",
        persisted_total_usd=Decimal("0.00182"),
    )

    assert report["rate_source"] == {
        "kind": "agentflow_catalog_snapshot",
        "file": "model_catalog_snapshot.json",
        "id": "catalog:fixture",
        "captured_at": "2026-08-21T12:00:00Z",
        "model_provenance": "litellm",
    }
    assert report["provider_charge_verified"] is False
    assert report["rate_card_reconciled"] is None
    assert report["failed_checks"] == ["provider_charge_present"]
    assert report["pass"] is False
