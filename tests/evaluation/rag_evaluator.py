"""
Comprehensive RAG Evaluation Framework

Based on latest best practices for evaluating Retrieval-Augmented Generation systems.
Supports multiple evaluation dimensions:
- Retrieval Quality: Context relevance, sufficiency, precision@k
- Generation Quality: Answer correctness, relevance, faithfulness
- End-to-End: Overall system performance

References:
- ARES Framework (https://arxiv.org/abs/2311.09476)
- RAGChecker (https://arxiv.org/abs/2408.08067)
- FRAMES Benchmark (https://huggingface.co/datasets/google/frames-benchmark)
"""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from framework.knowledge.knowledge_base import KnowledgeBase
import json as _json
from datetime import datetime
from enum import Enum

import numpy as np

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.llm.llm_service import LLMService
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from tools.internal.retrieval import search_knowledge_bases

logger = get_logger()


class EvaluationMetric(Enum):
    """Supported evaluation metrics"""

    # Retrieval Metrics
    CONTEXT_RELEVANCE = "context_relevance"
    CONTEXT_SUFFICIENCY = "context_sufficiency"
    RETRIEVAL_PRECISION_AT_K = "retrieval_precision_at_k"
    RETRIEVAL_RECALL_AT_K = "retrieval_recall_at_k"

    # Generation Metrics
    ANSWER_CORRECTNESS = "answer_correctness"
    ANSWER_RELEVANCE = "answer_relevance"
    ANSWER_FAITHFULNESS = "answer_faithfulness"
    HALLUCINATION_RATE = "hallucination_rate"

    # End-to-End Metrics
    EXACT_MATCH = "exact_match"
    SEMANTIC_SIMILARITY = "semantic_similarity"
    BLEU_SCORE = "bleu_score"
    ROUGE_L = "rouge_l"


@dataclass
class EvaluationResult:
    """Single evaluation result"""

    question_id: str
    question: str
    gold_answer: str
    predicted_answer: str
    retrieved_context: list[dict[str, Any]]

    # Retrieval scores
    context_relevance: float
    context_sufficiency: float
    retrieval_precision: float

    # Generation scores
    answer_correctness: float
    answer_relevance: float
    answer_faithfulness: float
    is_hallucinated: bool

    # End-to-end scores
    exact_match: bool
    semantic_similarity: float
    bleu_score: float
    rouge_l: float

    # Metadata
    reasoning_types: list[str]
    wiki_links: list[str]
    evaluation_time: float
    error: str | None = None
    # Optional: LLM-judged correctness flag (binary)
    llm_judged_correct: bool | None = None


@dataclass
class BenchmarkResults:
    """Aggregated benchmark results"""

    total_questions: int
    successful_evaluations: int

    # Overall scores
    overall_accuracy: float
    mean_context_relevance: float
    mean_context_sufficiency: float
    mean_answer_correctness: float
    mean_answer_faithfulness: float
    hallucination_rate: float

    # By reasoning type
    performance_by_reasoning_type: dict[str, dict[str, float]]

    # Comparison to baselines
    baseline_comparisons: dict[str, float]

    # Detailed results
    individual_results: list[EvaluationResult]

    # Evaluation metadata
    evaluation_config: dict[str, Any]
    evaluation_time: datetime
    total_duration: float


class RAGEvaluator:
    """
    Comprehensive RAG evaluation framework following industry best practices
    """

    def __init__(
        self,
        llm_service: LLMService | None = None,
        evaluation_model: str = "openai/gpt-4o-mini",
        enable_llm_evaluation: bool = True,
        enable_traditional_metrics: bool = True,
    ):
        """
        Initialize the RAG evaluator

        Args:
            llm_service: LLM service for evaluation
            evaluation_model: Model to use for LLM-based evaluation
            enable_llm_evaluation: Whether to use LLM for evaluation
            enable_traditional_metrics: Whether to compute traditional metrics
        """
        # Set model before creating the LLM service so defaults can use it
        self.evaluation_model = evaluation_model
        self.llm_service = llm_service or self._get_or_create_llm_service()
        self.enable_llm_evaluation = enable_llm_evaluation
        self.enable_traditional_metrics = enable_traditional_metrics

        # FRAMES benchmark baselines for comparison
        self.frames_baselines = {
            "naive_prompting": 40.8,
            "bm25_retrieval_4docs": 47.4,
            "oracle_retrieval": 72.9,
            "multi_step_retrieval": 66.0,
        }

    def _get_or_create_llm_service(self) -> LLMService:
        """Get LLM service from registry or create one"""
        try:
            svc = ServiceRegistry.get("llm_service", LLMService)
            # Harden retries/timeouts on existing instance
            try:
                import litellm as _litellm

                _litellm.num_retries = 1
                _litellm.request_timeout = 20
                # If our instance exposes request_timeout, update it
                if hasattr(svc, "request_timeout"):
                    svc.request_timeout = 20
            except Exception:
                pass
            return svc
        except ValueError:
            # Service not found - create LiteLLM service for better model support
            from framework.llm.litellm_service import LiteLLMService

            # Create LiteLLM service which handles GPT-5 properly
            llm_service = LiteLLMService(
                default_model=self.evaluation_model,
                retry_attempts=1,
                request_timeout=20,
                enable_fallbacks=False,
            )

            # Register it in ServiceRegistry for future use
            ServiceRegistry.register("llm_service", llm_service)

            return llm_service

    async def _generate_response_simple(
        self, prompt: str, max_tokens: int = 200, temperature: float = 0.0
    ) -> str:
        """Helper method to generate simple responses using chat completion"""
        messages = [{"role": "user", "content": prompt}]

        # Use model as-is (let the service handle model-specific normalization)
        model = self.evaluation_model

        # Add delay to avoid rate limits (especially important for parallel evaluation)
        await asyncio.sleep(0.3)  # 300ms delay between LLM calls (faster iteration)

        try:
            # Hard timeout to avoid indefinite hangs on provider retries
            response = await asyncio.wait_for(
                self.llm_service.create_chat_completion(
                    messages=messages,
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=False,
                ),
                timeout=75,
            )

            # Extract content from response (support dict or object)
            try:
                # Object style (OpenAI SDK / LiteLLM with namespace)
                if hasattr(response, "choices") and response.choices:
                    choice0 = response.choices[0]
                    msg = getattr(choice0, "message", None) or (
                        choice0.get("message") if isinstance(choice0, dict) else None
                    )
                    content = getattr(msg, "content", None) if msg is not None else None
                    if content is None and isinstance(msg, dict):
                        content = msg.get("content")
                    # Some providers surface non-stream output under delta on object-like choices
                    if (
                        content is None
                        or (isinstance(content, str) and not content.strip())
                    ) and hasattr(choice0, "delta"):
                        delta = choice0.delta
                        if (
                            delta is not None
                            and hasattr(delta, "content")
                            and delta.content
                        ):
                            content = delta.content
                    if isinstance(content, str) and content.strip():
                        return content.strip()
                # Dict style (common with LiteLLM)
                if isinstance(response, dict):
                    choices = response.get("choices") or []
                    if choices:
                        first = choices[0] if isinstance(choices[0], dict) else {}
                        msg = first.get("message") if isinstance(first, dict) else None
                        content = (
                            (msg or {}).get("content")
                            if isinstance(msg, dict)
                            else None
                        )
                        # Some providers return non-stream content under delta for dict-style responses
                        if (
                            content is None
                            or (isinstance(content, str) and not content.strip())
                        ) and isinstance(first, dict):
                            delta = first.get("delta")
                            if isinstance(delta, dict):
                                content = delta.get("content")
                        # Fallback to text-style content if present
                        if (
                            content is None
                            or (isinstance(content, str) and not content.strip())
                        ) and isinstance(first, dict):
                            text_content = first.get("text")
                            if isinstance(text_content, str):
                                content = text_content
                        if isinstance(content, str) and content.strip():
                            return content.strip()
            except Exception:
                pass

            # No fallbacks in evaluation mode to preserve pipeline integrity
            logger.warning(
                "LLM returned empty content; returning empty string (no fallback)"
            )
            return ""

        except asyncio.TimeoutError:
            logger.error(
                "LLM response generation timed out (75s) - returning empty response; disabling LLM evaluation for this run"
            )
            # Circuit-breaker: disable further LLM evaluation this run
            self.enable_llm_evaluation = False
            return ""
        except Exception as e:
            logger.error(
                f"LLM response generation failed: {e}; disabling LLM evaluation for this run"
            )
            # Circuit-breaker: disable further LLM evaluation this run
            self.enable_llm_evaluation = False
            return ""

    def _parse_structured_answer(self, text: str) -> dict[str, Any]:
        """Parse a structured JSON answer from the model output.
        Accepts raw JSON or fenced code blocks with json.
        Returns dict with at least {'final_answer': str}.
        """

        def try_parse(s: str):
            try:
                return _json.loads(s)
            except Exception:
                return None

        raw = text.strip()
        # Normalize common markdown fences
        if raw.startswith("```json"):
            raw = raw[7:]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()
        # Direct JSON
        data = try_parse(raw)
        if data is not None:
            return data
        # Extract from code fence
        import re

        m = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", text)
        if m:
            data = try_parse(m.group(1))
            if data is not None:
                return data
        # Fallback minimal
        return {"final_answer": text.strip()}

    def _parse_numeric_score(self, text: str) -> float | None:
        """Extract a numeric score from model output and normalize to 0..1.
        Accepts either 0-100 or 0-1 scales; clamps to valid range.
        Returns None if no number found.
        """
        try:
            import re

            if not text:
                return None
            match = re.search(r"-?\d+(?:\.\d+)?", text)
            if not match:
                return None
            value = float(match.group(0))
            # If it's a percentage-like score, convert to 0..1
            if value > 1.0 or value < 0.0:
                value = max(0.0, min(100.0, value)) / 100.0
            else:
                value = max(0.0, min(1.0, value))
            return value
        except Exception:
            return None

    async def evaluate_context_relevance(
        self, query: str, contexts: list[dict[str, Any]]
    ) -> float:
        """
        Evaluate how relevant the retrieved contexts are to the query

        Args:
            query: The original query
            contexts: Retrieved context documents

        Returns:
            Relevance score between 0 and 1
        """
        if not contexts:
            return 0.0

        if self.enable_llm_evaluation:
            return await self._evaluate_context_relevance_llm(query, contexts)
        else:
            return await self._evaluate_context_relevance_traditional(query, contexts)

    async def _evaluate_context_relevance_llm(
        self, query: str, contexts: list[dict[str, Any]]
    ) -> float:
        """LLM-based context relevance evaluation"""

        context_text = "\n\n".join(
            [
                f"Document {i+1}: {ctx.get('chunk', {}).get('content', '')}"
                for i, ctx in enumerate(contexts)
            ]
        )

        prompt = f"""Rate how relevant these documents are to answering the query: "{query}"

Documents:
{context_text}

Return only a number from 0 to 100:
- 0 = not relevant at all
- 50 = somewhat relevant
- 100 = very relevant and contains all needed information

Number:"""

        try:
            response = await self._generate_response_simple(
                prompt, max_tokens=10, temperature=0.0
            )

            # Try to parse the numeric score
            parsed = self._parse_numeric_score(response)
            if parsed is not None:
                return parsed

            # Fallback parsing strategies
            try:
                # Try direct float conversion
                score = float(response.strip())
                # Convert to 0-1 scale if it's a percentage
                if score > 1.0:
                    score = score / 100.0
                return min(max(score, 0.0), 1.0)
            except:
                # If all parsing fails, try to extract any digit
                import re

                digits = re.findall(r"\d+", response)
                if digits:
                    try:
                        score = float(digits[0])
                        if score > 1.0:
                            score = score / 100.0
                        return min(max(score, 0.0), 1.0)
                    except:
                        pass

                logger.warning(f"No numeric score parsed from: '{response}'")
                return 0.0  # Return 0 instead of raising error
        except Exception as e:
            logger.warning(f"LLM context relevance evaluation failed: {e}")
            return 0.0  # Return 0 instead of fallback score

    async def _evaluate_context_relevance_traditional(
        self, query: str, contexts: list[dict[str, Any]]
    ) -> float:
        """Traditional context relevance evaluation using similarity scores"""
        if not contexts:
            return 0.0

        # Use average similarity score from retrieval as proxy
        scores = [ctx.get("score", 0.0) for ctx in contexts]
        return np.mean(scores) if scores else 0.0

    async def evaluate_context_sufficiency(
        self, query: str, contexts: list[dict[str, Any]], gold_answer: str
    ) -> float:
        """
        Evaluate whether the retrieved contexts contain sufficient information
        to answer the query correctly
        """
        if not contexts:
            return 0.0

        context_text = "\n\n".join(
            [ctx.get("chunk", {}).get("content", "") for ctx in contexts]
        )

        prompt = f"""Does this context have enough information to answer: "{query}"?

Expected answer: {gold_answer}

Context:
{context_text}

Return only a number from 0 to 100:
- 0 = not enough information
- 50 = partial information
- 100 = enough information to answer correctly

Number:"""

        try:
            response = await self._generate_response_simple(
                prompt, max_tokens=10, temperature=0.0
            )

            # Try to parse the numeric score
            parsed = self._parse_numeric_score(response)
            if parsed is not None:
                return parsed

            # Fallback parsing strategies
            try:
                # Try direct float conversion
                score = float(response.strip())
                # Convert to 0-1 scale if it's a percentage
                if score > 1.0:
                    score = score / 100.0
                return min(max(score, 0.0), 1.0)
            except:
                # If all parsing fails, try to extract any digit
                import re

                digits = re.findall(r"\d+", response)
                if digits:
                    try:
                        score = float(digits[0])
                        if score > 1.0:
                            score = score / 100.0
                        return min(max(score, 0.0), 1.0)
                    except:
                        pass

                logger.warning(f"No numeric score parsed from: '{response}'")
                return 0.0  # Return 0 instead of raising error
        except Exception as e:
            logger.warning(f"Context sufficiency evaluation failed: {e}")
            return 0.0  # Return 0 instead of fallback score

    async def evaluate_answer_correctness(
        self, query: str, predicted_answer: str, gold_answer: str
    ) -> float:
        """
        Evaluate the factual correctness of the predicted answer
        """
        prompt = f"""How correct is this predicted answer compared to the expected answer?

Query: {query}
Expected: {gold_answer}
Predicted: {predicted_answer}

Return only a number from 0 to 100:
- 0 = completely wrong
- 50 = partially correct
- 100 = completely correct

Number:"""

        try:
            response = await self._generate_response_simple(
                prompt, max_tokens=10, temperature=0.0
            )

            # Try to parse the numeric score
            parsed = self._parse_numeric_score(response)
            if parsed is not None:
                return parsed

            # Fallback parsing strategies
            try:
                # Try direct float conversion
                score = float(response.strip())
                # Convert to 0-1 scale if it's a percentage
                if score > 1.0:
                    score = score / 100.0
                return min(max(score, 0.0), 1.0)
            except:
                # If all parsing fails, try to extract any digit
                import re

                digits = re.findall(r"\d+", response)
                if digits:
                    try:
                        score = float(digits[0])
                        if score > 1.0:
                            score = score / 100.0
                        return min(max(score, 0.0), 1.0)
                    except:
                        pass

                logger.warning(f"No numeric score parsed from: '{response}'")
                return 0.0  # Return 0 instead of raising error
        except Exception as e:
            logger.warning(f"Answer correctness evaluation failed: {e}")
            return 0.0

    async def evaluate_answer_faithfulness(
        self, predicted_answer: str, contexts: list[dict[str, Any]]
    ) -> float:
        """
        Evaluate whether the answer is faithful to the retrieved context
        (not hallucinated)
        """
        if not contexts:
            return 0.0

        context_text = "\n\n".join(
            [ctx.get("chunk", {}).get("content", "") for ctx in contexts]
        )

        prompt = f"""How faithful is this answer to the provided context?

Answer: {predicted_answer}

Context:
{context_text}

Return only a number from 0 to 100:
- 0 = not faithful, makes up information
- 50 = partially faithful
- 100 = completely faithful to context

Number:"""

        try:
            response = await self._generate_response_simple(
                prompt, max_tokens=10, temperature=0.0
            )

            # Try to parse the numeric score
            parsed = self._parse_numeric_score(response)
            if parsed is not None:
                return parsed

            # Fallback parsing strategies
            try:
                # Try direct float conversion
                score = float(response.strip())
                # Convert to 0-1 scale if it's a percentage
                if score > 1.0:
                    score = score / 100.0
                return min(max(score, 0.0), 1.0)
            except:
                # If all parsing fails, try to extract any digit
                import re

                digits = re.findall(r"\d+", response)
                if digits:
                    try:
                        score = float(digits[0])
                        if score > 1.0:
                            score = score / 100.0
                        return min(max(score, 0.0), 1.0)
                    except:
                        pass

                logger.warning(f"No numeric score parsed from: '{response}'")
                return 0.0  # Return 0 instead of raising error
        except Exception as e:
            logger.warning(f"Answer faithfulness evaluation failed: {e}")
            return 0.0  # Return 0 instead of fallback score

    async def _judge_correctness_llm(
        self,
        question: str,
        predicted_answer: str,
        gold_answer: str,
    ) -> bool | None:
        """Binary LLM judge: correct or incorrect.

        Returns True/False or None if unavailable/error.
        """
        try:
            prompt = (
                "You are judging the correctness of an answer.\n"
                "Rules:\n"
                "- Consider semantic equivalence and common aliases.\n"
                "- Ignore trivial formatting differences (punctuation/case).\n"
                "- If the predicted answer is essentially the same as the expected answer, respond ONLY 'correct'.\n"
                "- Otherwise respond ONLY 'incorrect'.\n\n"
                f"Question: {question}\n"
                f"Expected answer: {gold_answer}\n"
                f"Predicted answer: {predicted_answer}\n\n"
                "Response (one word):"
            )
            reply = await self._generate_response_simple(
                prompt, max_tokens=3, temperature=0.0
            )
            text = (reply or "").strip().lower()
            if "correct" in text and "incorrect" not in text:
                return True
            if "incorrect" in text:
                return False
            # If unclear, fall back to exact match check
            return None
        except Exception:
            return None

    def calculate_exact_match(self, predicted_answer: str, gold_answer: str) -> bool:
        """Calculate exact match score"""
        return predicted_answer.strip().lower() == gold_answer.strip().lower()

    def calculate_semantic_similarity(
        self, predicted_answer: str, gold_answer: str
    ) -> float:
        """Calculate semantic similarity using simple token overlap"""
        # Simple implementation - could be enhanced with embedding similarity
        pred_tokens = set(predicted_answer.lower().split())
        gold_tokens = set(gold_answer.lower().split())

        if not gold_tokens:
            return 1.0 if not pred_tokens else 0.0

        intersection = pred_tokens.intersection(gold_tokens)
        union = pred_tokens.union(gold_tokens)

        return len(intersection) / len(union) if union else 0.0

    async def evaluate_single_question(
        self,
        question_id: str,
        question: str,
        gold_answer: str,
        reasoning_types: list[str],
        wiki_links: list[str],
        kb_search_config: dict[str, Any] | None = None,
        kb_instance: Optional["KnowledgeBase"] = None,
    ) -> EvaluationResult:
        """
        Evaluate a single question through the complete RAG pipeline
        """
        start_time = asyncio.get_event_loop().time()

        try:
            # Step 1: Retrieve relevant context
            search_config = kb_search_config or {
                "top_k": 10,
                "search_type": "hybrid",
                "similarity_threshold": 0.1,
                "enable_query_rewrite": False,
                "enable_hyde": False,
            }

            # Use specific KB instance if provided, otherwise search all KBs
            if kb_instance is not None:
                search_results = await kb_instance.search(
                    query=question,
                    top_k=search_config.get("top_k", 10),
                    search_type=search_config.get("search_type", "hybrid"),
                    similarity_threshold=search_config.get("similarity_threshold", 0.1),
                    enable_surrounding_chunks=search_config.get(
                        "enable_surrounding_chunks", False
                    ),
                    neighboring_chunks_count=search_config.get(
                        "neighboring_chunks_count", 0
                    ),
                )
                # Format results to match expected structure
                # Handle different result formats from KB search
                retrieved_contexts = []
                for result in search_results:
                    if hasattr(result, "content"):
                        # KB search returns Document-like objects
                        score = getattr(
                            result, "score", getattr(result, "similarity_score", 1.0)
                        )
                        retrieved_contexts.append(
                            {
                                "chunk": {"content": result.content},
                                "score": float(score),
                                "metadata": getattr(result, "metadata", {}),
                            }
                        )
                    else:
                        # Fallback for other formats
                        retrieved_contexts.append(
                            {
                                "chunk": {"content": str(result)},
                                "score": 1.0,
                                "metadata": {},
                            }
                        )
            else:
                # Fallback to global KB search via tool, with one retry on zero-context
                retrieval_result = await search_knowledge_bases(
                    query=question, **search_config
                )
                retrieved_contexts = retrieval_result.get("results", [])
                if not retrieved_contexts:
                    try:
                        retrieval_result = await search_knowledge_bases(
                            query=question, **search_config
                        )
                        retrieved_contexts = retrieval_result.get("results", [])
                    except Exception:
                        pass

            # Step 2: Generate answer (simulate with LLM)
            # Build answer context from the full retrieved set to match top_k
            context_text = "\n\n".join(
                [ctx.get("chunk", {}).get("content", "") for ctx in retrieved_contexts]
            )

            # Simplified prompt that prefers answering when any evidence is present
            answer_prompt = f"""Use the following context to answer the question. Answer concisely using any evidence present in the context. If and only if none of the context contains evidence for the answer, say 'I cannot find this information in the provided context.'

Context:
{context_text}

Question: {question}

Answer:"""

            raw_answer = await self._generate_response_simple(
                answer_prompt, max_tokens=200, temperature=0.0
            )
            # Simple parsing for the simplified prompt - handle None response
            if raw_answer is None:
                predicted_answer = "No response generated."
            else:
                answer_text = raw_answer.strip()
                if (
                    "cannot find" in answer_text.lower()
                    or "insufficient" in answer_text.lower()
                ):
                    predicted_answer = "Insufficient information."
                else:
                    predicted_answer = answer_text

            # Step 3: Evaluate all metrics
            context_relevance = await self.evaluate_context_relevance(
                question, retrieved_contexts
            )
            context_sufficiency = await self.evaluate_context_sufficiency(
                question, retrieved_contexts, gold_answer
            )
            answer_correctness = await self.evaluate_answer_correctness(
                question, predicted_answer, gold_answer
            )
            answer_faithfulness = await self.evaluate_answer_faithfulness(
                predicted_answer, retrieved_contexts
            )
            # LLM judge for binary accuracy
            judged_flag = (
                await self._judge_correctness_llm(
                    question, predicted_answer, gold_answer
                )
                if self.enable_llm_evaluation
                else None
            )

            # Traditional metrics
            exact_match = self.calculate_exact_match(predicted_answer, gold_answer)
            semantic_similarity = self.calculate_semantic_similarity(
                predicted_answer, gold_answer
            )

            # Simple precision calculation
            retrieval_precision = len(
                [ctx for ctx in retrieved_contexts if ctx.get("score", 0) > 0.7]
            ) / max(len(retrieved_contexts), 1)

            evaluation_time = asyncio.get_event_loop().time() - start_time

            return EvaluationResult(
                question_id=question_id,
                question=question,
                gold_answer=gold_answer,
                predicted_answer=predicted_answer,
                retrieved_context=retrieved_contexts,
                context_relevance=context_relevance,
                context_sufficiency=context_sufficiency,
                retrieval_precision=retrieval_precision,
                answer_correctness=answer_correctness,
                answer_relevance=context_relevance,  # Proxy for now
                answer_faithfulness=answer_faithfulness,
                is_hallucinated=answer_faithfulness < 0.5,
                exact_match=exact_match,
                semantic_similarity=semantic_similarity,
                bleu_score=semantic_similarity,  # Simplified
                rouge_l=semantic_similarity,  # Simplified
                reasoning_types=reasoning_types,
                wiki_links=wiki_links,
                evaluation_time=evaluation_time,
                llm_judged_correct=judged_flag,
            )

        except Exception as e:
            logger.error(f"Evaluation failed for question {question_id}: {e}")
            evaluation_time = asyncio.get_event_loop().time() - start_time

            return EvaluationResult(
                question_id=question_id,
                question=question,
                gold_answer=gold_answer,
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
                reasoning_types=reasoning_types,
                wiki_links=wiki_links,
                evaluation_time=evaluation_time,
                error=str(e),
            )

    def aggregate_results(
        self, results: list[EvaluationResult], evaluation_config: dict[str, Any]
    ) -> BenchmarkResults:
        """
        Aggregate individual evaluation results into benchmark summary
        """
        successful_results = [r for r in results if r.error is None]

        if not successful_results:
            logger.warning("No successful evaluations to aggregate")
            return BenchmarkResults(
                total_questions=len(results),
                successful_evaluations=0,
                overall_accuracy=0.0,
                mean_context_relevance=0.0,
                mean_context_sufficiency=0.0,
                mean_answer_correctness=0.0,
                mean_answer_faithfulness=0.0,
                hallucination_rate=1.0,
                performance_by_reasoning_type={},
                baseline_comparisons={},
                individual_results=results,
                evaluation_config=evaluation_config,
                evaluation_time=datetime.now(),
                total_duration=sum(r.evaluation_time for r in results),
            )

        # Calculate overall metrics
        # Define accuracy using LLM judge when available; otherwise fallback:
        # exact match OR high correctness
        use_llm_flags = any(
            r.llm_judged_correct is not None for r in successful_results
        )
        if use_llm_flags:
            correct_flags = [
                1.0 if (r.llm_judged_correct is True) else 0.0
                for r in successful_results
            ]
        else:
            correct_flags = [
                1.0 if (r.exact_match or r.answer_correctness >= 0.7) else 0.0
                for r in successful_results
            ]
        overall_accuracy = np.mean(correct_flags) if correct_flags else 0.0
        mean_context_relevance = np.mean(
            [r.context_relevance for r in successful_results]
        )
        mean_context_sufficiency = np.mean(
            [r.context_sufficiency for r in successful_results]
        )
        mean_answer_correctness = np.mean(
            [r.answer_correctness for r in successful_results]
        )
        mean_answer_faithfulness = np.mean(
            [r.answer_faithfulness for r in successful_results]
        )
        hallucination_rate = np.mean([r.is_hallucinated for r in successful_results])

        # Performance by reasoning type
        performance_by_reasoning_type = {}
        reasoning_types = set()
        for r in successful_results:
            reasoning_types.update(r.reasoning_types)

        for reasoning_type in reasoning_types:
            type_results = [
                r for r in successful_results if reasoning_type in r.reasoning_types
            ]
            if type_results:
                type_correct_flags = [
                    1.0 if (r.exact_match or r.answer_correctness >= 0.7) else 0.0
                    for r in type_results
                ]
                performance_by_reasoning_type[reasoning_type] = {
                    "count": len(type_results),
                    "accuracy": (
                        np.mean(type_correct_flags) if type_correct_flags else 0.0
                    ),
                    "context_relevance": np.mean(
                        [r.context_relevance for r in type_results]
                    ),
                    "context_sufficiency": np.mean(
                        [r.context_sufficiency for r in type_results]
                    ),
                }

        # Compare to baselines (convert to percentages for comparison)
        baseline_comparisons = {}
        accuracy_percentage = overall_accuracy * 100

        for baseline_name, baseline_score in self.frames_baselines.items():
            baseline_comparisons[baseline_name] = {
                "baseline_score": baseline_score,
                "our_score": accuracy_percentage,
                "difference": accuracy_percentage - baseline_score,
                "percentage_improvement": (
                    ((accuracy_percentage - baseline_score) / baseline_score * 100)
                    if baseline_score > 0
                    else 0
                ),
            }

        return BenchmarkResults(
            total_questions=len(results),
            successful_evaluations=len(successful_results),
            overall_accuracy=overall_accuracy,
            mean_context_relevance=mean_context_relevance,
            mean_context_sufficiency=mean_context_sufficiency,
            mean_answer_correctness=mean_answer_correctness,
            mean_answer_faithfulness=mean_answer_faithfulness,
            hallucination_rate=hallucination_rate,
            performance_by_reasoning_type=performance_by_reasoning_type,
            baseline_comparisons=baseline_comparisons,
            individual_results=results,
            evaluation_config=evaluation_config,
            evaluation_time=datetime.now(),
            total_duration=sum(r.evaluation_time for r in results),
        )
