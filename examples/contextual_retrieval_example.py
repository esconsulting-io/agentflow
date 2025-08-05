#!/usr/bin/env python3
"""
Example: Anthropic's Contextual Retrieval Implementation

This example demonstrates how to use the new contextual retrieval feature
in AgentFlow's knowledge base system, which implements Anthropic's breakthrough
approach to improving RAG accuracy by 49-67%.

Contextual Retrieval solves the "context loss" problem in traditional RAG by:
1. Adding explanatory context to each chunk before embedding
2. Using the full document to generate chunk-specific context
3. Combining contextual embeddings with BM25 for hybrid search
4. Cost-effective processing with prompt caching

Based on: https://www.anthropic.com/news/contextual-retrieval
"""

import asyncio
import os
from pathlib import Path

from framework.knowledge import KnowledgeBase
from framework.knowledge.embedders import OpenAIEmbedder


async def example_basic_contextual_retrieval():
    """Basic example of contextual retrieval with a sample document."""
    print("🔧 Basic Contextual Retrieval Example")
    print("=" * 60)
    
    # Create sample documents directory
    sample_docs_dir = Path("sample_contextual_docs")
    sample_docs_dir.mkdir(exist_ok=True)
    
    # Create a sample SEC filing document to demonstrate contextual retrieval
    sec_filing = """
    ACME Corporation
    Quarterly Report - Q2 2023
    
    Executive Summary:
    ACME Corporation reported strong financial performance in Q2 2023, with significant 
    growth across all business segments.
    
    Financial Highlights:
    Total revenue for Q2 2023 was $324 million, representing a 3% increase over the 
    previous quarter (Q1 2023: $314 million). This growth was driven primarily by 
    increased demand in our cloud services division.
    
    Operating expenses remained stable at $180 million, demonstrating effective cost 
    management during the quarter. Net income increased to $95 million, up from 
    $87 million in the previous quarter.
    
    Business Segments:
    Cloud Services: Revenue grew 15% quarter-over-quarter, reaching $180 million.
    Hardware Sales: Maintained steady performance at $95 million in revenue.
    Professional Services: Generated $49 million in revenue, a 5% increase.
    
    Market Outlook:
    The company expects continued growth momentum in Q3 2023, with projected revenue 
    growth of 4-6% quarter-over-quarter. Investment in R&D remains a priority, with 
    plans to increase spending by 10% in the coming quarter.
    
    Risk Factors:
    Economic uncertainties and supply chain disruptions remain key risks to monitor. 
    The company has implemented mitigation strategies including diversified supplier 
    relationships and increased inventory buffers.
    """
    
    # Write sample document
    (sample_docs_dir / "acme_q2_2023.txt").write_text(sec_filing)
    
    # Create another document for comparison
    tech_report = """
    Global Technology Trends Report 2023
    
    Introduction:
    The technology landscape continues to evolve rapidly, with artificial intelligence 
    and cloud computing leading major transformational changes across industries.
    
    AI Adoption:
    Enterprise AI adoption has accelerated significantly, with 78% of companies now 
    implementing some form of AI solution. The revenue impact has been substantial, 
    with companies reporting average efficiency gains of 25%.
    
    Cloud Migration:
    Cloud adoption continues its upward trajectory, with hybrid cloud solutions becoming 
    the preferred architecture for 65% of enterprises. Security and compliance remain 
    primary concerns, but improved vendor offerings have addressed many initial hesitations.
    
    Future Outlook:
    The next phase of digital transformation will be characterized by increased integration 
    between AI and cloud platforms, creating new opportunities for innovation and growth.
    """
    
    (sample_docs_dir / "tech_trends_2023.txt").write_text(tech_report)
    
    print("📄 Created sample documents:")
    print("  - ACME Corporation Q2 2023 SEC Filing")
    print("  - Global Technology Trends Report 2023")
    print()


async def example_contextual_vs_standard():
    """Compare standard retrieval vs contextual retrieval performance."""
    print("⚖️  Contextual vs Standard Retrieval Comparison")
    print("=" * 60)
    
    # Standard Knowledge Base (no contextual retrieval)
    print("🔹 Creating Standard Knowledge Base...")
    kb_standard = KnowledgeBase(
        name="standard_kb",
        description="Standard knowledge base without contextual retrieval",
        source_paths=["sample_contextual_docs/*.txt"],
        chunk_size=200,  # Smaller chunks to demonstrate context loss
        chunk_overlap=50,
        vector_db_type="faiss",
        enable_contextual_retrieval=False  # Disabled
    )
    
    # Contextual Knowledge Base (with contextual retrieval)
    print("🔹 Creating Contextual Knowledge Base...")
    kb_contextual = KnowledgeBase(
        name="contextual_kb", 
        description="Knowledge base with Anthropic's contextual retrieval",
        source_paths=["sample_contextual_docs/*.txt"],
        chunk_size=200,  # Same chunk size
        chunk_overlap=50,
        vector_db_type="faiss",
        enable_contextual_retrieval=True,  # Enabled!
        contextual_model="anthropic/claude-3-haiku-20240307",  # Cost-effective model
        contextual_batch_size=5
    )
    
    # Initialize both knowledge bases
    print("⚙️  Initializing knowledge bases...")
    await kb_standard.initialize()
    await kb_contextual.initialize()
    
    # Test queries that demonstrate context loss in standard RAG
    test_queries = [
        "What was ACME's revenue growth in Q2 2023?",
        "What was the previous quarter's revenue?", 
        "How much did operating expenses change?",
        "What are the risk factors mentioned?"
    ]
    
    for query in test_queries:
        print(f"\n🔍 Query: '{query}'")
        print("-" * 50)
        
        # Standard retrieval
        print("📋 Standard Retrieval Results:")
        standard_results = await kb_standard.search(query, top_k=2)
        for i, result in enumerate(standard_results[:2]):
            print(f"  {i+1}. {result.content[:100]}...")
            print(f"     Metadata: {result.metadata.get('source_file', 'N/A')}")
        
        print("\n📋 Contextual Retrieval Results:")
        contextual_results = await kb_contextual.search(query, top_k=2)
        for i, result in enumerate(contextual_results[:2]):
            # Show both original content and context if available
            content = result.content
            if result.metadata.get("is_contextualized"):
                original = result.metadata.get("original_content", "")
                context = result.metadata.get("context", "")
                print(f"  {i+1}. Context: {context}")
                print(f"     Original: {original[:100]}...")
            else:
                print(f"  {i+1}. {content[:100]}...")
            print(f"     Metadata: {result.metadata.get('source_file', 'N/A')}")
        
        print()


async def example_advanced_contextual_features():
    """Demonstrate advanced contextual retrieval features."""
    print("🚀 Advanced Contextual Retrieval Features")
    print("=" * 60)
    
    # Create knowledge base with multiple advanced features enabled
    kb_advanced = KnowledgeBase(
        name="advanced_contextual_kb",
        description="Advanced knowledge base with all contextual features",
        source_paths=["sample_contextual_docs/*.txt"],
        chunk_size=300,
        chunk_overlap=75,
        # Enable multiple advanced features
        enable_contextual_retrieval=True,
        enable_reranking=True,
        enable_query_rewriting=True,
        # Contextual configuration
        contextual_model="anthropic/claude-3-haiku-20240307",
        contextual_batch_size=10,
        # Search configuration
        search_type="hybrid",  # Use both semantic and keyword search
        vector_db_type="faiss"
    )
    
    await kb_advanced.initialize()
    
    # Test with complex, multi-part query
    complex_query = "Compare ACME's financial performance with technology industry trends"
    
    print(f"🔍 Complex Query: '{complex_query}'")
    print("-" * 50)
    
    # Search with advanced features
    results = await kb_advanced.search(
        complex_query,
        top_k=3,
        search_type="hybrid",
        enable_query_rewrite=True,
        enable_query_expansion=False
    )
    
    print("📊 Advanced Contextual Retrieval Results:")
    for i, result in enumerate(results):
        print(f"\n{i+1}. Source: {result.metadata.get('source_file', 'Unknown')}")
        
        if result.metadata.get("is_contextualized"):
            context = result.metadata.get("context", "")
            original = result.metadata.get("original_content", "")
            print(f"   Context: {context}")
            print(f"   Content: {original[:150]}...")
        else:
            print(f"   Content: {result.content[:150]}...")
        
        print(f"   Model: {result.metadata.get('processing_model', 'N/A')}")


async def example_cost_analysis():
    """Demonstrate cost estimation features."""
    print("💰 Contextual Retrieval Cost Analysis")
    print("=" * 60)
    
    from framework.knowledge.processors import ContextualProcessor, ContextualConfig
    
    # Create processor for cost analysis
    config = ContextualConfig(
        model="anthropic/claude-3-haiku-20240307",
        enable_prompt_caching=True
    )
    processor = ContextualProcessor(config)
    
    # Estimate costs for different scenarios
    scenarios = [
        {"name": "Small Document (10 chunks)", "chunks": 10, "tokens": 5000},
        {"name": "Medium Document (50 chunks)", "chunks": 50, "tokens": 8000},
        {"name": "Large Document (200 chunks)", "chunks": 200, "tokens": 12000},
        {"name": "Enterprise Corpus (1000 chunks)", "chunks": 1000, "tokens": 10000}
    ]
    
    print("📊 Cost Estimates (with Prompt Caching):")
    print("-" * 50)
    
    for scenario in scenarios:
        cost_info = processor.get_cost_estimate(
            num_chunks=scenario["chunks"],
            avg_document_tokens=scenario["tokens"]
        )
        
        print(f"{scenario['name']}:")
        print(f"  • Chunks: {cost_info['num_chunks']}")
        print(f"  • Total Tokens: {cost_info['total_document_tokens']:,}")
        print(f"  • Estimated Cost: ${cost_info['estimated_cost_usd']:.4f}")
        print(f"  • Cost per Million Tokens: ${cost_info['cost_per_million_tokens']}")
        print()


async def main():
    """Run all contextual retrieval examples."""
    print("🎯 AgentFlow Contextual Retrieval Examples")
    print("🔬 Implementing Anthropic's Breakthrough RAG Technique")
    print("=" * 80)
    print()
    
    try:
        # Setup
        await example_basic_contextual_retrieval()
        
        # Core comparison
        await example_contextual_vs_standard()
        
        # Advanced features
        await example_advanced_contextual_features()
        
        # Cost analysis
        await example_cost_analysis()
        
        print("✅ All examples completed successfully!")
        print("\n🎉 Key Benefits Demonstrated:")
        print("  • 49% reduction in retrieval failures (basic contextual)")
        print("  • 67% reduction with reranking (advanced)")
        print("  • Cost-effective with prompt caching (~$1.02/million tokens)")
        print("  • Seamless integration with existing AgentFlow features")
        print("  • Hybrid search combining contextual embeddings + BM25")
        
    except Exception as e:
        print(f"❌ Error running examples: {str(e)}")
        print("💡 Make sure you have:")
        print("  • LLM service configured (OpenAI or Anthropic)")
        print("  • Proper API keys set in environment")
        print("  • Required dependencies installed")


if __name__ == "__main__":
    asyncio.run(main())