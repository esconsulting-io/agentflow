#!/usr/bin/env python3
"""
RAG Evaluation Framework Demo

This script demonstrates how to use the comprehensive RAG evaluation framework
to benchmark your system against the Google FRAMES dataset and industry standards.
"""

import asyncio
import json
import sys
from pathlib import Path

# Add agentflow to Python path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from tests.evaluation.rag_evaluator import RAGEvaluator
from tests.evaluation.frames_benchmark import FramesBenchmarkRunner
from tests.evaluation.evaluation_metrics import AdvancedEvaluationMetrics, BenchmarkComparison
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

async def demo_single_question_evaluation():
    """Demo: Evaluate a single question through the complete RAG pipeline"""
    
    print("🔍 DEMO: Single Question Evaluation")
    print("=" * 50)
    
    # Initialize evaluator
    try:
        evaluator = RAGEvaluator(
            evaluation_model="openai/gpt-4",
            enable_llm_evaluation=True,
            enable_traditional_metrics=True
        )
    except RuntimeError as e:
        print(f"❌ Failed to initialize evaluator: {e}")
        print("💡 Make sure OPENAI_API_KEY is set in your .env file")
        return
    
    # Evaluate a sample question
    result = await evaluator.evaluate_single_question(
        question_id="demo_1",
        question="What is the capital of France?",
        gold_answer="Paris",
        reasoning_types=["Multiple constraints"],
        wiki_links=["https://en.wikipedia.org/wiki/Paris"]
    )
    
    # Display results
    print(f"📊 Evaluation Results:")
    print(f"   Question: {result.question}")
    print(f"   Gold Answer: {result.gold_answer}")
    print(f"   Predicted Answer: {result.predicted_answer}")
    print(f"   Context Relevance: {result.context_relevance:.2f}")
    print(f"   Answer Correctness: {result.answer_correctness:.2f}")
    print(f"   Answer Faithfulness: {result.answer_faithfulness:.2f}")
    print(f"   Exact Match: {result.exact_match}")
    print(f"   Semantic Similarity: {result.semantic_similarity:.2f}")
    print("")

def demo_evaluation_metrics():
    """Demo: Calculate advanced evaluation metrics"""
    
    print("📈 DEMO: Advanced Evaluation Metrics")
    print("=" * 50)
    
    # Initialize metrics calculator
    metrics_calc = AdvancedEvaluationMetrics()
    
    # Sample data
    predicted_answer = "Machine learning is a branch of artificial intelligence"
    gold_answer = "Machine learning is artificial intelligence"
    
    # Calculate comprehensive metrics
    detailed_metrics = metrics_calc.calculate_comprehensive_metrics(
        predicted_answer=predicted_answer,
        gold_answer=gold_answer
    )
    
    # Display metrics
    print(f"📊 Detailed Metrics:")
    print(f"   Exact Match: {detailed_metrics.exact_match}")
    print(f"   F1 Score: {detailed_metrics.f1_score:.3f}")
    print(f"   Token Overlap: {detailed_metrics.token_overlap:.3f}")
    print(f"   BLEU-1: {detailed_metrics.bleu_1:.3f}")
    print(f"   BLEU-4: {detailed_metrics.bleu_4:.3f}")
    print(f"   ROUGE-L: {detailed_metrics.rouge_l:.3f}")
    print(f"   Semantic Similarity: {detailed_metrics.semantic_similarity:.3f}")
    print("")

def demo_benchmark_comparison():
    """Demo: Compare results to published baselines"""
    
    print("🏆 DEMO: Benchmark Comparison")
    print("=" * 50)
    
    # Initialize comparison
    comparison = BenchmarkComparison()
    
    # Simulate our system's performance (60% accuracy)
    our_results = {"overall_accuracy": 0.60}
    
    # Generate comparison report
    report = comparison.generate_benchmark_report(our_results)
    print(report)
    print("")

async def demo_mini_frames_evaluation():
    """Demo: Run a mini FRAMES evaluation with limited questions"""
    
    print("🎯 DEMO: Mini FRAMES Benchmark")
    print("=" * 50)
    
    try:
        # Check if FRAMES data exists
        frames_file = Path("frames_benchmark.tsv")
        if not frames_file.exists():
            print("⚠️ FRAMES benchmark file not found. Download it first:")
            print("   curl -o frames_benchmark.tsv https://huggingface.co/datasets/google/frames-benchmark/raw/main/test.tsv")
            return
        
        # Initialize runner with limited questions for demo
        runner = FramesBenchmarkRunner(
            benchmark_file="frames_benchmark.tsv",
            max_questions=3,  # Just 3 questions for demo
            reasoning_type_filter=["Multiple constraints"]  # Focus on one type
        )
        
        print(f"📝 Loaded {len(runner.questions_df)} questions for evaluation")
        
        # Run evaluation
        print("🚀 Running evaluation...")
        results = await runner.run_evaluation(
            parallel_workers=2,
            save_results=True,
            results_dir="demo_results"
        )
        
        # Generate and display report
        report = runner.generate_performance_report(results)
        print(report)
        
        # Show sample results
        if results.individual_results:
            sample_result = results.individual_results[0]
            print("\n📝 Sample Question Result:")
            print(f"   Question: {sample_result.question[:100]}...")
            print(f"   Gold Answer: {sample_result.gold_answer}")
            print(f"   Predicted: {sample_result.predicted_answer[:100]}...")
            print(f"   Score: {sample_result.answer_correctness:.2f}")
        
    except Exception as e:
        logger.error(f"Demo FRAMES evaluation failed: {e}")
        print(f"❌ Demo failed: {e}")

async def demo_custom_search_config():
    """Demo: Using custom search configuration"""
    
    print("⚙️ DEMO: Custom Search Configuration")
    print("=" * 50)
    
    # Define custom search configuration
    custom_config = {
        "top_k": 15,
        "search_type": "hybrid",
        "similarity_threshold": 0.25,
        "enable_query_rewrite": True,
        "enable_query_expansion": True,
        "enable_hyde": True,
        "enable_surrounding_chunks": True,
        "neighboring_chunks_count": 2,
        "dynamic_threshold_percentile": 75.0,
        "mmr_lambda": 0.7
    }
    
    # Save config to file
    config_file = Path("demo_search_config.json")
    with open(config_file, 'w') as f:
        json.dump(custom_config, f, indent=2)
    
    print(f"💾 Saved custom search config to: {config_file}")
    print("📋 Configuration:")
    for key, value in custom_config.items():
        print(f"   {key}: {value}")
    
    print(f"\n🔧 Use this config with:")
    print(f"   python run_frames_benchmark.py --config {config_file}")
    print("")

def show_usage_examples():
    """Show practical usage examples"""
    
    print("💡 USAGE EXAMPLES")
    print("=" * 50)
    
    examples = [
        ("Quick test with 20 questions", "python run_frames_benchmark.py --max-questions 20"),
        ("Focus on numerical reasoning", 'python run_frames_benchmark.py --reasoning-types "Numerical reasoning"'),
        ("Use custom config", "python run_frames_benchmark.py --config search_config.json"),
        ("Parallel evaluation", "python run_frames_benchmark.py --parallel-workers 5"),
        ("Create sample config", "python run_frames_benchmark.py create-config"),
        ("Verbose logging", "python run_frames_benchmark.py --verbose"),
    ]
    
    for description, command in examples:
        print(f"🔹 {description}:")
        print(f"   {command}")
        print("")

async def main():
    """Run all demos"""
    print("🚀 RAG EVALUATION FRAMEWORK DEMO")
    print("=" * 60)
    print("")
    
    # Run demos
    await demo_single_question_evaluation()
    demo_evaluation_metrics()
    demo_benchmark_comparison()
    await demo_mini_frames_evaluation()
    await demo_custom_search_config()
    show_usage_examples()
    
    print("✅ Demo completed! Check the evaluation_results/ directory for outputs.")
    print("\n🎯 Next Steps:")
    print("1. Run full FRAMES evaluation: python run_frames_benchmark.py")
    print("2. Optimize your search configuration based on results")
    print("3. Set up continuous evaluation for production monitoring")
    print("4. Compare different model configurations")

if __name__ == "__main__":
    asyncio.run(main())
