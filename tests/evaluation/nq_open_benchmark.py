"""
NQ-Open Benchmark Runner (single-hop QA)

Provides a simpler, single-hop benchmark compared to FRAMES.
Loads a JSONL file with fields: {"question": str, "answers": [str, ...]}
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


class NQOpenBenchmarkRunner:
    """
    Runner for the NQ-Open style single-hop QA benchmark
    """

    def __init__(
        self,
        dataset_file: str = "datasets/nq_open/nq_open_dev.jsonl",
        evaluator: RAGEvaluator | None = None,
        evaluation_model: str = "openai/gpt-4o-mini",
        max_questions: int | None = None,
    ):
        self.dataset_file = Path(dataset_file)
        self.evaluator = evaluator or RAGEvaluator(evaluation_model=evaluation_model)
        self.max_questions = max_questions
        self._progress_callback = None
        self.questions_df: pd.DataFrame | None = None
        self.load_dataset()

    def set_progress_callback(self, callback):
        self._progress_callback = callback

    def load_dataset(self) -> None:
        if not self.dataset_file.exists():
            raise FileNotFoundError(
                f"NQ-Open dataset not found at '{self.dataset_file}'. "
                "Please place a JSONL with objects {question, answers[]} at this path."
            )

        logger.info(f"Loading NQ-Open dataset from {self.dataset_file}")
        records: list[dict[str, Any]] = []
        with open(self.dataset_file, encoding="utf-8") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                    question = obj.get("question", "").strip()
                    answers = obj.get("answers", []) or []
                    if not question:
                        continue
                    # Normalize gold answer: choose first answer as canonical for EM; keep list for metrics
                    gold_answer = answers[0] if answers else ""
                    records.append(
                        {
                            "Prompt": question,
                            "Answer": gold_answer,
                            "all_answers": answers,
                        }
                    )
                except json.JSONDecodeError:
                    continue

        df = pd.DataFrame.from_records(records)
        if self.max_questions:
            df = df.head(self.max_questions)
        self.questions_df = df
        logger.info(f"Loaded {len(self.questions_df)} NQ-Open questions")

    async def run_evaluation(
        self,
        kb_search_config: dict[str, Any] | None = None,
        parallel_workers: int = 3,
        save_results: bool = True,
        results_dir: str = "evaluation_results",
        kb_instance: Optional["KnowledgeBase"] = None,
    ) -> BenchmarkResults:
        logger.info("Starting NQ-Open benchmark evaluation")
        start_time = datetime.now()

        default_search_config = {
            "top_k": 10,
            "search_type": "hybrid",
            "similarity_threshold": 0.2,
            "enable_query_rewrite": False,
            "enable_query_expansion": False,
            "enable_hyde": False,
            "enable_surrounding_chunks": False,
            "neighboring_chunks_count": 0,
        }
        search_config = {**default_search_config, **(kb_search_config or {})}

        if save_results:
            results_path = Path(results_dir)
            results_path.mkdir(exist_ok=True)

        semaphore = asyncio.Semaphore(parallel_workers)
        processed_count = 0
        lock = asyncio.Lock()

        async def evaluate_row(idx: int, row):
            nonlocal processed_count
            async with semaphore:
                try:
                    result = await self.evaluator.evaluate_single_question(
                        question_id=str(idx),
                        question=row["Prompt"],
                        gold_answer=row["Answer"],
                        reasoning_types=["single-hop"],
                        wiki_links=[],
                        kb_search_config=search_config,
                        kb_instance=kb_instance,
                    )
                    return result
                except Exception as e:
                    return e
                finally:
                    if self._progress_callback:
                        async with lock:
                            processed_count += 1
                            current = processed_count
                        try:
                            await self._progress_callback(
                                current, len(self.questions_df)
                            )
                        except Exception:
                            pass

        tasks = [evaluate_row(i, row) for i, row in self.questions_df.iterrows()]
        evaluation_results = await asyncio.gather(*tasks, return_exceptions=True)

        valid_results: list[EvaluationResult] = []
        failed_count = 0
        for i, result in enumerate(evaluation_results):
            if isinstance(result, Exception):
                failed_count += 1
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
                    reasoning_types=["single-hop"],
                    wiki_links=[],
                    evaluation_time=0.0,
                    error=str(result),
                )
                valid_results.append(error_result)
            else:
                valid_results.append(result)

        logger.info(
            f"Completed NQ-Open evaluation: {len(valid_results)} total, {failed_count} failed"
        )

        evaluation_config = {
            "dataset_file": str(self.dataset_file),
            "search_config": search_config,
            "max_questions": self.max_questions,
            "parallel_workers": parallel_workers,
            "evaluation_model": self.evaluator.evaluation_model,
            "evaluation_time": start_time.isoformat(),
        }

        benchmark_results = self.evaluator.aggregate_results(
            valid_results, evaluation_config
        )

        if save_results:
            await self.save_results(benchmark_results, Path(results_dir))

        duration = (datetime.now() - start_time).total_seconds()
        logger.info(f"NQ-Open evaluation completed in {duration:.2f} seconds")
        logger.info(f"Overall accuracy: {benchmark_results.overall_accuracy:.3f}")
        return benchmark_results

    async def save_results(self, results: BenchmarkResults, results_dir: Path):
        timestamp = results.evaluation_time.strftime("%Y%m%d_%H%M%S")
        summary_file = results_dir / f"nq_open_summary_{timestamp}.json"
        detailed_file = results_dir / f"nq_open_detailed_{timestamp}.json"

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

        def make_json_serializable(obj):
            if hasattr(obj, "__dict__"):
                return {k: make_json_serializable(v) for k, v in obj.__dict__.items()}
            if isinstance(obj, list):
                return [make_json_serializable(x) for x in obj]
            if isinstance(obj, dict):
                return {k: make_json_serializable(v) for k, v in obj.items()}
            try:
                json.dumps(obj)
                return obj
            except (TypeError, ValueError):
                return str(obj)

        detailed_data = [
            make_json_serializable(asdict(result))
            for result in results.individual_results
        ]
        with open(detailed_file, "w") as f:
            json.dump(detailed_data, f, indent=2)
