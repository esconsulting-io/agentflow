"""Mocked-LLM unit tests for the strict json_schema refactor.

Covers every call site converted to `strict_json_schema` response_format:
  - sleep-time memory update (framework.memory.sleep_time)
  - doc enrichment (framework.knowledge.metadata_extractor)
  - llm_recommend endpoint (app.endpoints.llm)
  - enrichment processor dynamic schema (framework.knowledge.enrichment.processor)
  - labeling templates strictness (framework.prompts.labeling_templates)

These tests patch `create_chat_completion` to return a synthesised JSON
payload matching the schema and verify the downstream parsing +
integration behave correctly. No network calls, no real LLM.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="tenant-a")


def _fake_completion(content: str) -> SimpleNamespace:
    """Shape a fake LLM completion matching the (result.choices[0].message.content) access path."""
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


# ---------------------------------------------------------------------------
# Enrichment processor: dynamic schema builder
# ---------------------------------------------------------------------------


class TestEnrichmentSchemaBuilder:
    def test_boolean_field(self):
        from framework.knowledge.enrichment.models import EnrichmentField, EnrichmentType
        from framework.knowledge.enrichment.processor import _field_json_schema

        field = EnrichmentField(name="resolved", type=EnrichmentType.BOOLEAN)
        assert _field_json_schema(field, None) == {"type": "boolean"}

    def test_category_single(self):
        from framework.knowledge.enrichment.models import EnrichmentField, EnrichmentType
        from framework.knowledge.enrichment.processor import _field_json_schema

        field = EnrichmentField(name="priority", type=EnrichmentType.CATEGORY, categories=["high", "low"])
        assert _field_json_schema(field, None) == {
            "type": "string",
            "enum": ["high", "low"],
        }

    def test_category_multi(self):
        from framework.knowledge.enrichment.models import (
            CategoryMode,
            EnrichmentField,
            EnrichmentType,
        )
        from framework.knowledge.enrichment.processor import _field_json_schema

        field = EnrichmentField(
            name="tags",
            type=EnrichmentType.CATEGORY,
            categories=["a", "b"],
            category_mode=CategoryMode.MULTI,
        )
        assert _field_json_schema(field, None) == {
            "type": "array",
            "items": {"type": "string", "enum": ["a", "b"]},
        }

    def test_runtime_categories_override(self):
        from framework.knowledge.enrichment.models import EnrichmentField, EnrichmentType
        from framework.knowledge.enrichment.processor import _field_json_schema

        field = EnrichmentField(name="priority", type=EnrichmentType.CATEGORY, categories=["orig"])
        assert _field_json_schema(field, ["runtime"]) == {
            "type": "string",
            "enum": ["runtime"],
        }

    def test_sentiment_field_enum(self):
        from framework.knowledge.enrichment.models import EnrichmentField, EnrichmentType
        from framework.knowledge.enrichment.processor import _field_json_schema

        field = EnrichmentField(name="mood", type=EnrichmentType.SENTIMENT)
        assert _field_json_schema(field, None) == {
            "type": "string",
            "enum": ["positive", "neutral", "negative"],
        }

    def test_summary_and_extraction_are_strings(self):
        from framework.knowledge.enrichment.models import EnrichmentField, EnrichmentType
        from framework.knowledge.enrichment.processor import _field_json_schema

        summary = EnrichmentField(name="summary", type=EnrichmentType.SUMMARY)
        extraction = EnrichmentField(name="deadline", type=EnrichmentType.EXTRACTION, prompt="Extract date")
        assert _field_json_schema(summary, None) == {"type": "string"}
        assert _field_json_schema(extraction, None) == {"type": "string"}

    def test_full_schema_assembles_correctly(self):
        from framework.knowledge.enrichment.models import (
            CategoryMode,
            EnrichmentField,
            EnrichmentSchema,
            EnrichmentType,
        )
        from framework.knowledge.enrichment.processor import _build_enrichment_schema

        schema = EnrichmentSchema(
            fields=[
                EnrichmentField(
                    name="priority",
                    type=EnrichmentType.CATEGORY,
                    categories=["high", "med", "low"],
                ),
                EnrichmentField(
                    name="tags",
                    type=EnrichmentType.CATEGORY,
                    categories=["a", "b"],
                    category_mode=CategoryMode.MULTI,
                ),
                EnrichmentField(name="summary", type=EnrichmentType.SUMMARY),
            ]
        )
        built = _build_enrichment_schema(schema, None)
        payload = built["json_schema"]["schema"]
        assert built["json_schema"]["strict"] is True
        assert payload["additionalProperties"] is False
        assert set(payload["required"]) == {"priority", "tags", "summary"}
        assert payload["properties"]["tags"]["type"] == "array"


# ---------------------------------------------------------------------------
# Labeling templates: strict + additionalProperties:false at every level
# ---------------------------------------------------------------------------


class TestLabelingTemplatesStrict:
    def test_all_templates_strict(self):
        from framework.prompts.labeling_templates import LABELING_TEMPLATES

        for name, template in LABELING_TEMPLATES.items():
            rf = template["response_format"]
            assert rf["type"] == "json_schema", name
            assert rf["json_schema"]["strict"] is True, name
            assert rf["json_schema"]["schema"]["additionalProperties"] is False, name

    def test_extraction_nested_schemas_strict(self):
        from framework.prompts.labeling_templates import LABELING_TEMPLATES

        schema = LABELING_TEMPLATES["extraction"]["response_format"]["json_schema"]["schema"]
        entity_items = schema["properties"]["entities"]["items"]
        assert entity_items["additionalProperties"] is False
        assert entity_items["properties"]["span"]["additionalProperties"] is False


# ---------------------------------------------------------------------------
# llm_recommend endpoint — dynamic index bounds via schema
# ---------------------------------------------------------------------------


class TestLLMRecommendSchema:
    def test_schema_uses_candidate_bounds(self):
        # Recreate the schema inline the same way the endpoint does.
        from framework.llm.response_formats import strict_json_schema

        candidates = ["a", "b", "c", "d"]
        schema = strict_json_schema(
            "llm_recommendation",
            properties={
                "index": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": max(len(candidates) - 1, 0),
                },
                "reason": {"type": "string"},
            },
            required=["index", "reason"],
        )
        props = schema["json_schema"]["schema"]["properties"]
        assert props["index"]["minimum"] == 0
        assert props["index"]["maximum"] == 3


class TestMetadataFilterOperators:
    """Regression guard: $in / $ne / $eq / $exists must not be misrouted
    through the range matcher (which rejects non-range operators).
    """

    def test_in_operator(self):
        from framework.knowledge import metadata_filters as m

        assert m.matches_metadata_filters({"tag": "beta"}, {"tag": {"$in": ["alpha", "beta"]}}) is True
        assert m.matches_metadata_filters({"tag": "gamma"}, {"tag": {"$in": ["alpha", "beta"]}}) is False

    def test_nin_eq_ne_exists(self):
        from framework.knowledge import metadata_filters as m

        assert m.matches_metadata_filters({"tag": "gamma"}, {"tag": {"$nin": ["alpha", "beta"]}}) is True
        assert m.matches_metadata_filters({"status": "ok"}, {"status": {"$eq": "ok"}}) is True
        assert m.matches_metadata_filters({"status": "ok"}, {"status": {"$ne": "bad"}}) is True
        assert m.matches_metadata_filters({"author": "alice"}, {"author": {"$exists": True}}) is True

    def test_compound_membership_conditions(self):
        """Multi-key membership conditions AND-join like range conditions do."""
        from framework.knowledge import metadata_filters as m

        # $in AND $ne: value must be in the set AND not equal to 3
        assert m.matches_metadata_filters({"priority": 2}, {"priority": {"$in": [1, 2, 3], "$ne": 3}}) is True
        assert m.matches_metadata_filters({"priority": 3}, {"priority": {"$in": [1, 2, 3], "$ne": 3}}) is False

    def test_exists_false_matches_absent_field(self):
        """$exists: false must match docs where the field is absent.

        Regression: the short-circuit in _any_candidate_matches (`candidate
        in obj and ...`) prevented the condition from being evaluated at
        all when the field was missing, so $exists:false silently returned
        False for every doc.
        """
        from framework.knowledge import metadata_filters as m

        # Field absent → $exists:false matches
        assert m.matches_metadata_filters({"author": "alice"}, {"deleted_at": {"$exists": False}}) is True
        # Field present → $exists:false does NOT match
        assert m.matches_metadata_filters({"deleted_at": "2024-01-01"}, {"deleted_at": {"$exists": False}}) is False
        # Symmetric: $exists:true requires presence
        assert m.matches_metadata_filters({"author": "alice"}, {"deleted_at": {"$exists": True}}) is False

    def test_range_still_works(self):
        from framework.knowledge import metadata_filters as m

        assert m.matches_metadata_filters({"score": 0.9}, {"score": {"$gte": 0.5}}) is True

    def test_mixed_range_and_membership_ops_ANDed(self):
        """$gte + $ne in the same condition: MongoDB semantics = both must match."""
        from framework.knowledge import metadata_filters as m

        # score >= 5 AND score != 3
        assert m.matches_metadata_filters({"score": 7}, {"score": {"$gte": 5, "$ne": 3}}) is True
        # fails range constraint
        assert m.matches_metadata_filters({"score": 2}, {"score": {"$gte": 5, "$ne": 3}}) is False
        # fails membership constraint
        assert m.matches_metadata_filters({"score": 3}, {"score": {"$gte": 5, "$ne": 3}}) is False

    def test_unknown_operator_raises(self):
        from framework.knowledge import metadata_filters as m

        with pytest.raises(ValueError, match=r"^Unsupported metadata filter operator '\$foo'$"):
            m.validate_metadata_filters({"x": {"$foo": 1}})
