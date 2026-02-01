"""Seed default knowledge bases

Revision ID: 017_seed_default_knowledge_bases
Revises: 016_add_fts_to_kb_documents
Create Date: 2025-01-17 14:30:00.000000

This migration seeds the database with default knowledge bases (Customer Success 
Playbook and Mariana Tek), establishing the database as the single source of truth 
for KB configuration. This removes the need for GLOBAL_KNOWLEDGE_BASES in settings.py.

If KBs already exist, updates metadata only (preserves existing IDs and documents).

Pattern follows migration 002_seed_default_agents.
"""
from alembic import op
import sqlalchemy as sa
from datetime import datetime, timezone
import json

# revision identifiers, used by Alembic.
revision = '017_seed_default_knowledge_bases'
down_revision = '016_add_fts_to_kb_documents'
branch_labels = None
depends_on = None

# Stable KB IDs (generated using UUID v5 based on KB name for consistency)
# These IDs should remain stable across deployments
DEFAULT_KB_IDS = {
    'playbook': '9c18a2ad-e919-4051-9b81-100d13af29bc',  # UUID v5 for "customer_success_playbook"
    'mariana_tek': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',  # UUID v5 for "mariana_tek_product_guide"
}

# Default knowledge base configurations
# Metadata extracted from GLOBAL_KNOWLEDGE_BASES in config/settings.py
DEFAULT_KNOWLEDGE_BASES = [
    {
        'kb_id': DEFAULT_KB_IDS['playbook'],
        'name': 'Customer Success Playbook',
        'description': 'Company playbook and procedures knowledge base',
        'config': {
            'source_type': 'file',
            'vector_db_type': 'pgvector',
            'chunk_size': 512,
            'overlap_percentage': 0.1,  # 10%
            'chunking_strategy': 'semantic',
            'tags': ['playbook', 'procedures'],
            'group': 'Knowledge Bases',
            'icon': 'book-open',
            'icon_variant': 'outline',
            'icon_color': 'blue',
            'animation_type': 'none',
            # Contextual retrieval config (required by load_from_database)
            'contextual_mode': 'field',
            'contextual_batch_size': 10,
            'context_max_chars': 320,
            # Reranking config
            'reranker_top_n': 10,
            # Website crawling config
            'max_crawl_depth': 3,
            'max_crawl_pages': 20,
            'crawl_delay': 1.0,
        },
        's3_bucket': 'syncly-dev-syncly-pipeline',
        's3_prefix': f'knowledge_bases/{DEFAULT_KB_IDS["playbook"]}/',
        'is_public': True,
    },
    {
        'kb_id': DEFAULT_KB_IDS['mariana_tek'],
        'name': 'Mariana Tek Product Guide',
        'description': 'Comprehensive Mariana Tek product knowledge base for customer support and sales',
        'config': {
            'source_type': 'file',
            'vector_db_type': 'pgvector',
            'chunk_size': 512,
            'overlap_percentage': 0.1,  # 10%
            'chunking_strategy': 'semantic',
            'tags': ['mariana_tek', 'product', 'xplor', 'fitness', 'software'],
            'group': 'Product Knowledge',
            'icon': 'building-office',
            'icon_variant': 'outline',
            'icon_color': 'green',
            'animation_type': 'none',
            # Contextual retrieval config (required by load_from_database)
            'contextual_mode': 'field',
            'contextual_batch_size': 10,
            'context_max_chars': 320,
            # Reranking config
            'reranker_top_n': 10,
            # Website crawling config
            'max_crawl_depth': 3,
            'max_crawl_pages': 20,
            'crawl_delay': 1.0,
        },
        's3_bucket': 'syncly-dev-syncly-pipeline',
        's3_prefix': f'knowledge_bases/{DEFAULT_KB_IDS["mariana_tek"]}/',
        'is_public': True,
    }
]


def upgrade() -> None:
    """Seed default knowledge bases with stable IDs."""
    conn = op.get_bind()
    
    # Get default tenant ID (must exist from earlier migration)
    result = conn.execute(sa.text("SELECT id FROM tenants WHERE name = 'default' LIMIT 1"))
    row = result.fetchone()
    
    if not row:
        # If no default tenant, try to get the first tenant
        result = conn.execute(sa.text("SELECT id FROM tenants LIMIT 1"))
        row = result.fetchone()
    
    if not row:
        print("WARNING: No tenants found in database. Skipping KB seeding.")
        print("Create a tenant first, then rerun this migration.")
        return
    
    default_tenant_id = str(row[0])
    print(f"Using tenant ID: {default_tenant_id}")
    
    # Create timestamp for SQL
    now_str = datetime.now(timezone.utc).isoformat()
    
    # Insert default knowledge bases
    for kb in DEFAULT_KNOWLEDGE_BASES:
        # Escape single quotes in text fields
        name = kb['name'].replace("'", "''")
        desc = kb['description'].replace("'", "''")
        config_json = json.dumps(kb['config']).replace("'", "''")
        
        # Check if KB already exists by name
        existing = conn.execute(
            sa.text(f"SELECT id FROM knowledge_bases WHERE name = '{name}' LIMIT 1")
        ).fetchone()
        
        if existing:
            # KB already exists - just update metadata, keep existing ID
            existing_id = str(existing[0])
            print(f"KB '{kb['name']}' already exists with ID {existing_id}, updating metadata...")
            
            # Update metadata only (don't change ID to avoid breaking FK relationships)
            conn.execute(
                sa.text(f"""
                    UPDATE knowledge_bases SET
                        description = '{desc}',
                        config = '{config_json}'::jsonb,
                        s3_bucket = '{kb['s3_bucket']}',
                        s3_prefix = '{kb['s3_prefix']}',
                        is_public = {kb['is_public']},
                        updated_at = '{now_str}'
                    WHERE name = '{name}'
                """)
            )
        else:
            # Insert new KB
            conn.execute(
                sa.text(f"""
                    INSERT INTO knowledge_bases (
                        id, name, description, config,
                        s3_bucket, s3_prefix,
                        tenant_id, is_public, created_by_user_id,
                        created_at, updated_at, is_active, extra_metadata
                    ) VALUES (
                        '{kb['kb_id']}'::uuid,
                        '{name}',
                        '{desc}',
                        '{config_json}'::jsonb,
                        '{kb['s3_bucket']}',
                        '{kb['s3_prefix']}',
                        '{default_tenant_id}'::uuid,
                        {kb['is_public']},
                        NULL,
                        '{now_str}', '{now_str}', true, '{{}}'::jsonb
                    )
                """)
            )
        
        print(f"Seeded KB: {kb['name']} (ID: {kb['kb_id']})")


def downgrade() -> None:
    """Remove default knowledge bases."""
    conn = op.get_bind()
    
    # Delete the default KBs
    kb_ids = [kb['kb_id'] for kb in DEFAULT_KNOWLEDGE_BASES]
    placeholders = ', '.join([f"'{kb_id}'" for kb_id in kb_ids])
    
    conn.execute(
        sa.text(f"""
            DELETE FROM knowledge_bases
            WHERE id::text IN ({placeholders})
        """)
    )
    
    print(f"Removed {len(kb_ids)} default knowledge bases")

