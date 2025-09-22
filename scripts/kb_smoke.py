#!/usr/bin/env python3
"""
KB Smoke Test

Initializes a small KnowledgeBase with sensible defaults and performs a simple search
to validate that QueryPipeline and contextual retrieval initialize without errors.
"""

import asyncio

from framework.knowledge.knowledge_base import KnowledgeBase


async def main() -> int:
    # Create a temporary KB with minimal content via file source
    # Use an in-memory-like approach by pointing to a simple text file in uploads/temp
    import os

    os.makedirs("uploads/temp", exist_ok=True)
    sample_path = "uploads/temp/kb_smoke_sample.txt"
    with open(sample_path, "w", encoding="utf-8") as f:
        f.write(
            "Machine learning improves from data. Retrieval augmented generation helps answers."
        )

    kb = KnowledgeBase(
        name="kb_smoke",
        description="KB smoke test",
        source_paths=[sample_path],
        source_type="file",
        vector_db_type="faiss",
        # Defaults should enable pipeline and contextual automatically
        # Explicitly set to None to use defaults in __init__
        enable_query_processors=None,
        enable_contextual_retrieval=None,
        top_k=3,
    )

    await kb.initialize()
    results = await kb.search("retrieval", top_k=3)

    print(
        {
            "ok": True,
            "kb": kb.to_dict()["name"],
            "results": len(results),
            "first": results[0].content if results else None,
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
