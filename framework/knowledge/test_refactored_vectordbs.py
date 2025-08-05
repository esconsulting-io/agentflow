#!/usr/bin/env python3
"""
Test script to verify that the refactored FAISS and ChromaDB implementations
maintain the same behavior as before while using shared components.
"""

import asyncio
import tempfile
import os
from typing import List, Dict, Any
import logging

# Import the refactored implementations
from framework.knowledge.vectordb.faiss_db import FaissVectorDB
from framework.knowledge.vectordb.chroma_db import ChromaVectorDB
from framework.knowledge.base import Document
from framework.knowledge.embedders.sentence_transformer import SentenceTransformerEmbedder

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class TestVectorDBRefactoring:
    """Test suite for refactored vector database implementations."""
    
    def __init__(self):
        self.test_documents = [
            Document(
                id="doc1",
                content="Machine learning is a subset of artificial intelligence.",
                metadata={"category": "AI", "author": "John", "chunk_number": 1}
            ),
            Document(
                id="doc2", 
                content="Python is a popular programming language for data science.",
                metadata={"category": "Programming", "author": "Jane", "chunk_number": 1}
            ),
            Document(
                id="doc3",
                content="Deep learning uses neural networks with multiple layers.",
                metadata={"category": "AI", "author": "John", "chunk_number": 2}
            ),
            Document(
                id="doc4",
                content="Data visualization helps understand complex datasets.",
                metadata={"category": "Data", "author": "Bob", "chunk_number": 1}
            )
        ]
        
        self.test_queries = [
            "machine learning artificial intelligence",
            "python programming",
            "neural networks deep learning",
            "data science visualization"
        ]

    async def setup_embedder(self) -> SentenceTransformerEmbedder:
        """Set up embedder for testing."""
        embedder = SentenceTransformerEmbedder()
        await embedder.initialize()
        return embedder

    async def test_faiss_implementation(self) -> bool:
        """Test the refactored FAISS implementation."""
        logger.info("Testing refactored FAISS implementation...")
        
        try:
            # Create FAISS database
            faiss_db = FaissVectorDB(content_type="general", fusion_strategy="rrf")
            embedder = await self.setup_embedder()
            
            # Generate embeddings
            embeddings = await embedder.embed_documents([doc.content for doc in self.test_documents])
            
            # Add documents
            await faiss_db.add_documents(self.test_documents, embeddings)
            
            # Test different search types
            for search_type in ["semantic", "keyword", "hybrid"]:
                logger.info(f"Testing FAISS {search_type} search...")
                
                query_embedding = await embedder.embed_query(self.test_queries[0])
                results = await faiss_db.search(
                    query_embedding=query_embedding,
                    query=self.test_queries[0],
                    top_k=3,
                    threshold=0.1,
                    search_type=search_type
                )
                
                logger.info(f"FAISS {search_type} search returned {len(results)} results")
                
                # Verify results format
                for doc, score in results:
                    assert isinstance(doc, Document), f"Expected Document, got {type(doc)}"
                    assert isinstance(score, float), f"Expected float score, got {type(score)}"
                    assert 'source' in doc.metadata, "Missing 'source' in metadata"
                    logger.info(f"  Result: {doc.id} (score: {score:.3f}, source: {doc.metadata['source']})")
            
            # Test metadata filtering
            logger.info("Testing FAISS metadata filtering...")
            query_embedding = await embedder.embed_query("artificial intelligence")
            filtered_results = await faiss_db.search(
                query_embedding=query_embedding,
                query="artificial intelligence",
                top_k=5,
                threshold=0.1,
                search_type="hybrid",
                metadata_filters={"category": "AI"}
            )
            
            logger.info(f"FAISS filtered search returned {len(filtered_results)} results")
            for doc, score in filtered_results:
                assert doc.metadata.get("category") == "AI", f"Filter failed: {doc.metadata}"
            
            # Test BM25 stats
            stats = faiss_db.get_stats()
            logger.info(f"FAISS stats: {stats}")
            
            logger.info("✅ FAISS implementation test passed!")
            return True
            
        except Exception as e:
            logger.error(f"❌ FAISS implementation test failed: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def test_chroma_implementation(self) -> bool:
        """Test the refactored ChromaDB implementation."""
        logger.info("Testing refactored ChromaDB implementation...")
        
        try:
            # Create temporary directory for ChromaDB
            with tempfile.TemporaryDirectory() as temp_dir:
                embedder = await self.setup_embedder()
                
                # Create ChromaDB database
                chroma_db = ChromaVectorDB(
                    path=temp_dir,
                    collection_name="test_collection",
                    embedder=embedder,
                    content_type="general",
                    fusion_strategy="rrf"
                )
                
                # Generate embeddings
                embeddings = await embedder.embed_documents([doc.content for doc in self.test_documents])
                
                # Add documents
                await chroma_db.add_documents(self.test_documents, embeddings)
                
                # Test different search types
                for search_type in ["semantic", "keyword", "hybrid"]:
                    logger.info(f"Testing ChromaDB {search_type} search...")
                    
                    query_embedding = await embedder.embed_query(self.test_queries[0])
                    results = await chroma_db.search(
                        query_embedding=query_embedding,
                        query=self.test_queries[0],
                        top_k=3,
                        threshold=0.1,
                        search_type=search_type
                    )
                    
                    logger.info(f"ChromaDB {search_type} search returned {len(results)} results")
                    
                    # Verify results format
                    for doc, score in results:
                        assert isinstance(doc, Document), f"Expected Document, got {type(doc)}"
                        assert isinstance(score, float), f"Expected float score, got {type(score)}"
                        assert 'source' in doc.metadata, "Missing 'source' in metadata"
                        logger.info(f"  Result: {doc.id} (score: {score:.3f}, source: {doc.metadata['source']})")
                
                # Test metadata filtering
                logger.info("Testing ChromaDB metadata filtering...")
                query_embedding = await embedder.embed_query("artificial intelligence")
                filtered_results = await chroma_db.search(
                    query_embedding=query_embedding,
                    query="artificial intelligence",
                    top_k=5,
                    threshold=0.1,
                    search_type="hybrid",
                    metadata_filters={"category": "AI"}
                )
                
                logger.info(f"ChromaDB filtered search returned {len(filtered_results)} results")
                for doc, score in filtered_results:
                    assert doc.metadata.get("category") == "AI", f"Filter failed: {doc.metadata}"
                
                # Test BM25 stats
                stats = chroma_db.get_stats()
                logger.info(f"ChromaDB stats: {stats}")
            
            logger.info("✅ ChromaDB implementation test passed!")
            return True
            
        except Exception as e:
            logger.error(f"❌ ChromaDB implementation test failed: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def test_consistency_between_implementations(self) -> bool:
        """Test that both implementations produce consistent results."""
        logger.info("Testing consistency between FAISS and ChromaDB implementations...")
        
        try:
            embedder = await self.setup_embedder()
            embeddings = await embedder.embed_documents([doc.content for doc in self.test_documents])
            
            # Setup FAISS
            faiss_db = FaissVectorDB(content_type="general", fusion_strategy="rrf")
            await faiss_db.add_documents(self.test_documents, embeddings)
            
            # Setup ChromaDB
            with tempfile.TemporaryDirectory() as temp_dir:
                chroma_db = ChromaVectorDB(
                    path=temp_dir,
                    collection_name="consistency_test",
                    embedder=embedder,
                    content_type="general",
                    fusion_strategy="rrf"
                )
                await chroma_db.add_documents(self.test_documents, embeddings)
                
                # Compare search results
                query_embedding = await embedder.embed_query("machine learning")
                
                faiss_results = await faiss_db.search(
                    query_embedding=query_embedding,
                    query="machine learning",
                    top_k=3,
                    threshold=0.1,
                    search_type="hybrid"
                )
                
                chroma_results = await chroma_db.search(
                    query_embedding=query_embedding,
                    query="machine learning",
                    top_k=3,
                    threshold=0.1,
                    search_type="hybrid"
                )
                
                # Both should return results
                assert len(faiss_results) > 0, "FAISS returned no results"
                assert len(chroma_results) > 0, "ChromaDB returned no results"
                
                # Both should find some common documents (though order may differ)
                faiss_doc_ids = {doc.id for doc, _ in faiss_results}
                chroma_doc_ids = {doc.id for doc, _ in chroma_results}
                
                common_docs = faiss_doc_ids & chroma_doc_ids
                logger.info(f"Common documents found: {len(common_docs)} out of max {min(len(faiss_results), len(chroma_results))}")
                
                # At least some overlap expected for the same query
                assert len(common_docs) > 0, "No common documents found between implementations"
            
            logger.info("✅ Consistency test passed!")
            return True
            
        except Exception as e:
            logger.error(f"❌ Consistency test failed: {e}")
            import traceback
            traceback.print_exc()
            return False

    async def run_all_tests(self) -> bool:
        """Run all tests."""
        logger.info("🚀 Starting vector database refactoring tests...")
        
        tests = [
            ("FAISS Implementation", self.test_faiss_implementation),
            ("ChromaDB Implementation", self.test_chroma_implementation),
            ("Implementation Consistency", self.test_consistency_between_implementations)
        ]
        
        results = []
        for test_name, test_func in tests:
            logger.info(f"\n{'='*50}")
            logger.info(f"Running: {test_name}")
            logger.info('='*50)
            
            result = await test_func()
            results.append((test_name, result))
        
        # Summary
        logger.info(f"\n{'='*50}")
        logger.info("TEST SUMMARY")
        logger.info('='*50)
        
        all_passed = True
        for test_name, passed in results:
            status = "✅ PASSED" if passed else "❌ FAILED"
            logger.info(f"{test_name}: {status}")
            if not passed:
                all_passed = False
        
        if all_passed:
            logger.info("\n🎉 ALL TESTS PASSED! Refactoring successful!")
        else:
            logger.info("\n💥 SOME TESTS FAILED! Review implementation.")
        
        return all_passed


async def main():
    """Main test runner."""
    tester = TestVectorDBRefactoring()
    success = await tester.run_all_tests()
    return success


if __name__ == "__main__":
    asyncio.run(main())