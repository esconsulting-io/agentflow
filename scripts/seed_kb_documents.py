#!/usr/bin/env python3
"""
Seed KB Documents Script

This script uploads the local knowledge base source files to S3 and indexes them
into the kb_documents table.

The seeded KBs (Customer Success Playbook, Mariana Tek) were created in migration 017
but without any documents. This script populates them with the local source files.

Usage:
    # From the agentflow directory:
    python scripts/seed_kb_documents.py
    
    # Or with specific tenant:
    TENANT_NAME=syncly python scripts/seed_kb_documents.py
"""

import asyncio
import os
import sys
from pathlib import Path

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# KB source files mapping (KB name -> local file path)
KB_SOURCE_FILES = {
    "Customer Success Playbook": "knowledge_bases/customer_success_playbook.txt",
    "Mariana Tek Product Guide": "knowledge_bases/mariana_tek_product_guide.txt",
}


async def seed_kb_documents(tenant: str = "syncly") -> dict[str, any]:
    """
    Seed knowledge base documents from local files.
    
    Args:
        tenant: Tenant name for S3 bucket scoping
        
    Returns:
        Dict with results for each KB
    """
    from framework.database.connection import get_database, set_current_tenant
    from framework.knowledge.knowledge_base import KnowledgeBase
    from framework.services.s3_service import get_s3_service
    
    # Set tenant context
    set_current_tenant(tenant)
    
    results = {}
    db = await get_database()
    s3_service = get_s3_service(tenant)
    
    for kb_name, local_path in KB_SOURCE_FILES.items():
        try:
            logger.info(f"Processing KB: {kb_name}")
            
            # Check if local file exists
            full_path = Path(__file__).parent.parent / local_path
            if not full_path.exists():
                results[kb_name] = {"status": "error", "message": f"Local file not found: {full_path}"}
                continue
            
            # Load KB from database
            kb = await KnowledgeBase.load_from_database_by_name(kb_name)
            if not kb:
                results[kb_name] = {"status": "error", "message": "KB not found in database"}
                continue
            
            logger.info(f"Found KB '{kb_name}' with ID: {kb.id}")
            
            # Upload file to S3
            original_filename = full_path.name
            s3_key, etag = await s3_service.upload_kb_file(
                kb_id=kb.id,
                local_file_path=str(full_path),
                original_filename=original_filename,
            )
            logger.info(f"Uploaded {original_filename} to S3: {s3_key}")
            
            # Set source paths for KB
            kb.source_paths = [str(full_path)]
            
            # Initialize KB (this triggers build_or_load which indexes documents)
            await kb.initialize()
            
            # Get stats to verify documents were indexed
            stats = await kb.get_stats()
            chunk_count = stats.get("total_chunks", 0)
            
            results[kb_name] = {
                "status": "success",
                "kb_id": kb.id,
                "s3_key": s3_key,
                "chunk_count": chunk_count,
            }
            logger.info(f"Successfully indexed KB '{kb_name}' with {chunk_count} chunks")
            
        except Exception as e:
            logger.error(f"Error seeding KB '{kb_name}': {e}", exc_info=True)
            results[kb_name] = {"status": "error", "message": str(e)}
    
    return results


async def main():
    """Main entry point."""
    import argparse
    
    parser = argparse.ArgumentParser(description="Seed KB documents from local files")
    parser.add_argument("--tenant", default=os.environ.get("TENANT_NAME", "syncly"),
                        help="Tenant name for S3 bucket (default: syncly)")
    args = parser.parse_args()
    
    logger.info(f"Seeding KB documents for tenant: {args.tenant}")
    
    results = await seed_kb_documents(args.tenant)
    
    print("\n" + "=" * 60)
    print("KB Document Seeding Results")
    print("=" * 60)
    
    for kb_name, result in results.items():
        status = result.get("status", "unknown")
        if status == "success":
            print(f"\n✓ {kb_name}")
            print(f"  KB ID: {result.get('kb_id')}")
            print(f"  S3 Key: {result.get('s3_key')}")
            print(f"  Chunks Indexed: {result.get('chunk_count')}")
        else:
            print(f"\n✗ {kb_name}")
            print(f"  Error: {result.get('message')}")
    
    print("\n" + "=" * 60)
    
    # Return exit code based on results
    all_success = all(r.get("status") == "success" for r in results.values())
    return 0 if all_success else 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
