#!/usr/bin/env python3
"""
Seed KB documents from local knowledge_bases/ text files into pgvector.

Reads each file, chunks it, generates embeddings (local sentence-transformer),
and inserts directly into kb_documents via the KnowledgeBase.add_content() path.

Usage:
    cd Agents/agentflow
    source .venv/bin/activate
    python scripts/seed_kb_documents.py
"""

import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

KB_SOURCE_FILES = {
    "Customer Success Playbook": "knowledge_bases/customer_success_playbook.txt",
    "Mariana Tek Product Guide": "knowledge_bases/mariana_tek_product_guide.txt",
    "Palantir Equity Research": "knowledge_bases/palantir_equity_research.md",
    "Palantir Competitive Landscape": "knowledge_bases/palantir_competitive_landscape.md",
    "Palantir Expert Call Transcript": "knowledge_bases/palantir_expert_call_transcript.md",
}


async def seed_kb_documents(tenant: str = "syncly") -> dict[str, dict]:
    from framework.database.connection import set_current_tenant
    from framework.knowledge.knowledge_base import KnowledgeBase

    set_current_tenant(tenant)

    results = {}
    for kb_name, local_path in KB_SOURCE_FILES.items():
        full_path = Path(__file__).parent.parent / local_path
        if not full_path.exists():
            results[kb_name] = {"status": "error", "message": f"File not found: {full_path}"}
            continue

        kb = await KnowledgeBase.load_from_database_by_name(kb_name)
        if not kb:
            results[kb_name] = {"status": "error", "message": "KB not found in database"}
            continue

        logger.info(f"Ingesting '{full_path.name}' into KB '{kb_name}' (ID: {kb.id})")

        result = await kb.add_content(path=str(full_path), skip_if_exists=False, force_reprocess=True)
        results[kb_name] = {"kb_id": kb.id, **result}
        logger.info(f"  -> {result.get('status')}: {result.get('chunk_count', 0)} chunks")

    return results


async def main():
    import os

    tenant = os.environ.get("TENANT_NAME", "syncly")
    logger.info(f"Seeding KB documents for tenant: {tenant}")

    results = await seed_kb_documents(tenant)

    print("\n" + "=" * 60)
    print("KB Document Seeding Results")
    print("=" * 60)
    for kb_name, result in results.items():
        status = result.get("status", "unknown")
        if status in ("added", "success"):
            print(f"\n  {kb_name}")
            print(f"  KB ID: {result.get('kb_id')}")
            print(f"  Chunks: {result.get('chunk_count')}")
        else:
            print(f"\n  {kb_name}")
            print(f"  Error: {result.get('message', status)}")
    print("\n" + "=" * 60)

    return 0 if all(r.get("status") in ("added", "success") for r in results.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
