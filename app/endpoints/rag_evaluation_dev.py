"""
RAG Evaluation Development API

Provides endpoints for rapid iteration and experimentation with RAG evaluation.
Supports configurable question counts, parallelism, and KB settings.
"""

import asyncio
import dataclasses
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from tests.evaluation.frames_benchmark import FramesBenchmarkRunner
from tests.evaluation.rag_evaluator import RAGEvaluator

logger = get_logger()
router = APIRouter(prefix="/api/rag-evaluation-dev", tags=["rag-evaluation-dev"])


# Request/Response Models
class KBConfigRequest(BaseModel):
    chunk_size: int = 1000
    chunk_overlap: int = 50
    chunking_strategy: str | None = None
    search_type: str = "hybrid"
    enable_reranking: bool = False
    enable_query_rewriting: bool = False
    enable_hyde: bool = False
    top_k: int = 10
    similarity_threshold: float = 0.3
    # Surrounding chunks controls (nearest neighbors in-document)
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 0
    # Advanced hybrid/fusion params
    alpha: float | None = None
    rrf_k: float | None = None
    freshness_boost: float | None = None
    freshness_half_life_days: float | None = None
    reranker_model: str | None = None
    # Processor controls
    enable_query_processors: bool | None = None
    multi_query_enabled: bool | None = True


class EvaluationRequest(BaseModel):
    question_count: int = 10
    parallel_workers: int = 2
    evaluation_model: str = "gpt-5"
    kb_config: KBConfigRequest = KBConfigRequest()
    benchmark_file: str = "frames_benchmark_87_questions.tsv"
    benchmark: str = "nq_open"  # options: nq_open, frames
    async_mode: bool = True


class QuestionResult(BaseModel):
    question_id: str
    question: str
    gold_answer: str
    predicted_answer: str
    exact_match: bool
    answer_correctness: float
    context_relevance: float
    context_sufficiency: float
    answer_faithfulness: float
    reasoning_types: list[str]
    retrieved_context: list[dict[str, Any]]
    evaluation_time: float


class EvaluationResponse(BaseModel):
    results: dict[str, Any]
    detailed_results: list[QuestionResult]
    evaluation_id: str
    timestamp: str
    duration: float


# Global state for tracking evaluations
active_evaluations: dict[str, dict[str, Any]] = {}
# Simple in-process KB cache to avoid repeated rebuilds across evaluations
_kb_cache: dict[str, KnowledgeBase] = {}

# Local persistence directory for evaluation artifacts
_RESULTS_DIR = Path("evaluation_results")
_RESULTS_DIR.mkdir(parents=True, exist_ok=True)

# In-process evaluation queue & workers (configurable concurrency)
_queue_maxsize: int = 8
_evaluation_queue: asyncio.Queue | None = None
_worker_tasks: list[asyncio.Task] = []
_worker_started: bool = False


async def _evaluation_worker_loop():
    global _evaluation_queue
    while True:
        try:
            item = await _evaluation_queue.get()  # type: ignore
            if item is None:
                _evaluation_queue.task_done()  # type: ignore
                break
            evaluation_id, request = item
            try:
                await _execute_evaluation_task(evaluation_id, request)
            except Exception as e:
                # Ensure failures are reflected in status as well
                active_evaluations.setdefault(evaluation_id, {})
                active_evaluations[evaluation_id]["status"] = "failed"
                active_evaluations[evaluation_id]["error"] = str(e)
            finally:
                _evaluation_queue.task_done()  # type: ignore
        except asyncio.CancelledError:
            break
        except Exception:
            # Keep the worker alive on unexpected errors
            continue


async def start_evaluation_worker():
    global _evaluation_queue, _worker_tasks, _worker_started
    # Ensure S3 service is registered so artifacts always persist
    try:
        if not ServiceRegistry.has("s3_service"):
            from framework.services.s3_service import get_s3_service

            ServiceRegistry.register("s3_service", get_s3_service())
    except Exception:
        # Non-fatal: proceed without S3 if unavailable
        pass
    if _evaluation_queue is None:
        _evaluation_queue = asyncio.Queue(maxsize=_queue_maxsize)
    if not _worker_started:
        # Spawn N workers for parallel runs
        try:
            worker_count = max(1, int(os.getenv("EVAL_WORKERS", "2")))
        except Exception:
            worker_count = 2
        for _ in range(worker_count):
            _worker_tasks.append(asyncio.create_task(_evaluation_worker_loop()))
        _worker_started = True


async def stop_evaluation_worker():
    global _evaluation_queue, _worker_tasks, _worker_started
    try:
        if _evaluation_queue is not None:
            await _evaluation_queue.put(None)  # Signal shutdown
            await _evaluation_queue.join()
    except Exception:
        pass
    try:
        for t in _worker_tasks:
            try:
                t.cancel()
            except Exception:
                pass
        _worker_tasks.clear()
    except Exception:
        pass
    _worker_started = False


async def _persist_evaluation_artifacts(
    evaluation_id: str,
    summary_results: dict[str, Any],
    detailed_results: list[dict[str, Any]],
    manifest: dict[str, Any] | None = None,
    diagnostics: dict[str, Any] | None = None,
    questions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist evaluation results locally and to S3 if configured.

    Returns a dict with local paths and optional S3 keys.
    """
    # Local save
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = _RESULTS_DIR / f"{evaluation_id}_{timestamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    summary_path = run_dir / "summary.json"
    detailed_path = run_dir / "detailed.json"
    manifest_path = run_dir / "manifest.json"
    diagnostics_path = run_dir / "diagnostics.json"
    questions_path = run_dir / "questions.json"

    # JSON serializer that handles common non-serializable objects
    def _json_default(o):
        try:
            # Pydantic models
            if hasattr(o, "model_dump"):
                return o.model_dump()
            # Dataclasses
            if dataclasses.is_dataclass(o):
                return dataclasses.asdict(o)
        except Exception:
            pass
        try:
            # Dates
            import datetime as _dt

            if isinstance(o, (_dt.datetime, _dt.date)):
                return o.isoformat()
        except Exception:
            pass
        try:
            if isinstance(o, set):
                return list(o)
        except Exception:
            pass
        # Fallback to string representation
        return str(o)

    try:
        with open(summary_path, "w", encoding="utf-8") as f:
            json.dump(
                summary_results, f, ensure_ascii=False, indent=2, default=_json_default
            )
        with open(detailed_path, "w", encoding="utf-8") as f:
            json.dump(detailed_results, f, ensure_ascii=False, default=_json_default)
        if manifest is not None:
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(
                    manifest, f, ensure_ascii=False, indent=2, default=_json_default
                )
        if diagnostics is not None:
            with open(diagnostics_path, "w", encoding="utf-8") as f:
                json.dump(
                    diagnostics, f, ensure_ascii=False, indent=2, default=_json_default
                )
        if questions is not None:
            with open(questions_path, "w", encoding="utf-8") as f:
                json.dump(
                    questions, f, ensure_ascii=False, indent=2, default=_json_default
                )
    except Exception as e:
        logger.warning(f"Failed to write local evaluation artifacts: {e}")

    artifact_info: dict[str, Any] = {
        "local": {
            "summary": str(summary_path),
            "detailed": str(detailed_path),
            "manifest": str(manifest_path) if manifest_path.exists() else None,
            "diagnostics": str(diagnostics_path) if diagnostics_path.exists() else None,
            "questions": str(questions_path) if questions_path.exists() else None,
        }
    }

    # Optional S3 upload
    if ServiceRegistry.has("s3_service"):
        try:
            s3_service = ServiceRegistry.get("s3_service")
            base_parts = ("rag_evaluations", evaluation_id)
            s3_key_summary = await s3_service.upload_file(
                str(summary_path),
                "query_results",
                *base_parts,
                "summary.json",
                metadata={
                    "evaluation_id": evaluation_id,
                    "artifact": "summary",
                },
                content_type="application/json",
            )
            s3_key_detailed = await s3_service.upload_file(
                str(detailed_path),
                "query_results",
                *base_parts,
                "detailed.json",
                metadata={
                    "evaluation_id": evaluation_id,
                    "artifact": "detailed",
                },
                content_type="application/json",
            )
            s3_manifest = None
            s3_diagnostics = None
            s3_questions = None
            if manifest_path.exists():
                s3_manifest = await s3_service.upload_file(
                    str(manifest_path),
                    "query_results",
                    *base_parts,
                    "manifest.json",
                    metadata={"evaluation_id": evaluation_id, "artifact": "manifest"},
                    content_type="application/json",
                )
            if diagnostics_path.exists():
                s3_diagnostics = await s3_service.upload_file(
                    str(diagnostics_path),
                    "query_results",
                    *base_parts,
                    "diagnostics.json",
                    metadata={
                        "evaluation_id": evaluation_id,
                        "artifact": "diagnostics",
                    },
                    content_type="application/json",
                )
            if questions_path.exists():
                s3_questions = await s3_service.upload_file(
                    str(questions_path),
                    "query_results",
                    *base_parts,
                    "questions.json",
                    metadata={"evaluation_id": evaluation_id, "artifact": "questions"},
                    content_type="application/json",
                )
            artifact_info["s3"] = {
                "summary": s3_key_summary,
                "detailed": s3_key_detailed,
                "manifest": s3_manifest,
                "diagnostics": s3_diagnostics,
                "questions": s3_questions,
            }
        except Exception as e:
            logger.warning(f"S3 upload skipped/failed: {e}")

    return artifact_info


async def _sync_nq_open_corpus_from_s3(out_dir: Path) -> int:
    """Download any missing NQ-Open corpus .txt files from S3 into out_dir.

    Returns number of files downloaded.
    """
    if not ServiceRegistry.has("s3_service"):
        return 0
    try:
        s3_service = ServiceRegistry.get("s3_service")
        prefix = "knowledge_bases/nq_open/corpus/"
        files = await s3_service.list_files(prefix=prefix, max_keys=10000)
        out_dir.mkdir(parents=True, exist_ok=True)
        downloaded = 0
        for obj in files:
            key = obj.get("key") or obj.get("Key")
            if not key or not key.endswith(".txt"):
                continue
            local_name = key.split("/")[-1]
            local_path = out_dir / local_name
            if local_path.exists():
                continue
            await s3_service.download_file(key, str(local_path))
            downloaded += 1
        return downloaded
    except Exception as e:
        logger.warning(f"Failed S3 corpus download: {e}")
        return 0


async def _sync_nq_open_corpus_to_s3(out_dir: Path) -> int:
    """Upload local NQ-Open corpus .txt files to S3 under a stable prefix.

    Returns number of files uploaded.
    """
    if not ServiceRegistry.has("s3_service"):
        return 0
    try:
        s3_service = ServiceRegistry.get("s3_service")
        uploaded = 0
        for p in sorted(out_dir.glob("*.txt")):
            try:
                await s3_service.upload_file(
                    str(p),
                    "knowledge_bases",
                    "nq_open",
                    "corpus",
                    p.name,
                    metadata={
                        "dataset": "nq_open",
                        "file_type": "wiki_plaintext",
                    },
                    content_type="text/plain",
                )
                uploaded += 1
            except Exception:
                continue
        return uploaded
    except Exception as e:
        logger.warning(f"Failed S3 corpus upload: {e}")
        return 0


async def _sync_frames_corpus_from_s3(out_dir: Path) -> int:
    """Download any missing FRAMES corpus .txt files from S3 into out_dir."""
    if not ServiceRegistry.has("s3_service"):
        return 0
    try:
        s3_service = ServiceRegistry.get("s3_service")
        prefix = "knowledge_bases/frames/corpus/"
        files = await s3_service.list_files(prefix=prefix, max_keys=10000)
        out_dir.mkdir(parents=True, exist_ok=True)
        downloaded = 0
        for obj in files:
            key = obj.get("key") or obj.get("Key")
            if not key or not key.endswith(".txt"):
                continue
            local_name = key.split("/")[-1]
            local_path = out_dir / local_name
            if local_path.exists():
                continue
            await s3_service.download_file(key, str(local_path))
            downloaded += 1
        return downloaded
    except Exception as e:
        logger.warning(f"Failed S3 FRAMES corpus download: {e}")
        return 0


async def _sync_frames_corpus_to_s3(out_dir: Path) -> int:
    """Upload local FRAMES corpus .txt files to S3 under a stable prefix."""
    if not ServiceRegistry.has("s3_service"):
        return 0
    try:
        s3_service = ServiceRegistry.get("s3_service")
        uploaded = 0
        for p in sorted(out_dir.glob("*.txt")):
            try:
                await s3_service.upload_file(
                    str(p),
                    "knowledge_bases",
                    "frames",
                    "corpus",
                    p.name,
                    metadata={
                        "dataset": "frames",
                        "file_type": "wiki_plaintext",
                    },
                    content_type="text/plain",
                )
                uploaded += 1
            except Exception:
                continue
        return uploaded
    except Exception as e:
        logger.warning(f"Failed S3 FRAMES corpus upload: {e}")
        return 0


async def _execute_evaluation_task(
    evaluation_id: str, request: EvaluationRequest
) -> None:
    """Run evaluation and update active_evaluations with results."""
    try:
        # Mark as running immediately so clients don't sit in 'queued' during KB init
        active_evaluations[evaluation_id]["status"] = "running"
        active_evaluations[evaluation_id]["last_update"] = datetime.now().isoformat()
        active_evaluations[evaluation_id]["progress"] = 0

        # Prepare per-run directory early and attach a file logger for persistence
        timestamp_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        run_dir = _RESULTS_DIR / f"{evaluation_id}_{timestamp_str}"
        run_dir.mkdir(parents=True, exist_ok=True)
        active_evaluations[evaluation_id]["run_dir"] = str(run_dir)

        # Attach a file handler to capture detailed logs per run
        _file_handler = logging.FileHandler(str(run_dir / "run.log"), encoding="utf-8")
        _file_handler.setLevel(logging.INFO)
        _file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        )
        try:
            # Attach handler to both root and our module logger so entries are captured
            root_logger = logging.getLogger()
            root_logger.addHandler(_file_handler)
            root_logger.setLevel(logging.INFO)
            try:
                # Our enhanced logger instance
                logger.addHandler(_file_handler)  # type: ignore[arg-type]
                logger.setLevel(logging.INFO)
            except Exception:
                pass
        except Exception:
            _file_handler = None

        # Helper to persist a lightweight status snapshot to disk for restart-safety
        import json as _json_local

        def _write_status_snapshot():
            try:
                snap = {
                    "evaluation_id": evaluation_id,
                    "status": active_evaluations.get(evaluation_id, {}).get("status"),
                    "progress": active_evaluations.get(evaluation_id, {}).get(
                        "progress"
                    ),
                    "total": active_evaluations.get(evaluation_id, {}).get("total"),
                    "last_update": active_evaluations.get(evaluation_id, {}).get(
                        "last_update"
                    ),
                    "error": active_evaluations.get(evaluation_id, {}).get("error"),
                }
                with open(run_dir / "status.json", "w", encoding="utf-8") as sf:
                    _json_local.dump(snap, sf, ensure_ascii=False, indent=2)
            except Exception:
                pass

        _write_status_snapshot()
        # Stable KB identity to enable disk + in-process caching
        selected_benchmark = getattr(request, "benchmark", "nq_open")
        # Decouple retrieval params from KB identity; keep chunk_size since it changes chunking
        kb_key = f"kb_{selected_benchmark}_{request.kb_config.chunk_size}"

        # Reuse in-memory KB instance if available (avoids re-initialize + embedding)
        kb = _kb_cache.get(kb_key)
        if kb is None:
            # Update status: preparing KB/corpus
            active_evaluations[evaluation_id]["phase"] = "prepare_corpus"
            active_evaluations[evaluation_id][
                "last_update"
            ] = datetime.now().isoformat()
            _write_status_snapshot()
            if selected_benchmark == "frames":
                # Use a stable, deterministic list of all available articles (sorted)
                articles_dir = Path("frames_wikipedia_corpus/text_corpus")
                # Pull frames corpus from S3 if available
                try:
                    await _sync_frames_corpus_from_s3(articles_dir)
                except Exception:
                    pass
                txt_files = sorted([p for p in articles_dir.glob("*.txt")])
                # Push any locally present files to S3
                try:
                    await _sync_frames_corpus_to_s3(articles_dir)
                except Exception:
                    pass
                kb = KnowledgeBase(
                    name=kb_key,
                    description=f"FRAMES KB: chunk={request.kb_config.chunk_size}, search={request.kb_config.search_type}",
                    source_paths=[str(f) for f in txt_files],
                    vector_db_type="pgvector",
                    chunk_size=request.kb_config.chunk_size,
                    chunk_overlap=request.kb_config.chunk_overlap,
                    chunking_strategy=request.kb_config.chunking_strategy,
                    enable_reranking=False,
                    enable_query_rewriting=False,
                    enable_contextual_retrieval=False,
                    # Ensure stable collection for PG reuse
                    collection_name=kb_key,
                    # Optional processor controls
                    enable_query_processors=request.kb_config.enable_query_processors,
                    query_processor_config=(
                        {
                            "multi_query": {
                                "enabled": bool(request.kb_config.multi_query_enabled)
                            }
                        }
                        if request.kb_config.enable_query_processors is not False
                        else {"multi_query": {"enabled": False}}
                    ),
                )
            else:
                # NQ-Open: prefer lightweight Wikipedia corpus directory if present
                from tests.evaluation.nq_open_corpus_builder import (
                    ensure_corpus_for_questions,
                )

                ds = "datasets/nq_open/nq_open_dev.jsonl"
                out_dir = Path("nq_open_wikipedia_corpus/text_corpus")
                # Pull any existing corpus from S3 first to minimize re-downloading
                try:
                    await _sync_nq_open_corpus_from_s3(out_dir)
                except Exception:
                    pass
                try:
                    ensure_corpus_for_questions(
                        ds, str(out_dir), max_questions=request.question_count
                    )
                except Exception:
                    pass
                nq_files = (
                    sorted([p for p in out_dir.glob("*.txt")])
                    if out_dir.exists()
                    else []
                )
                # Push any newly-downloaded/created files to S3 for reuse
                try:
                    await _sync_nq_open_corpus_to_s3(out_dir)
                except Exception:
                    pass
                kb = KnowledgeBase(
                    name=kb_key,
                    description=f"NQ-Open KB: chunk={request.kb_config.chunk_size}, search={request.kb_config.search_type}",
                    source_paths=[str(f) for f in nq_files],
                    vector_db_type="pgvector",
                    chunk_size=min(300, max(100, request.kb_config.chunk_size)),
                    chunk_overlap=request.kb_config.chunk_overlap,
                    chunking_strategy=request.kb_config.chunking_strategy
                    or "character",
                    enable_reranking=False,
                    enable_query_rewriting=False,
                    enable_contextual_retrieval=False,
                    # Ensure stable collection for PG reuse
                    collection_name=kb_key,
                    # Optional processor controls
                    enable_query_processors=request.kb_config.enable_query_processors,
                    query_processor_config=(
                        {
                            "multi_query": {
                                "enabled": bool(request.kb_config.multi_query_enabled)
                            }
                        }
                        if request.kb_config.enable_query_processors is not False
                        else {"multi_query": {"enabled": False}}
                    ),
                )

            logger.info(f"Initializing KB (load or build if missing): {kb_key}")
            # Update phase
            active_evaluations[evaluation_id]["phase"] = "initializing_kb"
            active_evaluations[evaluation_id][
                "last_update"
            ] = datetime.now().isoformat()
            _write_status_snapshot()
            # Guard KB init with timeout to avoid indefinite hangs
            try:
                await asyncio.wait_for(kb.initialize(), timeout=300)
            except asyncio.TimeoutError:
                logger.error("KB initialize timed out after 300s")
                active_evaluations[evaluation_id]["status"] = "failed"
                active_evaluations[evaluation_id][
                    "error"
                ] = "KB initialize timed out after 300s"
                _write_status_snapshot()
                return
            # Warm-up readiness search to prime PG pool and BM25
            try:
                active_evaluations[evaluation_id]["phase"] = "kb_warmup"
                active_evaluations[evaluation_id][
                    "last_update"
                ] = datetime.now().isoformat()
                _write_status_snapshot()
                await asyncio.wait_for(
                    kb.search(
                        query="__kb_ready__",
                        top_k=1,
                        search_type=request.kb_config.search_type,
                        similarity_threshold=request.kb_config.similarity_threshold,
                    ),
                    timeout=60,
                )
            except Exception as e:
                logger.warning(f"KB warm-up search failed or timed out: {e}")
            logger.info(f"KB ready: {kb_key}")
            _kb_cache[kb_key] = kb
            # Register KB in global registry so it can be queried via API endpoints
            try:
                from framework.knowledge.knowledge_base import KnowledgeBase as _KB

                await _KB.register(kb, auto_initialize=False)
                logger.info(
                    f"Registered KB in global registry: {kb.name} (ID: {kb.id})"
                )
            except Exception as _reg_err:
                logger.warning(f"Failed to register KB: {_reg_err}")
        else:
            logger.info(f"Reusing cached KB: {kb_key}")

        active_evaluations[evaluation_id]["status"] = "running"
        active_evaluations[evaluation_id]["phase"] = "evaluating"
        active_evaluations[evaluation_id]["last_update"] = datetime.now().isoformat()
        _write_status_snapshot()

        # Use a working model instead of GPT-5 for now
        working_model = (
            "openai/gpt-4o-mini"
            if request.evaluation_model == "gpt-5"
            else f"openai/{request.evaluation_model}"
        )
        evaluator = RAGEvaluator(evaluation_model=working_model)

        # Route to selected benchmark
        runner: Any
        if getattr(request, "benchmark", "nq_open") == "frames":
            runner = FramesBenchmarkRunner(
                benchmark_file=request.benchmark_file,
                evaluator=evaluator,
                evaluation_model=working_model,
                max_questions=request.question_count,
            )
        else:
            from tests.evaluation.nq_open_benchmark import NQOpenBenchmarkRunner

            # For NQ-Open, corpus was ensured above when building the KB; reuse cached KB
            runner = NQOpenBenchmarkRunner(
                evaluator=evaluator,
                evaluation_model=working_model,
                max_questions=request.question_count,
            )

        kb_search_config = {
            "top_k": request.kb_config.top_k,
            "search_type": request.kb_config.search_type,
            "similarity_threshold": request.kb_config.similarity_threshold,
            # Nearest-neighbor (surrounding chunks) controls
            "enable_surrounding_chunks": request.kb_config.enable_surrounding_chunks,
            "neighboring_chunks_count": request.kb_config.neighboring_chunks_count,
            # Disable LLM-dependent features to avoid service issues
            "enable_query_rewrite": False,
            "enable_hyde": False,
            # Advanced fusion/rerank
            "alpha": request.kb_config.alpha,
            "rrf_k": request.kb_config.rrf_k,
            "freshness_boost": request.kb_config.freshness_boost,
            "freshness_half_life_days": request.kb_config.freshness_half_life_days,
            "rerank": request.kb_config.enable_reranking,
            "reranker_model": request.kb_config.reranker_model,
        }

        # Set up progress tracking for long evaluations
        start_time = datetime.now()
        progress_update_count = 0

        async def progress_callback(current: int, total: int):
            # Always surface progress so 1-question jobs reflect movement
            active_evaluations[evaluation_id].update(
                {
                    "progress": current,
                    "total": total,
                    "last_update": datetime.now().isoformat(),
                }
            )
            logger.info(f"Evaluation {evaluation_id} progress: {current}/{total}")
            _write_status_snapshot()

        # Add progress callback if the runner supports it
        if hasattr(runner, "set_progress_callback"):
            runner.set_progress_callback(progress_callback)

        results = await runner.run_evaluation(
            kb_search_config=kb_search_config,
            parallel_workers=request.parallel_workers,
            kb_instance=kb,
        )
        end_time_dt = datetime.now()
        duration = (end_time_dt - start_time).total_seconds()

        # Prepare detailed results as serializable dicts
        detailed_results: list[dict[str, Any]] = []
        for result in results.individual_results:
            detailed_results.append(
                {
                    "question_id": result.question_id,
                    "question": result.question,
                    "gold_answer": result.gold_answer,
                    "predicted_answer": result.predicted_answer,
                    "exact_match": result.exact_match,
                    "answer_correctness": result.answer_correctness,
                    "context_relevance": result.context_relevance,
                    "context_sufficiency": result.context_sufficiency,
                    "answer_faithfulness": result.answer_faithfulness,
                    "reasoning_types": result.reasoning_types,
                    "retrieved_context": result.retrieved_context,
                    "evaluation_time": result.evaluation_time,
                }
            )

        # Failure analysis: pick 10 lowest-correctness items
        try:
            sorted_by_correctness = sorted(
                results.individual_results, key=lambda r: r.answer_correctness
            )
            failures = []
            for r in sorted_by_correctness[:10]:
                # Extract top-5 snippets with file/source if available
                snippets = []
                for ctx in (r.retrieved_context or [])[:5]:
                    meta = ctx.get("metadata") or {}
                    source = (
                        meta.get("source")
                        or meta.get("source_path")
                        or meta.get("file")
                        or meta.get("document_id")
                        or meta.get("id")
                    )
                    snippets.append(
                        {
                            "source": source or "unknown",
                            "text": (ctx.get("chunk") or {}).get("content", ""),
                        }
                    )
                failures.append(
                    {
                        "question_id": r.question_id,
                        "question": r.question,
                        "gold": r.gold_answer,
                        "predicted": r.predicted_answer,
                        "metrics": {
                            "answer_correctness": r.answer_correctness,
                            "context_relevance": r.context_relevance,
                            "context_sufficiency": r.context_sufficiency,
                            "answer_faithfulness": r.answer_faithfulness,
                        },
                        "snippets": snippets,
                    }
                )
        except Exception:
            failures = []

        # Diagnostics: retrieval hit-rate and KB manifest
        try:
            total = max(1, len(results.individual_results))
            hits = 0
            per_question_diag = []
            for r in results.individual_results:
                gold = (r.gold_answer or "").strip().lower()
                retrieved = r.retrieved_context or []
                hit = False
                if gold:
                    for ctx in retrieved:
                        text = ((ctx.get("chunk") or {}).get("content") or "").lower()
                        if gold and gold in text:
                            hit = True
                            break
                if hit:
                    hits += 1
                per_question_diag.append(
                    {
                        "question_id": r.question_id,
                        "retrieval_hit": hit,
                        "top_k": kb_search_config.get("top_k"),
                        "similarity_threshold": kb_search_config.get(
                            "similarity_threshold"
                        ),
                    }
                )
            retrieval_hit_rate = hits / total
        except Exception:
            retrieval_hit_rate = None
            per_question_diag = []

        kb_manifest = {
            "sources_count": len(getattr(kb, "source_paths", []) or []),
            "chunk_size": getattr(kb, "chunk_size", None),
            "vector_db_type": getattr(kb, "vector_db_type", None),
            "search_type": kb_search_config.get("search_type"),
            "top_k": kb_search_config.get("top_k"),
            "similarity_threshold": kb_search_config.get("similarity_threshold"),
            "alpha": kb_search_config.get("alpha"),
            "rrf_k": kb_search_config.get("rrf_k"),
            "freshness_boost": kb_search_config.get("freshness_boost"),
            "freshness_half_life_days": kb_search_config.get(
                "freshness_half_life_days"
            ),
            "rerank": kb_search_config.get("rerank"),
            "reranker_model": kb_search_config.get("reranker_model"),
            "benchmark": getattr(request, "benchmark", "nq_open"),
        }

        diagnostics = {
            "retrieval_hit_rate": retrieval_hit_rate,
            "per_question": per_question_diag,
        }

        summary_results = {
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
            "started_at": start_time.isoformat(),
            "ended_at": end_time_dt.isoformat(),
            "duration_seconds": duration,
            "evaluation_config": {
                "question_count": request.question_count,
                "parallel_workers": request.parallel_workers,
                "evaluation_model": request.evaluation_model,
                "kb_config": request.kb_config.dict(),
                "benchmark_file": request.benchmark_file,
                "benchmark": getattr(request, "benchmark", "nq_open"),
            },
            "failure_report": failures,
        }

        # Persist artifacts locally and to S3 if available
        try:
            # Save the questions subset used for this run for reproducibility
            questions_list = [
                {
                    "question_id": r.question_id,
                    "question": r.question,
                    "gold_answer": r.gold_answer,
                }
                for r in results.individual_results
            ]
            artifacts = await _persist_evaluation_artifacts(
                evaluation_id=evaluation_id,
                summary_results=summary_results,
                detailed_results=detailed_results,
                manifest=kb_manifest,
                diagnostics=diagnostics,
                questions=questions_list,
            )
        except Exception:
            artifacts = {"local": {}}

        active_evaluations[evaluation_id].update(
            {
                "status": "completed",
                "results": summary_results,
                "detailed_results": detailed_results,
                "duration": duration,
                "end_time": datetime.now().isoformat(),
                "artifacts": artifacts,
            }
        )
        _write_status_snapshot()
    except Exception as e:
        logger.error(f"Evaluation {evaluation_id} failed: {e}")
        active_evaluations[evaluation_id]["status"] = "failed"
        active_evaluations[evaluation_id]["error"] = str(e)
        # Persist failure status snapshot
        try:
            with open(
                (_RESULTS_DIR / f"{evaluation_id}_failed.json"), "w", encoding="utf-8"
            ) as f:
                import json as _json_local2

                _json_local2.dump(
                    {
                        "evaluation_id": evaluation_id,
                        "status": "failed",
                        "error": str(e),
                        "timestamp": datetime.now().isoformat(),
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
        except Exception:
            pass
    finally:
        # Detach file handler to avoid handler leaks in long-running process
        try:
            if "_file_handler" in locals() and _file_handler:
                logging.getLogger().removeHandler(_file_handler)
                _file_handler.close()
        except Exception:
            pass


@router.post("/run-evaluation")
async def run_evaluation(request: EvaluationRequest, background_tasks: BackgroundTasks):
    """
    Run a configurable RAG evaluation for rapid iteration
    """
    evaluation_id = f"eval_{int(datetime.now().timestamp())}"

    try:
        logger.info(
            f"Starting evaluation {evaluation_id} with {request.question_count} questions"
        )

        # Store evaluation status
        active_evaluations[evaluation_id] = {
            "status": "starting",
            "progress": 0,
            "total": request.question_count,
            "start_time": datetime.now().isoformat(),
            "estimated_completion": None,
            "last_update": datetime.now().isoformat(),
        }

        if request.async_mode:
            # Submit to single in-process queue
            active_evaluations[evaluation_id]["status"] = "queued"
            try:
                # Non-blocking if possible; fall back to await on full queue
                try:
                    _evaluation_queue.put_nowait((evaluation_id, request))  # type: ignore
                except Exception:
                    await _evaluation_queue.put((evaluation_id, request))  # type: ignore
            except Exception as e:
                active_evaluations[evaluation_id]["status"] = "failed"
                active_evaluations[evaluation_id][
                    "error"
                ] = f"Queue submission failed: {e}"
                raise HTTPException(
                    status_code=503, detail="Evaluation queue is unavailable or full"
                )
            return {
                "evaluation_id": evaluation_id,
                "status": "queued",
                "timestamp": datetime.now().isoformat(),
            }
        else:
            # Synchronous execution
            await _execute_evaluation_task(evaluation_id, request)
            data = active_evaluations[evaluation_id]
            return EvaluationResponse(
                results=data.get("results", {}),
                detailed_results=[
                    QuestionResult(**qr) for qr in data.get("detailed_results", [])
                ],
                evaluation_id=evaluation_id,
                timestamp=datetime.now().isoformat(),
                duration=data.get("duration", 0.0),
            )

    except Exception as e:
        logger.error(f"Evaluation {evaluation_id} failed: {e}")
        active_evaluations[evaluation_id]["status"] = "failed"
        active_evaluations[evaluation_id]["error"] = str(e)
        raise HTTPException(status_code=500, detail=f"Evaluation failed: {str(e)}")


@router.get("/status/{evaluation_id}")
async def get_evaluation_status(evaluation_id: str):
    """
    Get the status of a running evaluation
    """
    if evaluation_id not in active_evaluations:
        raise HTTPException(status_code=404, detail="Evaluation not found")

    return active_evaluations[evaluation_id]


@router.get("/benchmarks")
async def list_available_benchmarks():
    """
    List available benchmark files
    """
    benchmark_files = []

    # Check for available benchmark files
    for file_path in Path(".").glob("frames_benchmark*.tsv"):
        import pandas as pd

        try:
            df = pd.read_csv(file_path, sep="\t")
            benchmark_files.append(
                {
                    "filename": file_path.name,
                    "description": f"{len(df)} questions",
                    "path": str(file_path),
                }
            )
        except Exception:
            continue

    # Add built-in options
    built_in = [
        {"key": "nq_open", "label": "NQ-Open (single-hop)", "default": True},
        {"key": "frames", "label": "FRAMES (multi-hop, difficult)", "default": False},
    ]

    return {"benchmarks": benchmark_files, "options": built_in}


@router.get("/knowledge-bases")
async def list_knowledge_bases():
    """
    List available knowledge bases
    """
    try:
        all_kbs = KnowledgeBase.get_all()
        kb_list = []
        # Support both list and legacy dict returns
        if isinstance(all_kbs, list):
            for kb in all_kbs:
                kb_list.append(
                    {
                        "id": getattr(kb, "id", None),
                        "name": kb.name,
                        "description": kb.description,
                        "chunk_size": getattr(kb, "chunk_size", "unknown"),
                        "vector_db_type": getattr(kb, "vector_db_type", "unknown"),
                    }
                )
        elif isinstance(all_kbs, dict):
            for kb_id, kb in all_kbs.items():
                kb_list.append(
                    {
                        "id": kb_id,
                        "name": kb.name,
                        "description": kb.description,
                        "chunk_size": getattr(kb, "chunk_size", "unknown"),
                        "vector_db_type": getattr(kb, "vector_db_type", "unknown"),
                    }
                )

        return {"knowledge_bases": kb_list}

    except Exception as e:
        logger.error(f"Failed to list knowledge bases: {e}")
        return {"knowledge_bases": []}


@router.delete("/evaluation/{evaluation_id}")
async def cancel_evaluation(evaluation_id: str):
    """
    Cancel a running evaluation
    """
    if evaluation_id in active_evaluations:
        active_evaluations[evaluation_id]["status"] = "cancelled"
        return {"message": f"Evaluation {evaluation_id} cancelled"}
    else:
        raise HTTPException(status_code=404, detail="Evaluation not found")


# ---------------------
# Parameter Sweep Runner
# ---------------------


class SweepRequest(BaseModel):
    # Arrays for sweep; if omitted, use current defaults (single value)
    chunk_sizes: list[int] | None = None
    search_types: list[str] | None = None
    top_ks: list[int] | None = None
    similarity_thresholds: list[float] | None = None
    rerank_flags: list[bool] | None = None
    rrf_ks: list[float] | None = None
    alphas: list[float] | None = None
    freshness_boosts: list[float] | None = None
    freshness_half_life_days_list: list[float] | None = None
    # Evaluation-wide params
    question_count: int = 10
    parallel_workers: int = 2
    evaluation_model: str = "gpt-5"
    benchmark: str = "nq_open"
    target_metric: str = "overall_accuracy"
    max_runs: int = 10


class SweepStatusResponse(BaseModel):
    sweep_id: str
    status: str
    total_runs: int
    completed: int
    queued: int
    running: int
    failed: int
    results: dict[str, Any] | None = None


# Track sweeps
active_sweeps: dict[str, dict[str, Any]] = {}


@router.post("/run-sweep")
async def run_sweep(request: SweepRequest):
    sweep_id = f"sweep_{int(datetime.now().timestamp())}"
    # Build parameter grid with caps
    cs = request.chunk_sizes or [1000]
    st = request.search_types or ["hybrid"]
    tk = request.top_ks or [10]
    th = request.similarity_thresholds or [0.3]
    rf = request.rerank_flags or [False]
    rk = request.rrf_ks or [60.0]
    al = request.alphas or [0.5]
    fb = request.freshness_boosts or [0.0]
    fh = request.freshness_half_life_days_list or [30.0]

    combos: list[dict[str, Any]] = []
    for a in cs:
        for b in st:
            for c in tk:
                for d in th:
                    for e in rf:
                        for f in rk:
                            for g in al:
                                for h in fb:
                                    for i in fh:
                                        combos.append(
                                            {
                                                "chunk_size": int(a),
                                                "search_type": str(b),
                                                "top_k": int(c),
                                                "similarity_threshold": float(d),
                                                "enable_reranking": bool(e),
                                                "rrf_k": float(f),
                                                "alpha": float(g),
                                                "freshness_boost": float(h),
                                                "freshness_half_life_days": float(i),
                                            }
                                        )

    # Cap total combos
    combos = combos[: max(1, request.max_runs)]

    # Submit runs
    eval_ids: list[str] = []
    for idx, cfg in enumerate(combos):
        eval_id = f"{sweep_id}_run_{idx+1}"
        eval_req = EvaluationRequest(
            question_count=request.question_count,
            parallel_workers=request.parallel_workers,
            evaluation_model=request.evaluation_model,
            kb_config=KBConfigRequest(**cfg),
            benchmark=request.benchmark,
            async_mode=True,
        )
        # Initialize status entry and queue item
        active_evaluations[eval_id] = {
            "status": "queued",
            "progress": 0,
            "total": request.question_count,
            "start_time": datetime.now().isoformat(),
            "last_update": datetime.now().isoformat(),
        }
        try:
            try:
                _evaluation_queue.put_nowait((eval_id, eval_req))  # type: ignore
            except Exception:
                await _evaluation_queue.put((eval_id, eval_req))  # type: ignore
        except Exception as e:
            active_evaluations[eval_id]["status"] = "failed"
            active_evaluations[eval_id]["error"] = f"Queue submission failed: {e}"
        eval_ids.append(eval_id)

    active_sweeps[sweep_id] = {
        "eval_ids": eval_ids,
        "target_metric": request.target_metric,
        "benchmark": request.benchmark,
        "created_at": datetime.now().isoformat(),
    }

    return {"sweep_id": sweep_id, "total_runs": len(eval_ids)}


@router.get("/sweep-status/{sweep_id}")
async def sweep_status(sweep_id: str) -> SweepStatusResponse:
    if sweep_id not in active_sweeps:
        raise HTTPException(status_code=404, detail="Sweep not found")
    info = active_sweeps[sweep_id]
    eval_ids: list[str] = info["eval_ids"]
    total = len(eval_ids)
    statuses = [
        active_evaluations.get(eid, {}).get("status", "unknown") for eid in eval_ids
    ]
    completed_ids = [
        eid for eid, st in zip(eval_ids, statuses, strict=False) if st == "completed"
    ]
    failed_ids = [
        eid for eid, st in zip(eval_ids, statuses, strict=False) if st == "failed"
    ]
    running = statuses.count("running")
    queued = statuses.count("queued") + statuses.count("starting")

    result_payload: dict[str, Any] | None = None
    if len(completed_ids) + len(failed_ids) == total and total > 0:
        # Aggregate results
        rows = []
        for eid in eval_ids:
            data = active_evaluations.get(eid, {})
            res = data.get("results") or {}
            cfg = (res.get("evaluation_config") or {}).get("kb_config") or {}
            metric = res.get(info["target_metric"], None)
            rows.append(
                {
                    "evaluation_id": eid,
                    "metric": metric,
                    "config": cfg,
                    "overall_accuracy": res.get("overall_accuracy"),
                    "mean_context_relevance": res.get("mean_context_relevance"),
                    "mean_context_sufficiency": res.get("mean_context_sufficiency"),
                    "mean_answer_correctness": res.get("mean_answer_correctness"),
                    "mean_answer_faithfulness": res.get("mean_answer_faithfulness"),
                }
            )
        # Rank by target metric (desc)
        rows = [r for r in rows if r["metric"] is not None]
        rows.sort(key=lambda r: r["metric"], reverse=True)
        baseline = rows[0]["metric"] if rows else None
        for r in rows:
            r["delta_vs_baseline"] = (
                (r["metric"] - baseline)
                if (baseline is not None and r["metric"] is not None)
                else None
            )

        # Build aggregates for simple charts
        def agg(series_key: str) -> list[dict[str, Any]]:
            buckets: dict[str, list[float]] = {}
            for r in rows:
                cfg = r.get("config", {})
                key = cfg.get(series_key)
                if key is None:
                    continue
                buckets.setdefault(str(key), []).append(
                    r.get("overall_accuracy") or 0.0
                )
            out = []
            for k, vals in buckets.items():
                if vals:
                    out.append(
                        {
                            "key": k,
                            "avg_overall_accuracy": sum(vals) / len(vals),
                            "count": len(vals),
                        }
                    )

            # Sort numerically if possible
            def try_float(x: str):
                try:
                    return float(x)
                except Exception:
                    return x

            out.sort(key=lambda x: try_float(x["key"]))
            return out

        aggregates = {
            "by_top_k": agg("top_k"),
            "by_similarity_threshold": agg("similarity_threshold"),
            "by_alpha": agg("alpha"),
            "by_rrf_k": agg("rrf_k"),
            "by_rerank": agg("enable_reranking"),
        }

        result_payload = {
            "rows": rows,
            "aggregates": aggregates,
            "target_metric": info["target_metric"],
        }

    return SweepStatusResponse(
        sweep_id=sweep_id,
        status=(
            "completed"
            if result_payload
            else ("running" if running else ("queued" if queued else "partial"))
        ),
        total_runs=total,
        completed=len(completed_ids),
        queued=queued,
        running=running,
        failed=len(failed_ids),
        results=result_payload,
    )


@router.get("/evaluations")
async def list_past_evaluations(include_s3: bool = True):
    """List saved evaluations from local storage and optionally S3."""
    items: list[dict[str, Any]] = []

    # Local runs
    try:
        if _RESULTS_DIR.exists():
            for child in sorted(_RESULTS_DIR.iterdir(), reverse=True):
                if not child.is_dir():
                    continue
                eval_id = child.name.split("_")[0]
                summary_path = child / "summary.json"
                if summary_path.exists():
                    try:
                        with open(summary_path, encoding="utf-8") as f:
                            summary = json.load(f)
                    except Exception:
                        summary = {}
                    # Prefer started_at/ended_at from summary if present; else infer from dir name
                    started_at = summary.get("started_at")
                    ended_at = summary.get("ended_at")
                    if not started_at or not ended_at:
                        try:
                            ts_part = child.name.split("_")[1]
                            # Parse YYYYMMDD_HHMMSS into ISO string
                            dt = datetime.strptime(
                                ts_part, "%Y%m%d"
                            )  # fallback just date
                            started_at = started_at or dt.isoformat()
                        except Exception:
                            pass
                    items.append(
                        {
                            "evaluation_id": eval_id,
                            "location": "local",
                            "dir": str(child),
                            "summary_path": str(summary_path),
                            "started_at": summary.get("started_at"),
                            "ended_at": summary.get("ended_at"),
                            "metrics": {
                                k: summary.get(k)
                                for k in [
                                    "overall_accuracy",
                                    "mean_context_relevance",
                                    "mean_context_sufficiency",
                                    "mean_answer_correctness",
                                    "mean_answer_faithfulness",
                                ]
                            },
                            "config": summary.get("evaluation_config", {}),
                        }
                    )
    except Exception as e:
        logger.warning(f"Failed listing local evaluations: {e}")

    # S3 runs
    if include_s3 and ServiceRegistry.has("s3_service"):
        try:
            s3_service = ServiceRegistry.get("s3_service")
            prefix = "query_results/rag_evaluations/"
            files = await s3_service.list_files(prefix=prefix, max_keys=10000)
            by_eval: dict[str, dict[str, Any]] = {}
            for obj in files:
                key = obj.get("key") or obj.get("Key")
                if not key:
                    continue
                parts = key.split("/")
                if len(parts) < 4:
                    continue
                eval_id = parts[2]
                by_eval.setdefault(
                    eval_id, {"evaluation_id": eval_id, "location": "s3", "keys": []}
                )
                by_eval[eval_id]["keys"].append(key)
            # For each eval, try to fetch summary.json to populate metrics without loading everything
            temp_dir = Path("uploads/temp/s3_summaries")
            temp_dir.mkdir(parents=True, exist_ok=True)
            for rec in by_eval.values():
                eval_id = rec["evaluation_id"]
                summary_key = f"{prefix}{eval_id}/summary.json"
                metrics: dict[str, Any] = {}
                config: dict[str, Any] = {}
                try:
                    local_path = await s3_service.download_file(
                        summary_key, str(temp_dir / f"{eval_id}_summary.json")
                    )
                    with open(local_path, encoding="utf-8") as f:
                        summary = json.load(f)
                    metrics = {
                        k: summary.get(k)
                        for k in [
                            "overall_accuracy",
                            "mean_context_relevance",
                            "mean_context_sufficiency",
                            "mean_answer_correctness",
                            "mean_answer_faithfulness",
                        ]
                    }
                    config = summary.get("evaluation_config", {})
                except Exception:
                    # Leave metrics blank if summary not available
                    pass
                rec["metrics"] = metrics
                # Add timestamps from summary when available
                rec["started_at"] = (
                    (summary or {}).get("started_at") if "summary" in locals() else None
                )
                rec["ended_at"] = (
                    (summary or {}).get("ended_at") if "summary" in locals() else None
                )
                rec["config"] = config
                items.append(rec)
        except Exception as e:
            logger.warning(f"Failed listing S3 evaluations: {e}")

    return {"evaluations": items}


@router.get("/evaluations/{evaluation_id}")
async def load_evaluation(evaluation_id: str, location: str | None = None):
    """Load a saved evaluation by ID from local disk or S3.

    If location is provided ('local' | 's3'), prefer that source first.
    """
    loc = (location or "auto").lower()

    # Helper to read local artifacts
    def _try_load_local() -> dict[str, Any] | None:
        try:
            for child in sorted(_RESULTS_DIR.iterdir(), reverse=True):
                if child.is_dir() and child.name.startswith(f"{evaluation_id}_"):
                    summary_path = child / "summary.json"
                    detailed_path = child / "detailed.json"
                    manifest_path = child / "manifest.json"
                    diagnostics_path = child / "diagnostics.json"
                    if summary_path.exists():
                        with open(summary_path, encoding="utf-8") as f:
                            summary = json.load(f)
                    else:
                        summary = {}
                    detailed = []
                    if detailed_path.exists():
                        try:
                            with open(detailed_path, encoding="utf-8") as f:
                                detailed = json.load(f)
                        except Exception:
                            detailed = []
                    manifest = None
                    diagnostics = None
                    try:
                        if manifest_path.exists():
                            with open(manifest_path, encoding="utf-8") as f:
                                manifest = json.load(f)
                    except Exception:
                        manifest = None
                    try:
                        if diagnostics_path.exists():
                            with open(diagnostics_path, encoding="utf-8") as f:
                                diagnostics = json.load(f)
                    except Exception:
                        diagnostics = None
                    return {
                        "evaluation_id": evaluation_id,
                        "results": summary,
                        "detailed_results": detailed,
                        "manifest": manifest,
                        "diagnostics": diagnostics,
                        "location": "local",
                    }
        except Exception:
            return None

    async def _try_load_s3() -> dict[str, Any] | None:
        # Ensure S3 service is available
        if not ServiceRegistry.has("s3_service"):
            try:
                from framework.services.s3_service import get_s3_service

                ServiceRegistry.register("s3_service", get_s3_service())
            except Exception:
                return None
        try:
            s3_service = ServiceRegistry.get("s3_service")
            base = f"query_results/rag_evaluations/{evaluation_id}/"
            temp_dir = Path("uploads/temp") / evaluation_id
            temp_dir.mkdir(parents=True, exist_ok=True)
            sum_local = await s3_service.download_file(
                base + "summary.json", str(temp_dir / "summary.json")
            )
            det_local = await s3_service.download_file(
                base + "detailed.json", str(temp_dir / "detailed.json")
            )
            man_local = None
            diag_local = None
            try:
                man_local = await s3_service.download_file(
                    base + "manifest.json", str(temp_dir / "manifest.json")
                )
            except Exception:
                man_local = None
            try:
                diag_local = await s3_service.download_file(
                    base + "diagnostics.json", str(temp_dir / "diagnostics.json")
                )
            except Exception:
                diag_local = None
            with open(sum_local, encoding="utf-8") as f:
                summary = json.load(f)
            with open(det_local, encoding="utf-8") as f:
                detailed = json.load(f)
            manifest = None
            diagnostics = None
            try:
                if man_local:
                    with open(man_local, encoding="utf-8") as f:
                        manifest = json.load(f)
            except Exception:
                manifest = None
            try:
                if diag_local:
                    with open(diag_local, encoding="utf-8") as f:
                        diagnostics = json.load(f)
            except Exception:
                diagnostics = None
            return {
                "evaluation_id": evaluation_id,
                "results": summary,
                "detailed_results": detailed,
                "manifest": manifest,
                "diagnostics": diagnostics,
                "location": "s3",
            }
        except Exception:
            return None

    # Respect location preference order
    if loc in ("local", "auto"):
        data = _try_load_local()
        if data:
            return data
    if loc in ("s3", "auto"):
        data = await _try_load_s3()
        if data:
            return data

    raise HTTPException(status_code=404, detail="Saved evaluation not found")


@router.delete("/evaluations/{evaluation_id}")
async def delete_evaluation_artifacts(evaluation_id: str, location: str | None = None):
    """Delete a saved evaluation's artifacts from local and/or S3.

    Args:
        evaluation_id: ID of the evaluation to delete
        location: 'local', 's3', or 'auto' (both). Defaults to 'auto'
    """
    loc = (location or "auto").lower()
    deleted_local = False
    deleted_s3 = False

    # Delete local
    if loc in ("local", "auto"):
        try:
            for child in sorted(_RESULTS_DIR.iterdir(), reverse=True):
                if child.is_dir() and child.name.startswith(f"{evaluation_id}_"):
                    import shutil

                    shutil.rmtree(child, ignore_errors=True)
                    deleted_local = True
        except Exception as e:
            logger.warning(f"Failed deleting local artifacts for {evaluation_id}: {e}")

    # Delete S3
    if loc in ("s3", "auto") and ServiceRegistry.has("s3_service"):
        try:
            s3_service = ServiceRegistry.get("s3_service")
            prefix = f"query_results/rag_evaluations/{evaluation_id}/"
            files = await s3_service.list_files(prefix=prefix, max_keys=10000)
            for obj in files:
                key = obj.get("key") or obj.get("Key")
                if key:
                    try:
                        await s3_service.delete_file(key)
                    except Exception:
                        continue
            deleted_s3 = True
        except Exception as e:
            logger.warning(f"Failed deleting S3 artifacts for {evaluation_id}: {e}")

    if not deleted_local and not deleted_s3:
        raise HTTPException(
            status_code=404, detail="No artifacts found to delete or delete failed"
        )

    return {
        "evaluation_id": evaluation_id,
        "deleted_local": deleted_local,
        "deleted_s3": deleted_s3,
    }


# -----------------------------
# Active runs & logs endpoints
# -----------------------------


@router.get("/active-evaluations")
async def list_active_evaluations():
    """Return active/queued evaluations with progress and phase info."""
    out: list[dict[str, Any]] = []
    for eid, data in active_evaluations.items():
        status = data.get("status")
        if status in ("queued", "starting", "running"):
            out.append(
                {
                    "evaluation_id": eid,
                    "status": status,
                    "phase": data.get("phase"),
                    "progress": data.get("progress"),
                    "total": data.get("total"),
                    "start_time": data.get("start_time"),
                    "last_update": data.get("last_update"),
                    "run_dir": data.get("run_dir"),
                    "error": data.get("error"),
                }
            )
    return {"evaluations": out}


def _find_local_run_dir(evaluation_id: str) -> Path | None:
    try:
        candidates = sorted(
            [
                p
                for p in _RESULTS_DIR.iterdir()
                if p.is_dir() and p.name.startswith(f"{evaluation_id}_")
            ],
            reverse=True,
        )
        return candidates[0] if candidates else None
    except Exception:
        return None


def _tail_file(path: Path, lines: int) -> str:
    try:
        if not path.exists():
            return ""
        # Efficient tail
        with open(path, "rb") as f:
            try:
                f.seek(0, 2)
                size = f.tell()
                block = 1024
                data = b""
                while size > 0 and data.count(b"\n") <= lines:
                    read_size = min(block, size)
                    f.seek(size - read_size)
                    data = f.read(read_size) + data
                    size -= read_size
                return data.decode("utf-8", errors="ignore").splitlines()[-lines:]
            except Exception:
                f.seek(0)
                return f.read().decode("utf-8", errors="ignore").splitlines()[-lines:]
    except Exception:
        return ""


@router.get("/evaluations/{evaluation_id}/log")
async def get_evaluation_log(
    evaluation_id: str, lines: int = 200, location: str | None = None
):
    """Return the last N lines of the run.log for an evaluation.

    Attempts local first; if location == 's3' tries S3 at query_results/rag_evaluations/{id}/run.log.
    """
    loc = (location or "auto").lower()

    # 1) Active runs may have run_dir immediately
    run_dir = Path(active_evaluations.get(evaluation_id, {}).get("run_dir") or "")
    if run_dir and run_dir.exists():
        text = _tail_file(run_dir / "run.log", max(1, lines))
        return {"evaluation_id": evaluation_id, "location": "local", "lines": text}

    # 2) Local saved runs
    if loc in ("local", "auto"):
        local_dir = _find_local_run_dir(evaluation_id)
        if local_dir:
            text = _tail_file(local_dir / "run.log", max(1, lines))
            return {"evaluation_id": evaluation_id, "location": "local", "lines": text}

    # 3) Try S3 (best-effort)
    if loc in ("s3", "auto") and ServiceRegistry.has("s3_service"):
        try:
            s3_service = ServiceRegistry.get("s3_service")
            base = f"query_results/rag_evaluations/{evaluation_id}/"
            temp_dir = Path("uploads/temp") / evaluation_id
            temp_dir.mkdir(parents=True, exist_ok=True)
            try:
                log_local = await s3_service.download_file(
                    base + "run.log", str(temp_dir / "run.log")
                )
            except Exception:
                # Run logs may not be uploaded; return empty
                log_local = None
            if log_local and Path(log_local).exists():
                text = _tail_file(Path(log_local), max(1, lines))
                return {"evaluation_id": evaluation_id, "location": "s3", "lines": text}
        except Exception as e:
            raise HTTPException(status_code=404, detail=f"Could not fetch log: {e}")

    raise HTTPException(status_code=404, detail="Log not found")


@router.get("/evaluations/scan")
async def scan_evaluations(include_s3: bool = False):
    """Scan filesystem (and optionally S3) for evaluations and return their latest known status.

    Merges in-memory active states with any status.json/summary.json found under evaluation_results.
    """
    items: dict[str, dict[str, Any]] = {}

    # Add active
    for eid, data in active_evaluations.items():
        items[eid] = {
            "evaluation_id": eid,
            "status": data.get("status"),
            "phase": data.get("phase"),
            "progress": data.get("progress"),
            "total": data.get("total"),
            "start_time": data.get("start_time"),
            "last_update": data.get("last_update"),
            "run_dir": data.get("run_dir"),
            "location": "local",
        }

    # Walk local directories
    try:
        if _RESULTS_DIR.exists():
            for child in sorted(_RESULTS_DIR.iterdir(), reverse=True):
                if not child.is_dir():
                    continue
                eid = child.name.split("_")[0]
                status_path = child / "status.json"
                summary_path = child / "summary.json"
                status = None
                progress = None
                total = None
                phase = None
                if status_path.exists():
                    try:
                        with open(status_path, encoding="utf-8") as f:
                            s = json.load(f)
                        status = s.get("status")
                        progress = s.get("progress")
                        total = s.get("total")
                    except Exception:
                        pass
                loc_item = items.get(eid, {"evaluation_id": eid})
                if status is not None:
                    loc_item.update(
                        {"status": status, "progress": progress, "total": total}
                    )
                if not loc_item.get("status") and summary_path.exists():
                    loc_item["status"] = "completed"
                loc_item["run_dir"] = str(child)
                loc_item["location"] = "local"
                items[eid] = loc_item
    except Exception:
        pass

    # Optionally add S3 presence only (summary/keys) via existing list endpoint
    if include_s3 and ServiceRegistry.has("s3_service"):
        try:
            ls = await list_past_evaluations(include_s3=True)
            for rec in ls.get("evaluations", []):
                if rec.get("location") == "s3":
                    eid = rec.get("evaluation_id")
                    base = items.get(eid, {"evaluation_id": eid})
                    base.update(
                        {
                            "location": "s3",
                            "status": base.get("status") or "unknown",
                            "metrics": rec.get("metrics"),
                            "keys": rec.get("keys"),
                        }
                    )
                    items[eid] = base
        except Exception:
            pass

    # Return as list
    return {
        "evaluations": sorted(
            items.values(),
            key=lambda x: (x.get("start_time") or "", x.get("evaluation_id")),
            reverse=True,
        )
    }
