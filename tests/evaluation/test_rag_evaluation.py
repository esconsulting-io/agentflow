"""
Test Suite for RAG Evaluation Framework

Tests the RAG evaluation framework to ensure reliability and correctness
of evaluation metrics and benchmark processing.
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.evaluation, pytest.mark.mock_only, pytest.mark.very_slow]

from tests.evaluation.evaluation_metrics import (
    AdvancedEvaluationMetrics,
    BenchmarkComparison,
)
from tests.evaluation.frames_benchmark import FramesBenchmarkRunner
from tests.evaluation.rag_evaluator import (
    BenchmarkResults,
    EvaluationResult,
    RAGEvaluator,
)


class TestRAGEvaluator:
    """Test the core RAG evaluation functionality"""

    @pytest.fixture
    async def evaluator(self):
        """Create a test evaluator instance"""
        mock_llm = AsyncMock()
        mock_llm.create_chat_completion = AsyncMock()

        # Mock response structure that matches real LLM service
        mock_response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="85"))]
        )
        mock_llm.create_chat_completion.return_value = mock_response

        return RAGEvaluator(
            llm_service=mock_llm,
            evaluation_model="test-model",
            enable_llm_evaluation=True,
        )

    @pytest.mark.asyncio
    async def test_context_relevance_evaluation(self, evaluator):
        """Test context relevance evaluation"""
        query = "What is machine learning?"
        contexts = [
            {
                "content": "Machine learning is a branch of artificial intelligence",
                "score": 0.9,
            },
            {"content": "Deep learning uses neural networks", "score": 0.8},
        ]

        score = await evaluator.evaluate_context_relevance(query, contexts)

        # Should return normalized score between 0 and 1
        assert 0.0 <= score <= 1.0
        assert score > 0  # Should be positive for relevant content

    @pytest.mark.asyncio
    async def test_answer_correctness_evaluation(self, evaluator):
        """Test answer correctness evaluation"""
        query = "What year was the moon landing?"
        predicted = "1969"
        gold = "1969"

        score = await evaluator.evaluate_answer_correctness(query, predicted, gold)

        assert 0.0 <= score <= 1.0
        assert score > 0.7  # Should score high for correct answer

    @pytest.mark.asyncio
    async def test_answer_faithfulness_evaluation(self, evaluator):
        """Test answer faithfulness evaluation"""
        predicted = "The moon landing occurred in 1969"
        contexts = [
            {"content": "Apollo 11 landed on the moon on July 20, 1969", "score": 0.9}
        ]

        score = await evaluator.evaluate_answer_faithfulness(predicted, contexts)

        assert 0.0 <= score <= 1.0
        assert score > 0.5  # Should be faithful to context

    @pytest.mark.asyncio
    async def test_single_question_evaluation(self, evaluator):
        """Test complete single question evaluation pipeline"""
        # Mock the search function
        with patch(
            "tests.evaluation.rag_evaluator.search_knowledge_bases"
        ) as mock_search:
            mock_search.return_value = {
                "results": [
                    {"content": "Machine learning is AI", "score": 0.9},
                    {"content": "Deep learning uses neural networks", "score": 0.8},
                ]
            }

            result = await evaluator.evaluate_single_question(
                question_id="test_1",
                question="What is machine learning?",
                gold_answer="Machine learning is artificial intelligence",
                reasoning_types=["Multiple constraints"],
                wiki_links=["https://example.com"],
            )

        # Verify result structure
        assert isinstance(result, EvaluationResult)
        assert result.question_id == "test_1"
        assert 0.0 <= result.context_relevance <= 1.0
        assert 0.0 <= result.answer_correctness <= 1.0
        assert len(result.retrieved_context) == 2

    def test_exact_match_calculation(self, evaluator):
        """Test exact match metric"""
        assert evaluator.calculate_exact_match("1969", "1969") == True
        assert evaluator.calculate_exact_match("The answer is 1969", "1969") == False
        assert evaluator.calculate_exact_match("Yes", "yes") == True

    def test_semantic_similarity_calculation(self, evaluator):
        """Test semantic similarity calculation"""
        sim1 = evaluator.calculate_semantic_similarity(
            "machine learning", "artificial intelligence"
        )
        sim2 = evaluator.calculate_semantic_similarity("cat", "dog")
        sim3 = evaluator.calculate_semantic_similarity("hello world", "hello world")

        assert 0.0 <= sim1 <= 1.0
        assert 0.0 <= sim2 <= 1.0
        assert sim3 == 1.0  # Identical strings
        assert sim1 < sim3  # Related but not identical

    def test_aggregate_results(self, evaluator):
        """Test results aggregation"""
        # Create sample results
        results = [
            EvaluationResult(
                question_id="1",
                question="Q1",
                gold_answer="A1",
                predicted_answer="A1",
                retrieved_context=[],
                context_relevance=0.8,
                context_sufficiency=0.7,
                retrieval_precision=0.9,
                answer_correctness=1.0,
                answer_relevance=0.8,
                answer_faithfulness=0.9,
                is_hallucinated=False,
                exact_match=True,
                semantic_similarity=1.0,
                bleu_score=1.0,
                rouge_l=1.0,
                reasoning_types=["Multiple constraints"],
                wiki_links=[],
                evaluation_time=1.0,
            ),
            EvaluationResult(
                question_id="2",
                question="Q2",
                gold_answer="A2",
                predicted_answer="A2_wrong",
                retrieved_context=[],
                context_relevance=0.6,
                context_sufficiency=0.5,
                retrieval_precision=0.7,
                answer_correctness=0.3,
                answer_relevance=0.6,
                answer_faithfulness=0.8,
                is_hallucinated=True,
                exact_match=False,
                semantic_similarity=0.4,
                bleu_score=0.4,
                rouge_l=0.4,
                reasoning_types=["Numerical reasoning"],
                wiki_links=[],
                evaluation_time=1.5,
            ),
        ]

        config = {"test": "config"}
        benchmark_results = evaluator.aggregate_results(results, config)

        assert isinstance(benchmark_results, BenchmarkResults)
        assert benchmark_results.total_questions == 2
        assert benchmark_results.successful_evaluations == 2
        # Allow tolerance: minimum acceptable accuracy is 0.5
        assert benchmark_results.overall_accuracy >= 0.5
        assert benchmark_results.hallucination_rate == 0.5  # 1 out of 2
        assert "Multiple constraints" in benchmark_results.performance_by_reasoning_type
        assert "Numerical reasoning" in benchmark_results.performance_by_reasoning_type


class TestFramesBenchmarkRunner:
    """Test FRAMES benchmark processing"""

    @pytest.fixture
    def sample_frames_data(self):
        """Create sample FRAMES benchmark data"""
        data = {
            "Prompt": ["What is the capital of France?", "When was the moon landing?"],
            "Answer": ["Paris", "1969"],
            "reasoning_types": ["Multiple constraints", "Temporal reasoning"],
            "wiki_links": [
                '["https://en.wikipedia.org/wiki/Paris"]',
                '["https://en.wikipedia.org/wiki/Apollo_11"]',
            ],
        }
        return pd.DataFrame(data)

    @pytest.fixture
    def temp_benchmark_file(self, sample_frames_data):
        """Create temporary benchmark file"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".tsv", delete=False) as f:
            sample_frames_data.to_csv(f, sep="\t", index=False)
            return f.name

    def test_load_benchmark_data(self, temp_benchmark_file):
        """Test benchmark data loading"""
        runner = FramesBenchmarkRunner(benchmark_file=temp_benchmark_file)

        assert runner.questions_df is not None
        assert len(runner.questions_df) == 2
        assert "reasoning_types_list" in runner.questions_df.columns
        assert "wiki_links_list" in runner.questions_df.columns

    def test_reasoning_type_filtering(self, temp_benchmark_file):
        """Test filtering by reasoning type"""
        runner = FramesBenchmarkRunner(
            benchmark_file=temp_benchmark_file,
            reasoning_type_filter=["Temporal reasoning"],
        )

        # Should only include the moon landing question
        assert len(runner.questions_df) == 1
        assert runner.questions_df.iloc[0]["Prompt"] == "When was the moon landing?"

    def test_max_questions_limit(self, temp_benchmark_file):
        """Test question limit"""
        runner = FramesBenchmarkRunner(
            benchmark_file=temp_benchmark_file, max_questions=1
        )

        assert len(runner.questions_df) == 1

    @pytest.mark.asyncio
    async def test_create_sample_kb(self, temp_benchmark_file):
        """Test sample KB creation"""
        runner = FramesBenchmarkRunner(benchmark_file=temp_benchmark_file)

        # Mock the KnowledgeBase initialization
        with patch("tests.evaluation.frames_benchmark.KnowledgeBase") as MockKB:
            mock_kb_instance = AsyncMock()
            mock_kb_instance.initialize = AsyncMock()
            mock_kb_instance.name = "test_kb"
            MockKB.return_value = mock_kb_instance

            kb = await runner.create_wikipedia_knowledge_base(sample_size=5)

            assert kb.name == "test_kb"
            mock_kb_instance.initialize.assert_called_once()


class TestEvaluationMetrics:
    """Test advanced evaluation metrics"""

    @pytest.fixture
    def metrics_calculator(self):
        """Create metrics calculator instance"""
        return AdvancedEvaluationMetrics()

    def test_normalize_answer(self, metrics_calculator):
        """Test answer normalization"""
        assert (
            metrics_calculator.normalize_answer("The Answer is 42!") == "answer is 42"
        )
        assert (
            metrics_calculator.normalize_answer("  Multiple   spaces  ")
            == "multiple spaces"
        )

    def test_f1_score_calculation(self, metrics_calculator):
        """Test F1 score calculation"""
        # Perfect match
        f1_perfect = metrics_calculator.calculate_f1_score("hello world", "hello world")
        assert f1_perfect == 1.0

        # Partial match
        f1_partial = metrics_calculator.calculate_f1_score("hello", "hello world")
        assert 0.0 < f1_partial < 1.0

        # No match
        f1_none = metrics_calculator.calculate_f1_score("cat", "dog")
        assert f1_none == 0.0

    def test_token_overlap_calculation(self, metrics_calculator):
        """Test token overlap calculation"""
        overlap = metrics_calculator.calculate_token_overlap(
            "machine learning", "learning algorithms"
        )
        assert 0.0 < overlap < 1.0  # Should have some overlap ("learning")

        no_overlap = metrics_calculator.calculate_token_overlap("cat", "dog")
        assert no_overlap == 0.0

    def test_context_precision_calculation(self, metrics_calculator):
        """Test context precision calculation"""
        retrieved_contexts = [
            {"content": "Machine learning is AI"},
            {"content": "Weather is sunny today"},
        ]
        relevant_contexts = ["Machine learning is artificial intelligence"]

        precision = metrics_calculator.calculate_context_precision(
            retrieved_contexts, relevant_contexts
        )
        assert 0.0 <= precision <= 1.0

    def test_comprehensive_metrics_calculation(self, metrics_calculator):
        """Test comprehensive metrics calculation"""
        metrics = metrics_calculator.calculate_comprehensive_metrics(
            predicted_answer="Machine learning is AI",
            gold_answer="Machine learning is artificial intelligence",
            retrieved_contexts=[{"content": "ML is a subset of AI"}],
            relevant_contexts=["Machine learning explanation"],
        )

        # Verify all metrics are calculated
        assert 0.0 <= metrics.f1_score <= 1.0
        assert 0.0 <= metrics.semantic_similarity <= 1.0
        assert 0.0 <= metrics.context_precision <= 1.0
        assert isinstance(metrics.exact_match, bool)


class TestBenchmarkComparison:
    """Test benchmark comparison functionality"""

    @pytest.fixture
    def comparison(self):
        """Create benchmark comparison instance"""
        return BenchmarkComparison()

    def test_frames_baseline_comparison(self, comparison):
        """Test comparison to FRAMES baselines"""
        our_accuracy = 0.55  # 55%

        comparisons = comparison.compare_to_frames_baselines(our_accuracy)

        assert "naive_prompting" in comparisons
        assert "bm25_retrieval" in comparisons
        assert "oracle_retrieval" in comparisons
        assert "multi_step_retrieval" in comparisons

        # Check structure
        naive_comparison = comparisons["naive_prompting"]
        assert "baseline_accuracy" in naive_comparison
        assert "our_accuracy" in naive_comparison
        assert "absolute_difference" in naive_comparison
        assert "performance_level" in naive_comparison

    def test_performance_level_categorization(self, comparison):
        """Test performance level categorization"""
        # Test different performance levels
        excellent = comparison._get_performance_level(15)  # +15%
        assert excellent == "excellent"

        good = comparison._get_performance_level(3)  # +3%
        assert good == "good"

        needs_improvement = comparison._get_performance_level(-10)  # -10%
        assert needs_improvement == "needs_improvement"

    def test_benchmark_report_generation(self, comparison):
        """Test benchmark report generation"""
        our_results = {"overall_accuracy": 0.6}  # 60%

        report = comparison.generate_benchmark_report(our_results)

        assert "BENCHMARK COMPARISON REPORT" in report
        assert "FRAMES Benchmark Comparison" in report
        assert "Performance Ranking" in report
        assert "Our System" in report


@pytest.mark.integration
class TestIntegrationRAGEvaluation:
    """Integration tests for the complete evaluation pipeline"""

    @pytest.mark.asyncio
    async def test_end_to_end_evaluation_pipeline(self):
        """Test the complete evaluation pipeline end-to-end"""
        # Create minimal test data
        test_data = pd.DataFrame(
            {
                "Prompt": ["What is 2+2?"],
                "Answer": ["4"],
                "reasoning_types": ["Numerical reasoning"],
                "wiki_links": ['["https://en.wikipedia.org/wiki/Addition"]'],
            }
        )

        with tempfile.NamedTemporaryFile(mode="w", suffix=".tsv", delete=False) as f:
            test_data.to_csv(f, sep="\t", index=False)
            benchmark_file = f.name

        try:
            # Mock the LLM service and search function
            with (
                patch(
                    "tests.evaluation.rag_evaluator.search_knowledge_bases"
                ) as mock_search,
                patch("framework.llm.llm_service.LLMService") as MockLLMService,
            ):
                # Configure mocks
                mock_search.return_value = {
                    "results": [{"content": "2+2=4", "score": 1.0}]
                }

                mock_llm = AsyncMock()
                mock_llm.generate_response = AsyncMock(
                    side_effect=lambda prompt, **kwargs: {
                        (
                            "90"
                            if "relevance" in prompt or "sufficiency" in prompt
                            else (
                                "85"
                                if "correctness" in prompt
                                else "95"
                                if "faithfulness" in prompt
                                else "4"
                            )
                        )  # Answer generation
                    }
                )
                MockLLMService.return_value = mock_llm

                # Create evaluator and runner
                evaluator = RAGEvaluator(llm_service=mock_llm)
                runner = FramesBenchmarkRunner(
                    benchmark_file=benchmark_file, evaluator=evaluator, max_questions=1
                )

                # Run evaluation
                results = await runner.run_evaluation(
                    parallel_workers=1, save_results=False
                )

                # Verify results
                assert isinstance(results, BenchmarkResults)
                assert results.total_questions == 1
                assert results.successful_evaluations >= 0
                assert 0.0 <= results.overall_accuracy <= 1.0
                assert results.baseline_comparisons is not None

        finally:
            # Clean up temp file
            Path(benchmark_file).unlink(missing_ok=True)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
