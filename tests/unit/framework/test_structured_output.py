"""Mocked-LLM unit tests for the strict json_schema refactor.

Covers every call site converted to `strict_json_schema` response_format:
  - MultiQueryProcessor / HyDEProcessor (framework.knowledge.query_processors)
  - sleep-time memory update (framework.memory.sleep_time)
  - doc enrichment (framework.knowledge.metadata_extractor)
  - llm_recommend endpoint (app.endpoints.llm)
  - KB preview suggestions (app.endpoints.knowledge_bases.preview)
  - enrichment processor dynamic schema (framework.knowledge.enrichment.processor)
  - deep_research helper + 5 phases (tools.research.deep_research)
  - account_summary / company_news / transcript_summary (tools.research, tools.meetings)
  - xplor_contracts pipeline dynamic schema (clients.xplor_contracts.pipeline)
  - labeling templates strictness (framework.prompts.labeling_templates)

These tests patch `create_chat_completion` to return a synthesised JSON
payload matching the schema and verify the downstream parsing +
integration behave correctly. No network calls, no real LLM.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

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

    def test_schema_is_strict(self):
        from framework.knowledge.query_processors.multi_query import _MULTI_QUERY_RESPONSE_FORMAT

        assert _MULTI_QUERY_RESPONSE_FORMAT["type"] == "json_schema"
        assert _MULTI_QUERY_RESPONSE_FORMAT["json_schema"]["strict"] is True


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
# Deep research: helper + 4 schemas
# ---------------------------------------------------------------------------


class TestDeepResearchSchemas:
    def test_all_schemas_are_strict(self):
        from tools.research.deep_research import (
            _GAP_ANALYSIS_SCHEMA,
            _PLANNING_SCHEMA,
            _QUALITY_ASSESSMENT_SCHEMA,
            _QUERIES_SCHEMA,
        )

        for schema in (_PLANNING_SCHEMA, _QUERIES_SCHEMA, _GAP_ANALYSIS_SCHEMA, _QUALITY_ASSESSMENT_SCHEMA):
            assert schema["type"] == "json_schema"
            assert schema["json_schema"]["strict"] is True
            assert schema["json_schema"]["schema"]["additionalProperties"] is False

    def test_llm_structured_json_returns_parsed_payload(self):
        from tools.research.deep_research import _QUERIES_SCHEMA, _llm_structured_json

        llm = SimpleNamespace(
            create_chat_completion=AsyncMock(return_value=_fake_completion(json.dumps({"queries": ["a", "b"]})))
        )
        import asyncio

        got = asyncio.run(
            _llm_structured_json(
                llm,
                "prompt",
                {"model": "openai/gpt-5.4", "temperature": 0.3},
                _QUERIES_SCHEMA,
            )
        )
        assert got == {"queries": ["a", "b"]}
        llm.create_chat_completion.assert_awaited_once()
        kwargs = llm.create_chat_completion.await_args.kwargs
        assert kwargs["response_format"] is _QUERIES_SCHEMA
        assert kwargs["stream"] is False

    def test_llm_structured_json_raises_on_empty_content(self):
        from tools.research.deep_research import _QUERIES_SCHEMA, _llm_structured_json

        llm = SimpleNamespace(create_chat_completion=AsyncMock(return_value=_fake_completion("")))
        import asyncio

        with pytest.raises(ValueError, match="Empty LLM response"):
            asyncio.run(
                _llm_structured_json(
                    llm,
                    "prompt",
                    {"model": "openai/gpt-5.4"},
                    _QUERIES_SCHEMA,
                )
            )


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
# xplor_contracts: dynamic extraction schema
# ---------------------------------------------------------------------------


class TestXplorContractsSchemas:
    def test_classification_schema_strict(self):
        from clients.xplor_contracts.pipeline import _CLASSIFICATION_SCHEMA

        assert _CLASSIFICATION_SCHEMA["json_schema"]["strict"] is True
        props = _CLASSIFICATION_SCHEMA["json_schema"]["schema"]["properties"]
        assert props["label"]["enum"] == ["zingfit", "agreement"]
        assert props["confidence"]["minimum"] == 0
        assert props["confidence"]["maximum"] == 1

    def test_field_property_schema_boolean(self):
        from clients.xplor_contracts.field_specs import FieldSpec
        from clients.xplor_contracts.pipeline import _field_property_schema

        # Native boolean (no allowed_values) → json "boolean"
        native = FieldSpec(name="is_active", csv_column="Active", type="boolean", extract_prompt="Active?")
        assert _field_property_schema(native)["properties"]["value"] == {"type": "boolean"}

        # Boolean with allowed_values (Yes/No) stays a string-enum so CSV
        # output preserves human labels rather than "True"/"False".
        yes_no = FieldSpec(
            name="signed",
            csv_column="Signed",
            type="boolean",
            extract_prompt="Signed?",
            allowed_values=["Yes", "No"],
        )
        assert _field_property_schema(yes_no)["properties"]["value"] == {
            "type": "string",
            "enum": ["Yes", "No"],
        }

    def test_field_property_schema_nullable_optional(self):
        from clients.xplor_contracts.field_specs import FieldSpec
        from clients.xplor_contracts.pipeline import _field_property_schema

        # Optional integer — LLM gets an explicit "unknown" path via null.
        spec = FieldSpec(
            name="count",
            csv_column="Count",
            type="integer",
            extract_prompt="Count?",
            required=False,
        )
        value = _field_property_schema(spec)["properties"]["value"]
        assert value["type"] == ["integer", "null"]

    def test_field_property_schema_integer_currency_percentage(self):
        from clients.xplor_contracts.field_specs import FieldSpec
        from clients.xplor_contracts.pipeline import _field_property_schema

        for spec_type, expected in (
            ("integer", {"type": "integer"}),
            ("currency", {"type": "number"}),
            ("percentage", {"type": "number"}),
        ):
            spec = FieldSpec(name="x", csv_column="X", type=spec_type, extract_prompt="p")
            got = _field_property_schema(spec)
            assert got["properties"]["value"] == expected

    def test_field_property_schema_category_single_and_multi(self):
        from clients.xplor_contracts.field_specs import FieldSpec
        from clients.xplor_contracts.pipeline import _field_property_schema

        single = FieldSpec(
            name="status",
            csv_column="Status",
            type="category",
            extract_prompt="p",
            allowed_values=["active", "draft"],
        )
        got = _field_property_schema(single)["properties"]["value"]
        assert got == {"type": "string", "enum": ["active", "draft"]}

        multi = FieldSpec(
            name="tags",
            csv_column="Tags",
            type="category",
            extract_prompt="p",
            allowed_values=["t1", "t2"],
            multi_select=True,
        )
        got = _field_property_schema(multi)["properties"]["value"]
        assert got == {
            "type": "array",
            "items": {"type": "string", "enum": ["t1", "t2"]},
        }

    def test_build_extraction_schema_covers_all_fields(self):
        from clients.xplor_contracts.field_specs import AGREEMENT_FIELDS
        from clients.xplor_contracts.pipeline import _EXTRACTION_SCHEMA

        props = _EXTRACTION_SCHEMA["json_schema"]["schema"]["properties"]
        required = _EXTRACTION_SCHEMA["json_schema"]["schema"]["required"]
        assert set(props.keys()) == {spec.name for spec in AGREEMENT_FIELDS}
        # Strict mode requires every declared property to be in `required`.
        assert set(required) == set(props.keys())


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


class TestAccountRecommendationsSchemaShape:
    """Regression guard: recommendations must be OBJECTS, not strings.

    The generator's system prompt + downstream UI both expect
    `{title, description, type, ...}` objects.
    """

    def test_recommendations_are_objects_with_typed_fields(self):
        from tools.research.account_research._contracts import RECOMMENDATION_TYPES
        from tools.research.account_research.account_recommendations import _RECOMMENDATIONS_SCHEMA

        schema = _RECOMMENDATIONS_SCHEMA["json_schema"]["schema"]
        recs = schema["properties"]["recommendations"]
        assert recs["type"] == "array"
        item = recs["items"]
        assert item["type"] == "object"
        assert item["additionalProperties"] is False
        # Required keys must cover everything the renderer reads.
        assert set(item["required"]) == {
            "title",
            "description",
            "type",
            "customType",
            "proposedAction",
        }
        assert item["properties"]["type"]["enum"] == RECOMMENDATION_TYPES


class TestCompanyNewsSchemaShape:
    """Regression guard: source fields must match UI expectations."""

    def test_sources_use_published_date_not_date(self):
        from tools.research.account_research.company_news import _COMPANY_NEWS_SCHEMA

        schema = _COMPANY_NEWS_SCHEMA["json_schema"]["schema"]
        source = schema["properties"]["sources"]["items"]
        assert set(source["required"]) == {"title", "url", "snippet", "published_date"}
        assert source["additionalProperties"] is False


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
        (
            "tools.research.account_research.account_summary",
            "_ACCOUNT_SUMMARY_SCHEMA",
            {"summary"},
        ),
        (
            "tools.research.account_research.account_recommendations",
            "_RECOMMENDATIONS_SCHEMA",
            {"recommendations"},
        ),
        (
            "tools.research.account_research.company_news",
            "_COMPANY_NEWS_SCHEMA",
            {"summary", "sources"},
        ),
        (
            "tools.meetings.transcript_summary",
            "_TRANSCRIPT_SUMMARY_SCHEMA",
            {"summary", "action_items", "risks"},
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


class TestDeepResearchInitialQueriesFallback:
    """Regression guard: first-iteration LLM hiccups shouldn't fail the run."""

    @pytest.mark.asyncio
    async def test_falls_back_to_original_on_llm_failure(self):
        from tools.research.deep_research import _generate_initial_queries

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(side_effect=RuntimeError("provider down"))
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _generate_initial_queries(llm, "research topic")
        assert got == ["research topic"]

    @pytest.mark.asyncio
    async def test_falls_back_on_bad_json(self):
        from tools.research.deep_research import _generate_initial_queries

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(return_value=_fake_completion("not json"))
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _generate_initial_queries(llm, "research topic")
        assert got == ["research topic"]

    @pytest.mark.asyncio
    async def test_strips_blank_and_duplicate_queries(self):
        from tools.research.deep_research import _generate_initial_queries

        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(
            return_value=_fake_completion(json.dumps({"queries": [" q1 ", "", "q1", "q2"]}))
        )
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _generate_initial_queries(llm, "research topic")
        assert got == ["q1", "q2"]


class TestLLMStructuredJsonIntegration:
    """End-to-end of the deep_research helper + each phase schema."""

    def _patch_llm(self, payload: dict[str, Any]) -> AsyncMock:
        llm = AsyncMock()
        llm.create_chat_completion = AsyncMock(return_value=_fake_completion(json.dumps(payload)))
        return llm

    @pytest.mark.asyncio
    async def test_planning_phase_returns_parsed_dict(self):
        from tools.research.deep_research import _planning_phase

        expected = {
            "search_strategies": ["a", "b"],
            "information_areas": ["x"],
            "priority_sources": ["web"],
            "methodology_notes": "note",
        }
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _planning_phase(self._patch_llm(expected), "research q")
        assert got == expected

    @pytest.mark.asyncio
    async def test_initial_queries_returns_list(self):
        from tools.research.deep_research import _generate_initial_queries

        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _generate_initial_queries(self._patch_llm({"queries": ["q1", "q2"]}), "topic")
        assert got == ["q1", "q2"]

    @pytest.mark.asyncio
    async def test_initial_queries_falls_back_when_empty(self):
        from tools.research.deep_research import _generate_initial_queries

        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _generate_initial_queries(self._patch_llm({"queries": []}), "fallback topic")
        assert got == ["fallback topic"]

    @pytest.mark.asyncio
    async def test_structured_json_rejects_non_object_payload(self):
        from tools.research.deep_research import _PLANNING_SCHEMA, _llm_structured_json

        with (
            patch("tools.research.deep_research.get_tenant_id", return_value="t"),
            pytest.raises(ValueError, match="JSON object"),
        ):
            await _llm_structured_json(
                self._patch_llm(["not", "an", "object"]),
                "topic",
                {"model": "test-model"},
                _PLANNING_SCHEMA,
            )

    @pytest.mark.asyncio
    async def test_gap_analysis_returns_dict(self):
        from tools.research.deep_research import ResearchState, _gap_analysis_phase

        state = ResearchState(query="q")
        payload = {
            "knowledge_gaps": ["g1"],
            "quality_score": 0.7,
            "assessment_notes": "note",
        }
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _gap_analysis_phase(self._patch_llm(payload), state, "q")
        assert got == payload

    @pytest.mark.asyncio
    async def test_gap_analysis_falls_back_on_invalid_model_score(self):
        from tools.research.deep_research import ResearchState, _gap_analysis_phase

        state = ResearchState(query="q")
        state.all_findings = [{"summary": "finding"} for _ in range(3)]
        payload = {
            "knowledge_gaps": [],
            "quality_score": 85,
            "assessment_notes": "note",
        }
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _gap_analysis_phase(self._patch_llm(payload), state, "q")
        assert got["quality_score"] == pytest.approx(0.3)
        assert got["knowledge_gaps"] == ["Additional research needed"]

    @pytest.mark.asyncio
    async def test_quality_assessment_returns_dict(self):
        from tools.research.deep_research import ResearchState, _quality_assessment_phase

        state = ResearchState(query="q")
        payload = {
            "quality_score": 0.9,
            "coverage_score": 0.9,
            "depth_score": 0.85,
            "reliability_score": 0.9,
            "is_complete": True,
            "assessment_reasoning": "solid",
        }
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _quality_assessment_phase(self._patch_llm(payload), state, "q", 0.8)
        assert got == payload

    @pytest.mark.asyncio
    async def test_quality_assessment_falls_back_on_invalid_score_fields(self):
        from tools.research.deep_research import ResearchState, _quality_assessment_phase

        state = ResearchState(query="q")
        state.current_quality_score = 0.7
        payload = {
            "quality_score": 2,
            "coverage_score": -1,
            "depth_score": 0.5,
            "reliability_score": 4,
            "is_complete": True,
            "assessment_reasoning": "solid",
        }
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _quality_assessment_phase(self._patch_llm(payload), state, "q", 0.8)
        assert got["quality_score"] == 0.6
        assert got["coverage_score"] == 0.6
        assert got["depth_score"] == 0.6
        assert got["reliability_score"] == 0.6
        assert got["is_complete"] is False

    @pytest.mark.asyncio
    async def test_quality_assessment_does_not_complete_below_threshold(self):
        from tools.research.deep_research import ResearchState, _quality_assessment_phase

        state = ResearchState(query="q")
        payload = {
            "quality_score": 0.7,
            "coverage_score": 1,
            "depth_score": 1,
            "reliability_score": 1,
            "is_complete": True,
            "assessment_reasoning": "solid",
        }
        with patch("tools.research.deep_research.get_tenant_id", return_value="t"):
            got = await _quality_assessment_phase(self._patch_llm(payload), state, "q", 0.8)
        assert got["quality_score"] == 0.7
        assert got["is_complete"] is False
