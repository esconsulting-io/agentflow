"""
Prompt configuration store with database persistence.

Stores prompt configurations in PostgreSQL for durability across restarts.
Maintains an in-memory cache for fast synchronous access (needed for Agent.system_prompt @cached_property).

Architecture:
- Database (prompt_configurations table) is the source of truth
- In-memory cache populated on read/write for fast sync access
- Async functions for database operations (used by API endpoints)
- Sync get_prompt_config() reads from cache (used by Agent.system_prompt)
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# In-memory cache for fast synchronous access
_PROMPT_CONFIGS_CACHE: dict[str, dict[str, Any]] = {}


# =============================================================================
# SYNCHRONOUS FUNCTIONS (for Agent.system_prompt cached_property)
# =============================================================================


def get_prompt_config(config_key: str) -> dict[str, Any] | None:
    """
    Get a saved prompt config by key from the in-memory cache.
    
    This is synchronous for compatibility with Agent.system_prompt @cached_property.
    Cache is populated when configs are set via API or loaded from DB.
    
    Returns None if not in cache (cold start behavior - uses defaults).
    """
    return _PROMPT_CONFIGS_CACHE.get(config_key)


# =============================================================================
# ASYNC FUNCTIONS (for API endpoints - read/write to database)
# =============================================================================


async def get_prompt_config_async(config_key: str) -> dict[str, Any] | None:
    """
    Get a saved prompt config by key from database.
    
    Also updates the in-memory cache for future sync access.
    """
    # Check cache first
    if config_key in _PROMPT_CONFIGS_CACHE:
        return _PROMPT_CONFIGS_CACHE[config_key]
    
    # Load from database
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text("""
                    SELECT selected_blocks, include_datetime, custom_instructions,
                           block_overrides, custom_blocks, block_order, updated_at
                    FROM prompt_configurations
                    WHERE config_key = :config_key
                """),
                {"config_key": config_key}
            )
            row = result.fetchone()
            
            if not row:
                return None
            
            config = {
                "selected_blocks": row[0],
                "include_datetime": row[1],
                "custom_instructions": row[2],
                "block_overrides": row[3],
                "custom_blocks": row[4],
                "block_order": row[5],
                "last_updated": row[6].isoformat() if row[6] else None,
            }
            
            # Update cache
            _PROMPT_CONFIGS_CACHE[config_key] = config
            return config
            
    except Exception as e:
        logger.warning(f"Failed to load prompt config from database: {e}")
        return _PROMPT_CONFIGS_CACHE.get(config_key)


async def set_prompt_config_async(config_key: str, config: dict[str, Any]) -> None:
    """
    Save a prompt config to database.
    
    Also updates the in-memory cache for sync access.
    """
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            stmt = (
                sa.text(
                    """
                    INSERT INTO prompt_configurations
                        (config_key, selected_blocks, include_datetime, custom_instructions,
                         block_overrides, custom_blocks, block_order, updated_at)
                    VALUES
                        (:config_key, :selected_blocks, :include_datetime, :custom_instructions,
                         :block_overrides, :custom_blocks, :block_order, CURRENT_TIMESTAMP)
                    ON CONFLICT (config_key) DO UPDATE SET
                        selected_blocks = EXCLUDED.selected_blocks,
                        include_datetime = EXCLUDED.include_datetime,
                        custom_instructions = EXCLUDED.custom_instructions,
                        block_overrides = EXCLUDED.block_overrides,
                        custom_blocks = EXCLUDED.custom_blocks,
                        block_order = EXCLUDED.block_order,
                        updated_at = CURRENT_TIMESTAMP
                    """
                )
                .bindparams(
                    sa.bindparam("selected_blocks", type_=JSONB),
                    sa.bindparam("block_overrides", type_=JSONB),
                    sa.bindparam("custom_blocks", type_=JSONB),
                    sa.bindparam("block_order", type_=JSONB),
                )
            )

            await session.execute(
                stmt,
                {
                    "config_key": config_key,
                    "selected_blocks": config.get("selected_blocks", []),
                    "include_datetime": config.get("include_datetime", True),
                    "custom_instructions": config.get("custom_instructions"),
                    "block_overrides": config.get("block_overrides"),
                    "custom_blocks": config.get("custom_blocks"),
                    "block_order": config.get("block_order"),
                },
            )
            await session.commit()
            
        # Update cache
        _PROMPT_CONFIGS_CACHE[config_key] = config
        logger.debug(f"Saved prompt config for '{config_key}'")
        
    except Exception as e:
        logger.error(f"Failed to save prompt config to database: {e}")
        # Still update cache for this session
        _PROMPT_CONFIGS_CACHE[config_key] = config
        raise


async def delete_prompt_config_async(config_key: str) -> bool:
    """
    Delete a prompt config from database.
    
    Also removes from in-memory cache.
    Returns True if deleted, False if not found.
    """
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text("DELETE FROM prompt_configurations WHERE config_key = :config_key"),
                {"config_key": config_key}
            )
            await session.commit()
            
            deleted = result.rowcount > 0
            
        # Remove from cache
        _PROMPT_CONFIGS_CACHE.pop(config_key, None)
        
        if deleted:
            logger.debug(f"Deleted prompt config for '{config_key}'")
        return deleted
        
    except Exception as e:
        logger.error(f"Failed to delete prompt config from database: {e}")
        # Still remove from cache
        return _PROMPT_CONFIGS_CACHE.pop(config_key, None) is not None


# =============================================================================
# UTILITY FUNCTIONS
# =============================================================================


def list_prompt_config_keys() -> list[str]:
    """List all config keys in cache (primarily for debugging/tests)."""
    return list(_PROMPT_CONFIGS_CACHE.keys())


async def load_all_prompt_configs() -> int:
    """
    Load all prompt configs from database into cache.
    
    Call this at startup to populate the cache for sync access.
    Returns the number of configs loaded.
    """
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text("""
                    SELECT config_key, selected_blocks, include_datetime, custom_instructions,
                           block_overrides, custom_blocks, block_order, updated_at
                    FROM prompt_configurations
                """)
            )
            rows = result.fetchall()
            
            for row in rows:
                config = {
                    "selected_blocks": row[1],
                    "include_datetime": row[2],
                    "custom_instructions": row[3],
                    "block_overrides": row[4],
                    "custom_blocks": row[5],
                    "block_order": row[6],
                    "last_updated": row[7].isoformat() if row[7] else None,
                }
                _PROMPT_CONFIGS_CACHE[row[0]] = config
            
            logger.info(f"Loaded {len(rows)} prompt configurations from database")
            return len(rows)
            
    except Exception as e:
        logger.warning(f"Failed to load prompt configs from database: {e}")
        return 0

