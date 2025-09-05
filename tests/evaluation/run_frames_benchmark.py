#!/usr/bin/env python3
"""
Run FRAMES Benchmark Evaluation

This script runs the complete FRAMES benchmark evaluation against the current
RAG system and generates comprehensive performance reports.

Usage:
    python run_frames_benchmark.py [options]

Examples:
    # Run full evaluation
    python run_frames_benchmark.py
    
    # Run with limited questions for testing
    python run_frames_benchmark.py --max-questions 20
    
    # Run only specific reasoning types
    python run_frames_benchmark.py --reasoning-types "Multiple constraints" "Numerical reasoning"
    
    # Use custom search configuration
    python run_frames_benchmark.py --config search_config.json
"""

import asyncio
import argparse
import json
import sys
from pathlib import Path
from typing import Dict, Any, List, Optional

# Add agentflow to Python path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from tests.evaluation.frames_benchmark import FramesBenchmarkRunner
from tests.evaluation.rag_evaluator import RAGEvaluator
from framework.llm.llm_service import LLMService
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

async def main():
    parser = argparse.ArgumentParser(description="Run FRAMES benchmark evaluation")
    
    parser.add_argument(
        "--benchmark-file", 
        default="frames_benchmark.tsv",
        help="Path to FRAMES benchmark TSV file"
    )
    
    parser.add_argument(
        "--max-questions", 
        type=int,
        help="Maximum number of questions to evaluate (default: all)"
    )
    
    parser.add_argument(
        "--reasoning-types",
        nargs='+',
        help="Filter to specific reasoning types"
    )
    
    parser.add_argument(
        "--config",
        help="JSON file with search configuration"
    )
    
    parser.add_argument(
        "--evaluation-model",
        default="openai/gpt-4",
        help="Model to use for LLM-based evaluation"
    )
    
    parser.add_argument(
        "--parallel-workers",
        type=int,
        default=3,
        help="Number of parallel evaluation workers"
    )
    
    parser.add_argument(
        "--output-dir",
        default="evaluation_results",
        help="Directory to save results"
    )
    
    parser.add_argument(
        "--create-sample-kb",
        action="store_true",
        help="Create a sample Wikipedia KB for testing"
    )
    
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose logging"
    )
    
    args = parser.parse_args()
    
    if args.verbose:
        import logging
        logging.getLogger().setLevel(logging.INFO)
    
    # Load search configuration if provided
    search_config = None
    if args.config:
        with open(args.config) as f:
            search_config = json.load(f)
    
    try:
        logger.info("🚀 Starting FRAMES benchmark evaluation")
        
        # Initialize evaluator
        evaluator = RAGEvaluator(
            evaluation_model=args.evaluation_model,
            enable_llm_evaluation=True,
            enable_traditional_metrics=True
        )
        
        # Initialize benchmark runner
        runner = FramesBenchmarkRunner(
            benchmark_file=args.benchmark_file,
            evaluator=evaluator,
            max_questions=args.max_questions,
            reasoning_type_filter=args.reasoning_types
        )
        
        # Create sample KB if requested
        if args.create_sample_kb:
            logger.info("Creating sample Wikipedia knowledge base...")
            kb = await runner.create_wikipedia_knowledge_base()
            logger.info(f"Created knowledge base: {kb.name}")
        
        # Run evaluation
        logger.info("Running benchmark evaluation...")
        results = await runner.run_evaluation(
            kb_search_config=search_config,
            parallel_workers=args.parallel_workers,
            save_results=True,
            results_dir=args.output_dir
        )
        
        # Generate and display report
        report = runner.generate_performance_report(results)
        print(report)
        
        # Save report to file
        output_path = Path(args.output_dir)
        output_path.mkdir(exist_ok=True)
        
        timestamp = results.evaluation_time.strftime("%Y%m%d_%H%M%S")
        report_file = output_path / f"frames_benchmark_report_{timestamp}.txt"
        
        with open(report_file, 'w') as f:
            f.write(report)
        
        logger.info(f"📊 Evaluation complete! Report saved to: {report_file}")
        
        # Return exit code based on performance
        if results.overall_accuracy >= 0.5:  # 50% threshold
            logger.info("✅ Performance meets threshold")
            return 0
        else:
            logger.warning("⚠️ Performance below threshold")
            return 1
            
    except Exception as e:
        logger.error(f"❌ Evaluation failed: {e}")
        import traceback
        traceback.print_exc()
        return 1

def create_sample_search_config():
    """Create a sample search configuration file"""
    config = {
        "top_k": 15,
        "search_type": "hybrid",
        "similarity_threshold": 0.25,
        "enable_query_rewrite": True,
        "enable_query_expansion": True,
        "enable_hyde": True,
        "enable_surrounding_chunks": True,
        "neighboring_chunks_count": 2,
        "enable_reranking": True,
        "reranker_top_n": 10,
        "dynamic_threshold_percentile": 75.0,
        "mmr_lambda": 0.7
    }
    
    with open("frames_search_config.json", "w") as f:
        json.dump(config, f, indent=2)
    
    print("Sample search configuration saved to: frames_search_config.json")

if __name__ == "__main__":
    # Handle special commands
    if len(sys.argv) > 1 and sys.argv[1] == "create-config":
        create_sample_search_config()
        sys.exit(0)
    
    # Run main evaluation
    exit_code = asyncio.run(main())
    sys.exit(exit_code)



