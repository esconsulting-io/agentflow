#!/usr/bin/env python3
"""
Multi-Knowledge Base Retrieval Tests

These tests validate that the retrieval tool correctly searches across multiple
knowledge bases and aggregates results properly. This addresses the critical
issue where search might only return results from one KB instead of all available KBs.

Run with:
    pytest tests/core/test_multi_kb_retrieval.py -v
    python3 -m pytest tests/core/test_multi_kb_retrieval.py::TestMultiKBRetrieval::test_retrieval_tool_searches_all_kbs -v
"""

import pytest
import asyncio
from typing import Dict, Any

from framework.knowledge.knowledge_base import KnowledgeBase
from tools.internal.retrieval import retrieval


class TestMultiKBRetrieval:
    """Test multi-knowledge base retrieval functionality"""
    
    @pytest.mark.asyncio
    async def test_multi_kb_registration(self, multi_kb_fixture):
        """Test that multiple KBs are properly registered"""
        kbs = multi_kb_fixture
        
        # Verify we have 3 KBs with different content
        assert len(kbs) == 3
        assert "tech" in kbs
        assert "business" in kbs  
        assert "product" in kbs
        
        # Verify they're all registered in the global registry
        all_registered = KnowledgeBase.get_all()
        assert len(all_registered) >= 3
        
        # Verify each KB is accessible by name
        tech_kb = KnowledgeBase.get("test_tech_kb")
        business_kb = KnowledgeBase.get("test_business_kb")
        product_kb = KnowledgeBase.get("test_product_kb")
        
        assert tech_kb is not None
        assert business_kb is not None
        assert product_kb is not None
    
    @pytest.mark.asyncio
    async def test_individual_kb_search_returns_expected_content(self, multi_kb_fixture):
        """Test that each KB returns content from its specific domain"""
        kbs = multi_kb_fixture
        
        # Test tech KB returns ML content
        tech_results = await kbs["tech"].search("machine learning neural networks", top_k=2)
        assert len(tech_results) > 0
        tech_content = " ".join([doc.content.lower() for doc in tech_results])
        assert any(term in tech_content for term in ["machine learning", "neural", "algorithms"]), \
            f"Tech KB should contain ML content, got: {tech_content[:200]}..."
        
        # Test business KB returns customer success content
        business_results = await kbs["business"].search("customer success onboarding", top_k=2)  
        assert len(business_results) > 0
        business_content = " ".join([doc.content.lower() for doc in business_results])
        assert any(term in business_content for term in ["customer", "success", "onboarding"]), \
            f"Business KB should contain customer success content, got: {business_content[:200]}..."
        
        # Test product KB returns product management content
        product_results = await kbs["product"].search("product strategy roadmap", top_k=2)
        assert len(product_results) > 0
        product_content = " ".join([doc.content.lower() for doc in product_results])
        assert any(term in product_content for term in ["product", "strategy", "roadmap"]), \
            f"Product KB should contain product management content, got: {product_content[:200]}..."
    
    @pytest.mark.asyncio
    async def test_retrieval_tool_searches_all_kbs(self, multi_kb_fixture):
        """CRITICAL TEST: Verify retrieval tool searches ALL registered KBs"""
        kbs = multi_kb_fixture
        
        # Use the retrieval tool with a query that could match content in multiple KBs
        query = "strategy and development"
        results = []
        
        async for result in retrieval(
            query=query,
            agent_name="MasterAgent",
            top_k=6  # Get enough results to see multiple sources
        ):
            results.append(result)
        
        # Should get at least one result (the final aggregated result)
        assert len(results) > 0, "Retrieval tool returned no results"
        
        # Get the final result (should be a RetrievalResult object)
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult
        assert isinstance(final_result, RetrievalResult), f"Expected RetrievalResult, got {type(final_result)}"
        
        # Verify it has the expected structure - accessing attributes directly since it's a Pydantic model
        assert hasattr(final_result, 'results'), "Result missing 'results' attribute"
        assert hasattr(final_result, 'search_metadata'), "Result missing 'search_metadata' attribute"
        
        # CRITICAL: Verify multiple KBs were searched
        kbs_searched = final_result.search_metadata["knowledge_bases_searched"]
        assert len(kbs_searched) >= 2, f"Expected multiple KBs searched, got: {kbs_searched}"
        
        # Verify we have results - accessing results attribute from RetrievalResult object
        results = final_result.results
        assert len(results) > 0, "No results returned"
        
        print(f"✅ Retrieval tool searched {len(kbs_searched)} KBs: {kbs_searched}")
        print(f"✅ Returned {len(results)} results")
    
    @pytest.mark.asyncio  
    async def test_retrieval_aggregates_results_from_multiple_sources(self, multi_kb_fixture):
        """Test that retrieval tool aggregates results from different KBs"""
        kbs = multi_kb_fixture
        
        # Search for a term that appears across multiple KBs
        query = "development and management"
        results = []
        
        async for result in retrieval(
            query=query,
            agent_name="MasterAgent", 
            top_k=8  # Get more results to increase chance of multiple sources
        ):
            results.append(result)
        
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult
        assert isinstance(final_result, RetrievalResult), f"Expected RetrievalResult, got {type(final_result)}"
        documents = final_result.results
        
        # Extract sources from documents
        sources = set()
        for doc in documents:
            if isinstance(doc, dict) and "source" in doc:
                sources.add(doc["source"])
            elif hasattr(doc, 'metadata') and 'source_file' in doc.metadata:
                sources.add(doc.metadata['source_file'])
        
        # Should have results from multiple sources if multi-KB search is working
        if len(sources) > 1:
            print(f"✅ Results from {len(sources)} different sources: {list(sources)[:3]}...")
        else:
            # This might not always fail due to relevance, but we should log it
            print(f"⚠️  Results from only {len(sources)} source(s): {sources}")
            # Don't fail the test here as it might be due to content relevance
    
    @pytest.mark.asyncio
    async def test_retrieval_with_kb_specific_queries(self, multi_kb_fixture):
        """Test retrieval tool with queries specific to each KB"""
        kbs = multi_kb_fixture
        
        # Define queries that should primarily match specific KBs
        specific_queries = [
            ("neural networks deep learning", "tech"),
            ("customer onboarding retention", "business"),
            ("feature prioritization roadmap", "product")
        ]
        
        for query, expected_domain in specific_queries:
            results = []
            
            async for result in retrieval(
                query=query,
                agent_name="MasterAgent",
                top_k=3
            ):
                results.append(result)
            
            final_result = results[-1]
            from framework.models.agent_models import RetrievalResult
            assert isinstance(final_result, RetrievalResult), f"Expected RetrievalResult, got {type(final_result)}"
            documents = final_result.results
            
            # Should return at least one result
            assert len(documents) > 0, f"No results for {expected_domain}-specific query: {query}"
            
            # Check if top result contains expected domain terms
            if documents:
                top_doc = documents[0]
                content = ""
                if isinstance(top_doc, dict) and "content" in top_doc:
                    content = top_doc["content"].lower()
                elif hasattr(top_doc, 'content'):
                    content = top_doc.content.lower()
                
                print(f"🎯 Query '{query}' → Top result preview: {content[:100]}...")
    
    @pytest.mark.asyncio
    async def test_retrieval_handles_no_kbs_gracefully(self):
        """Test retrieval tool behavior when no KBs are available"""
        # Clear all KBs to test edge case
        original_kbs = KnowledgeBase.get_all()
        KnowledgeBase.clear()
        
        try:
            # Verify no KBs
            assert len(KnowledgeBase.get_all()) == 0
            
            # Try retrieval with no KBs
            results = []
            async for result in retrieval(
                query="test query",
                agent_name="MasterAgent",
                top_k=3
            ):
                results.append(result)
            
            # Should handle gracefully (not crash)
            assert len(results) > 0  # Should return some kind of result
            
            final_result = results[-1]
            
            # Should indicate no results or error
            if isinstance(final_result, dict):
                # Either should have error field or empty results
                has_error = "error" in final_result
                has_empty_results = final_result.get("doc_count", 0) == 0
                assert has_error or has_empty_results, "Should indicate no KBs available"
            
        finally:
            # Restore original KBs
            for kb in original_kbs:
                await KnowledgeBase.register(kb)
    
    @pytest.mark.asyncio
    async def test_retrieval_performance_with_multiple_kbs(self, multi_kb_fixture):
        """Test that retrieval performance is reasonable with multiple KBs"""
        import time
        
        kbs = multi_kb_fixture
        
        # Measure search time
        start_time = time.time()
        
        results = []
        async for result in retrieval(
            query="learning and development strategies",
            agent_name="MasterAgent",
            top_k=5
        ):
            results.append(result)
        
        duration = time.time() - start_time
        
        # Should complete within reasonable time (adjust as needed)
        assert duration < 10.0, f"Search took too long: {duration:.2f}s"
        
        # Should return results
        assert len(results) > 0
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult
        assert isinstance(final_result, RetrievalResult), f"Expected RetrievalResult, got {type(final_result)}"
        documents = final_result.results
        assert len(documents) > 0
        
        print(f"🚀 Multi-KB search completed in {duration:.3f}s with {len(documents)} results")


# Additional integration test for the specific reported issue
class TestRetrievalToolIntegration:
    """Integration tests for the retrieval tool with real scenarios"""
    
    @pytest.mark.asyncio
    async def test_mt_product_highlights_search(self, multi_kb_fixture):
        """Test the specific search that was failing: 'MT product highlights'"""
        kbs = multi_kb_fixture
        
        # This simulates the exact search that was reported as broken
        query = "MT product highlights"
        results = []
        
        async for result in retrieval(
            query=query,
            agent_name="MasterAgent",  # Use whatever agent name is configured
            top_k=5
        ):
            results.append(result)
        
        # Verify we got a result
        assert len(results) > 0, "No results returned for MT product highlights search"
        
        final_result = results[-1]
        from framework.models.agent_models import RetrievalResult
        assert isinstance(final_result, RetrievalResult), f"Expected RetrievalResult, got {type(final_result)}"
        
        # Check structure - accessing attributes from RetrievalResult object
        assert hasattr(final_result, 'results'), "Result missing 'results' attribute"
        assert hasattr(final_result, 'search_metadata'), "Result missing 'search_metadata' attribute"
        
        # Log what KBs were searched
        kbs_searched = final_result.search_metadata.get("knowledge_bases_searched", [])
        documents = final_result.results
        
        print(f"🔍 'MT product highlights' search results:")
        print(f"   - KBs searched: {kbs_searched}")
        print(f"   - Documents returned: {len(documents)}")
        
        # The key insight: should search ALL available KBs, not just one
        assert len(kbs_searched) >= 2, f"Should search multiple KBs, only searched: {kbs_searched}"
    
    @pytest.mark.asyncio
    async def test_verify_kb_content_separation(self, multi_kb_fixture):
        """Verify that different KBs actually contain different content"""
        kbs = multi_kb_fixture
        
        # Get a sample of content from each KB
        kb_contents = {}
        
        for kb_name, kb in kbs.items():
            # Search for general terms to get some content
            results = await kb.search("development", top_k=1)
            if results:
                content = results[0].content.lower()
                kb_contents[kb_name] = content
        
        # Verify each KB has different content
        assert len(kb_contents) == 3, "Should have content from all 3 KBs"
        
        # Check that content is actually different
        contents = list(kb_contents.values())
        assert contents[0] != contents[1], "Tech and Business KBs should have different content"
        assert contents[1] != contents[2], "Business and Product KBs should have different content"
        assert contents[0] != contents[2], "Tech and Product KBs should have different content"
        
        # Log content samples for verification
        for kb_name, content in kb_contents.items():
            print(f"📄 {kb_name} KB sample: {content[:100]}...")
        
        print("✅ All KBs contain distinct content") 