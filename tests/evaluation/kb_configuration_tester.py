#!/usr/bin/env python3
"""
KB Configuration Tester

Tests multiple knowledge base configurations against FRAMES benchmark
to identify optimal settings and provide comprehensive analytics.
"""

import asyncio
import json

# Add agentflow to Python path
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from tests.evaluation.rag_evaluator import BenchmarkResults, RAGEvaluator

logger = get_logger()


@dataclass
class KBConfiguration:
    """Knowledge base configuration for testing"""

    name: str
    description: str
    chunk_size: int
    chunk_overlap: int
    vector_db_type: str
    search_type: str
    similarity_threshold: float
    enable_reranking: bool
    enable_query_rewriting: bool
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"

    # Search configuration
    search_config: dict[str, Any] = None

    def __post_init__(self):
        if self.search_config is None:
            self.search_config = {
                "top_k": 8,
                "search_type": self.search_type,
                "similarity_threshold": self.similarity_threshold,
                "enable_query_rewrite": self.enable_query_rewriting,
                "enable_query_expansion": False,
                "enable_hyde": False,
                "enable_surrounding_chunks": True,
                "neighboring_chunks_count": 1 if self.chunk_size >= 1000 else 0,
                "rerank": self.enable_reranking,
            }


@dataclass
class ConfigurationTestResult:
    """Results from testing a specific KB configuration"""

    config_name: str
    config_details: KBConfiguration
    benchmark_results: BenchmarkResults
    kb_creation_time: float
    evaluation_time: float
    total_chunks_created: int
    avg_chunk_size: float

    # Performance summary
    overall_score: float
    context_relevance_score: float
    retrieval_precision: float
    generation_quality: float

    # Comparison metrics
    best_performing_reasoning_types: list[str]
    worst_performing_reasoning_types: list[str]

    # Error analysis
    common_failure_patterns: list[str]
    improvement_recommendations: list[str]


class MultiKBConfigurationTester:
    """
    Tests multiple KB configurations and provides comprehensive analytics
    """

    def __init__(
        self,
        corpus_dir: str = "frames_wikipedia_corpus/text_corpus",
        benchmark_file: str = "frames_benchmark_filtered.tsv",
        max_articles: int = 100,
        max_questions: int = 20,
        results_dir: str = "multi_kb_evaluation_results",
    ):
        """
        Initialize the multi-configuration tester

        Args:
            corpus_dir: Directory containing Wikipedia articles
            benchmark_file: Filtered FRAMES benchmark file
            max_articles: Maximum Wikipedia articles to use
            max_questions: Maximum questions to evaluate per config
            results_dir: Directory to save results
        """
        self.corpus_dir = Path(corpus_dir)
        self.benchmark_file = benchmark_file
        self.max_articles = max_articles
        self.max_questions = max_questions
        self.results_dir = Path(results_dir)
        self.results_dir.mkdir(exist_ok=True)

        # Load Wikipedia articles
        self.wikipedia_files = list(self.corpus_dir.glob("*.txt"))[:max_articles]
        self.wikipedia_paths = [str(f) for f in self.wikipedia_files]

        logger.info(
            f"Initialized tester with {len(self.wikipedia_files)} Wikipedia articles"
        )

    def get_test_configurations(self) -> list[KBConfiguration]:
        """
        Define the KB configurations to test

        Returns comprehensive set of configurations for comparison
        """
        configurations = [
            # Baseline configurations
            KBConfiguration(
                name="baseline_small_chunks",
                description="Baseline: Small chunks, semantic search",
                chunk_size=500,
                chunk_overlap=50,
                vector_db_type="faiss",
                search_type="semantic",
                similarity_threshold=0.3,
                enable_reranking=False,
                enable_query_rewriting=False,
            ),
            KBConfiguration(
                name="baseline_large_chunks",
                description="Baseline: Large chunks, hybrid search",
                chunk_size=1500,
                chunk_overlap=200,
                vector_db_type="faiss",
                search_type="hybrid",
                similarity_threshold=0.25,
                enable_reranking=False,
                enable_query_rewriting=False,
            ),
            # Optimized configurations
            KBConfiguration(
                name="optimized_balanced",
                description="Optimized: Balanced chunks with reranking",
                chunk_size=1000,
                chunk_overlap=150,
                vector_db_type="faiss",
                search_type="hybrid",
                similarity_threshold=0.2,
                enable_reranking=True,
                enable_query_rewriting=False,  # Disable LLM features for stability
                search_config={
                    "top_k": 12,
                    "search_type": "hybrid",
                    "similarity_threshold": 0.2,
                    "enable_query_rewrite": False,
                    "enable_query_expansion": False,
                    "enable_hyde": False,
                    "enable_surrounding_chunks": True,
                    "neighboring_chunks_count": 2,
                    "dynamic_threshold_percentile": 65.0,
                    "mmr_lambda": 0.7,
                    "rerank": True,
                },
            ),
            KBConfiguration(
                name="high_recall_config",
                description="High Recall: Large top_k, low threshold",
                chunk_size=800,
                chunk_overlap=100,
                vector_db_type="faiss",
                search_type="hybrid",
                similarity_threshold=0.1,
                enable_reranking=True,
                enable_query_rewriting=False,
                search_config={
                    "top_k": 15,
                    "search_type": "hybrid",
                    "similarity_threshold": 0.1,
                    "enable_query_rewrite": False,
                    "enable_query_expansion": False,
                    "enable_hyde": False,
                    "enable_surrounding_chunks": True,
                    "neighboring_chunks_count": 2,
                    "rerank": True,
                },
            ),
            KBConfiguration(
                name="precision_focused",
                description="Precision Focused: Higher threshold, selective retrieval",
                chunk_size=1200,
                chunk_overlap=200,
                vector_db_type="faiss",
                search_type="semantic",
                similarity_threshold=0.4,
                enable_reranking=True,
                enable_query_rewriting=False,
                search_config={
                    "top_k": 6,
                    "search_type": "semantic",
                    "similarity_threshold": 0.4,
                    "enable_query_rewrite": False,
                    "enable_query_expansion": False,
                    "enable_hyde": False,
                    "enable_surrounding_chunks": False,
                    "rerank": True,
                },
            ),
            # Advanced configurations
            KBConfiguration(
                name="contextualized_chunks",
                description="Advanced: Large chunks with context",
                chunk_size=1500,
                chunk_overlap=300,
                vector_db_type="faiss",
                search_type="hybrid",
                similarity_threshold=0.25,
                enable_reranking=True,
                enable_query_rewriting=False,
                search_config={
                    "top_k": 10,
                    "search_type": "hybrid",
                    "similarity_threshold": 0.25,
                    "enable_query_rewrite": False,
                    "enable_query_expansion": False,
                    "enable_hyde": False,
                    "enable_surrounding_chunks": True,
                    "neighboring_chunks_count": 3,
                    "mmr_lambda": 0.6,
                    "rerank": True,
                },
            ),
        ]

        return configurations

    async def test_configuration(
        self, config: KBConfiguration, evaluator: RAGEvaluator
    ) -> ConfigurationTestResult:
        """
        Test a single KB configuration and return comprehensive results
        """
        logger.info(f"🧪 Testing configuration: {config.name}")
        start_time = asyncio.get_event_loop().time()

        try:
            # Create KB with this configuration
            kb_start_time = asyncio.get_event_loop().time()

            kb = KnowledgeBase(
                name=f"frames_{config.name}_kb",
                description=f"FRAMES KB - {config.description}",
                source_paths=self.wikipedia_paths,
                vector_db_type=config.vector_db_type,
                chunk_size=config.chunk_size,
                chunk_overlap=config.chunk_overlap,
                enable_reranking=config.enable_reranking,
                enable_query_rewriting=config.enable_query_rewriting,
                enable_contextual_retrieval=False,
                search_type=config.search_type,
                similarity_threshold=config.similarity_threshold,
                tags=["frames", "test", config.name],
            )

            await kb.initialize()
            await KnowledgeBase.register(kb, auto_initialize=False)

            kb_creation_time = asyncio.get_event_loop().time() - kb_start_time
            logger.info(f"  ✅ KB created in {kb_creation_time:.2f}s")

            # Verify KB is registered and accessible
            all_kbs = KnowledgeBase.get_all()
            logger.info(f"  📊 Registry check: {len(all_kbs)} KBs available for search")

            # Run evaluation IN THE SAME PROCESS
            eval_start_time = asyncio.get_event_loop().time()

            # Load questions directly instead of using runner to avoid process separation
            import pandas as pd

            questions_df = pd.read_csv(self.benchmark_file, sep="\t")
            questions_df["reasoning_types_list"] = questions_df[
                "reasoning_types"
            ].apply(
                lambda x: [rt.strip() for rt in x.split("|")] if pd.notna(x) else []
            )

            # Parse wiki_links safely
            def safe_json_parse(x):
                if pd.notna(x) and isinstance(x, str):
                    try:
                        if x.startswith("["):
                            return json.loads(x)
                        else:
                            return [url.strip() for url in x.split(",")] if x else []
                    except:
                        return [x] if x else []
                return []

            questions_df["wiki_links_list"] = questions_df["wiki_links"].apply(
                safe_json_parse
            )

            if self.max_questions:
                questions_df = questions_df.head(self.max_questions)

            # Evaluate questions directly
            evaluation_results = []
            for _, row in questions_df.iterrows():
                try:
                    result = await evaluator.evaluate_single_question(
                        question_id=str(row.name),
                        question=row["Prompt"],
                        gold_answer=row["Answer"],
                        reasoning_types=row["reasoning_types_list"],
                        wiki_links=row["wiki_links_list"],
                        kb_search_config=config.search_config,
                    )
                    evaluation_results.append(result)
                except Exception as e:
                    logger.error(f"Question {row.name} evaluation failed: {e}")
                    # Create error result but don't break the loop
                    continue

            # Aggregate results
            evaluation_config = {
                "benchmark_file": str(self.benchmark_file),
                "search_config": config.search_config,
                "max_questions": self.max_questions,
                "evaluation_model": evaluator.evaluation_model,
            }

            benchmark_results = evaluator.aggregate_results(
                evaluation_results, evaluation_config
            )

            evaluation_time = asyncio.get_event_loop().time() - eval_start_time
            logger.info(f"  📊 Evaluation completed in {evaluation_time:.2f}s")

            # Analyze results
            analysis = self._analyze_configuration_results(config, benchmark_results)

            # Create comprehensive test result
            result = ConfigurationTestResult(
                config_name=config.name,
                config_details=config,
                benchmark_results=benchmark_results,
                kb_creation_time=kb_creation_time,
                evaluation_time=evaluation_time,
                total_chunks_created=len(self.wikipedia_files),  # Approximate
                avg_chunk_size=config.chunk_size,
                overall_score=benchmark_results.overall_accuracy,
                context_relevance_score=benchmark_results.mean_context_relevance,
                retrieval_precision=(
                    sum(
                        r.retrieval_precision
                        for r in benchmark_results.individual_results
                    )
                    / len(benchmark_results.individual_results)
                    if benchmark_results.individual_results
                    else 0
                ),
                generation_quality=benchmark_results.mean_answer_correctness,
                best_performing_reasoning_types=analysis["best_types"],
                worst_performing_reasoning_types=analysis["worst_types"],
                common_failure_patterns=analysis["failure_patterns"],
                improvement_recommendations=analysis["recommendations"],
            )

            logger.info(f"  🎯 Overall accuracy: {result.overall_score:.1%}")
            return result

        except Exception as e:
            logger.error(f"  ❌ Configuration test failed: {e}")
            # Return empty result for failed configuration
            return ConfigurationTestResult(
                config_name=config.name,
                config_details=config,
                benchmark_results=None,
                kb_creation_time=0,
                evaluation_time=0,
                total_chunks_created=0,
                avg_chunk_size=0,
                overall_score=0,
                context_relevance_score=0,
                retrieval_precision=0,
                generation_quality=0,
                best_performing_reasoning_types=[],
                worst_performing_reasoning_types=[],
                common_failure_patterns=[f"Configuration failed: {str(e)}"],
                improvement_recommendations=["Fix configuration errors"],
            )

    def _analyze_configuration_results(
        self, config: KBConfiguration, results: BenchmarkResults
    ) -> dict[str, Any]:
        """Analyze configuration results for insights"""

        if not results or not results.individual_results:
            return {
                "best_types": [],
                "worst_types": [],
                "failure_patterns": ["No results to analyze"],
                "recommendations": ["Check configuration and data"],
            }

        # Analyze performance by reasoning type
        type_performance = results.performance_by_reasoning_type

        # Get best and worst performing types
        sorted_types = sorted(type_performance.items(), key=lambda x: x[1]["accuracy"])

        best_types = [t[0] for t in sorted_types[-2:]] if len(sorted_types) >= 2 else []
        worst_types = [t[0] for t in sorted_types[:2]] if len(sorted_types) >= 2 else []

        # Analyze failure patterns
        failure_patterns = []
        low_context_relevance = sum(
            1 for r in results.individual_results if r.context_relevance < 0.3
        )
        high_hallucination = sum(
            1 for r in results.individual_results if r.is_hallucinated
        )
        no_retrieval = sum(
            1 for r in results.individual_results if len(r.retrieved_context) == 0
        )

        if no_retrieval / len(results.individual_results) > 0.5:
            failure_patterns.append("High no-retrieval rate (>50%)")
        if low_context_relevance / len(results.individual_results) > 0.7:
            failure_patterns.append("Low context relevance (>70%)")
        if high_hallucination / len(results.individual_results) > 0.8:
            failure_patterns.append("High hallucination rate (>80%)")

        # Generate recommendations
        recommendations = []

        if results.mean_context_relevance < 0.3:
            recommendations.append("Increase top_k or lower similarity threshold")
        if results.mean_answer_correctness < results.mean_context_relevance:
            recommendations.append("Improve generation prompting or model")
        if config.chunk_size < 800 and results.mean_context_sufficiency < 0.4:
            recommendations.append("Increase chunk size for more context")
        if not config.enable_reranking and results.mean_context_relevance < 0.5:
            recommendations.append("Enable reranking to improve result quality")

        return {
            "best_types": best_types,
            "worst_types": worst_types,
            "failure_patterns": failure_patterns,
            "recommendations": recommendations,
        }

    async def run_all_configurations(self) -> dict[str, ConfigurationTestResult]:
        """
        Run evaluation across all test configurations

        Returns:
            Dictionary mapping configuration names to results
        """
        logger.info("🚀 Starting multi-configuration FRAMES evaluation")

        # Initialize evaluator
        evaluator = RAGEvaluator(
            evaluation_model="openai/gpt-4o-mini",
            enable_llm_evaluation=True,
            enable_traditional_metrics=True,
        )

        # Get test configurations
        configurations = self.get_test_configurations()
        logger.info(f"📋 Testing {len(configurations)} configurations")

        # Test each configuration
        results = {}

        for i, config in enumerate(configurations, 1):
            logger.info(f"[{i}/{len(configurations)}] Testing: {config.name}")

            try:
                result = await self.test_configuration(config, evaluator)
                results[config.name] = result

                # Log summary
                logger.info(
                    f"  📊 Results: {result.overall_score:.1%} accuracy, {result.context_relevance_score:.1%} relevance"
                )

            except Exception as e:
                logger.error(f"  ❌ Failed to test {config.name}: {e}")
                continue

        # Save comprehensive results
        await self.save_multi_config_results(results)

        logger.info("✅ Multi-configuration testing completed")
        logger.info(f"📊 Tested {len(results)} configurations successfully")

        return results

    async def save_multi_config_results(
        self, results: dict[str, ConfigurationTestResult]
    ):
        """Save comprehensive multi-configuration results"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        # Prepare data for JSON serialization
        def make_serializable(obj):
            """Convert objects to JSON-serializable format"""
            if isinstance(obj, BenchmarkResults):
                return {
                    "total_questions": obj.total_questions,
                    "successful_evaluations": obj.successful_evaluations,
                    "overall_accuracy": obj.overall_accuracy,
                    "mean_context_relevance": obj.mean_context_relevance,
                    "mean_context_sufficiency": obj.mean_context_sufficiency,
                    "mean_answer_correctness": obj.mean_answer_correctness,
                    "mean_answer_faithfulness": obj.mean_answer_faithfulness,
                    "hallucination_rate": obj.hallucination_rate,
                    "performance_by_reasoning_type": obj.performance_by_reasoning_type,
                    "baseline_comparisons": obj.baseline_comparisons,
                    "evaluation_time": obj.evaluation_time.isoformat(),
                    "total_duration": obj.total_duration,
                }
            elif hasattr(obj, "__dict__"):
                return {k: make_serializable(v) for k, v in obj.__dict__.items()}
            elif isinstance(obj, list):
                return [make_serializable(item) for item in obj]
            elif isinstance(obj, dict):
                return {k: make_serializable(v) for k, v in obj.items()}
            else:
                try:
                    json.dumps(obj)
                    return obj
                except (TypeError, ValueError):
                    return str(obj)

        # Save comprehensive analytics data
        analytics_data = {
            "evaluation_metadata": {
                "timestamp": timestamp,
                "total_configurations": len(results),
                "corpus_size": len(self.wikipedia_files),
                "max_questions_per_config": self.max_questions,
                "benchmark_file": self.benchmark_file,
            },
            "configuration_results": {
                name: make_serializable(asdict(result))
                for name, result in results.items()
            },
            "comparative_analysis": self._generate_comparative_analysis(results),
            "optimization_insights": self._generate_optimization_insights(results),
            "question_level_analysis": self._generate_question_level_analysis(results),
        }

        # Save main analytics file
        analytics_file = self.results_dir / f"multi_kb_analytics_{timestamp}.json"
        with open(analytics_file, "w") as f:
            json.dump(analytics_data, f, indent=2)

        # Save summary CSV for easy analysis
        summary_data = []
        for name, result in results.items():
            summary_data.append(
                {
                    "config_name": name,
                    "description": result.config_details.description,
                    "chunk_size": result.config_details.chunk_size,
                    "chunk_overlap": result.config_details.chunk_overlap,
                    "search_type": result.config_details.search_type,
                    "similarity_threshold": result.config_details.similarity_threshold,
                    "enable_reranking": result.config_details.enable_reranking,
                    "overall_accuracy": result.overall_score,
                    "context_relevance": result.context_relevance_score,
                    "generation_quality": result.generation_quality,
                    "kb_creation_time": result.kb_creation_time,
                    "evaluation_time": result.evaluation_time,
                    "best_reasoning_types": "|".join(
                        result.best_performing_reasoning_types
                    ),
                    "worst_reasoning_types": "|".join(
                        result.worst_performing_reasoning_types
                    ),
                    "recommendations": "|".join(result.improvement_recommendations),
                }
            )

        summary_df = pd.DataFrame(summary_data)
        summary_csv = self.results_dir / f"configuration_comparison_{timestamp}.csv"
        summary_df.to_csv(summary_csv, index=False)

        logger.info("💾 Analytics saved to:")
        logger.info(f"  📊 Comprehensive: {analytics_file}")
        logger.info(f"  📋 Summary CSV: {summary_csv}")

        return analytics_file

    def _generate_comparative_analysis(
        self, results: dict[str, ConfigurationTestResult]
    ) -> dict[str, Any]:
        """Generate comparative analysis across configurations"""

        if not results:
            return {"error": "No results to analyze"}

        # Find best and worst performers
        valid_results = {k: v for k, v in results.items() if v.overall_score > 0}

        if not valid_results:
            return {"error": "No valid results to compare"}

        best_config = max(valid_results.items(), key=lambda x: x[1].overall_score)
        worst_config = min(valid_results.items(), key=lambda x: x[1].overall_score)

        # Performance statistics
        accuracy_scores = [r.overall_score for r in valid_results.values()]
        context_scores = [r.context_relevance_score for r in valid_results.values()]

        return {
            "best_configuration": {
                "name": best_config[0],
                "accuracy": best_config[1].overall_score,
                "description": best_config[1].config_details.description,
            },
            "worst_configuration": {
                "name": worst_config[0],
                "accuracy": worst_config[1].overall_score,
                "description": worst_config[1].config_details.description,
            },
            "performance_statistics": {
                "mean_accuracy": sum(accuracy_scores) / len(accuracy_scores),
                "max_accuracy": max(accuracy_scores),
                "min_accuracy": min(accuracy_scores),
                "accuracy_std": (
                    sum(
                        (x - sum(accuracy_scores) / len(accuracy_scores)) ** 2
                        for x in accuracy_scores
                    )
                    / len(accuracy_scores)
                )
                ** 0.5,
                "mean_context_relevance": sum(context_scores) / len(context_scores),
                "max_context_relevance": max(context_scores),
                "min_context_relevance": min(context_scores),
            },
            "configuration_insights": {
                "chunk_size_impact": self._analyze_chunk_size_impact(valid_results),
                "search_type_impact": self._analyze_search_type_impact(valid_results),
                "reranking_impact": self._analyze_reranking_impact(valid_results),
            },
        }

    def _analyze_chunk_size_impact(
        self, results: dict[str, ConfigurationTestResult]
    ) -> dict[str, float]:
        """Analyze the impact of chunk size on performance"""
        chunk_performance = {}

        for result in results.values():
            chunk_size = result.config_details.chunk_size
            accuracy = result.overall_score

            if chunk_size not in chunk_performance:
                chunk_performance[chunk_size] = []
            chunk_performance[chunk_size].append(accuracy)

        # Average performance by chunk size
        avg_performance = {}
        for size, scores in chunk_performance.items():
            avg_performance[f"chunk_{size}"] = sum(scores) / len(scores)

        return avg_performance

    def _analyze_search_type_impact(
        self, results: dict[str, ConfigurationTestResult]
    ) -> dict[str, float]:
        """Analyze the impact of search type on performance"""
        search_performance = {}

        for result in results.values():
            search_type = result.config_details.search_type
            accuracy = result.overall_score

            if search_type not in search_performance:
                search_performance[search_type] = []
            search_performance[search_type].append(accuracy)

        # Average performance by search type
        avg_performance = {}
        for search_type, scores in search_performance.items():
            avg_performance[search_type] = sum(scores) / len(scores)

        return avg_performance

    def _analyze_reranking_impact(
        self, results: dict[str, ConfigurationTestResult]
    ) -> dict[str, float]:
        """Analyze the impact of reranking on performance"""
        rerank_performance = {"with_reranking": [], "without_reranking": []}

        for result in results.values():
            if result.config_details.enable_reranking:
                rerank_performance["with_reranking"].append(result.overall_score)
            else:
                rerank_performance["without_reranking"].append(result.overall_score)

        # Calculate averages
        avg_performance = {}
        for rerank_type, scores in rerank_performance.items():
            if scores:
                avg_performance[rerank_type] = sum(scores) / len(scores)

        return avg_performance

    def _generate_optimization_insights(
        self, results: dict[str, ConfigurationTestResult]
    ) -> list[str]:
        """Generate optimization insights based on all results"""
        insights = []

        if not results:
            return ["No results available for analysis"]

        valid_results = [r for r in results.values() if r.overall_score > 0]

        if not valid_results:
            return ["No valid results to analyze"]

        # Best overall configuration
        best_result = max(valid_results, key=lambda x: x.overall_score)
        insights.append(
            f"Best overall configuration: {best_result.config_name} ({best_result.overall_score:.1%} accuracy)"
        )

        # Best context relevance
        best_context = max(valid_results, key=lambda x: x.context_relevance_score)
        if best_context.config_name != best_result.config_name:
            insights.append(
                f"Best context relevance: {best_context.config_name} ({best_context.context_relevance_score:.1%})"
            )

        # Performance vs FRAMES baselines
        baseline_comparison = (
            best_result.benchmark_results.baseline_comparisons
            if best_result.benchmark_results
            else {}
        )
        if baseline_comparison:
            for baseline_name, comparison in baseline_comparison.items():
                if comparison["difference"] > 0:
                    insights.append(
                        f"✅ Outperforms {baseline_name}: +{comparison['difference']:.1f}%"
                    )
                else:
                    insights.append(
                        f"❌ Below {baseline_name}: {comparison['difference']:.1f}%"
                    )

        # Configuration recommendations
        chunk_sizes = [r.config_details.chunk_size for r in valid_results]
        best_chunk_size = valid_results[
            chunk_sizes.index(
                max(
                    chunk_sizes,
                    key=lambda cs: [
                        r.overall_score
                        for r in valid_results
                        if r.config_details.chunk_size == cs
                    ][0],
                )
            )
        ].config_details.chunk_size

        insights.append(f"Optimal chunk size appears to be: {best_chunk_size}")

        return insights

    def _generate_question_level_analysis(
        self, results: dict[str, ConfigurationTestResult]
    ) -> dict[str, Any]:
        """Generate question-level analysis for dashboard drill-down"""

        question_analysis = {}

        for config_name, result in results.items():
            if (
                not result.benchmark_results
                or not result.benchmark_results.individual_results
            ):
                continue

            # Analyze each question's performance across configurations
            for q_result in result.benchmark_results.individual_results:
                question_id = q_result.question_id

                if question_id not in question_analysis:
                    question_analysis[question_id] = {
                        "question": q_result.question,
                        "gold_answer": q_result.gold_answer,
                        "reasoning_types": q_result.reasoning_types,
                        "wiki_links": q_result.wiki_links,
                        "config_performances": {},
                    }

                question_analysis[question_id]["config_performances"][config_name] = {
                    "predicted_answer": q_result.predicted_answer,
                    "answer_correctness": q_result.answer_correctness,
                    "context_relevance": q_result.context_relevance,
                    "retrieved_chunks": len(q_result.retrieved_context),
                    "exact_match": q_result.exact_match,
                    "is_hallucinated": q_result.is_hallucinated,
                    "evaluation_time": q_result.evaluation_time,
                }

        # Find questions with high variance across configurations
        high_variance_questions = []
        for q_id, q_data in question_analysis.items():
            if len(q_data["config_performances"]) >= 3:
                scores = [
                    perf["answer_correctness"]
                    for perf in q_data["config_performances"].values()
                ]
                if len(scores) > 1:
                    variance = sum(
                        (x - sum(scores) / len(scores)) ** 2 for x in scores
                    ) / len(scores)
                    if variance > 0.1:  # High variance threshold
                        high_variance_questions.append(
                            {
                                "question_id": q_id,
                                "question": q_data["question"][:100] + "...",
                                "variance": variance,
                                "score_range": f"{min(scores):.1%} - {max(scores):.1%}",
                            }
                        )

        return {
            "total_questions_analyzed": len(question_analysis),
            "questions_with_variance": len(high_variance_questions),
            "high_variance_questions": sorted(
                high_variance_questions, key=lambda x: x["variance"], reverse=True
            )[:10],
            "detailed_question_data": question_analysis,
        }


async def main():
    """Main function for multi-configuration testing"""
    import argparse

    parser = argparse.ArgumentParser(description="Test multiple KB configurations")
    parser.add_argument(
        "--max-articles", type=int, default=100, help="Max Wikipedia articles"
    )
    parser.add_argument(
        "--max-questions", type=int, default=20, help="Max questions per config"
    )
    parser.add_argument(
        "--corpus-dir",
        default="frames_wikipedia_corpus/text_corpus",
        help="Corpus directory",
    )
    parser.add_argument(
        "--benchmark-file",
        default="frames_benchmark_filtered.tsv",
        help="Benchmark file",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")

    args = parser.parse_args()

    if args.verbose:
        import logging

        logging.getLogger().setLevel(logging.INFO)

    try:
        # Initialize tester
        tester = MultiKBConfigurationTester(
            corpus_dir=args.corpus_dir,
            benchmark_file=args.benchmark_file,
            max_articles=args.max_articles,
            max_questions=args.max_questions,
        )

        # Run all configurations
        results = await tester.run_all_configurations()

        # Display summary
        print("\n" + "=" * 80)
        print("🏆 MULTI-CONFIGURATION EVALUATION RESULTS")
        print("=" * 80)

        if results:
            # Sort by performance
            sorted_results = sorted(
                results.items(), key=lambda x: x[1].overall_score, reverse=True
            )

            print("\n📊 CONFIGURATION PERFORMANCE RANKING:")
            for i, (name, result) in enumerate(sorted_results, 1):
                symbol = (
                    "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else "  "
                )
                print(f"{symbol} {i}. {name}")
                print(f"      Accuracy: {result.overall_score:.1%}")
                print(f"      Context Relevance: {result.context_relevance_score:.1%}")
                print(f"      Chunk Size: {result.config_details.chunk_size}")
                print(f"      Search Type: {result.config_details.search_type}")
                print(
                    f"      Reranking: {'Yes' if result.config_details.enable_reranking else 'No'}"
                )
                print()

            # Show best configuration details
            best_config = sorted_results[0][1]
            print(f"🏆 BEST CONFIGURATION: {best_config.config_name}")
            print(f"   📋 {best_config.config_details.description}")
            print(f"   🎯 Overall Accuracy: {best_config.overall_score:.1%}")
            print(f"   📊 Context Relevance: {best_config.context_relevance_score:.1%}")
            print(
                f"   ⚙️ Settings: {best_config.config_details.chunk_size} chunks, {best_config.config_details.search_type} search"
            )

        print(f"\n📁 Results saved to: {tester.results_dir}")
        print("🚀 Ready for dashboard integration!")

    except Exception as e:
        logger.error(f"❌ Multi-configuration testing failed: {e}")
        import traceback

        traceback.print_exc()
        return 1

    return 0


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
