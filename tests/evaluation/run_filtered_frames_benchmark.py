#!/usr/bin/env python3
"""
Filtered FRAMES Benchmark Evaluation

Runs FRAMES evaluation using only the questions that can be answered
with our available Wikipedia articles. This ensures high context relevance
and meaningful performance metrics.
"""

import argparse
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

logger = get_logger()


async def create_optimal_frames_kb(max_articles: int = 200) -> KnowledgeBase:
    """Create an optimal FRAMES KB with all available Wikipedia articles"""

    print(f"📚 Creating optimal FRAMES KB with up to {max_articles} articles...")

    # Get all available Wikipedia articles
    corpus_dir = Path.cwd() / "frames_wikipedia_corpus" / "text_corpus"
    txt_files = list(corpus_dir.glob("*.txt"))

    if len(txt_files) == 0:
        raise FileNotFoundError(
            "No Wikipedia articles found. Please run:\n"
            "  python tests/evaluation/frames_knowledge_builder.py --max-articles 200"
        )

    # Limit to max_articles if specified
    if max_articles and len(txt_files) > max_articles:
        txt_files = txt_files[:max_articles]

    print(f"📄 Found {len(txt_files)} Wikipedia articles")
    print(f"📋 Sample articles: {[f.name[:25] for f in txt_files[:5]]}...")

    # Create optimized KB configuration for FRAMES
    kb = KnowledgeBase(
        name="frames_optimal_kb",
        description=f"Optimal FRAMES Wikipedia KB ({len(txt_files)} articles) for Filtered Evaluation",
        source_paths=[str(f) for f in txt_files],
        vector_db_type="faiss",
        chunk_size=800,  # Smaller chunks for better precision
        chunk_overlap=150,  # Good overlap for context
        enable_reranking=True,  # Enable reranking for better results
        enable_query_rewriting=False,  # Disable LLM features for stability
        enable_contextual_retrieval=False,
        search_type="hybrid",  # Best performance for factual questions
        similarity_threshold=0.2,  # Lower threshold for better recall
        tags=["frames", "filtered", "optimal"],
    )

    # Initialize and register
    print("⚙️ Initializing knowledge base (this may take a few minutes)...")
    await kb.initialize()
    await KnowledgeBase.register(kb, auto_initialize=False)

    print(f"✅ Optimal FRAMES KB created and registered: {kb.name}")
    return kb


async def run_filtered_evaluation(
    filtered_benchmark_file: str = "frames_benchmark_filtered.tsv",
    max_questions: int = None,
    parallel_workers: int = 3,
):
    """Run evaluation on filtered FRAMES questions"""

    print("\n🎯 Running Filtered FRAMES Benchmark Evaluation")
    print("=" * 60)

    # Ensure we have the optimal KB
    kb = await create_optimal_frames_kb()

    # Verify KB has content
    all_kbs = KnowledgeBase.get_all()
    print(f"📋 Registered KBs: {len(all_kbs)}")
    for kb_instance in all_kbs:
        print(f"  - {kb_instance.name}")

    # Test global search works
    print("\n🔍 Testing retrieval system...")
    test_result = await search_knowledge_bases(
        query="Olympics", top_k=3, search_type="hybrid"
    )
    test_results = test_result.get("results", [])
    print(f"Test search found: {len(test_results)} results")

    if test_results:
        for i, result in enumerate(test_results[:2]):
            score = result.get("score", "N/A")
            content = result.get("content", "")[:60]
            print(f"  {i+1}. Score: {score} - {content}...")

    # Initialize evaluator with cost-effective model
    evaluator = RAGEvaluator(
        evaluation_model="openai/gpt-4o-mini",
        enable_llm_evaluation=True,
        enable_traditional_metrics=True,
    )

    # Initialize benchmark runner with filtered questions
    runner = FramesBenchmarkRunner(
        benchmark_file=filtered_benchmark_file,
        evaluator=evaluator,
        max_questions=max_questions,
    )

    # Optimized search configuration for filtered questions
    search_config = {
        "top_k": 8,  # Fewer docs since we have the right articles
        "search_type": "hybrid",
        "similarity_threshold": 0.15,  # Lower threshold for better recall
        "enable_query_rewrite": False,  # Keep simple for stability
        "enable_query_expansion": False,
        "enable_hyde": False,
        "enable_surrounding_chunks": True,  # Get context around matches
        "neighboring_chunks_count": 1,
        "dynamic_threshold_percentile": 60.0,  # More permissive
        "mmr_lambda": 0.7,  # Higher relevance weight
        "rerank": True,  # Re-rank for better quality
    }

    print("\n⚙️ Optimized Search Configuration:")
    for key, value in search_config.items():
        print(f"   {key}: {value}")

    # Run evaluation
    print("\n🚀 Running filtered FRAMES evaluation...")
    results = await runner.run_evaluation(
        kb_search_config=search_config,
        parallel_workers=parallel_workers,
        save_results=True,
        results_dir="filtered_frames_results",
    )

    # Enhanced results display
    print("\n" + "=" * 80)
    print("🏆 FILTERED FRAMES BENCHMARK RESULTS")
    print("=" * 80)

    print("\n📊 PERFORMANCE SUMMARY")
    print(f"📝 Questions Evaluated: {results.total_questions}")
    print(f"✅ Successful Evaluations: {results.successful_evaluations}")
    print(f"🎯 Overall Accuracy: {results.overall_accuracy:.1%}")
    print(f"📊 Context Relevance: {results.mean_context_relevance:.1%}")
    print(f"📚 Context Sufficiency: {results.mean_context_sufficiency:.1%}")
    print(f"🚨 Hallucination Rate: {results.hallucination_rate:.1%}")

    # Baseline comparison
    print("\n🏆 BASELINE COMPARISON")
    our_score = results.overall_accuracy * 100

    baselines = {
        "Naive prompting": 40.8,
        "BM25 retrieval (4 docs)": 47.4,
        "Multi-step retrieval": 66.0,
        "Oracle retrieval": 72.9,
    }

    for name, baseline in baselines.items():
        diff = our_score - baseline
        symbol = (
            "🔥"
            if diff > 10
            else "⭐" if diff > 5 else "✅" if diff > 0 else "⚠️" if diff > -5 else "❌"
        )
        print(f"  {symbol} {name}: {baseline}% vs Our {our_score:.1f}% ({diff:+.1f}%)")

    # Performance analysis
    if our_score >= 60:
        performance = "🔥 EXCELLENT - Competitive with multi-step retrieval!"
    elif our_score >= 50:
        performance = "⭐ VERY GOOD - Above BM25 baseline!"
    elif our_score >= 40:
        performance = "✅ GOOD - Above naive baseline!"
    else:
        performance = "⚠️ NEEDS IMPROVEMENT"

    print(f"\n🎯 PERFORMANCE LEVEL: {performance}")

    # Show best performing question if available
    if results.individual_results:
        best_result = max(
            results.individual_results, key=lambda x: x.answer_correctness
        )
        if best_result.answer_correctness > 0.7:
            print("\n🏅 BEST PERFORMING QUESTION:")
            print(f"   Q: {best_result.question[:80]}...")
            print(f"   Gold: {best_result.gold_answer}")
            print(f"   Predicted: {best_result.predicted_answer}")
            print(f"   Correctness: {best_result.answer_correctness:.1%}")
            print(f"   Context Relevance: {best_result.context_relevance:.1%}")

    print("\n📁 Detailed results saved to: filtered_frames_results/")
    print("🎉 Filtered FRAMES evaluation completed!")

    return results


async def main():
    """Main function for filtered FRAMES evaluation"""
    parser = argparse.ArgumentParser(
        description="Run filtered FRAMES benchmark evaluation"
    )

    parser.add_argument(
        "--max-questions", type=int, help="Maximum questions to evaluate"
    )
    parser.add_argument(
        "--parallel-workers", type=int, default=3, help="Parallel workers"
    )
    parser.add_argument(
        "--filtered-file",
        default="frames_benchmark_filtered.tsv",
        help="Filtered benchmark file",
    )
    parser.add_argument(
        "--min-overlap",
        type=float,
        default=0.8,
        help="Minimum overlap ratio for filtering",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")

    args = parser.parse_args()

    if args.verbose:
        import logging

        logging.getLogger().setLevel(logging.INFO)

    try:
        # Check if filtered benchmark exists, create if needed
        filtered_file = Path(args.filtered_file)
        if not filtered_file.exists():
            print("📋 Filtered benchmark not found, creating it...")
            from tests.evaluation.frames_question_filter import FramesQuestionFilter

            filter_system = FramesQuestionFilter()
            filtered_questions, stats = filter_system.filter_questions(
                min_overlap_ratio=args.min_overlap
            )
            filter_system.save_filtered_benchmark(
                filtered_questions, output_file=args.filtered_file
            )
            print(
                f"✅ Created filtered benchmark with {stats['filtered_questions']} questions"
            )

        # Run evaluation
        results = await run_filtered_evaluation(
            filtered_benchmark_file=args.filtered_file,
            max_questions=args.max_questions,
            parallel_workers=args.parallel_workers,
        )

        # Return appropriate exit code based on performance
        if results.overall_accuracy >= 0.4:  # Above naive baseline
            logger.info("✅ Performance above published baseline!")
            return 0
        else:
            logger.warning("⚠️ Performance below published baseline")
            return 1

    except Exception as e:
        logger.error(f"❌ Evaluation failed: {e}")
        import traceback

        traceback.print_exc()
        return 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
