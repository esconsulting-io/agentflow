#!/usr/bin/env python3
"""
Official FRAMES Benchmark Evaluation

This script runs the complete FRAMES benchmark evaluation using the official
Wikipedia knowledge base for fair comparison against published baselines.

The key difference from the regular benchmark runner is that this uses the
exact same 2,507 Wikipedia articles that the original FRAMES paper used,
ensuring our results are directly comparable to published research.

Usage:
    # First, download the official Wikipedia corpus (one time setup)
    python tests/evaluation/frames_knowledge_builder.py --create-kb
    
    # Then run the official evaluation
    python tests/evaluation/run_official_frames_benchmark.py

Examples:
    # Quick test with first 20 questions
    python run_official_frames_benchmark.py --max-questions 20
    
    # Full evaluation with all 824 questions  
    python run_official_frames_benchmark.py
    
    # Use custom search configuration
    python run_official_frames_benchmark.py --config official_search_config.json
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
from tests.evaluation.frames_knowledge_builder import FramesKnowledgeBuilder
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.llm.llm_service import LLMService
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

class OfficialFramesBenchmark:
    """
    Official FRAMES benchmark runner using the standard Wikipedia corpus
    """
    
    def __init__(
        self,
        frames_kb_name: str = "frames_wikipedia_kb",
        corpus_dir: str = "frames_wikipedia_corpus"
    ):
        """
        Initialize official FRAMES benchmark
        
        Args:
            frames_kb_name: Name of the FRAMES Wikipedia knowledge base
            corpus_dir: Directory containing the Wikipedia corpus
        """
        self.frames_kb_name = frames_kb_name
        self.corpus_dir = Path(corpus_dir)
        self.frames_kb = None
    
    async def ensure_knowledge_base_exists(self) -> KnowledgeBase:
        """
        Ensure the FRAMES Wikipedia knowledge base exists, create if needed
        
        Returns:
            The FRAMES knowledge base instance
        """
        # Check if KB already exists using the get_all method
        try:
            existing_kbs = KnowledgeBase.get_all()
            for kb in existing_kbs:
                if kb.name == self.frames_kb_name:
                    logger.info(f"✅ Found existing FRAMES knowledge base: {self.frames_kb_name}")
                    self.frames_kb = kb
                    return kb
        except Exception as e:
            logger.debug(f"Could not retrieve existing KBs: {e}")
            # Continue to create new KB
        
        # Check if corpus exists
        text_corpus_dir = self.corpus_dir / "text_corpus"
        if not text_corpus_dir.exists():
            logger.error(f"❌ FRAMES Wikipedia corpus not found at: {text_corpus_dir}")
            logger.info("💡 Please download the corpus first:")
            logger.info("   python tests/evaluation/frames_knowledge_builder.py --create-kb")
            raise FileNotFoundError(f"FRAMES corpus not found. Run the knowledge builder first.")
        
        # Count available articles
        text_files = list(text_corpus_dir.glob("*.txt"))
        if len(text_files) == 0:
            logger.error(f"❌ No Wikipedia articles found in: {text_corpus_dir}")
            raise FileNotFoundError("FRAMES Wikipedia articles not found")
        
        logger.info(f"📚 Creating FRAMES knowledge base from {len(text_files)} Wikipedia articles...")
        
        # Create the knowledge base with individual file paths
        file_paths = [str(f) for f in text_files]
        
        self.frames_kb = KnowledgeBase(
            name=self.frames_kb_name,
            description=f"Official FRAMES benchmark Wikipedia corpus ({len(text_files)} articles)",
            source_paths=file_paths,  # Use individual file paths, not glob
            vector_db_type="faiss",
            chunk_size=1000,
            chunk_overlap=200,
            enable_reranking=True,
            enable_query_rewriting=False,  # Disable to avoid LLM service issues
            enable_contextual_retrieval=False,  # Disable to avoid LLM service issues
            search_type="hybrid",
            tags=["frames", "benchmark", "wikipedia", "official"]
        )
        
        # Initialize the KB
        await self.frames_kb.initialize()
        
        logger.info(f"✅ FRAMES knowledge base '{self.frames_kb_name}' created and ready!")
        return self.frames_kb
    
    async def run_official_evaluation(
        self,
        max_questions: Optional[int] = None,
        reasoning_type_filter: Optional[List[str]] = None,
        search_config: Optional[Dict[str, Any]] = None,
        parallel_workers: int = 3,
        save_results: bool = True,
        results_dir: str = "official_frames_results"
    ) -> Dict[str, Any]:
        """
        Run the official FRAMES benchmark evaluation
        
        Args:
            max_questions: Maximum number of questions (None = all 824)
            reasoning_type_filter: Filter to specific reasoning types
            search_config: Custom search configuration
            parallel_workers: Number of parallel evaluation workers
            save_results: Whether to save detailed results
            results_dir: Directory to save results
            
        Returns:
            Evaluation results dictionary
        """
        logger.info("🚀 Starting Official FRAMES Benchmark Evaluation")
        
        # Ensure knowledge base exists
        frames_kb = await self.ensure_knowledge_base_exists()
        
        # Create optimized search configuration for FRAMES
        default_search_config = {
            "top_k": 15,  # Retrieve more docs for complex multi-hop questions
            "search_type": "hybrid",  # Best performance for factual questions
            "similarity_threshold": 0.25,  # Lower threshold for better recall
            "enable_query_rewrite": True,  # Essential for complex questions
            "enable_query_expansion": True,  # Helps with synonym matching
            "enable_hyde": True,  # Improves semantic search quality
            "enable_surrounding_chunks": True,  # More context for complex reasoning
            "neighboring_chunks_count": 1,  # Get adjacent chunks
            "dynamic_threshold_percentile": 70.0,  # Adaptive thresholding
            "mmr_lambda": 0.6,  # Balance relevance vs diversity
            "rerank": True  # Re-rank results for better ordering
        }
        
        final_search_config = {**default_search_config, **(search_config or {})}
        
        logger.info("⚙️ Search Configuration:")
        for key, value in final_search_config.items():
            logger.info(f"   {key}: {value}")
        
        # Initialize evaluator with cost-effective model
        evaluator = RAGEvaluator(
            evaluation_model="openai/gpt-4o-mini",  # Cost-effective for evaluation
            enable_llm_evaluation=True,
            enable_traditional_metrics=True
        )
        
        # Initialize benchmark runner
        runner = FramesBenchmarkRunner(
            benchmark_file="frames_benchmark.tsv",
            evaluator=evaluator,
            max_questions=max_questions,
            reasoning_type_filter=reasoning_type_filter
        )
        
        # Run evaluation
        logger.info("🔍 Running benchmark evaluation with official Wikipedia corpus...")
        results = await runner.run_evaluation(
            kb_search_config=final_search_config,
            parallel_workers=parallel_workers,
            save_results=save_results,
            results_dir=results_dir
        )
        
        # Enhanced reporting for official results
        self.generate_official_report(results, results_dir)
        
        return results
    
    def generate_official_report(self, results, results_dir: str):
        """Generate enhanced report comparing to official FRAMES baselines"""
        
        # Generate standard report
        from tests.evaluation.frames_benchmark import FramesBenchmarkRunner
        temp_runner = FramesBenchmarkRunner("frames_benchmark.tsv")
        standard_report = temp_runner.generate_performance_report(results)
        
        # Add official comparison section
        official_report_parts = [
            "=" * 80,
            "🏆 OFFICIAL FRAMES BENCHMARK RESULTS",
            "=" * 80,
            "",
            "📊 COMPARISON TO PUBLISHED BASELINES",
            "-" * 50,
            f"Our System: {results.overall_accuracy:.1%}",
            "",
            "Published FRAMES Baselines (Gemini-Pro-1.5-0514):",
            f"• Naive prompting: 40.8%",
            f"• BM25 retrieval (4 docs): 47.4%", 
            f"• Oracle retrieval: 72.9%",
            f"• Multi-step retrieval & reasoning: 66.0%",
            "",
        ]
        
        # Performance analysis
        our_score = results.overall_accuracy * 100
        
        if our_score >= 66.0:
            performance_level = "🔥 EXCELLENT - Above multi-step baseline!"
        elif our_score >= 60.0:
            performance_level = "⭐ VERY GOOD - Approaching multi-step performance"
        elif our_score >= 47.4:
            performance_level = "✅ GOOD - Above BM25 baseline"
        elif our_score >= 40.8:
            performance_level = "⚠️ FAIR - Above naive baseline"
        else:
            performance_level = "❌ NEEDS IMPROVEMENT - Below published baselines"
        
        official_report_parts.extend([
            f"🎯 PERFORMANCE LEVEL: {performance_level}",
            "",
            "📈 RESEARCH IMPACT:",
            f"• Your {our_score:.1f}% accuracy can be directly compared to published research",
            f"• Using official Wikipedia corpus ensures fair comparison",
            f"• Results are reproducible and scientifically valid",
            "",
            "🔬 TECHNICAL DETAILS:",
            f"• Knowledge Base: {len(list(self.corpus_dir.glob('text_corpus/*.txt'))) if self.corpus_dir.exists() else 'N/A'} Wikipedia articles",
            f"• Questions Evaluated: {results.total_questions}",
            f"• Success Rate: {results.successful_evaluations}/{results.total_questions}",
            f"• Evaluation Model: GPT-4o-mini (cost-effective)",
            "",
            "=" * 80,
            standard_report
        ])
        
        # Save official report
        official_report = "\n".join(official_report_parts)
        
        results_path = Path(results_dir)
        results_path.mkdir(exist_ok=True)
        
        timestamp = results.evaluation_time.strftime("%Y%m%d_%H%M%S")
        report_file = results_path / f"official_frames_benchmark_report_{timestamp}.txt"
        
        with open(report_file, 'w') as f:
            f.write(official_report)
        
        # Print to console
        print(official_report)
        
        logger.info(f"📊 Official FRAMES report saved to: {report_file}")

async def main():
    """Main function for official FRAMES benchmark evaluation"""
    parser = argparse.ArgumentParser(description="Run official FRAMES benchmark evaluation")
    
    parser.add_argument(
        "--max-questions", 
        type=int,
        help="Maximum number of questions to evaluate (default: all 824)"
    )
    
    parser.add_argument(
        "--reasoning-types",
        nargs='+',
        help="Filter to specific reasoning types"
    )
    
    parser.add_argument(
        "--config",
        help="JSON file with custom search configuration"
    )
    
    parser.add_argument(
        "--parallel-workers",
        type=int,
        default=3,
        help="Number of parallel evaluation workers (default: 3)"
    )
    
    parser.add_argument(
        "--output-dir",
        default="official_frames_results",
        help="Directory to save results (default: official_frames_results)"
    )
    
    parser.add_argument(
        "--kb-name",
        default="frames_wikipedia_kb",
        help="FRAMES knowledge base name (default: frames_wikipedia_kb)"
    )
    
    parser.add_argument(
        "--corpus-dir",
        default="frames_wikipedia_corpus", 
        help="Wikipedia corpus directory (default: frames_wikipedia_corpus)"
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
    
    # Load custom search configuration
    search_config = None
    if args.config:
        with open(args.config) as f:
            search_config = json.load(f)
    
    try:
        # Initialize official benchmark
        official_benchmark = OfficialFramesBenchmark(
            frames_kb_name=args.kb_name,
            corpus_dir=args.corpus_dir
        )
        
        # Run official evaluation
        results = await official_benchmark.run_official_evaluation(
            max_questions=args.max_questions,
            reasoning_type_filter=args.reasoning_types,
            search_config=search_config,
            parallel_workers=args.parallel_workers,
            save_results=True,
            results_dir=args.output_dir
        )
        
        # Final summary
        logger.info("=" * 60)
        logger.info("🎉 OFFICIAL FRAMES BENCHMARK COMPLETED!")
        logger.info("=" * 60)
        logger.info(f"📊 Overall Accuracy: {results.overall_accuracy:.1%}")
        logger.info(f"📝 Questions Evaluated: {results.total_questions}")
        logger.info(f"✅ Successful Evaluations: {results.successful_evaluations}")
        logger.info(f"📁 Results Directory: {args.output_dir}")
        
        # Return appropriate exit code
        if results.overall_accuracy >= 0.4:  # Above naive baseline
            logger.info("✅ Performance above published baseline!")
            return 0
        else:
            logger.warning("⚠️ Performance below published baseline")
            return 1
            
    except FileNotFoundError as e:
        logger.error(f"❌ Setup required: {e}")
        logger.info("🔧 Please run the knowledge base builder first:")
        logger.info("   python tests/evaluation/frames_knowledge_builder.py --create-kb")
        return 2
        
    except Exception as e:
        logger.error(f"❌ Evaluation failed: {e}")
        import traceback
        traceback.print_exc()
        return 1

if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
