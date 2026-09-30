"""Mocked-LLM unit tests for the strict json_schema refactor.

Covers every call site converted to `strict_json_schema` response_format:
  - MultiQueryProcessor / HyDEProcessor (framework.knowledge.query_processors)
  - sleep-time memory update (framework.memory.sleep_time)
  - doc enrichment (framework.knowledge.metadata_extractor)
  - llm_recommend endpoint (app.endpoints.llm)
  - KB preview suggestions (app.endpoints.knowledge_bases.preview)
  - enrichment processor dynamic schema (framework.knowledge.enrichment.processor)
  - labeling templates strictness (framework.prompts.labeling_templates)

These tests patch `create_chat_completion` to return a synthesised JSON
payload matching the schema and verify the downstream parsing +
integration behave correctly. No network calls, no real LLM.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


def _fake_completion(content: str) -> SimpleNamespace:
    """Shape a fake LLM completion matching the (result.choices[0].message.content) access path."""
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


# ---------------------------------------------------------------------------
# Query processors: MultiQuery + HyDE
# ---------------------------------------------------------------------------


class TestMultiQueryProcessor:
    def test_parse_valid_payload(self):
        from framework.knowledge.query_processors.multi_query import _parse_queries

        got = _parse_queries(_fake_completion(json.dumps({"queries": ["a", "b", "c"]})), "orig", "MultiQuery")
        assert got == ["a", "b", "c"]

    def test_parse_filters_empty_and_whitespace(self):
        from framework.knowledge.query_processors.multi_query import _parse_queries

        got = _parse_queries(_fake_completion(json.dumps({"queries": ["a", "", "  ", "b"]})), "orig", "MultiQuery")
        assert got == ["a", "b"]

    def test_parse_filters_non_strings(self):
        from framework.knowledge.query_processors.multi_query import _parse_queries

        got = _parse_queries(_fake_completion(json.dumps({"queries": ["a", 42, None, "b"]})), "orig", "MultiQuery")
        assert got == ["a", "b"]

    def test_parse_raises_on_non_json(self):
        from framework.knowledge.query_processors.base import QueryProcessorError
        from framework.knowledge.query_processors.multi_query import _parse_queries

        with pytest.raises(QueryProcessorError, match="non-JSON"):
            _parse_queries(_fake_completion("not json"), "orig", "MultiQuery")

    def test_parse_raises_on_missing_key(self):
        from framework.knowledge.query_processors.base import QueryProcessorError
        from framework.knowledge.query_processors.multi_query import _parse_queries

        with pytest.raises(QueryProcessorError, match="missing `queries`"):
            _parse_queries(_fake_completion(json.dumps({"wrong_key": ["x"]})), "orig", "MultiQuery")


class TestHyDEProcessor:
    def test_parse_valid(self):
        from framework.knowledge.query_processors.hyde import _parse_passage

        got = _parse_passage(
            _fake_completion(json.dumps({"passage": "A hypothetical answer."})),
            "q",
            "HyDE",
        )
        assert got == "A hypothetical answer."

    def test_parse_strips_whitespace(self):
        from framework.knowledge.query_processors.hyde import _parse_passage

        got = _parse_passage(_fake_completion(json.dumps({"passage": "  trimmed  "})), "q", "HyDE")
        assert got == "trimmed"

    def test_parse_raises_on_non_json(self):
        from framework.knowledge.query_processors.base import QueryProcessorError
        from framework.knowledge.query_processors.hyde import _parse_passage

        with pytest.raises(QueryProcessorError, match="non-JSON"):
            _parse_passage(_fake_completion("plain text"), "q", "HyDE")

    def test_parse_raises_on_missing_key(self):
        from framework.knowledge.query_processors.base import QueryProcessorError
        from framework.knowledge.query_processors.hyde import _parse_passage

        with pytest.raises(QueryProcessorError, match="missing `passage`"):
            _parse_passage(_fake_completion(json.dumps({"wrong": "x"})), "q", "HyDE")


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


# ---------------------------------------------------------------------------
# Remaining sites: smoke checks that the response_format is the right shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "module_path, schema_name, required_keys",
    [
        (
            "framework.memory.sleep_time",
            "_MEMORY_OPERATION_SCHEMA",
            {"operations"},
        ),
        (
            "framework.knowledge.metadata_extractor",
            "_METADATA_ENRICHMENT_SCHEMA",
            {"summary", "topics"},
        ),
        (
            "app.endpoints.knowledge_bases.preview",
            "_KB_PREVIEW_SCHEMA",
            {
                "recommended_metadata_fields",
                "multi_vector_fields",
                "enrichment_helpful",
                "kb_description",
                "metadata_suggestions",
            },
        ),
    ],
)
def test_site_schema_shape(module_path: str, schema_name: str, required_keys: set[str]):
    """Every converted site exports a strict schema with the documented required keys."""
    import importlib

    module = importlib.import_module(module_path)
    schema = getattr(module, schema_name)
    assert schema["type"] == "json_schema"
    assert schema["json_schema"]["strict"] is True
    assert schema["json_schema"]["schema"]["additionalProperties"] is False
    assert set(schema["json_schema"]["schema"]["required"]) == required_keys


# ---------------------------------------------------------------------------
# Integration-style tests: end-to-end processor flow with a mocked LLM
# ---------------------------------------------------------------------------


class TestMultiQueryProcessorIntegration:
    """Drive MultiQueryProcessor.process_query end-to-end with a mocked LLM."""

    @pytest.mark.asyncio
    async def test_happy_path(self):
        from framework.knowledge.query_processors.multi_query import MultiQueryProcessor

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(
            return_value=_fake_completion(json.dumps({"queries": ["variant 1", "variant 2", "variant 3"]}))
        )
        processor = MultiQueryProcessor(llm_service=llm)
        result = await processor.process_query("original query")
        # include_original=True by default → original prepended.
        assert "original query" in result.queries
        assert "variant 1" in result.queries
        # Schema-enforced call
        kwargs = llm.create_chat_completion.await_args.kwargs
        assert kwargs["response_format"]["type"] == "json_schema"
        assert kwargs["response_format"]["json_schema"]["strict"] is True

    @pytest.mark.asyncio
    async def test_filters_duplicate_of_original(self):
        from framework.knowledge.query_processors.multi_query import MultiQueryProcessor

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(
            return_value=_fake_completion(json.dumps({"queries": ["original query", "variant"]}))
        )
        processor = MultiQueryProcessor(llm_service=llm)
        result = await processor.process_query("original query")
        # The original-as-variant dedupes; case-insensitive dedupe keeps one.
        lowered = [q.lower() for q in result.queries]
        assert lowered.count("original query") == 1

    @pytest.mark.asyncio
    async def test_raises_query_processor_error_on_bad_json(self):
        from framework.knowledge.query_processors.base import QueryProcessorError
        from framework.knowledge.query_processors.multi_query import MultiQueryProcessor

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(return_value=_fake_completion("not valid json at all"))
        processor = MultiQueryProcessor(llm_service=llm)
        with pytest.raises(QueryProcessorError):
            await processor.process_query("q")


class TestHyDEProcessorIntegration:
    @pytest.mark.asyncio
    async def test_happy_path(self):
        from framework.knowledge.query_processors.hyde import HyDEProcessor

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(
            return_value=_fake_completion(json.dumps({"passage": "A detailed hypothetical answer."}))
        )
        processor = HyDEProcessor(llm_service=llm)
        result = await processor.process_query("query")
        # Original first, then passage
        assert result.queries[0] == "query"
        assert result.queries[1] == "A detailed hypothetical answer."

    @pytest.mark.asyncio
    async def test_include_original_false(self):
        from framework.knowledge.query_processors.base import QueryProcessorConfig
        from framework.knowledge.query_processors.hyde import HyDEProcessor

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(return_value=_fake_completion(json.dumps({"passage": "passage"})))
        processor = HyDEProcessor(
            llm_service=llm,
            config=QueryProcessorConfig(enabled=True, parallel=True, priority=40, config={"include_original": False}),
        )
        result = await processor.process_query("q")
        assert result.queries == ["passage"]


class TestMetadataFilterOperators:
    """Regression guard: $in / $ne / $eq / $exists must not be misrouted
    through the range matcher (which rejects non-range operators).
    """

    def test_in_operator(self):
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin

        m = MetadataFilterMixin()
        assert m.matches_metadata_filters({"tag": "beta"}, {"tag": {"$in": ["alpha", "beta"]}}) is True
        assert m.matches_metadata_filters({"tag": "gamma"}, {"tag": {"$in": ["alpha", "beta"]}}) is False

    def test_nin_eq_ne_exists(self):
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin

        m = MetadataFilterMixin()
        assert m.matches_metadata_filters({"tag": "gamma"}, {"tag": {"$nin": ["alpha", "beta"]}}) is True
        assert m.matches_metadata_filters({"status": "ok"}, {"status": {"$eq": "ok"}}) is True
        assert m.matches_metadata_filters({"status": "ok"}, {"status": {"$ne": "bad"}}) is True
        assert m.matches_metadata_filters({"author": "alice"}, {"author": {"$exists": True}}) is True

    def test_compound_membership_conditions(self):
        """Multi-key membership conditions AND-join like range conditions do."""
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin

        m = MetadataFilterMixin()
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
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin

        m = MetadataFilterMixin()
        # Field absent → $exists:false matches
        assert m.matches_metadata_filters({"author": "alice"}, {"deleted_at": {"$exists": False}}) is True
        # Field present → $exists:false does NOT match
        assert m.matches_metadata_filters({"deleted_at": "2024-01-01"}, {"deleted_at": {"$exists": False}}) is False
        # Symmetric: $exists:true requires presence
        assert m.matches_metadata_filters({"author": "alice"}, {"deleted_at": {"$exists": True}}) is False

    def test_range_still_works(self):
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin

        m = MetadataFilterMixin()
        assert m.matches_metadata_filters({"score": 0.9}, {"score": {"$gte": 0.5}}) is True

    def test_mixed_range_and_membership_ops_ANDed(self):
        """$gte + $ne in the same condition: MongoDB semantics = both must match."""
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin

        m = MetadataFilterMixin()
        # score >= 5 AND score != 3
        assert m.matches_metadata_filters({"score": 7}, {"score": {"$gte": 5, "$ne": 3}}) is True
        # fails range constraint
        assert m.matches_metadata_filters({"score": 2}, {"score": {"$gte": 5, "$ne": 3}}) is False
        # fails membership constraint
        assert m.matches_metadata_filters({"score": 3}, {"score": {"$gte": 5, "$ne": 3}}) is False

    def test_unknown_operator_raises(self):
        from framework.knowledge.mixins.metadata_filtering import MetadataFilterMixin

        m = MetadataFilterMixin()
        with pytest.raises(ValueError, match="Unsupported operators"):
            m.matches_metadata_filters({"x": 1}, {"x": {"$foo": 1}})
