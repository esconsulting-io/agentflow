from pathlib import Path

import pytest

from agentflow_core.batch.models import CompletionRequest, JobResultsResponse, JobStatusResponse, OperationJobResponse
from agentflow_core.batch.upload_parser import parse_upload_file
from agentflow_core.knowledge.enrichment.models import CategoryMode, EnrichmentField, EnrichmentType
from agentflow_core.llm.reasoning import ReasoningConfig

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "batch_upload_files"


def _fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text()


def test_parse_upload_file_accepts_repository_sample_formats():
    """Batch uploads accept the repository's JSONL, JSON, and CSV sample files in their declared formats."""
    jsonl_items = parse_upload_file(_fixture("emails.jsonl"), file_format="jsonl")
    json_items = parse_upload_file(_fixture("emails.json"), file_format="json")
    csv_items = parse_upload_file(_fixture("emails.csv"), file_format="csv")

    assert len(jsonl_items) == 5
    assert len(json_items) == 3
    assert len(csv_items) == 3
    assert jsonl_items[0]["metadata"]["subject"] == "Password Reset Help"
    assert json_items[1]["metadata"]["from"] == "ceo@acme.com"
    assert csv_items[2]["subject"] == "Bug Report: Export Crash"


def test_parse_upload_file_splits_text_into_paragraph_content_records():
    """Text uploads keep punctuation and split on blank lines."""
    items = parse_upload_file(
        """
Meeting notes, April 2026
Follow up with the customer, then send pricing.

Second paragraph is still plain text.
""",
        file_format="text",
    )

    assert items == [
        {"content": "Meeting notes, April 2026\nFollow up with the customer, then send pricing."},
        {"content": "Second paragraph is still plain text."},
    ]


def test_parse_upload_file_reads_single_column_csv_header_as_field_name():
    """A one-column CSV uses its header as the field name, not as an item."""
    assert parse_upload_file("content\nFirst row\nSecond row", file_format="csv") == [
        {"content": "First row"},
        {"content": "Second row"},
    ]


def test_parse_upload_file_keeps_every_text_line_as_content():
    """A single-paragraph text upload yields one item per line, including a heading-like first line."""
    assert parse_upload_file("Title\nFirst row\nSecond row", file_format="text") == [
        {"content": "Title"},
        {"content": "First row"},
        {"content": "Second row"},
    ]


def test_batch_response_models_serialize_current_public_fields():
    """Batch response models expose the current API field names."""
    job_response = OperationJobResponse(id="job_123", status="queued", total_items=100)
    status_response = JobStatusResponse(
        id="job_123",
        status="processing",
        progress={"processed": 50, "total": 100, "percent": 50.0},
        created_by_user_id="usr_123",
        created_at="2026-04-27T00:00:00Z",
        started_at="2026-04-27T00:00:01Z",
        completed_at=None,
        error=None,
        metadata={"operation": "label"},
    )
    results_response = JobResultsResponse(
        id="job_123",
        status="completed",
        limit=2,
        total=3,
        has_more=True,
        next_cursor="opaque-cursor",
        results=[
            {"index": 0, "success": True, "result": {"category": "Support"}, "error": None},
            {"index": 1, "success": True, "result": {"category": "Sales"}, "error": None},
        ],
    )

    assert job_response.model_dump() == {"id": "job_123", "status": "queued", "total_items": 100}
    assert status_response.progress["percent"] == 50.0
    assert results_response.total == 3
    assert results_response.has_more is True
    assert results_response.next_cursor == "opaque-cursor"
    assert results_response.results[1]["result"] == {"category": "Sales"}


def test_enrichment_field_accepts_public_aliases():
    field = EnrichmentField(
        name="industry",
        type="categorical",
        valid_values=["SaaS", "Healthcare"],
        description="Classify the account industry.",
        category_mode="multi",
    )

    assert field.type is EnrichmentType.CATEGORY
    assert field.categories == ["SaaS", "Healthcare"]
    assert field.prompt == "Classify the account industry."
    assert field.category_mode is CategoryMode.MULTI


def test_completion_request_maps_enrichment_public_aliases_to_schema():
    request = CompletionRequest(
        items=[{"content": "Acme sells software to hospitals."}],
        fields=[
            {
                "name": "industry",
                "type": "categorical",
                "valid_values": ["SaaS", "Healthcare"],
                "description": "Classify the account industry.",
            }
        ],
    )

    config = request.to_config()

    assert config.response_format is not None
    properties = config.response_format["json_schema"]["schema"]["properties"]
    assert properties["industry"] == {"type": "string", "enum": ["SaaS", "Healthcare"]}
    assert "- industry (category): Classify the account industry." in (config.user_prompt_template or "")


def test_completion_request_leaves_omitted_model_for_the_tenant_waterfall():
    request = CompletionRequest(items=[{"content": "I love the product."}])

    config = request.to_config()

    assert config.model is None


def test_completion_request_preserves_explicit_model():
    request = CompletionRequest(items=[{"content": "I love the product."}], model="openai/custom-labeler")

    config = request.to_config()

    assert config.model == "openai/custom-labeler"


def test_completion_request_preserves_canonical_reasoning_for_local_batches():
    reasoning = ReasoningConfig(mode="effort", effort="high")
    request = CompletionRequest(
        items=[{"content": "I love the product."}],
        model="openrouter/qwen/qwen3-235b-a22b-thinking-2507",
        reasoning=reasoning,
    )

    assert request.to_config().reasoning == reasoning
    assert request.serialized_config()["reasoning"] == reasoning.model_dump()


def test_completion_request_rejects_legacy_reasoning_field_instead_of_dropping_it():
    with pytest.raises(ValueError, match="reasoning_effort"):
        CompletionRequest(items=[{"content": "hello"}], reasoning_effort="high")


def test_label_operation_with_custom_system_prompt_keeps_json_response_format_default():
    """A `LabelRequest` with a custom `system_prompt` but no `response_format`
    must still get the `{"type": "json_object"}` default — losing the JSON
    output guarantee silently was the regression behind the
    `_label_request_to_operation` refactor."""
    request = CompletionRequest(
        operation="label",
        items=[{"content": "Hello"}],
        system_prompt="You are a custom labeler. Return a JSON object.",
    )

    config = request.to_config()

    assert config.system_prompt == "You are a custom labeler. Return a JSON object."
    assert config.response_format == {"type": "json_object"}
    # Default user_template still kicks in since the caller didn't override it.
    assert config.user_prompt_template == "Classify this content:\n\n{content}"


def test_label_operation_with_categories_and_custom_system_prompt_keeps_classification_response_format():
    """Same guarantee as above, but with `categories` set the response_format
    should be the strict classification schema — not the generic JSON object."""
    request = CompletionRequest(
        operation="label",
        items=[{"content": "Hi"}],
        categories=["Support", "Sales"],
        system_prompt="You are a custom labeler.",
    )

    config = request.to_config()

    assert config.response_format is not None
    schema = config.response_format["json_schema"]["schema"]
    assert schema["properties"]["label"]["enum"] == ["Support", "Sales"]


def test_enrichment_with_custom_system_prompt_keeps_strict_schema_response_format_default():
    """A `CompletionRequest` with `fields` but a custom `system_prompt` and no
    `response_format` must still get the strict JSON-schema default — same
    gating bug the label block had, where a custom `system_prompt` silently
    dropped the structured-output guarantee."""
    request = CompletionRequest(
        items=[{"content": "Acme sells software to hospitals."}],
        fields=[
            {
                "name": "industry",
                "type": "categorical",
                "valid_values": ["SaaS", "Healthcare"],
                "description": "Classify the account industry.",
            }
        ],
        system_prompt="You are a custom enrichment assistant.",
    )

    config = request.to_config()

    assert config.system_prompt == "You are a custom enrichment assistant."
    assert config.response_format is not None
    schema = config.response_format["json_schema"]["schema"]
    assert schema["properties"]["industry"] == {"type": "string", "enum": ["SaaS", "Healthcare"]}
    # Default user_template still kicks in since the caller didn't override it.
    assert "Fields to extract:" in (config.user_prompt_template or "")


def test_extraction_with_custom_system_prompt_keeps_json_response_format_default():
    """A `CompletionRequest` with `extraction_instructions` but a custom
    `system_prompt` and no `response_format` must still get the
    `{"type": "json_object"}` default — same gating bug the label and
    enrichment blocks had, where a custom `system_prompt` silently dropped
    the structured-output guarantee."""
    request = CompletionRequest(
        items=[{"content": "Acme is headquartered in San Francisco."}],
        extraction_instructions="Pull the company name and headquarters city.",
        system_prompt="You are a custom extraction assistant.",
    )

    config = request.to_config()

    assert config.system_prompt == "You are a custom extraction assistant."
    assert config.response_format == {"type": "json_object"}
    # Default user_template still kicks in since the caller didn't override it.
    assert "Follow these instructions:" in (config.user_prompt_template or "")


def test_summarization_with_custom_system_prompt_keeps_user_template_default():
    """A `CompletionRequest` with `summary_instructions` but a custom
    `system_prompt` must still get the default `user_template` that injects
    the caller's instructions — gating both defaults on `not system_prompt`
    silently dropped `summary_instructions` from the prompt."""
    request = CompletionRequest(
        items=[{"content": "Long meeting transcript..."}],
        summary_instructions="Focus on decisions and action items.",
        system_prompt="You are a custom summarizer.",
    )

    config = request.to_config()

    assert config.system_prompt == "You are a custom summarizer."
    # Default user_template still kicks in even with a custom system_prompt;
    # the caller's `summary_instructions` reaches the LLM via the template.
    assert "Focus on decisions and action items." in (config.user_prompt_template or "")
    assert "{content}" in (config.user_prompt_template or "")


def test_completion_request_rejects_private_webhook_url():
    try:
        CompletionRequest(items=[{"content": "hello"}], webhook_url="http://127.0.0.1/webhook")
    except ValueError as exc:
        assert "webhook_url" in str(exc)
    else:
        raise AssertionError("Expected private webhook URL to be rejected")


@pytest.mark.parametrize(
    "url",
    [
        "http://224.0.0.1/webhook",  # IPv4 multicast — is_global=True but unsafe
        "http://[ff00::1]/webhook",  # IPv6 multicast — is_global=True but unsafe
    ],
)
def test_completion_request_rejects_non_public_special_ip_webhook_urls(url):
    """`is_global` alone admits multicast targets the delivery-time SSRF check rejects.

    `validate_webhook_url` must apply the same `is_public_ip` predicate
    used by `assert_url_fetch_allowed` so that submission and delivery
    agree on which IP literals are acceptable (otherwise the user only
    learns the webhook is invalid when the first delivery silently
    fails).
    """
    try:
        CompletionRequest(items=[{"content": "hello"}], webhook_url=url)
    except ValueError as exc:
        assert "webhook_url" in str(exc)
    else:
        raise AssertionError(f"Expected non-public webhook URL {url!r} to be rejected")


def test_parse_metadata_dict_handles_dict_string_and_invalid_inputs():
    """Single helper used by both the API endpoints and the batch worker
    must accept the JSONB dict that PostgreSQL returns directly, decode
    the JSON-string variant some drivers hand back, and surface
    malformed JSON loudly so corrupt rows can't be silently coerced
    into `{}`."""
    import json

    from agentflow_core.job_control.job_metadata import parse_metadata_dict

    payload = {"operation": "label", "config": {"webhook_url": "https://example.com/hook"}}

    assert parse_metadata_dict(payload) == payload
    assert parse_metadata_dict(json.dumps(payload)) == payload
    assert parse_metadata_dict(None) is None
    assert parse_metadata_dict("") is None
    assert parse_metadata_dict(json.dumps("just-a-string")) is None  # JSON-decoded to str, not dict
    assert parse_metadata_dict(json.dumps([1, 2, 3])) is None  # JSON-decoded to a list, not a dict

    with pytest.raises(json.JSONDecodeError):
        parse_metadata_dict("{not valid json")


def test_serialized_config_persists_webhook_secret_for_worker():
    """`serialized_config` must keep `webhook_secret` so the batch worker
    can reconstruct the request via `_attach_request_payload` and sign
    the outgoing webhook with HMAC. The secret never reaches API
    clients — `_public_metadata` redacts it at the response boundary
    (covered separately by `test_get_batch_status_redacts_internal_and_secret_metadata`)."""
    request = CompletionRequest(
        items=[{"content": "hello"}],
        webhook_url="https://example.com/webhooks/agentflow/batches",
        webhook_secret="whsec_private",
    )

    config = request.serialized_config()

    assert config["webhook_secret"] == "whsec_private"
    assert config["webhook_url"] == "https://example.com/webhooks/agentflow/batches"
