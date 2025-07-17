#!/usr/bin/env python3
"""
Multi-Knowledge Base Search Tests

These tests specifically validate that:
1. Multiple knowledge bases can be registered and managed simultaneously
2. The retrieval tool searches across ALL registered knowledge bases
3. Results from multiple KBs are properly aggregated and ranked
4. Different content in different KBs produces appropriate search results
5. Edge cases and error scenarios are handled correctly

This addresses the critical issue where search might only return results from one KB
instead of searching across all available knowledge bases.

Usage:
    python test_multi_kb_search.py [--verbose] [--log-file PATH]
"""

import sys
import os
import asyncio
import time
import argparse
import logging
from pathlib import Path
from typing import List, Dict, Any, Optional

# Add agentflow root to path
current_dir = Path(__file__).parent
agentflow_root = current_dir
while agentflow_root.name != 'agentflow' and agentflow_root.parent != agentflow_root:
    agentflow_root = agentflow_root.parent
sys.path.append(str(agentflow_root))

# Import knowledge base and retrieval components
from framework.knowledge.knowledge_base import KnowledgeBase, SearchType, Document
from tools.internal.retrieval import retrieval

class MultiKBTestResults:
    """Track multi-KB test results with detailed logging"""
    
    def __init__(self, logger: logging.Logger):
        self.passed = 0
        self.failed = 0
        self.errors = []
        self.start_time = time.time()
        self.current_section = ""
        self.logger = logger
        self.search_timings = []
    
    def start_section(self, section_name: str):
        """Start a new test section"""
        self.current_section = section_name
        self.logger.info(f"\n{'='*60}")
        self.logger.info(f"🧪 {section_name}")
        self.logger.info(f"{'='*60}")
    
    def test_passed(self, test_name: str):
        """Record a passed test"""
        self.passed += 1
        self.logger.info(f"✅ {test_name}")
    
    def test_failed(self, test_name: str, error: str):
        """Record a failed test"""
        self.failed += 1
        self.errors.append(f"{self.current_section} - {test_name}: {error}")
        self.logger.error(f"❌ {test_name}: {error}")
    
    def record_search_timing(self, operation: str, duration: float):
        """Record search operation timing"""
        self.search_timings.append((operation, duration))
        self.logger.debug(f"⏱️  {operation}: {duration:.3f}s")
    
    def summary(self) -> bool:
        """Display test summary and return success status"""
        total_time = time.time() - self.start_time
        total_tests = self.passed + self.failed
        
        self.logger.info(f"\n{'='*60}")
        self.logger.info(f"🏁 MULTI-KB SEARCH TEST SUMMARY")
        self.logger.info(f"{'='*60}")
        self.logger.info(f"📊 Results: {self.passed}/{total_tests} tests passed")
        self.logger.info(f"⏱️  Total time: {total_time:.2f} seconds")
        
        if self.search_timings:
            self.logger.info(f"\n📈 Search Performance:")
            for operation, duration in self.search_timings:
                self.logger.info(f"   {operation}: {duration:.3f}s")
        
        if self.errors:
            self.logger.error(f"\n💥 Failed Tests:")
            for error in self.errors:
                self.logger.error(f"   {error}")
        
        success = self.failed == 0
        if success:
            self.logger.info(f"\n🎉 ALL MULTI-KB SEARCH TESTS PASSED!")
        else:
            self.logger.error(f"\n💀 {self.failed} MULTI-KB SEARCH TESTS FAILED!")
        
        return success

def get_sample_file_paths() -> List[str]:
    """Get paths to sample files for testing"""
    test_files_dir = Path(__file__).parent.parent / "fixtures" / "sample_documents"
    
    if not test_files_dir.exists():
        return []
    
    sample_files = ["sample1.txt", "sample2.md", "sample3.txt"]
    file_paths = []
    
    for filename in sample_files:
        file_path = test_files_dir / filename
        if file_path.exists():
            file_paths.append(str(file_path))
    
    return file_paths

def create_test_content_files() -> Dict[str, str]:
    """Create temporary test files with distinct content for different KBs"""
    test_dir = Path(__file__).parent.parent / "fixtures"
    test_dir.mkdir(exist_ok=True)
    
    # Create distinct content for each KB to test multi-KB search
    test_files = {}
    
    # Technology KB content
    tech_content = """
    Artificial Intelligence and Machine Learning Guide
    
    Machine learning is a subset of artificial intelligence that enables computers to learn and improve from experience without being explicitly programmed. Key concepts include:
    
    - Supervised Learning: Training models with labeled data
    - Unsupervised Learning: Finding patterns in unlabeled data  
    - Deep Learning: Neural networks with multiple layers
    - Natural Language Processing: AI for understanding text
    - Computer Vision: AI for understanding images
    
    Popular algorithms include:
    - Linear Regression for prediction
    - Decision Trees for classification
    - Neural Networks for complex patterns
    - Support Vector Machines for classification
    """
    
    # Business KB content
    business_content = """
    Business Operations and Customer Success Guide
    
    Customer success is a business methodology focused on helping customers achieve their desired outcomes while using your product or service. Key principles include:
    
    - Onboarding: Guiding new customers to initial value
    - Adoption: Ensuring customers use key features
    - Retention: Keeping customers engaged long-term
    - Expansion: Growing revenue from existing customers
    - Advocacy: Turning customers into promoters
    
    Best practices include:
    - Regular health score monitoring
    - Proactive outreach and support
    - Data-driven decision making
    - Cross-functional collaboration
    """
    
    # Product KB content
    product_content = """
    Product Development and Management Guide
    
    Product management is the practice of strategically driving the development, market launch, and continuous support of a product. Core responsibilities include:
    
    - Market Research: Understanding customer needs
    - Product Strategy: Defining vision and roadmap
    - Feature Prioritization: Deciding what to build next
    - Cross-team Coordination: Working with engineering and design
    - Performance Monitoring: Tracking success metrics
    
    Key methodologies include:
    - Agile development for iterative improvement
    - User story mapping for requirement gathering
    - A/B testing for feature validation
    - Customer feedback loops for continuous improvement
    """
    
    # Write test files
    tech_file = test_dir / "tech_kb_content.txt"
    business_file = test_dir / "business_kb_content.txt"
    product_file = test_dir / "product_kb_content.txt"
    
    tech_file.write_text(tech_content)
    business_file.write_text(business_content)
    product_file.write_text(product_content)
    
    test_files = {
        "tech": str(tech_file),
        "business": str(business_file),
        "product": str(product_file)
    }
    
    return test_files

def cleanup_test_kbs(logger: logging.Logger):
    """Clean up test knowledge bases"""
    try:
        KnowledgeBase.clear()
        logger.debug("🧹 Cleaned up test knowledge bases")
    except Exception as e:
        logger.warning(f"⚠️  Cleanup warning: {e}")

def cleanup_test_files(test_files: Dict[str, str], logger: logging.Logger):
    """Clean up temporary test files"""
    try:
        for file_path in test_files.values():
            Path(file_path).unlink(missing_ok=True)
        logger.debug("🧹 Cleaned up test files")
    except Exception as e:
        logger.warning(f"⚠️  File cleanup warning: {e}")

async def measure_search_time(operation: str, search_func, *args, **kwargs):
    """Measure search operation time"""
    start_time = time.time()
    result = await search_func(*args, **kwargs)
    duration = time.time() - start_time
    return result, duration

async def test_multi_kb_creation_and_registration(results: MultiKBTestResults, test_files: Dict[str, str]):
    """Test creating and registering multiple knowledge bases"""
    results.start_section("1. Multi-KB Creation and Registration")
    
    cleanup_test_kbs(results.logger)
    
    # Test 1.1: Create multiple KBs with different content
    try:
        tech_kb = KnowledgeBase(
            name="tech_knowledge",
            description="Technology and AI knowledge base",
            source_paths=[test_files["tech"]],
            search_type="semantic",
            top_k=5,
            similarity_threshold=0.3,
            tags=["technology", "ai", "ml"]
        )
        
        business_kb = KnowledgeBase(
            name="business_knowledge", 
            description="Business and customer success knowledge base",
            source_paths=[test_files["business"]],
            search_type="hybrid",
            top_k=5,
            similarity_threshold=0.3,
            tags=["business", "customer", "success"]
        )
        
        product_kb = KnowledgeBase(
            name="product_knowledge",
            description="Product management knowledge base", 
            source_paths=[test_files["product"]],
            search_type="keyword",
            top_k=5,
            similarity_threshold=0.3,
            tags=["product", "management", "development"]
        )
        
        results.test_passed("Multiple KB creation with different content")
        
    except Exception as e:
        results.test_failed("Multiple KB creation", str(e))
        return None, None, None
    
    # Test 1.2: Initialize all KBs
    try:
        await tech_kb.initialize()
        await business_kb.initialize()
        await product_kb.initialize()
        
        assert tech_kb._initialized == True
        assert business_kb._initialized == True
        assert product_kb._initialized == True
        
        results.test_passed("Multiple KB initialization")
        
    except Exception as e:
        results.test_failed("Multiple KB initialization", str(e))
        return None, None, None
    
    # Test 1.3: Register all KBs
    try:
        await KnowledgeBase.register(tech_kb)
        await KnowledgeBase.register(business_kb)
        await KnowledgeBase.register(product_kb)
        
        # Verify registration
        registered_kbs = KnowledgeBase.get_all()
        assert len(registered_kbs) == 3
        
        kb_names = [kb.name for kb in registered_kbs]
        assert "tech_knowledge" in kb_names
        assert "business_knowledge" in kb_names
        assert "product_knowledge" in kb_names
        
        results.test_passed("Multiple KB registration")
        
    except Exception as e:
        results.test_failed("Multiple KB registration", str(e))
        return None, None, None
    
    # Test 1.4: Verify individual KB retrieval
    try:
        retrieved_tech = KnowledgeBase.get("tech_knowledge")
        retrieved_business = KnowledgeBase.get("business_knowledge")
        retrieved_product = KnowledgeBase.get("product_knowledge")
        
        assert retrieved_tech is not None
        assert retrieved_business is not None
        assert retrieved_product is not None
        
        assert retrieved_tech.name == "tech_knowledge"
        assert retrieved_business.name == "business_knowledge"
        assert retrieved_product.name == "product_knowledge"
        
        results.test_passed("Individual KB retrieval after registration")
        
    except Exception as e:
        results.test_failed("Individual KB retrieval", str(e))
    
    return tech_kb, business_kb, product_kb

async def test_individual_kb_search(results: MultiKBTestResults, tech_kb, business_kb, product_kb):
    """Test searching individual KBs to verify content separation"""
    results.start_section("2. Individual KB Search Validation")
    
    if not all([tech_kb, business_kb, product_kb]):
        results.test_failed("Individual KB search", "KBs not available")
        return
    
    # Test 2.1: Tech KB should return AI/ML content
    try:
        tech_results, duration = await measure_search_time(
            "tech_kb_search",
            tech_kb.search,
            query="machine learning algorithms",
            top_k=3
        )
        
        assert isinstance(tech_results, list)
        assert len(tech_results) > 0
        
        # Verify content is about technology
        tech_content = " ".join([doc.content.lower() for doc in tech_results])
        assert any(term in tech_content for term in ["machine learning", "artificial intelligence", "neural"]), \
            f"Tech KB should return AI/ML content, but got: {tech_content[:200]}..."
        
        results.record_search_timing("Tech KB individual search", duration)
        results.test_passed("Tech KB returns AI/ML content")
        
    except Exception as e:
        results.test_failed("Tech KB search", str(e))
    
    # Test 2.2: Business KB should return customer success content
    try:
        business_results, duration = await measure_search_time(
            "business_kb_search",
            business_kb.search,
            query="customer success onboarding",
            top_k=3
        )
        
        assert isinstance(business_results, list)
        assert len(business_results) > 0
        
        # Verify content is about business/customer success
        business_content = " ".join([doc.content.lower() for doc in business_results])
        assert any(term in business_content for term in ["customer", "success", "onboarding", "retention"]), \
            f"Business KB should return customer success content, but got: {business_content[:200]}..."
        
        results.record_search_timing("Business KB individual search", duration)
        results.test_passed("Business KB returns customer success content")
        
    except Exception as e:
        results.test_failed("Business KB search", str(e))
    
    # Test 2.3: Product KB should return product management content
    try:
        product_results, duration = await measure_search_time(
            "product_kb_search",
            product_kb.search,
            query="product roadmap strategy",
            top_k=3
        )
        
        assert isinstance(product_results, list)
        assert len(product_results) > 0
        
        # Verify content is about product management
        product_content = " ".join([doc.content.lower() for doc in product_results])
        assert any(term in product_content for term in ["product", "roadmap", "strategy", "development"]), \
            f"Product KB should return product management content, but got: {product_content[:200]}..."
        
        results.record_search_timing("Product KB individual search", duration)
        results.test_passed("Product KB returns product management content")
        
    except Exception as e:
        results.test_failed("Product KB search", str(e))

async def test_multi_kb_search_aggregation(results: MultiKBTestResults):
    """Test that searches aggregate results from multiple KBs"""
    results.start_section("3. Multi-KB Search Aggregation")
    
    # Get all registered KBs
    all_kbs = KnowledgeBase.get_all()
    if len(all_kbs) < 3:
        results.test_failed("Multi-KB aggregation setup", f"Expected 3 KBs, found {len(all_kbs)}")
        return
    
    # Test 3.1: Search all KBs for a term that appears in multiple
    try:
        all_results = []
        search_term = "management"  # Should appear in business and product KBs
        
        for kb in all_kbs:
            kb_results, duration = await measure_search_time(
                f"{kb.name}_search",
                kb.search,
                query=search_term,
                top_k=3
            )
            all_results.extend(kb_results)
            results.record_search_timing(f"Search {kb.name} for '{search_term}'", duration)
        
        # Verify we got results from multiple sources
        sources = set()
        for doc in all_results:
            if hasattr(doc, 'metadata') and 'source_file' in doc.metadata:
                sources.add(doc.metadata['source_file'])
        
        assert len(sources) > 1, f"Expected results from multiple sources, but only got: {sources}"
        results.test_passed("Multi-KB search produces results from multiple sources")
        
    except Exception as e:
        results.test_failed("Multi-KB search aggregation", str(e))
    
    # Test 3.2: Search for terms specific to each KB
    try:
        specific_searches = [
            ("machine learning", "tech"),
            ("customer success", "business"), 
            ("product strategy", "product")
        ]
        
        for search_term, expected_kb_type in specific_searches:
            found_in_expected = False
            
            for kb in all_kbs:
                if expected_kb_type in kb.name.lower():
                    results_specific = await kb.search(search_term, top_k=2)
                    if len(results_specific) > 0:
                        found_in_expected = True
                        break
            
            assert found_in_expected, f"Term '{search_term}' not found in expected KB type '{expected_kb_type}'"
        
        results.test_passed("KB-specific terms found in appropriate KBs")
        
    except Exception as e:
        results.test_failed("KB-specific term searches", str(e))

async def test_retrieval_tool_multi_kb_integration(results: MultiKBTestResults):
    """Test the retrieval tool with multiple KBs - THIS IS THE CRITICAL TEST"""
    results.start_section("4. Retrieval Tool Multi-KB Integration")
    
    # Verify we have multiple KBs registered
    all_kbs = KnowledgeBase.get_all()
    if len(all_kbs) < 3:
        results.test_failed("Retrieval tool setup", f"Expected 3 KBs, found {len(all_kbs)}")
        return
    
    results.logger.info(f"🔍 Testing retrieval tool with {len(all_kbs)} registered KBs:")
    for kb in all_kbs:
        results.logger.info(f"   - {kb.name}: {kb.description}")
    
    # Test 4.1: Retrieval tool searches all KBs for general term
    try:
        search_query = "learning and development"
        start_time = time.time()
        
        # Use the actual retrieval tool
        retrieval_results = []
        async for result in retrieval(
            query=search_query,
            agent_name="MasterAgent",  # Assuming MasterAgent has access to all KBs
            top_k=5
        ):
            retrieval_results.append(result)
        
        duration = time.time() - start_time
        results.record_search_timing("Retrieval tool multi-KB search", duration)
        
        # Verify we got results
        assert len(retrieval_results) > 0, "Retrieval tool returned no results"
        
        # The retrieval tool should return a structured result
        retrieval_data = retrieval_results[-1]  # Last result should be the final aggregated data
        assert isinstance(retrieval_data, dict), f"Expected dict result, got {type(retrieval_data)}"
        
        # Verify required fields
        required_fields = ["documents", "knowledge_bases_searched"]
        for field in required_fields:
            assert field in retrieval_data, f"Missing required field: {field}"
        
        # Verify multiple KBs were searched
        kbs_searched = retrieval_data.get("knowledge_bases_searched", [])
        assert len(kbs_searched) >= 2, f"Expected multiple KBs searched, got: {kbs_searched}"
        
        # Verify we got documents
        documents = retrieval_data.get("documents", [])
        assert len(documents) > 0, "No documents returned from retrieval tool"
        
        results.test_passed("Retrieval tool searches multiple KBs")
        results.logger.info(f"   📊 Searched {len(kbs_searched)} KBs, returned {len(documents)} documents")
        
    except Exception as e:
        results.test_failed("Retrieval tool multi-KB search", str(e))
    
    # Test 4.2: Verify retrieval tool aggregates results from different KBs
    try:
        search_query = "strategy management"  # Should hit multiple KBs
        
        retrieval_results = []
        async for result in retrieval(
            query=search_query,
            agent_name="MasterAgent",
            top_k=6  # Get more results to see multiple sources
        ):
            retrieval_results.append(result)
        
        retrieval_data = retrieval_results[-1]
        documents = retrieval_data.get("documents", [])
        
        # Check sources of documents
        sources = set()
        for doc in documents:
            if isinstance(doc, dict) and "source" in doc:
                sources.add(doc["source"])
            elif hasattr(doc, 'metadata') and 'source_file' in doc.metadata:
                sources.add(doc.metadata['source_file'])
        
        assert len(sources) > 1, f"Expected results from multiple sources, got: {sources}"
        results.test_passed("Retrieval tool aggregates results from multiple sources")
        results.logger.info(f"   📁 Results from {len(sources)} different sources")
        
    except Exception as e:
        results.test_failed("Retrieval tool result aggregation", str(e))
    
    # Test 4.3: Test retrieval with KB-specific queries
    try:
        specific_queries = [
            "artificial intelligence neural networks",  # Should favor tech KB
            "customer onboarding retention",           # Should favor business KB
            "product roadmap features"                 # Should favor product KB
        ]
        
        for query in specific_queries:
            retrieval_results = []
            async for result in retrieval(
                query=query,
                agent_name="MasterAgent",
                top_k=3
            ):
                retrieval_results.append(result)
            
            retrieval_data = retrieval_results[-1]
            documents = retrieval_data.get("documents", [])
            
            assert len(documents) > 0, f"No results for query: {query}"
            
            # Log the top result for manual verification
            if documents:
                top_doc = documents[0]
                content_preview = ""
                if isinstance(top_doc, dict) and "content" in top_doc:
                    content_preview = top_doc["content"][:100]
                elif hasattr(top_doc, 'content'):
                    content_preview = top_doc.content[:100]
                
                results.logger.info(f"   🎯 Query '{query}' → Top result: {content_preview}...")
        
        results.test_passed("Retrieval tool handles KB-specific queries")
        
    except Exception as e:
        results.test_failed("Retrieval tool KB-specific queries", str(e))

async def test_edge_cases_and_error_handling(results: MultiKBTestResults):
    """Test edge cases and error handling in multi-KB scenarios"""
    results.start_section("5. Edge Cases and Error Handling")
    
    # Test 5.1: Search with no KBs (after clearing)
    try:
        original_kbs = KnowledgeBase.get_all()
        KnowledgeBase.clear()
        
        # Verify no KBs
        assert len(KnowledgeBase.get_all()) == 0
        
        # Try retrieval tool with no KBs
        retrieval_results = []
        async for result in retrieval(
            query="test query",
            agent_name="MasterAgent",
            top_k=3
        ):
            retrieval_results.append(result)
        
        # Should handle gracefully
        retrieval_data = retrieval_results[-1] if retrieval_results else {}
        
        # Should indicate no KBs available
        if isinstance(retrieval_data, dict):
            assert "error" in retrieval_data or retrieval_data.get("doc_count", 0) == 0
        
        results.test_passed("Handles search with no KBs gracefully")
        
        # Restore KBs for other tests
        for kb in original_kbs:
            await KnowledgeBase.register(kb)
        
    except Exception as e:
        results.test_failed("No KBs error handling", str(e))
    
    # Test 5.2: Search with invalid query
    try:
        empty_query_results = []
        async for result in retrieval(
            query="",  # Empty query
            agent_name="MasterAgent",
            top_k=3
        ):
            empty_query_results.append(result)
        
        # Should handle empty query gracefully
        assert len(empty_query_results) > 0  # Should return some result even if empty
        
        results.test_passed("Handles empty query gracefully")
        
    except Exception as e:
        results.test_failed("Empty query handling", str(e))
    
    # Test 5.3: Search with very high top_k
    try:
        high_k_results = []
        async for result in retrieval(
            query="management strategy",
            agent_name="MasterAgent",
            top_k=100  # Very high number
        ):
            high_k_results.append(result)
        
        retrieval_data = high_k_results[-1] if high_k_results else {}
        
        # Should handle gracefully and not crash
        if isinstance(retrieval_data, dict):
            doc_count = retrieval_data.get("doc_count", 0)
            assert doc_count >= 0  # Should be non-negative
        
        results.test_passed("Handles high top_k values gracefully")
        
    except Exception as e:
        results.test_failed("High top_k handling", str(e))

async def run_all_multi_kb_tests(logger: logging.Logger) -> bool:
    """Run all multi-KB search tests"""
    
    logger.info("🔧 Multi-KB Search Test Environment Setup")
    logger.info("=" * 60)
    
    # Create test content files with distinct content
    test_files = create_test_content_files()
    logger.info(f"📁 Created {len(test_files)} test files with distinct content:")
    for kb_type, file_path in test_files.items():
        logger.info(f"  - {kb_type}: {Path(file_path).name}")
    
    cleanup_test_kbs(logger)
    logger.info("🚀 Starting Multi-Knowledge Base Search Tests...")
    
    results = MultiKBTestResults(logger)
    tech_kb, business_kb, product_kb = None, None, None
    
    try:
        # Run all test sections
        tech_kb, business_kb, product_kb = await test_multi_kb_creation_and_registration(results, test_files)
        await test_individual_kb_search(results, tech_kb, business_kb, product_kb)
        await test_multi_kb_search_aggregation(results)
        await test_retrieval_tool_multi_kb_integration(results)
        await test_edge_cases_and_error_handling(results)
        
        # Final cleanup
        cleanup_test_kbs(logger)
        results.test_passed("Final cleanup")
        
    except Exception as e:
        results.test_failed("Test execution", str(e))
        logger.exception("Unexpected error during test execution")
    
    finally:
        cleanup_test_kbs(logger)
        cleanup_test_files(test_files, logger)
    
    # Display summary
    success = results.summary()
    
    logger.info(f"\n🔍 Multi-KB Test Details:")
    logger.info(f"   - Test Environment: Multiple KBs with distinct content")
    logger.info(f"   - KBs Created: Technology, Business, Product")
    logger.info(f"   - Critical Focus: Retrieval tool multi-KB search")
    logger.info(f"   - Edge Cases: No KBs, empty queries, high top_k")
    
    return success

def setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> logging.Logger:
    """Setup logging configuration"""
    log_level = logging.DEBUG if verbose else logging.INFO
    
    # Create logger
    logger = logging.getLogger("multi_kb_search_test")
    logger.setLevel(log_level)
    
    # Clear existing handlers
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
    
    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(log_level)
    
    # Formatter
    formatter = logging.Formatter(
        '%(message)s'
    )
    console_handler.setFormatter(formatter)
    logger.addHandler(console_handler)
    
    # File handler if specified
    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(logging.Formatter(
            '%(asctime)s - %(levelname)s - %(message)s'
        ))
        logger.addHandler(file_handler)
    
    return logger

def main():
    """Main test execution function"""
    parser = argparse.ArgumentParser(description="Multi-Knowledge Base Search Tests")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable verbose logging")
    parser.add_argument("--log-file", help="Log file path for detailed output")
    
    args = parser.parse_args()
    
    # Setup logging
    logger = setup_logging(args.verbose, args.log_file)
    
    # Run tests
    try:
        success = asyncio.run(run_all_multi_kb_tests(logger))
        sys.exit(0 if success else 1)
    except KeyboardInterrupt:
        logger.info("\n🛑 Tests interrupted by user")
        sys.exit(1)
    except Exception as e:
        logger.error(f"💥 Unexpected error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main() 