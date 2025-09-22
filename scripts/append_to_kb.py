import argparse
import asyncio
import sys
from pathlib import Path as _P

# Ensure project root on sys.path for absolute imports
sys.path.append(str(_P(__file__).resolve().parents[1]))
from framework.knowledge.knowledge_base import KnowledgeBase


async def main():
    parser = argparse.ArgumentParser(description="Append files to a stable PGVector KB")
    parser.add_argument(
        "--kb_name", required=True, help="Stable KB name (also used as collection_name)"
    )
    parser.add_argument("--chunk_size", type=int, default=300)
    parser.add_argument(
        "--file",
        action="append",
        required=True,
        help="File path to append (can repeat)",
    )
    args = parser.parse_args()

    kb = KnowledgeBase(
        name=args.kb_name,
        description=f"Append-only KB: {args.kb_name}",
        source_paths=[],
        vector_db_type="pgvector",
        chunk_size=args.chunk_size,
        collection_name=args.kb_name,
        enable_query_processors=False,
    )
    await kb.initialize()
    await kb.append_files(args.file)
    print("kb_appended", len(args.file))


if __name__ == "__main__":
    asyncio.run(main())
