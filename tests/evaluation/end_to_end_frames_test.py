#!/usr/bin/env python3
"""
End-to-End FRAMES Evaluation Test

Creates the FRAMES knowledge base and runs evaluation in the same process
to ensure proper registration and retrieval.
"""

import asyncio
import sys
from pathlib import Path

# Add agentflow to Python path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from tests.evaluation.frames_benchmark import FramesBenchmarkRunner
from tests.evaluation.rag_evaluator import RAGEvaluator
from tools.internal.retrieval import search_knowledge_bases

# Mark all tests in this module
pytestmark = [pytest.mark.evaluation, pytest.mark.real_api, pytest.mark.very_slow]

logger = get_logger()


async def create_and_test_frames_kb():
    """Create FRAMES KB and test it end-to-end"""

    print("🚀 END-TO-END FRAMES EVALUATION TEST")
    print("=" * 60)

    # Step 1: Create and register FRAMES KB
    print("\n📚 Step 1: Creating FRAMES Knowledge Base")
    print("-" * 40)

    corpus_dir = Path.cwd() / "frames_wikipedia_corpus" / "text_corpus"
    txt_files = list(corpus_dir.glob("*.txt"))[:20]  # Use 20 articles for good coverage

    if len(txt_files) == 0:
        print("❌ No Wikipedia articles found!")
        print(
            "💡 Please run: python tests/evaluation/frames_knowledge_builder.py --max-articles 50"
        )
        return

    print(f"📄 Found {len(txt_files)} Wikipedia articles")
    print(f"📋 Sample articles: {[f.name[:25] for f in txt_files[:3]]}...")

    # Create KB with individual file paths
    kb = KnowledgeBase(
        name="frames_test_kb",
        description=f"FRAMES Wikipedia KB ({len(txt_files)} articles) for End-to-End Test",
        source_paths=[str(f) for f in txt_files],
        vector_db_type="faiss",
        chunk_size=1000,
        chunk_overlap=200,
        enable_reranking=False,
        enable_query_rewriting=False,
        enable_contextual_retrieval=False,
        search_type="hybrid",
        tags=["frames", "test", "registered"],
    )

    # Initialize and register
    await kb.initialize()
    await KnowledgeBase.register(kb, auto_initialize=False)

    print(f"✅ KB created and registered: {kb.name}")

    # Step 2: Test KB registration and search
    print("\n🔍 Step 2: Testing Knowledge Base Search")
    print("-" * 40)

    # Verify registration
    all_kbs = KnowledgeBase.get_all()
    print(f"📋 Registered KBs: {len(all_kbs)}")
    for kb_instance in all_kbs:
        print(f"  - {kb_instance.name}")

    # Test direct KB search
    print("\n🎯 Testing direct KB search...")
    direct_results = await kb.search("Olympics", top_k=3)
    print(f"Direct search results: {len(direct_results)}")

    for i, result in enumerate(direct_results[:2]):
        score = getattr(result, "score", result.metadata.get("score", "N/A"))
        print(f"  {i+1}. Score: {score} - {result.content[:80]}...")

    # Test global search function
    print("\n🌐 Testing global search function...")
    global_result = await search_knowledge_bases(
        query="Olympics", top_k=3, search_type="hybrid"
    )

    global_results = global_result.get("results", [])
    print(f"Global search results: {len(global_results)}")

    for i, result in enumerate(global_results[:2]):
        score = result.get("score", "N/A")
        content = result.get("content", "")
        print(f"  {i+1}. Score: {score} - {content[:80]}...")

    # Step 3: Run actual FRAMES evaluation
    print("\n🎯 Step 3: Running FRAMES Evaluation")
    print("-" * 40)

    # Initialize evaluator
    evaluator = RAGEvaluator(
        evaluation_model="openai/gpt-4o-mini",
        enable_llm_evaluation=True,
        enable_traditional_metrics=True,
    )

    # Initialize benchmark runner
    runner = FramesBenchmarkRunner(
        benchmark_file="frames_benchmark.tsv",
        evaluator=evaluator,
        max_questions=3,  # Just 3 questions for testing
    )

    # Custom search configuration optimized for our KB
    search_config = {
        "top_k": 10,
        "search_type": "hybrid",
        "similarity_threshold": 0.1,  # Lower threshold since we have limited articles
        "enable_query_rewrite": False,  # Disable LLM features for now
        "enable_query_expansion": False,
        "enable_hyde": False,
        "enable_surrounding_chunks": False,
    }

    print(f"⚙️ Search Configuration: {search_config}")

    # Run evaluation
    results = await runner.run_evaluation(
        kb_search_config=search_config,
        parallel_workers=1,
        save_results=True,
        results_dir="end_to_end_results",
    )

    # Display results
    print("\n📊 EVALUATION RESULTS")
    print("-" * 40)
    print(f"📝 Questions Evaluated: {results.total_questions}")
    print(f"✅ Successful Evaluations: {results.successful_evaluations}")
    print(f"🎯 Overall Accuracy: {results.overall_accuracy:.1%}")
    print(f"📊 Context Relevance: {results.mean_context_relevance:.1%}")
    print(f"📚 Context Sufficiency: {results.mean_context_sufficiency:.1%}")
    print(f"🚨 Hallucination Rate: {results.hallucination_rate:.1%}")

    # Show sample result
    if results.individual_results:
        sample = results.individual_results[0]
        print("\n📝 Sample Question:")
        print(f"  Q: {sample.question[:100]}...")
        print(f"  Gold: {sample.gold_answer}")
        print(f"  Predicted: {sample.predicted_answer}")
        print(f"  Retrieved chunks: {len(sample.retrieved_context)}")

        if sample.retrieved_context:
            print(
                f"  Best match: {sample.retrieved_context[0].get('content', '')[:100]}..."
            )

    # Final comparison to baselines
    print("\n🏆 BASELINE COMPARISON")
    print("-" * 40)
    accuracy_pct = results.overall_accuracy * 100

    baselines = {
        "Naive prompting": 40.8,
        "BM25 retrieval": 47.4,
        "Multi-step retrieval": 66.0,
        "Oracle retrieval": 72.9,
    }

    for name, baseline in baselines.items():
        diff = accuracy_pct - baseline
        symbol = "🔥" if diff > 5 else "✅" if diff > 0 else "⚠️" if diff > -5 else "❌"
        print(
            f"  {symbol} {name}: {baseline}% vs Our {accuracy_pct:.1f}% ({diff:+.1f}%)"
        )

    print("\n✅ End-to-end test completed!")
    return results


if __name__ == "__main__":
    asyncio.run(create_and_test_frames_kb())
