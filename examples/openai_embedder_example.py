#!/usr/bin/env python3
"""
Example: Using OpenAI Embedder with Knowledge Base

This example demonstrates how to use the new OpenAI embedder 
in various configurations with the knowledge base system.
"""

import asyncio
import os
from pathlib import Path

from framework.knowledge.embedders.openai_embedder import OpenAIEmbedder
from framework.knowledge.knowledge_base import KnowledgeBase


async def example_basic_usage():
    """Basic OpenAI embedder usage."""
    print("📘 Basic OpenAI Embedder Usage")
    print("=" * 50)
    
    # Create embedder with default model (text-embedding-3-small)
    embedder = OpenAIEmbedder()
    
    # Embed a single query
    query = "How do neural networks work?"
    embedding = await embedder.embed_query(query)
    print(f"Query: {query}")
    print(f"Embedding dimension: {len(embedding)}")
    print(f"First 5 values: {embedding[:5]}")
    
    # Embed multiple documents
    documents = [
        "Neural networks are inspired by biological neural networks.",
        "Deep learning uses multiple layers of neural networks.",
        "Backpropagation is used to train neural networks."
    ]
    
    doc_embeddings = await embedder.embed_documents(documents)
    print(f"\nEmbedded {len(doc_embeddings)} documents")
    for i, doc in enumerate(documents):
        print(f"  Doc {i+1}: {doc[:50]}... -> {len(doc_embeddings[i])} dims")


async def example_different_models():
    """Example using different OpenAI embedding models."""
    print("\n📘 Different OpenAI Models")
    print("=" * 50)
    
    models = [
        "text-embedding-3-small",  # 1536 dims, fast and efficient
        "text-embedding-3-large",  # 3072 dims, highest quality
        # "text-embedding-ada-002",  # Legacy model (commented out)
    ]
    
    query = "What is machine learning?"
    
    for model in models:
        embedder = OpenAIEmbedder(model=model)
        embedding = await embedder.embed_query(query)
        
        print(f"Model: {model}")
        print(f"  Dimension: {len(embedding)}")
        print(f"  Sample values: {embedding[:3]}")


async def example_custom_dimensions():
    """Example using custom dimensions for newer models."""
    print("\n📘 Custom Dimensions (Text-Embedding-3 Models)")
    print("=" * 50)
    
    query = "Artificial intelligence and machine learning"
    
    # Test different dimensions for text-embedding-3-small
    dimensions = [512, 1024, 1536]  # 1536 is the default max
    
    for dim in dimensions:
        embedder = OpenAIEmbedder(
            model="text-embedding-3-small",
            dimensions=dim
        )
        embedding = await embedder.embed_query(query)
        
        print(f"Dimensions: {dim} -> Actual: {len(embedding)}")


async def example_knowledge_base_integration():
    """Example: Using OpenAI embedder with knowledge base."""
    print("\n📘 Knowledge Base Integration")
    print("=" * 50)
    
    # Create sample documents
    sample_docs_dir = Path("sample_kb_docs")
    sample_docs_dir.mkdir(exist_ok=True)
    
    # Create sample files
    docs = {
        "ai_basics.txt": """
        Artificial Intelligence Basics
        
        Artificial Intelligence (AI) is a branch of computer science that aims to create 
        intelligent machines that can perform tasks that typically require human intelligence.
        
        Key areas of AI include:
        - Machine Learning
        - Natural Language Processing
        - Computer Vision
        - Robotics
        """,
        "ml_overview.txt": """
        Machine Learning Overview
        
        Machine Learning is a subset of artificial intelligence that enables computers 
        to learn and improve from experience without being explicitly programmed.
        
        Types of Machine Learning:
        - Supervised Learning
        - Unsupervised Learning
        - Reinforcement Learning
        """,
        "deep_learning.txt": """
        Deep Learning
        
        Deep Learning is a subset of machine learning that uses neural networks 
        with multiple layers to model and understand complex patterns in data.
        
        Applications include:
        - Image recognition
        - Speech recognition
        - Natural language understanding
        """
    }
    
    # Write sample files
    for filename, content in docs.items():
        (sample_docs_dir / filename).write_text(content.strip())
    
    try:
        # Create OpenAI embedder
        embedder = OpenAIEmbedder(
            model="text-embedding-3-small",
            dimensions=1024  # Use reduced dimensions for faster processing
        )
        
        # Create knowledge base with OpenAI embedder
        kb = KnowledgeBase(
            name="openai_ai_kb",
            source_type="file",
            source_paths=[str(sample_docs_dir)],
            chunk_size=300,
            chunk_overlap=50,
            vector_db_type="faiss"  # Use FAISS for local testing
        )
        
        # Set the OpenAI embedder
        kb._embedder = embedder
        
        print(f"Knowledge base created with OpenAI embedder: {embedder}")
        
        # Initialize and build
        await kb.initialize()
        await kb.build_or_load()
        print("Knowledge base built successfully!")
        
        # Test searches
        queries = [
            "What is artificial intelligence?",
            "Tell me about machine learning types",
            "How does deep learning work?",
            "What are AI applications?"
        ]
        
        for query in queries:
            print(f"\n🔍 Query: {query}")
            results = await kb.search(query, top_k=2)
            
            for i, doc in enumerate(results, 1):
                print(f"  Result {i}: {doc.content[:100]}...")
    
    finally:
        # Cleanup
        import shutil
        shutil.rmtree(sample_docs_dir, ignore_errors=True)


async def example_comparison_with_sentence_transformer():
    """Compare OpenAI embedder with Sentence Transformer."""
    print("\n📘 Comparison: OpenAI vs Sentence Transformer")
    print("=" * 50)
    
    from framework.knowledge.embedders.sentence_transformer import SentenceTransformerEmbedder
    
    query = "Machine learning algorithms for natural language processing"
    
    # OpenAI embedder
    openai_embedder = OpenAIEmbedder(model="text-embedding-3-small")
    openai_embedding = await openai_embedder.embed_query(query)
    
    # Sentence Transformer embedder
    st_embedder = SentenceTransformerEmbedder(model_name="all-MiniLM-L6-v2")
    st_embedding = await st_embedder.embed_query(query)
    
    print(f"Query: {query}")
    print(f"OpenAI embedding:       {len(openai_embedding)} dimensions")
    print(f"Sentence Transformer:   {len(st_embedding)} dimensions")
    print(f"OpenAI sample:          {openai_embedding[:3]}")
    print(f"SentenceTransformer:    {st_embedding[:3]}")


async def main():
    """Run all examples."""
    print("🚀 OpenAI Embedder Examples")
    print("=" * 60)
    
    # Check API key
    if not os.getenv("OPENAI_API_KEY"):
        print("❌ OPENAI_API_KEY not found!")
        print("Please set your OpenAI API key:")
        print("export OPENAI_API_KEY=your-api-key-here")
        return
    
    try:
        await example_basic_usage()
        await example_different_models()
        await example_custom_dimensions()
        await example_knowledge_base_integration()
        await example_comparison_with_sentence_transformer()
        
        print("\n🎉 All examples completed successfully!")
        print("\nNext steps:")
        print("1. Use OpenAIEmbedder in your knowledge base configurations")
        print("2. Experiment with different models and dimensions")
        print("3. Compare performance with other embedders")
        
    except Exception as e:
        print(f"\n❌ Example failed: {e}")
        import traceback
        traceback.print_exc()


if __name__ == "__main__":
    asyncio.run(main())