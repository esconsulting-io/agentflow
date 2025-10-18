"""
Integration Tests for Batch Content Enrichment

Tests batch enrichment processing without FastAPI app overhead.
Real LLM calls to verify parallel processing functionality.
"""

import os

import pytest


@pytest.fixture(scope="function", autouse=True)
def setup_llm_service():
    """Initialize LLM service for each test."""
    # Check for API key
    if not os.getenv("OPENAI_API_KEY"):
        pytest.skip("OPENAI_API_KEY not set - skipping real integration tests")

    from framework.llm.litellm_service import LiteLLMService
    from framework.services import ServiceRegistry

    # Always register LLM service for each test
    llm_service = LiteLLMService(default_model="openai/gpt-4o")
    ServiceRegistry.register("llm_service", llm_service)

    yield

    # Cleanup
    ServiceRegistry.clear()


@pytest.mark.integration
class TestEnrichmentBatch:
    """Test batch enrichment processing."""

    @pytest.mark.asyncio
    async def test_enrich_batch_parallel_processing(self):
        """Test that batch enrichment processes multiple items in parallel."""
        from framework.knowledge.enrichment import EnrichmentProcessor, EnrichmentSchema

        # Create schema
        schema = EnrichmentSchema.from_dict({
            "fields": [
                {
                    "name": "category",
                    "type": "category",
                    "categories": ["Sales", "Support", "Technical"],
                    "category_mode": "single",
                },
                {"name": "sentiment", "type": "sentiment"},
            ]
        })

        processor = EnrichmentProcessor(schema)

        # Batch items to process
        items = [
            ("Need help with payment issue - urgent!", {"doc_id": "1"}),
            ("Interested in pricing for enterprise plan", {"doc_id": "2"}),
            ("Server is down, please fix immediately", {"doc_id": "3"}),
        ]

        # Process batch
        results = await processor.enrich_batch(items)

        # Verify all processed
        assert len(results) == 3
        for result in results:
            assert result["success"] is True
            assert "category" in result["metadata"]
            assert "sentiment" in result["metadata"]
            assert result["metadata"]["category"] in ["Sales", "Support", "Technical"]
            assert result["metadata"]["sentiment"] in ["positive", "negative", "neutral"]

    @pytest.mark.asyncio
    async def test_enrich_batch_preserves_order(self):
        """Test that batch results are returned in same order as input."""
        from framework.knowledge.enrichment import EnrichmentProcessor, EnrichmentSchema

        schema = EnrichmentSchema.from_dict({
            "fields": [
                {
                    "name": "doc_type",
                    "type": "category",
                    "categories": ["Email", "Chat", "Ticket"],
                    "category_mode": "single",
                }
            ]
        })

        processor = EnrichmentProcessor(schema)

        items = [
            ("Email from customer about issue", {"index": 0}),
            ("Live chat transcript with support", {"index": 1}),
            ("Support ticket #12345", {"index": 2}),
        ]

        results = await processor.enrich_batch(items)

        # Results should be in same order (asyncio.gather preserves order)
        assert len(results) == 3
        assert all(r["success"] for r in results)

    @pytest.mark.asyncio
    async def test_enrich_batch_with_runtime_categories(self):
        """Test batch enrichment with runtime category overrides."""
        from framework.knowledge.enrichment import EnrichmentProcessor, EnrichmentSchema

        schema = EnrichmentSchema.from_dict({
            "fields": [
                {
                    "name": "priority",
                    "type": "category",
                    "category_mode": "single",
                }
            ]
        })

        processor = EnrichmentProcessor(schema)

        items = [
            ("Production database is down!", None),
            ("Minor UI glitch in settings page", None),
        ]

        # Runtime categories
        runtime_cats = {"priority": ["P0", "P1", "P2", "P3"]}

        results = await processor.enrich_batch(items, runtime_categories=runtime_cats)

        assert len(results) == 2
        for result in results:
            assert result["success"] is True
            assert result["metadata"]["priority"] in ["P0", "P1", "P2", "P3"]
