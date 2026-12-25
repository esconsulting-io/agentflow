import pytest

from agentflow_core.llm.billing.bedrock_billing_dimensions import (
    BedrockBillingDimensionError,
    bedrock_billing_dimensions,
    bedrock_pricing_model_id,
    bedrock_routing_type,
)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("bedrock/anthropic.claude-sonnet-4-20250514-v1:0", "in_region"),
        ("bedrock/converse/anthropic.claude-sonnet-4-20250514-v1:0", "in_region"),
        ("bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0", "geo"),
        ("bedrock/eu.anthropic.claude-sonnet-4-20250514-v1:0", "geo"),
        ("bedrock/global.anthropic.claude-sonnet-4-20250514-v1:0", "global"),
    ],
)
def test_bedrock_routing_type_uses_explicit_aws_profile_prefix(model, expected):
    assert bedrock_routing_type(model) == expected


def test_bedrock_billing_dimensions_preserve_exact_source_region():
    dimensions = bedrock_billing_dimensions(
        model="bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0",
        source_region="us-east-2",
    )

    assert dimensions.as_request_dimensions() == {
        "source_region": "us-east-2",
        "routing_type": "geo",
    }


@pytest.mark.parametrize(
    "model",
    [
        "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
        "bedrock/us.anthropic.claude-sonnet-4-20250514-v1:0",
        "bedrock/global.anthropic.claude-sonnet-4-20250514-v1:0",
    ],
)
def test_bedrock_pricing_model_id_removes_only_explicit_aws_routing_prefixes(model):
    assert bedrock_pricing_model_id(model) == "bedrock/anthropic.claude-sonnet-4-20250514-v1:0"


@pytest.mark.parametrize("source_region", ["", " us-east-1", "us-east-1 ", "not-a-region"])
def test_bedrock_billing_dimensions_reject_missing_or_implicit_region(source_region):
    with pytest.raises(BedrockBillingDimensionError, match="source_region"):
        bedrock_billing_dimensions(
            model="bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
            source_region=source_region,
        )


def test_bedrock_application_inference_profile_arn_fails_closed():
    with pytest.raises(BedrockBillingDimensionError, match="require explicit routing metadata"):
        bedrock_routing_type("bedrock/arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/team-route")
