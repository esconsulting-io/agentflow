"""
FRAMES Benchmark Runner

Processes the Google FRAMES benchmark dataset and evaluates RAG system performance.
FRAMES (Factuality, Retrieval, and REasoning) is a challenging benchmark for
multi-hop question answering requiring information from multiple Wikipedia articles.

Dataset structure:
- 824 complex questions requiring 2-15 Wikipedia articles
- Questions span history, sports, science, health domains
- Labeled with reasoning types: numerical, tabular, temporal, multiple constraints
- Published baselines: naive (40.8%), BM25 (47.4%), oracle (72.9%), multi-step (66%)
"""

import asyncio
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger

from .rag_evaluator import BenchmarkResults, EvaluationResult, RAGEvaluator

logger = get_logger()


class FramesBenchmarkRunner:
    """
    Runner for the FRAMES benchmark evaluation
    """

    def __init__(
        self,
        benchmark_file: str = "frames_benchmark.tsv",
        evaluator: RAGEvaluator | None = None,
        evaluation_model: str = "openai/gpt-4o-mini",
        max_questions: int | None = None,
        reasoning_type_filter: list[str] | None = None,
    ):
        """
        Initialize FRAMES benchmark runner

        Args:
            benchmark_file: Path to FRAMES benchmark TSV file
            evaluator: RAG evaluator instance
            evaluation_model: Model to use for evaluation (passed to RAGEvaluator)
            max_questions: Maximum number of questions to evaluate (None = all)
            reasoning_type_filter: Filter to specific reasoning types
        """
        self.benchmark_file = Path(benchmark_file)
        self.evaluator = evaluator or RAGEvaluator(evaluation_model=evaluation_model)
        self.max_questions = max_questions
        self.reasoning_type_filter = reasoning_type_filter
        # Progress callback for external status updates
        self._progress_callback = None

        # Load benchmark data
        self.questions_df = None
        self.load_benchmark_data()

    def set_progress_callback(self, callback):
        """Register a coroutine callback: callback(current:int, total:int)"""
        self._progress_callback = callback

    def load_benchmark_data(self):
        """Load and parse the FRAMES benchmark dataset"""
        try:
            logger.info(f"Loading FRAMES benchmark from {self.benchmark_file}")

            # Read TSV file
            self.questions_df = pd.read_csv(self.benchmark_file, sep="\t")

            logger.info(
                f"Loaded {len(self.questions_df)} questions from FRAMES benchmark"
            )

            # Parse reasoning types and wiki links
            self.questions_df["reasoning_types_list"] = self.questions_df[
                "reasoning_types"
            ].apply(
                lambda x: [rt.strip() for rt in x.split("|")] if pd.notna(x) else []
            )

            def safe_json_parse(x):
                if pd.notna(x) and isinstance(x, str):
                    try:
                        if x.startswith("["):
                            return json.loads(x)
                        else:
                            # Handle cases where it's just a string list like "url1, url2"
                            return [url.strip() for url in x.split(",")] if x else []
                    except json.JSONDecodeError:
                        # Fallback: treat as single URL or empty
                        return [x] if x else []
                return []

            self.questions_df["wiki_links_list"] = self.questions_df[
                "wiki_links"
            ].apply(safe_json_parse)

            # Filter by reasoning type if specified
            if self.reasoning_type_filter:
                filtered_mask = self.questions_df["reasoning_types_list"].apply(
                    lambda types: any(rt in self.reasoning_type_filter for rt in types)
                )
                self.questions_df = self.questions_df[filtered_mask]
                logger.info(
                    f"Filtered to {len(self.questions_df)} questions matching reasoning types: {self.reasoning_type_filter}"
                )

            # Limit number of questions if specified
            if self.max_questions:
                self.questions_df = self.questions_df.head(self.max_questions)
                logger.info(
                    f"Limited evaluation to first {len(self.questions_df)} questions"
                )

        except Exception as e:
            logger.error(f"Failed to load FRAMES benchmark data: {e}")
            raise

    async def create_wikipedia_knowledge_base(
        self, kb_name: str = "frames_wikipedia", sample_size: int | None = 100
    ) -> KnowledgeBase:
        """
        Create a knowledge base with Wikipedia articles from the benchmark

        This is a simplified version - ideally you'd fetch the actual Wikipedia
        articles referenced in the benchmark. For now, we'll create sample content.

        Args:
            kb_name: Name for the knowledge base
            sample_size: Number of sample Wikipedia articles to create
        """
        logger.info(f"Creating Wikipedia knowledge base: {kb_name}")

        # Get unique Wikipedia links from benchmark
        all_wiki_links = []
        for _, row in self.questions_df.iterrows():
            all_wiki_links.extend(row["wiki_links_list"])

        unique_wiki_links = (
            list(set(all_wiki_links))[:sample_size]
            if sample_size
            else list(set(all_wiki_links))
        )

        logger.info(
            f"Found {len(unique_wiki_links)} unique Wikipedia articles in benchmark"
        )

        # Create sample documents (in production, you'd fetch from Wikipedia API)
        sample_documents = []
        for i, link in enumerate(unique_wiki_links[:10]):  # Limited sample for demo
            # Extract article title from URL
            title = link.split("/")[-1].replace("_", " ").replace("%20", " ")

            sample_content = f"""
            Title: {title}
            
            This is a sample Wikipedia article about {title}. In a production implementation,
            this would contain the full Wikipedia article content fetched from the Wikipedia API.
            
            The article would include comprehensive information about the topic, including:
            - Introduction and overview
            - Historical background
            - Key facts and figures
            - Related topics and cross-references
            - Citations and references
            
            URL: {link}
            """

            sample_documents.append(sample_content)

        # Write sample documents to temporary directory
        temp_dir = Path("temp_wikipedia_docs")
        temp_dir.mkdir(exist_ok=True)

        for i, content in enumerate(sample_documents):
            doc_path = temp_dir / f"wikipedia_article_{i}.txt"
            doc_path.write_text(content, encoding="utf-8")

        # Create knowledge base
        kb = KnowledgeBase(
            name=kb_name,
            description="Wikipedia articles from FRAMES benchmark",
            source_paths=[str(temp_dir / "*.txt")],
            vector_db_type="faiss",
            chunk_size=1000,
            chunk_overlap=100,
            enable_reranking=True,
            enable_query_rewriting=True,
            search_type="hybrid",
        )

        # Initialize the KB (this will process the documents)
        await kb.initialize()

        logger.info(
            f"Created knowledge base {kb_name} with {len(sample_documents)} documents"
        )

        return kb

    async def run_evaluation(
        self,
        kb_search_config: dict[str, Any] | None = None,
        parallel_workers: int = 5,
        save_results: bool = True,
        results_dir: str = "evaluation_results",
        kb_instance: Optional["KnowledgeBase"] = None,
    ) -> BenchmarkResults:
        """
        Run the complete FRAMES benchmark evaluation

        Args:
            kb_search_config: Configuration for knowledge base search
            parallel_workers: Number of parallel evaluation workers
            save_results: Whether to save detailed results to files
            results_dir: Directory to save results
            kb_instance: Specific KB instance to use (if None, searches all registered KBs)

        Returns:
            Aggregated benchmark results
        """
        logger.info("Starting FRAMES benchmark evaluation")
        start_time = datetime.now()

        # Default search configuration optimized for FRAMES
        default_search_config = {
            "top_k": 10,
            "search_type": "hybrid",
            "similarity_threshold": 0.3,
            "enable_query_rewrite": True,
            "enable_query_expansion": True,
            "enable_hyde": True,
            "enable_surrounding_chunks": False,
            "neighboring_chunks_count": 0,
        }

        search_config = {**default_search_config, **(kb_search_config or {})}

        # Create results directory
        if save_results:
            results_path = Path(results_dir)
            results_path.mkdir(exist_ok=True)

        # Evaluate questions in parallel with progress updates per completion
        semaphore = asyncio.Semaphore(parallel_workers)
        processed_count = 0
        lock = asyncio.Lock()

        async def evaluate_question_with_semaphore(row):
            nonlocal processed_count
            async with semaphore:
                try:
                    result = await self.evaluator.evaluate_single_question(
                        question_id=str(row.name),
                        question=row["Prompt"],
                        gold_answer=row["Answer"],
                        reasoning_types=row["reasoning_types_list"],
                        wiki_links=row["wiki_links_list"],
                        kb_search_config=search_config,
                        kb_instance=kb_instance,
                    )
                    return result
                except Exception as e:
                    # Return exception to be handled uniformly below
                    return e
                finally:
                    # Update progress after each question completes
                    if self._progress_callback:
                        async with lock:
                            processed_count += 1
                            current = processed_count
                        try:
                            await self._progress_callback(
                                current, len(self.questions_df)
                            )
                        except Exception:
                            # Do not fail evaluation on progress callback errors
                            pass

        logger.info(
            f"Evaluating {len(self.questions_df)} questions with {parallel_workers} parallel workers"
        )

        tasks = [
            evaluate_question_with_semaphore(row)
            for _, row in self.questions_df.iterrows()
        ]
        evaluation_results = await asyncio.gather(*tasks, return_exceptions=True)

        # Handle exceptions
        valid_results = []
        failed_count = 0

        for i, result in enumerate(evaluation_results):
            if isinstance(result, Exception):
                logger.error(f"Question {i} evaluation failed: {result}")
                failed_count += 1
                # Create error result
                row = self.questions_df.iloc[i]
                error_result = EvaluationResult(
                    question_id=str(i),
                    question=row["Prompt"],
                    gold_answer=row["Answer"],
                    predicted_answer="",
                    retrieved_context=[],
                    context_relevance=0.0,
                    context_sufficiency=0.0,
                    retrieval_precision=0.0,
                    answer_correctness=0.0,
                    answer_relevance=0.0,
                    answer_faithfulness=0.0,
                    is_hallucinated=True,
                    exact_match=False,
                    semantic_similarity=0.0,
                    bleu_score=0.0,
                    rouge_l=0.0,
                    reasoning_types=row["reasoning_types_list"],
                    wiki_links=row["wiki_links_list"],
                    evaluation_time=0.0,
                    error=str(result),
                )
                valid_results.append(error_result)
            else:
                valid_results.append(result)

        logger.info(
            f"Completed evaluation: {len(valid_results)} total, {failed_count} failed"
        )

        # Aggregate results
        evaluation_config = {
            "benchmark_file": str(self.benchmark_file),
            "search_config": search_config,
            "max_questions": self.max_questions,
            "reasoning_type_filter": self.reasoning_type_filter,
            "parallel_workers": parallel_workers,
            "evaluation_model": self.evaluator.evaluation_model,
            "evaluation_time": start_time.isoformat(),
        }

        benchmark_results = self.evaluator.aggregate_results(
            valid_results, evaluation_config
        )

        # Save results if requested
        if save_results:
            await self.save_results(benchmark_results, results_path)

        duration = (datetime.now() - start_time).total_seconds()
        logger.info(f"FRAMES evaluation completed in {duration:.2f} seconds")
        logger.info(f"Overall accuracy: {benchmark_results.overall_accuracy:.3f}")

        return benchmark_results

    async def save_results(self, results: BenchmarkResults, results_dir: Path):
        """Save benchmark results to files"""
        timestamp = results.evaluation_time.strftime("%Y%m%d_%H%M%S")

        # Save summary results
        summary_file = results_dir / f"frames_benchmark_summary_{timestamp}.json"
        summary_data = {
            "total_questions": results.total_questions,
            "successful_evaluations": results.successful_evaluations,
            "overall_accuracy": results.overall_accuracy,
            "mean_context_relevance": results.mean_context_relevance,
            "mean_context_sufficiency": results.mean_context_sufficiency,
            "mean_answer_correctness": results.mean_answer_correctness,
            "mean_answer_faithfulness": results.mean_answer_faithfulness,
            "hallucination_rate": results.hallucination_rate,
            "performance_by_reasoning_type": results.performance_by_reasoning_type,
            "baseline_comparisons": results.baseline_comparisons,
            "evaluation_config": results.evaluation_config,
            "total_duration": results.total_duration,
        }

        with open(summary_file, "w") as f:
            json.dump(summary_data, f, indent=2)

        # Save detailed results (with JSON serialization fix)
        detailed_file = results_dir / f"frames_benchmark_detailed_{timestamp}.json"

        def make_json_serializable(obj):
            """Convert objects to JSON-serializable format"""
            if hasattr(obj, "__dict__"):
                return {k: make_json_serializable(v) for k, v in obj.__dict__.items()}
            elif isinstance(obj, list):
                return [make_json_serializable(item) for item in obj]
            elif isinstance(obj, dict):
                return {k: make_json_serializable(v) for k, v in obj.items()}
            else:
                try:
                    json.dumps(obj)  # Test if serializable
                    return obj
                except (TypeError, ValueError):
                    return str(obj)  # Convert to string if not serializable

        detailed_data = [
            make_json_serializable(asdict(result))
            for result in results.individual_results
        ]

        with open(detailed_file, "w") as f:
            json.dump(detailed_data, f, indent=2)

        # Save CSV for analysis (with serialization fix)
        csv_file = results_dir / f"frames_benchmark_results_{timestamp}.csv"
        try:
            csv_data = [
                make_json_serializable(asdict(result))
                for result in results.individual_results
            ]
            results_df = pd.DataFrame(csv_data)
            results_df.to_csv(csv_file, index=False)
        except Exception as e:
            logger.warning(f"Failed to save CSV results: {e}")
            # Save simplified CSV without complex objects
            simple_data = []
            for result in results.individual_results:
                simple_data.append(
                    {
                        "question_id": result.question_id,
                        "question": result.question,
                        "gold_answer": result.gold_answer,
                        "predicted_answer": result.predicted_answer,
                        "context_relevance": result.context_relevance,
                        "answer_correctness": result.answer_correctness,
                        "exact_match": result.exact_match,
                        "reasoning_types": str(result.reasoning_types),
                        "evaluation_time": result.evaluation_time,
                        "error": result.error,
                    }
                )
            results_df = pd.DataFrame(simple_data)
            results_df.to_csv(csv_file, index=False)

        logger.info(f"Results saved to {results_dir}:")
        logger.info(f"  Summary: {summary_file}")
        logger.info(f"  Detailed: {detailed_file}")
        logger.info(f"  CSV: {csv_file}")

    def generate_performance_report(self, results: BenchmarkResults) -> str:
        """
        Generate a comprehensive performance report
        """
        report = []
        report.append("=" * 80)
        report.append("FRAMES BENCHMARK EVALUATION REPORT")
        report.append("=" * 80)
        report.append("")

        # Overall Performance
        report.append("📊 OVERALL PERFORMANCE")
        report.append("-" * 40)
        report.append(f"Total Questions: {results.total_questions}")
        report.append(f"Successful Evaluations: {results.successful_evaluations}")
        report.append(f"Overall Accuracy: {results.overall_accuracy:.1%}")
        report.append(f"Mean Context Relevance: {results.mean_context_relevance:.1%}")
        report.append(
            f"Mean Context Sufficiency: {results.mean_context_sufficiency:.1%}"
        )
        report.append(f"Mean Answer Correctness: {results.mean_answer_correctness:.1%}")
        report.append(
            f"Mean Answer Faithfulness: {results.mean_answer_faithfulness:.1%}"
        )
        report.append(f"Hallucination Rate: {results.hallucination_rate:.1%}")
        report.append("")

        # Baseline Comparisons
        report.append("🏆 BASELINE COMPARISONS")
        report.append("-" * 40)
        for baseline_name, comparison in results.baseline_comparisons.items():
            improvement = comparison["difference"]
            symbol = "🔥" if improvement > 5 else "✅" if improvement > 0 else "❌"
            report.append(f"{symbol} {baseline_name.replace('_', ' ').title()}:")
            report.append(f"    Baseline: {comparison['baseline_score']:.1f}%")
            report.append(f"    Our Score: {comparison['our_score']:.1f}%")
            report.append(
                f"    Difference: {improvement:+.1f}% ({comparison['percentage_improvement']:+.1f}% improvement)"
            )
            report.append("")

        # Performance by Reasoning Type
        report.append("🧠 PERFORMANCE BY REASONING TYPE")
        report.append("-" * 40)
        for (
            reasoning_type,
            performance,
        ) in results.performance_by_reasoning_type.items():
            report.append(f"{reasoning_type}:")
            report.append(f"    Questions: {performance['count']}")
            report.append(f"    Accuracy: {performance['accuracy']:.1%}")
            report.append(
                f"    Context Relevance: {performance['context_relevance']:.1%}"
            )
            report.append(
                f"    Context Sufficiency: {performance['context_sufficiency']:.1%}"
            )
            report.append("")

        # Recommendations
        report.append("💡 RECOMMENDATIONS")
        report.append("-" * 40)

        if results.mean_context_relevance < 0.7:
            report.append("🔍 Improve retrieval relevance:")
            report.append("    - Optimize query rewriting and expansion")
            report.append("    - Tune similarity thresholds")
            report.append("    - Consider better embedding models")
            report.append("")

        if results.mean_context_sufficiency < 0.6:
            report.append("📚 Improve knowledge coverage:")
            report.append("    - Increase top_k for retrieval")
            report.append("    - Add more comprehensive source documents")
            report.append("    - Enable surrounding chunks for more context")
            report.append("")

        if results.hallucination_rate > 0.3:
            report.append("🚨 Reduce hallucination rate:")
            report.append("    - Strengthen answer faithfulness constraints")
            report.append("    - Improve context grounding")
            report.append("    - Use more conservative generation parameters")
            report.append("")

        # Get worst performing reasoning types
        worst_types = sorted(
            results.performance_by_reasoning_type.items(),
            key=lambda x: x[1]["accuracy"],
        )[:3]

        if worst_types:
            report.append("📈 Focus improvement on:")
            for reasoning_type, performance in worst_types:
                report.append(
                    f"    - {reasoning_type}: {performance['accuracy']:.1%} accuracy ({performance['count']} questions)"
                )
            report.append("")

        return "\n".join(report)
