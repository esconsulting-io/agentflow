import argparse
import asyncio
import json

# Ensure project root is on sys.path for absolute imports
import sys
from datetime import datetime
from pathlib import Path
from pathlib import Path as _P

sys.path.append(str(_P(__file__).resolve().parents[1]))

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.services import ServiceRegistry
from framework.services.s3_service import get_s3_service
from tests.evaluation.nq_open_benchmark import NQOpenBenchmarkRunner

logger = get_logger()


async def main():
    parser = argparse.ArgumentParser(
        description="Run NQ-Open evaluation via CLI (PGVector)"
    )
    parser.add_argument(
        "--questions", type=int, default=50, help="Number of questions to evaluate"
    )
    parser.add_argument("--chunk_size", type=int, default=300)
    parser.add_argument("--top_k", type=int, default=12)
    parser.add_argument(
        "--search_type",
        type=str,
        default="semantic",
        choices=["semantic", "hybrid", "keyword"],
    )
    parser.add_argument("--similarity_threshold", type=float, default=0.0)
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument(
        "--kb_name",
        type=str,
        default="nq_open_cli_kb",
        help="Stable KB name to reuse index",
    )
    parser.add_argument(
        "--disable_multi_query", action="store_true", help="Disable MultiQueryProcessor"
    )
    parser.add_argument(
        "--enable_surrounding_chunks",
        action="store_true",
        help="Include neighboring chunks around matches",
    )
    parser.add_argument(
        "--neighboring_chunks_count",
        type=int,
        default=0,
        help="Number of adjacent chunks to include per hit",
    )
    args = parser.parse_args()

    # Ensure S3 is available (optional)
    try:
        if not ServiceRegistry.has("s3_service"):
            ServiceRegistry.register("s3_service", get_s3_service())
    except Exception as e:
        logger.warning(f"S3 not available: {e}")

    # Prepare run dir and progress file
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = Path("evaluation_results") / f"cli_nq_open_{ts}"
    run_dir.mkdir(parents=True, exist_ok=True)
    status_path = run_dir / "status.json"
    log_path = run_dir / "run.log"

    def write_status(status: dict):
        try:
            with open(status_path, "w", encoding="utf-8") as f:
                json.dump(status, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    write_status(
        {
            "status": "starting",
            "progress": 0,
            "total": args.questions,
            "run_dir": str(run_dir),
        }
    )

    # Build KB (PGVector)
    ds_dir = Path("nq_open_wikipedia_corpus/text_corpus")
    files = sorted([str(p) for p in ds_dir.glob("*.txt")]) if ds_dir.exists() else []
    kb_name = args.kb_name or f"nq_open_cli_kb_{ts}"
    kb = KnowledgeBase(
        name=kb_name,
        description="NQ-Open KB (CLI, PGVector)",
        source_paths=files,
        vector_db_type="pgvector",
        chunk_size=args.chunk_size,
        chunk_overlap=50,
        chunking_strategy="character",
        enable_reranking=False,
        enable_query_rewriting=False,
        enable_contextual_retrieval=False,
        search_type=args.search_type,
        top_k=args.top_k,
        similarity_threshold=args.similarity_threshold,
        # Stable collection name for reuse across runs
        collection_name=kb_name,
        # Optionally disable query processors/multi-query
        enable_query_processors=(False if args.disable_multi_query else None),
        query_processor_config=(
            {"multi_query": {"enabled": False}} if args.disable_multi_query else None
        ),
    )

    await kb.initialize()
    # KB readiness warm-up to ensure pool/BM25 primed
    try:
        _ = await kb.search(
            query="__kb_ready__",
            top_k=1,
            search_type=args.search_type,
            similarity_threshold=args.similarity_threshold,
        )
    except Exception:
        pass

    # Runner
    runner = NQOpenBenchmarkRunner(max_questions=args.questions)

    async def on_progress(current: int, total: int):
        write_status(
            {
                "status": "running",
                "progress": current,
                "total": total,
                "run_dir": str(run_dir),
            }
        )

    runner.set_progress_callback(on_progress)

    # Run evaluation and save results
    results = await runner.run_evaluation(
        kb_search_config={
            "top_k": args.top_k,
            "search_type": args.search_type,
            "similarity_threshold": args.similarity_threshold,
            "enable_surrounding_chunks": bool(args.enable_surrounding_chunks),
            "neighboring_chunks_count": int(args.neighboring_chunks_count),
            "enable_query_rewrite": False,
            "enable_hyde": False,
        },
        parallel_workers=args.parallel,
        save_results=True,
        results_dir=str(run_dir),
        kb_instance=kb,
    )

    # Copy summary/detailed to canonical names and upload to S3 if available
    try:
        # Find the runner-created files
        summary_files = sorted(run_dir.glob("nq_open_summary_*.json"))
        detailed_files = sorted(run_dir.glob("nq_open_detailed_*.json"))
        summary_src = summary_files[-1] if summary_files else None
        detailed_src = detailed_files[-1] if detailed_files else None

        summary_dst = run_dir / "summary.json"
        detailed_dst = run_dir / "detailed.json"
        if summary_src:
            summary_dst.write_text(
                summary_src.read_text(encoding="utf-8"), encoding="utf-8"
            )
        if detailed_src:
            detailed_dst.write_text(
                detailed_src.read_text(encoding="utf-8"), encoding="utf-8"
            )

        if ServiceRegistry.has("s3_service"):
            s3 = ServiceRegistry.get("s3_service")
            eval_id = f"cli_{ts}"
            if summary_dst.exists():
                await s3.upload_file(
                    str(summary_dst),
                    "query_results",
                    "rag_evaluations",
                    eval_id,
                    "summary.json",
                    metadata={"evaluation_id": eval_id},
                    content_type="application/json",
                )
            if detailed_dst.exists():
                await s3.upload_file(
                    str(detailed_dst),
                    "query_results",
                    "rag_evaluations",
                    eval_id,
                    "detailed.json",
                    metadata={"evaluation_id": eval_id},
                    content_type="application/json",
                )
    except Exception as e:
        logger.warning(f"S3 upload skipped/failed: {e}")

    write_status(
        {
            "status": "completed",
            "progress": results.total_questions,
            "total": results.total_questions,
            "overall_accuracy": results.overall_accuracy,
            "run_dir": str(run_dir),
        }
    )

    print(
        json.dumps(
            {
                "run_dir": str(run_dir),
                "overall_accuracy": results.overall_accuracy,
                "mean_context_relevance": results.mean_context_relevance,
                "mean_context_sufficiency": results.mean_context_sufficiency,
                "mean_answer_faithfulness": results.mean_answer_faithfulness,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
