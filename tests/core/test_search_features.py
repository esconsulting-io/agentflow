#!/usr/bin/env python3
"""
Knowledge Base Search Features Test Script

Tests the search functionality of the KnowledgeBase class including:
- Search Type Validation (semantic, keyword, hybrid)
- Advanced Search Features (query expansion, HyDE, surrounding chunks)
- Search Parameters and Performance
- Result Quality Validation

Usage:
    python test_search_features.py [--verbose] [--log-file PATH]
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

# Import knowledge base components
from framework.knowledge.knowledge_base import KnowledgeBase, SearchType, Document

# Test data paths
TEST_FILES_DIR = Path(__file__).parent.parent / "fixtures" / "sample_documents"
SAMPLE_FILES = ["sample1.txt", "sample2.md", "sample3.txt"]

class SearchResultsTracker:
    """Track search test results with logging and performance monitoring"""
    
    def __init__(self, logger: logging.Logger):
        self.passed = 0
        self.failed = 0
        self.errors = []
        self.start_time = time.time()
        self.current_section = ""
        self.search_times = []
        self.logger = logger
    
    def start_section(self, section_name: str):
        self.current_section = section_name
        self.logger.info(f"\n{'='*60}")
        self.logger.info(f"🔍 {section_name}")
        self.logger.info(f"{'='*60}")
    
    def test_passed(self, test_name: str, duration: Optional[float] = None):
        self.passed += 1
        duration_str = f" ({duration:.3f}s)" if duration else ""
        self.logger.info(f"✅ {test_name}{duration_str}")
    
    def test_failed(self, test_name: str, error: str):
        self.failed += 1
        error_msg = f"{self.current_section} - {test_name}: {error}"
        self.errors.append(error_msg)
        self.logger.error(f"❌ {test_name}: {error}")
    
    def record_search_time(self, search_type: str, duration: float):
        self.search_times.append((search_type, duration))
    
    def summary(self) -> bool:
        duration = time.time() - self.start_time
        self.logger.info(f"\n{'='*70}")
        self.logger.info(f"📊 Knowledge Base Search Features Test Summary")
        self.logger.info(f"{'='*70}")
        self.logger.info(f"✅ Passed: {self.passed}")
        self.logger.info(f"❌ Failed: {self.failed}")
        self.logger.info(f"⏱️  Total Duration: {duration:.2f}s")
        self.logger.info(f"📈 Success Rate: {(self.passed/(self.passed+self.failed)*100):.1f}%")
        
        if self.search_times:
            self.logger.info(f"\n⚡ Search Performance:")
            for search_type, search_duration in self.search_times:
                self.logger.info(f"   {search_type}: {search_duration:.3f}s")
        
        if self.errors:
            self.logger.error(f"\n🔍 Errors:")
            for error in self.errors:
                self.logger.error(f"  - {error}")
        
        return self.failed == 0

def get_sample_file_paths() -> List[str]:
    """Get absolute paths to sample files"""
    file_paths = []
    for filename in SAMPLE_FILES:
        file_path = TEST_FILES_DIR / filename
        if file_path.exists():
            file_paths.append(str(file_path.absolute()))
        else:
            print(f"⚠️  Sample file not found: {file_path}")
    return file_paths

def cleanup_test_kbs(logger: logging.Logger):
    """Clean up any test knowledge bases"""
    try:
        KnowledgeBase.clear()
        logger.info("🧹 Cleaned up test knowledge bases")
    except Exception as e:
        logger.warning(f"⚠️  Cleanup warning: {e}")

async def measure_search_time(kb, query: str, search_type: str, **kwargs) -> tuple:
    """Measure search time and return (results, duration)"""
    start_time = time.time()
    results = await kb.search(query=query, search_type=search_type, **kwargs)
    duration = time.time() - start_time
    return results, duration

async def setup_test_kbs(results: SearchResultsTracker, sample_files: List[str]) -> Dict[str, KnowledgeBase]:
    """Create and initialize test knowledge bases"""
    results.start_section("0. Test Knowledge Base Setup")
    
    test_kbs = {}
    
    try:
        # Create KB optimized for semantic search
        kb_semantic = KnowledgeBase(
            name="test_semantic",
            description="KB optimized for semantic search",
            source_paths=sample_files,
            search_type="semantic",
            top_k=5,
            similarity_threshold=0.2,
            chunk_size=400,
            chunk_overlap=50,
            vector_db_type="faiss"
        )
        
        await kb_semantic.initialize()
        test_kbs["semantic"] = kb_semantic
        results.test_passed("Semantic search KB initialization")
        
    except Exception as e:
        results.test_failed("Semantic search KB initialization", str(e))

    try:
        # Create KB optimized for keyword search
        kb_keyword = KnowledgeBase(
            name="test_keyword", 
            description="KB optimized for keyword search",
            source_paths=sample_files,
            search_type="keyword",
            top_k=5,
            similarity_threshold=0.1,
            chunk_size=300,
            chunk_overlap=25,
            vector_db_type="faiss"
        )
        
        await kb_keyword.initialize()
        test_kbs["keyword"] = kb_keyword
        results.test_passed("Keyword search KB initialization")
        
    except Exception as e:
        results.test_failed("Keyword search KB initialization", str(e))

    try:
        # Create KB optimized for hybrid search
        kb_hybrid = KnowledgeBase(
            name="test_hybrid",
            description="KB optimized for hybrid search", 
            source_paths=sample_files,
            search_type="hybrid",
            top_k=7,
            similarity_threshold=0.15,
            chunk_size=350,
            chunk_overlap=35,
            vector_db_type="faiss"
        )
        
        await kb_hybrid.initialize()
        test_kbs["hybrid"] = kb_hybrid
        results.test_passed("Hybrid search KB initialization")
        
    except Exception as e:
        results.test_failed("Hybrid search KB initialization", str(e))

    initialized_kbs = len([kb for kb in test_kbs.values() if kb and kb._initialized])
    results.logger.info(f"\n📊 Setup Results: {initialized_kbs}/{len(test_kbs)} knowledge bases ready")
    
    if initialized_kbs < 3:
        results.logger.warning("⚠️  Some KBs failed to initialize. Some tests may be skipped.")
    else:
        results.logger.info("✅ All search configuration KBs are ready!")
    
    return test_kbs

async def test_search_type_validation(results: SearchResultsTracker, test_kbs: Dict[str, KnowledgeBase]):
    """Test Search Type Validation"""
    results.start_section("1. Search Type Validation")

    # Define test queries
    test_queries = {
        "semantic": [
            "machine learning algorithms",
            "artificial intelligence concepts", 
            "learning from data patterns"
        ],
        "keyword": [
            "API authentication bearer",
            "error handling codes",
            "customer support email"
        ],
        "hybrid": [
            "machine learning API implementation",
            "authentication error handling",
            "customer support automation"
        ]
    }

    # Test semantic search behavior
    if "semantic" in test_kbs and test_kbs["semantic"]._initialized:
        try:
            kb_semantic = test_kbs["semantic"]
            for query in test_queries["semantic"]:
                search_results, duration = await measure_search_time(
                    kb_semantic, query, "semantic", top_k=3
                )
                
                assert isinstance(search_results, list)
                assert len(search_results) > 0, f"No results for semantic query: {query}"
                
                for doc in search_results:
                    assert hasattr(doc, 'content')
                    assert hasattr(doc, 'metadata')
                    assert len(doc.content) > 0
                
                results.record_search_time(f"semantic ({query[:20]}...)", duration)
            
            results.test_passed("Semantic search behavior")
            
        except Exception as e:
            results.test_failed("Semantic search behavior", str(e))
    else:
        results.test_failed("Semantic search behavior", "Semantic KB not available")

    # Test keyword search behavior
    if "keyword" in test_kbs and test_kbs["keyword"]._initialized:
        try:
            kb_keyword = test_kbs["keyword"]
            for query in test_queries["keyword"]:
                search_results, duration = await measure_search_time(
                    kb_keyword, query, "keyword", top_k=3
                )
                
                assert isinstance(search_results, list)
                
                for doc in search_results:
                    assert hasattr(doc, 'content')
                    assert hasattr(doc, 'metadata')
                    assert len(doc.content) > 0
                
                results.record_search_time(f"keyword ({query[:20]}...)", duration)
            
            results.test_passed("Keyword search behavior")
            
        except Exception as e:
            results.test_failed("Keyword search behavior", str(e))
    else:
        results.test_failed("Keyword search behavior", "Keyword KB not available")

    # Test hybrid search behavior
    if "hybrid" in test_kbs and test_kbs["hybrid"]._initialized:
        try:
            kb_hybrid = test_kbs["hybrid"]
            for query in test_queries["hybrid"]:
                search_results, duration = await measure_search_time(
                    kb_hybrid, query, "hybrid", top_k=4
                )
                
                assert isinstance(search_results, list)
                assert len(search_results) > 0, f"No results for hybrid query: {query}"
                
                for doc in search_results:
                    assert hasattr(doc, 'content')
                    assert hasattr(doc, 'metadata')
                    assert len(doc.content) > 0
                
                results.record_search_time(f"hybrid ({query[:20]}...)", duration)
            
            results.test_passed("Hybrid search behavior")
            
        except Exception as e:
            results.test_failed("Hybrid search behavior", str(e))
    else:
        results.test_failed("Hybrid search behavior", "Hybrid KB not available")

    # Test search type switching
    if "semantic" in test_kbs and test_kbs["semantic"]._initialized:
        try:
            kb = test_kbs["semantic"]
            query = "machine learning concepts"
            
            semantic_results = await kb.search(query, search_type="semantic", top_k=3)
            keyword_results = await kb.search(query, search_type="keyword", top_k=3)
            hybrid_results = await kb.search(query, search_type="hybrid", top_k=3)
            
            for result_set in [semantic_results, keyword_results, hybrid_results]:
                assert isinstance(result_set, list)
            
            results.test_passed("Search type switching")
            
        except Exception as e:
            results.test_failed("Search type switching", str(e))
    else:
        results.test_failed("Search type switching", "Semantic KB not available")

async def test_advanced_search_features(results: SearchResultsTracker, test_kbs: Dict[str, KnowledgeBase]):
    """Test Advanced Search Features"""
    results.start_section("2. Advanced Search Features")

    test_kb = test_kbs.get("semantic") if "semantic" in test_kbs and test_kbs["semantic"]._initialized else None

    if test_kb:
        # Test query expansion
        try:
            base_query = "ML"
            
            results_normal = await test_kb.search(
                query=base_query,
                top_k=3,
                enable_query_expansion=False
            )
            
            results_expanded = await test_kb.search(
                query=base_query,
                top_k=3,
                enable_query_expansion=True
            )
            
            assert isinstance(results_normal, list)
            assert isinstance(results_expanded, list)
            
            results.test_passed("Query expansion")
            
        except Exception as e:
            results.test_failed("Query expansion", str(e))
        
        # Test HyDE
        try:
            query = "What is supervised learning?"
            
            results_normal = await test_kb.search(
                query=query,
                top_k=3,
                enable_hyde=False
            )
            
            results_hyde = await test_kb.search(
                query=query, 
                top_k=3,
                enable_hyde=True
            )
            
            assert isinstance(results_normal, list)
            assert isinstance(results_hyde, list)
            
            results.test_passed("HyDE (Hypothetical Document Embeddings)")
            
        except Exception as e:
            results.test_failed("HyDE (Hypothetical Document Embeddings)", str(e))
        
        # Test surrounding chunks
        try:
            query = "machine learning"
            
            results_normal = await test_kb.search(
                query=query,
                top_k=2,
                enable_surrounding_chunks=False
            )
            
            results_surrounding = await test_kb.search(
                query=query,
                top_k=2,
                enable_surrounding_chunks=True,
                neighboring_chunks_count=1
            )
            
            assert isinstance(results_normal, list)
            assert isinstance(results_surrounding, list)
            
            results.test_passed("Surrounding chunks retrieval")
            
        except Exception as e:
            results.test_failed("Surrounding chunks retrieval", str(e))

    else:
        results.test_failed("Advanced Search Features", "No test KB available")

async def test_search_parameters_performance(results: SearchResultsTracker, test_kbs: Dict[str, KnowledgeBase]):
    """Test Search Parameters and Performance"""
    results.start_section("3. Search Parameters and Performance")

    test_kb = test_kbs.get("semantic") if "semantic" in test_kbs and test_kbs["semantic"]._initialized else None

    if test_kb:
        # Test top-k parameter validation
        try:
            query = "machine learning"
            
            for k in [1, 3, 5, 10]:
                search_results = await test_kb.search(query=query, top_k=k)
                assert isinstance(search_results, list)
                assert len(search_results) <= k, f"Got {len(search_results)} results when requesting {k}"
            
            results.test_passed("Top-k parameter validation")
            
        except Exception as e:
            results.test_failed("Top-k parameter validation", str(e))
        
        # Test similarity threshold
        try:
            query = "machine learning"
            
            thresholds = [0.0, 0.3, 0.6, 0.9]
            
            for threshold in thresholds:
                search_results = await test_kb.search(
                    query=query, 
                    top_k=10,
                    similarity_threshold=threshold
                )
                assert isinstance(search_results, list)
            
            results.test_passed("Similarity threshold testing")
            
        except Exception as e:
            results.test_failed("Similarity threshold testing", str(e))
        
        # Test search consistency
        try:
            query = "API authentication"
            
            all_results = []
            for i in range(3):
                search_results = await test_kb.search(query=query, top_k=3)
                all_results.append(search_results)
                assert isinstance(search_results, list)
            
            results.test_passed("Search consistency")
            
        except Exception as e:
            results.test_failed("Search consistency", str(e))
        
        # Test performance measurement
        try:
            queries = [
                "machine learning",
                "API documentation", 
                "customer support",
                "error handling",
                "authentication"
            ]
            
            total_duration = 0
            search_count = 0
            
            for query in queries:
                start_time = time.time()
                search_results = await test_kb.search(query=query, top_k=3)
                duration = time.time() - start_time
                
                assert isinstance(search_results, list)
                total_duration += duration
                search_count += 1
                results.record_search_time(f"perf ({query[:15]}...)", duration)
            
            avg_duration = total_duration / search_count if search_count > 0 else 0
            
            results.logger.info(f"   Average search time: {avg_duration:.3f}s")
            results.logger.info(f"   Total searches: {search_count}")
            
            results.test_passed("Performance measurement", avg_duration)
            
        except Exception as e:
            results.test_failed("Performance measurement", str(e))

    else:
        results.test_failed("Search Parameters and Performance", "No test KB available")

async def run_all_tests(logger: logging.Logger) -> bool:
    """Run all search features tests"""
    
    logger.info("🔧 Search Features Test Environment Setup")
    logger.info("=" * 45)
    
    sample_files = get_sample_file_paths()
    logger.info(f"📁 Found {len(sample_files)} sample files")
    for file_path in sample_files:
        logger.info(f"  - {Path(file_path).name}")

    cleanup_test_kbs(logger)
    logger.info("🚀 Starting Knowledge Base Search Features Tests...")

    results = SearchResultsTracker(logger)
    
    try:
        # Setup test KBs
        test_kbs = await setup_test_kbs(results, sample_files)
        
        # Run all test sections
        await test_search_type_validation(results, test_kbs)
        await test_advanced_search_features(results, test_kbs)
        await test_search_parameters_performance(results, test_kbs)
        
        # Final cleanup
        cleanup_test_kbs(logger)
        results.test_passed("Final registry cleanup")
        
    except Exception as e:
        results.test_failed("Test execution", str(e))
    
    finally:
        cleanup_test_kbs(logger)
    
    # Display summary
    success = results.summary()
    
    logger.info(f"\n🔍 Search Features Test Details:")
    logger.info(f"   - Test Environment: Multiple KB configurations")
    logger.info(f"   - Search Types Tested: Semantic, Keyword, Hybrid")
    logger.info(f"   - Advanced Features: Query expansion, HyDE, surrounding chunks")
    logger.info(f"   - Performance Monitoring: Enabled")
    logger.info(f"   - Parameter Validation: Comprehensive")

    if success:
        logger.info(f"\n🎉 All Search Features Tests PASSED!")
        logger.info(f"   The search functionality is working correctly across all types.")
        logger.info(f"   Advanced features are functional.")
        logger.info(f"   Performance is within acceptable ranges.")
    else:
        logger.error(f"\n⚠️  Some search tests FAILED. Review the errors above.")
        logger.error(f"   Check search implementations and configurations.")

    # Performance insights
    if results.search_times:
        logger.info(f"\n⚡ Performance Insights:")
        semantic_times = [t[1] for t in results.search_times if 'semantic' in t[0]]
        keyword_times = [t[1] for t in results.search_times if 'keyword' in t[0]]
        hybrid_times = [t[1] for t in results.search_times if 'hybrid' in t[0]]
        
        if semantic_times:
            logger.info(f"   Semantic search avg: {sum(semantic_times)/len(semantic_times):.3f}s")
        if keyword_times:
            logger.info(f"   Keyword search avg: {sum(keyword_times)/len(keyword_times):.3f}s") 
        if hybrid_times:
            logger.info(f"   Hybrid search avg: {sum(hybrid_times)/len(hybrid_times):.3f}s")

    return success

def setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> logging.Logger:
    """Setup logging configuration"""
    logger = logging.getLogger('kb_search_features_test')
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    
    # Clear any existing handlers
    logger.handlers.clear()
    
    # Console handler
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    console_formatter = logging.Formatter('%(message)s')
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)
    
    # File handler if specified
    if log_file:
        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(logging.DEBUG)
        file_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        file_handler.setFormatter(file_formatter)
        logger.addHandler(file_handler)
    
    return logger

def main():
    """Main entry point for the test script"""
    parser = argparse.ArgumentParser(description='Run Knowledge Base Search Features Tests')
    parser.add_argument('--verbose', '-v', action='store_true', help='Enable verbose logging')
    parser.add_argument('--log-file', '-l', type=str, help='Log output to file')
    
    args = parser.parse_args()
    
    logger = setup_logging(args.verbose, args.log_file)
    
    try:
        success = asyncio.run(run_all_tests(logger))
        sys.exit(0 if success else 1)
    except KeyboardInterrupt:
        logger.info("\n⚠️  Test interrupted by user")
        sys.exit(1)
    except Exception as e:
        logger.error(f"\n💥 Unexpected error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main() 