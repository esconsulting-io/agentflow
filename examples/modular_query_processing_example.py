#!/usr/bin/env python3
"""
Example: Modular Query Processing with Multi-Query Generation

This example demonstrates how to use the new modular query processing system
with the Multi-Query processor to generate multiple query variants for better retrieval.
"""

import asyncio
import os
from pathlib import Path

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.embedders.openai_embedder import OpenAIEmbedder


async def example_basic_multi_query():
    """Basic example using multi-query processing."""
    print("📘 Basic Multi-Query Processing Example")
    print("=" * 60)
    
    # Create sample documents
    sample_docs_dir = Path("sample_query_docs")
    sample_docs_dir.mkdir(exist_ok=True)
    
    # Create sample files about AI and ML
    docs = {
        "ai_introduction.txt": """
        Artificial Intelligence (AI) Overview
        
        Artificial Intelligence is a branch of computer science that aims to create 
        intelligent machines capable of performing tasks that typically require human intelligence.
        
        Key Components of AI:
        - Machine Learning algorithms
        - Natural Language Processing
        - Computer Vision
        - Expert Systems
        - Neural Networks
        """,
        "machine_learning.txt": """
        Machine Learning Fundamentals
        
        Machine Learning is a subset of artificial intelligence that enables computers 
        to learn and improve from experience without being explicitly programmed.
        
        Types of Machine Learning:
        - Supervised Learning: Uses labeled training data
        - Unsupervised Learning: Finds patterns in unlabeled data  
        - Reinforcement Learning: Learns through trial and error
        - Deep Learning: Uses neural networks with multiple layers
        """,
        "ai_applications.txt": """
        Applications of Artificial Intelligence
        
        AI is transforming various industries and aspects of daily life:
        
        Healthcare: Medical diagnosis, drug discovery, personalized treatment
        Finance: Fraud detection, algorithmic trading, risk assessment
        Transportation: Autonomous vehicles, traffic optimization
        Technology: Virtual assistants, recommendation systems, search engines
        Manufacturing: Quality control, predictive maintenance, robotics
        """
    }
    
    # Write sample files
    for filename, content in docs.items():
        (sample_docs_dir / filename).write_text(content.strip())
    
    try:
        # Create knowledge base with modular query processing enabled
        kb = KnowledgeBase(
            name="ai_ml_kb_with_processors",
            description="AI/ML knowledge base with modular query processing",
            source_type="file",
            source_paths=[str(sample_docs_dir)],
            chunk_size=200,
            chunk_overlap=30,
            vector_db_type="faiss",
            # Enable modular query processing
            enable_query_processors=True,
            query_processor_config={
                "multi_query": {
                    "enabled": True,
                    "num_queries": 3,
                    "include_original": True,
                    "temperature": 0.3
                }
            }
        )
        
        # Optionally use OpenAI embedder for better semantic understanding
        # kb._embedder = OpenAIEmbedder(model="text-embedding-3-small")
        
        print(f"Knowledge base created: {kb.name}")
        print(f"Query processors enabled: {kb.enable_query_processors}")
        
        # Initialize and build
        await kb.initialize()
        await kb.build_or_load()
        print("✅ Knowledge base built successfully!")
        
        # Test queries with multi-query processing
        test_queries = [
            "What is artificial intelligence?",
            "How does machine learning work?",
            "What are AI applications in healthcare?",
            "Explain deep learning concepts"
        ]
        
        for query in test_queries:
            print(f"\n🔍 Query: {query}")
            
            # Search without query processors (baseline)
            baseline_results = await kb.search(
                query, 
                top_k=3,
                enable_query_processors=False  # Disable for baseline
            )
            
            # Search with multi-query processing
            enhanced_results = await kb.search(
                query,
                top_k=3,
                enable_query_processors=True,  # Enable processors
                query_processor_config={
                    "multi_query": {
                        "num_queries": 4,
                        "include_original": True
                    }
                }
            )
            
            print(f"  📊 Baseline results: {len(baseline_results)} documents")
            print(f"  🚀 Enhanced results: {len(enhanced_results)} documents")
            
            # Show top result from enhanced search
            if enhanced_results:
                top_result = enhanced_results[0]
                print(f"  📄 Top result: {top_result.content[:100]}...")
    
    finally:
        # Cleanup
        import shutil
        shutil.rmtree(sample_docs_dir, ignore_errors=True)


async def example_advanced_configuration():
    """Advanced example with custom query processor configuration."""
    print("\n📘 Advanced Multi-Query Configuration")
    print("=" * 60)
    
    # Create sample documents
    sample_docs_dir = Path("advanced_query_docs")
    sample_docs_dir.mkdir(exist_ok=True)
    
    # Create technical documentation
    (sample_docs_dir / "technical_guide.txt").write_text("""
    Technical Implementation Guide
    
    This guide covers advanced concepts in machine learning model deployment,
    including containerization, API design, monitoring, and scaling strategies.
    
    Topics covered:
    - Docker containerization of ML models
    - REST API development with FastAPI
    - Model versioning and A/B testing
    - Performance monitoring and alerting
    - Horizontal scaling with Kubernetes
    """)
    
    try:
        # Create knowledge base with advanced configuration
        kb = KnowledgeBase(
            name="technical_kb",
            description="Technical documentation with advanced query processing",
            source_type="file", 
            source_paths=[str(sample_docs_dir)],
            enable_query_processors=True,
            query_processor_config={
                "multi_query": {
                    "enabled": True,
                    "num_queries": 5,  # Generate more variants
                    "include_original": True,
                    "model": "gpt-4o-mini",
                    "temperature": 0.4,  # Higher temperature for more diversity
                    "max_tokens": 300
                }
            }
        )
        
        await kb.initialize()
        await kb.build_or_load()
        
        # Test with technical queries
        technical_query = "How to deploy machine learning models in production?"
        
        print(f"🔍 Technical Query: {technical_query}")
        
        # Get query processor pipeline info
        if kb.query_pipeline:
            pipeline_summary = kb.query_pipeline.get_processor_summary()
            print(f"📊 Pipeline: {pipeline_summary}")
        
        # Search with advanced configuration
        results = await kb.search(
            technical_query,
            top_k=2,
            enable_query_processors=True,
            # Override config at search time
            query_processor_config={
                "multi_query": {
                    "num_queries": 6,
                    "temperature": 0.5
                }
            }
        )
        
        print(f"✅ Found {len(results)} results")
        for i, result in enumerate(results, 1):
            print(f"  {i}. {result.content[:80]}...")
    
    finally:
        # Cleanup
        import shutil
        shutil.rmtree(sample_docs_dir, ignore_errors=True)


async def example_comparison_traditional_vs_modular():
    """Compare traditional single-query vs modular multi-query approaches."""
    print("\n📘 Traditional vs Modular Query Processing Comparison")
    print("=" * 60)
    
    # Create sample documents with specific topics
    sample_docs_dir = Path("comparison_docs")
    sample_docs_dir.mkdir(exist_ok=True)
    
    docs = {
        "nlp_techniques.txt": "Natural Language Processing techniques include tokenization, named entity recognition, and sentiment analysis.",
        "computer_vision.txt": "Computer Vision applications use deep learning for image classification, object detection, and facial recognition.",
        "robotics_ai.txt": "AI-powered robotics combines machine learning with mechanical engineering for autonomous navigation and manipulation."
    }
    
    for filename, content in docs.items():
        (sample_docs_dir / filename).write_text(content)
    
    try:
        # Create knowledge base
        kb = KnowledgeBase(
            name="comparison_kb",
            description="Knowledge base for comparing query approaches",
            source_type="file",
            source_paths=[str(sample_docs_dir)],
            enable_query_processors=True,
            query_processor_config={"multi_query": {"enabled": True, "num_queries": 3}}
        )
        
        await kb.initialize()
        await kb.build_or_load()
        
        # Test query that might benefit from multiple variants
        test_query = "AI computer applications"
        
        print(f"🔍 Test Query: '{test_query}'")
        
        # Traditional approach (single query)
        print("\n📈 Traditional Single-Query Approach:")
        traditional_results = await kb.search(
            test_query,
            top_k=3,
            enable_query_processors=False
        )
        
        print(f"  Results: {len(traditional_results)}")
        for i, doc in enumerate(traditional_results, 1):
            print(f"    {i}. {doc.content[:60]}...")
        
        # Modular approach (multi-query)
        print("\n🚀 Modular Multi-Query Approach:")
        modular_results = await kb.search(
            test_query,
            top_k=3,
            enable_query_processors=True
        )
        
        print(f"  Results: {len(modular_results)}")
        for i, doc in enumerate(modular_results, 1):
            print(f"    {i}. {doc.content[:60]}...")
        
        # Analysis
        print(f"\n📊 Analysis:")
        print(f"  Traditional found: {len(traditional_results)} unique results")
        print(f"  Modular found: {len(modular_results)} unique results")
        
        # Check overlap
        traditional_content = {doc.content for doc in traditional_results}
        modular_content = {doc.content for doc in modular_results}
        overlap = len(traditional_content.intersection(modular_content))
        
        print(f"  Content overlap: {overlap} documents")
        print(f"  New discoveries with modular: {len(modular_content) - overlap}")
    
    finally:
        # Cleanup
        import shutil
        shutil.rmtree(sample_docs_dir, ignore_errors=True)


async def main():
    """Run all examples."""
    print("🚀 Modular Query Processing Examples")
    print("=" * 70)
    
    # Check API key
    if not os.getenv("OPENAI_API_KEY"):
        print("⚠️  Note: OPENAI_API_KEY not found - using Sentence Transformers for embeddings")
        print("For better results, set your OpenAI API key:")
        print("export OPENAI_API_KEY=your-api-key-here\n")
    
    try:
        await example_basic_multi_query()
        await example_advanced_configuration()
        await example_comparison_traditional_vs_modular()
        
        print("\n🎉 All examples completed successfully!")
        print("\nKey Benefits of Modular Query Processing:")
        print("✅ Multiple query variants improve recall")
        print("✅ Configurable per search or at initialization")
        print("✅ Backward compatible with existing searches")
        print("✅ Easy to enable/disable different processors")
        print("✅ Extensible architecture for future processors")
        
    except Exception as e:
        print(f"\n❌ Example failed: {e}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    asyncio.run(main())