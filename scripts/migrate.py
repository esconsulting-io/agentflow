#!/usr/bin/env python3
"""
Database migration and initialization script for AgentFlow on Fly.io
Runs during deployment to ensure database is properly configured
"""

import asyncio
import logging
import os
import sys

import asyncpg
from asyncpg.exceptions import DuplicateExtensionError, UndefinedObjectError

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


class DatabaseMigration:
    """Handle database migrations and initialization for AgentFlow"""

    def __init__(self, database_url: str | None = None):
        """
        Initialize migration handler

        Args:
            database_url: PostgreSQL connection URL
        """
        self.database_url = database_url or os.getenv("DATABASE_URL")
        if not self.database_url:
            logger.warning("DATABASE_URL not set, skipping database migrations")
            self.database_url = None

    async def run_migrations(self):
        """Run all database migrations"""
        if not self.database_url:
            logger.info("No database configured, skipping migrations")
            return True

        try:
            # Connect to database
            conn = await asyncpg.connect(self.database_url)
            logger.info("Connected to database successfully")

            try:
                # Run migrations in order
                await self._create_extensions(conn)
                await self._create_schema(conn)
                await self._create_tables(conn)
                await self._create_indexes(conn)
                await self._create_functions(conn)
                await self._create_triggers(conn)
                await self._apply_permissions(conn)

                logger.info("All migrations completed successfully")
                return True

            finally:
                await conn.close()
                logger.info("Database connection closed")

        except Exception as e:
            logger.error(f"Migration failed: {e}")
            return False

    async def _create_extensions(self, conn: asyncpg.Connection):
        """Create required PostgreSQL extensions"""
        logger.info("Creating database extensions...")

        extensions = ["vector", "uuid-ossp", "pg_trgm"]

        for ext in extensions:
            try:
                await conn.execute(f"CREATE EXTENSION IF NOT EXISTS {ext};")
                logger.info(f"Extension '{ext}' created or already exists")
            except DuplicateExtensionError:
                logger.info(f"Extension '{ext}' already exists")
            except UndefinedObjectError as e:
                if ext == "vector":
                    logger.error(
                        "PGVector extension not available. " "Please ensure PostgreSQL has PGVector installed."
                    )
                    raise
                else:
                    logger.warning(f"Extension '{ext}' not available: {e}")

    async def _create_schema(self, conn: asyncpg.Connection):
        """Create application schema"""
        logger.info("Creating application schema...")

        await conn.execute(
            """
            CREATE SCHEMA IF NOT EXISTS agentflow;
        """
        )
        logger.info("Schema 'agentflow' created or already exists")

    async def _create_tables(self, conn: asyncpg.Connection):
        """Create application tables"""
        logger.info("Creating application tables...")

        # Embeddings table for vector search
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agentflow.embeddings (
                id SERIAL PRIMARY KEY,
                document_id VARCHAR(255) NOT NULL,
                chunk_id VARCHAR(255) NOT NULL UNIQUE,
                content TEXT NOT NULL,
                embedding vector(1536),
                metadata JSONB DEFAULT '{}',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """
        )
        logger.info("Table 'embeddings' created or already exists")

        # Documents table
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agentflow.documents (
                id VARCHAR(255) PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                content TEXT,
                file_path VARCHAR(500),
                file_type VARCHAR(50),
                file_size BIGINT,
                metadata JSONB DEFAULT '{}',
                agent_id VARCHAR(255),
                knowledge_base_id VARCHAR(255),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """
        )
        logger.info("Table 'documents' created or already exists")

        # Agent configurations
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agentflow.agent_configs (
                id SERIAL PRIMARY KEY,
                agent_name VARCHAR(100) UNIQUE NOT NULL,
                agent_type VARCHAR(50),
                config JSONB NOT NULL DEFAULT '{}',
                is_active BOOLEAN DEFAULT true,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """
        )
        logger.info("Table 'agent_configs' created or already exists")

        # Execution logs
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agentflow.execution_logs (
                id SERIAL PRIMARY KEY,
                agent_id VARCHAR(255) NOT NULL,
                session_id VARCHAR(255),
                event_type VARCHAR(50),
                event_name VARCHAR(100),
                payload JSONB DEFAULT '{}',
                error_message TEXT,
                duration_ms INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """
        )
        logger.info("Table 'execution_logs' created or already exists")

        # Knowledge base metadata
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agentflow.knowledge_bases (
                id VARCHAR(255) PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                description TEXT,
                agent_id VARCHAR(255),
                config JSONB DEFAULT '{}',
                document_count INTEGER DEFAULT 0,
                total_chunks INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """
        )
        logger.info("Table 'knowledge_bases' created or already exists")

        # Approval workflows
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agentflow.approvals (
                id VARCHAR(255) PRIMARY KEY,
                request_type VARCHAR(100) NOT NULL,
                requestor_id VARCHAR(255) NOT NULL,
                agent_id VARCHAR(255),
                tool_name VARCHAR(255),
                parameters JSONB DEFAULT '{}',
                status VARCHAR(50) DEFAULT 'pending',
                approved_by VARCHAR(255),
                rejection_reason TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                resolved_at TIMESTAMP
            );
        """
        )
        logger.info("Table 'approvals' created or already exists")

    async def _create_indexes(self, conn: asyncpg.Connection):
        """Create database indexes for performance"""
        logger.info("Creating database indexes...")

        indexes = [
            # Vector similarity search index
            """CREATE INDEX IF NOT EXISTS embeddings_vector_cosine_idx
               ON agentflow.embeddings
               USING ivfflat (embedding vector_cosine_ops)
               WITH (lists = 100);""",
            # Metadata filtering
            """CREATE INDEX IF NOT EXISTS embeddings_metadata_idx
               ON agentflow.embeddings
               USING gin (metadata);""",
            # Document lookups
            """CREATE INDEX IF NOT EXISTS embeddings_document_idx
               ON agentflow.embeddings (document_id);""",
            # Execution log queries
            """CREATE INDEX IF NOT EXISTS execution_logs_agent_idx
               ON agentflow.execution_logs (agent_id, created_at DESC);""",
            """CREATE INDEX IF NOT EXISTS execution_logs_session_idx
               ON agentflow.execution_logs (session_id, created_at DESC);""",
            # Document searches
            """CREATE INDEX IF NOT EXISTS documents_agent_idx
               ON agentflow.documents (agent_id);""",
            """CREATE INDEX IF NOT EXISTS documents_kb_idx
               ON agentflow.documents (knowledge_base_id);""",
            # Approval queries
            """CREATE INDEX IF NOT EXISTS approvals_status_idx
               ON agentflow.approvals (status, created_at DESC);""",
            """CREATE INDEX IF NOT EXISTS approvals_requestor_idx
               ON agentflow.approvals (requestor_id, created_at DESC);""",
        ]

        for idx_sql in indexes:
            try:
                await conn.execute(idx_sql)
                logger.info("Index created or already exists")
            except Exception as e:
                logger.warning(f"Could not create index: {e}")

    async def _create_functions(self, conn: asyncpg.Connection):
        """Create database functions"""
        logger.info("Creating database functions...")

        # Function to update updated_at timestamp
        await conn.execute(
            """
            CREATE OR REPLACE FUNCTION agentflow.update_updated_at_column()
            RETURNS TRIGGER AS $$
            BEGIN
                NEW.updated_at = CURRENT_TIMESTAMP;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
        """
        )
        logger.info("Function 'update_updated_at_column' created or replaced")

        # Function for similarity search
        await conn.execute(
            """
            CREATE OR REPLACE FUNCTION agentflow.similarity_search(
                query_embedding vector(1536),
                match_count int DEFAULT 10,
                filter_metadata jsonb DEFAULT '{}'::jsonb
            )
            RETURNS TABLE (
                document_id varchar,
                chunk_id varchar,
                content text,
                metadata jsonb,
                similarity float
            ) AS $$
            BEGIN
                RETURN QUERY
                SELECT
                    e.document_id,
                    e.chunk_id,
                    e.content,
                    e.metadata,
                    1 - (e.embedding <=> query_embedding) as similarity
                FROM agentflow.embeddings e
                WHERE
                    (filter_metadata = '{}'::jsonb OR e.metadata @> filter_metadata)
                ORDER BY e.embedding <=> query_embedding
                LIMIT match_count;
            END;
            $$ LANGUAGE plpgsql;
        """
        )
        logger.info("Function 'similarity_search' created or replaced")

    async def _create_triggers(self, conn: asyncpg.Connection):
        """Create database triggers"""
        logger.info("Creating database triggers...")

        tables_with_updated_at = [
            "embeddings",
            "documents",
            "agent_configs",
            "knowledge_bases",
        ]

        for table in tables_with_updated_at:
            trigger_name = f"update_{table}_updated_at"
            await conn.execute(
                f"""
                DROP TRIGGER IF EXISTS {trigger_name} ON agentflow.{table};
                CREATE TRIGGER {trigger_name}
                    BEFORE UPDATE ON agentflow.{table}
                    FOR EACH ROW
                    EXECUTE FUNCTION agentflow.update_updated_at_column();
            """
            )
            logger.info(f"Trigger '{trigger_name}' created for table '{table}'")

    async def _apply_permissions(self, conn: asyncpg.Connection):
        """Apply database permissions"""
        logger.info("Applying database permissions...")

        try:
            await conn.execute(
                """
                GRANT ALL PRIVILEGES ON SCHEMA agentflow TO CURRENT_USER;
                GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA agentflow TO CURRENT_USER;
                GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA agentflow TO CURRENT_USER;
                GRANT ALL PRIVILEGES ON ALL FUNCTIONS IN SCHEMA agentflow TO CURRENT_USER;
            """
            )
            logger.info("Permissions applied successfully")
        except Exception as e:
            logger.warning(f"Could not apply all permissions: {e}")

    async def verify_setup(self):
        """Verify database setup is correct"""
        if not self.database_url:
            logger.info("No database configured, skipping verification")
            return True

        try:
            conn = await asyncpg.connect(self.database_url)

            try:
                # Check PGVector extension
                result = await conn.fetchrow(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM pg_extension WHERE extname = 'vector'
                    );
                """
                )
                if result and result["exists"]:
                    logger.info("✓ PGVector extension is installed")
                else:
                    logger.error("✗ PGVector extension is not installed")
                    return False

                # Check schema exists
                result = await conn.fetchrow(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM information_schema.schemata
                        WHERE schema_name = 'agentflow'
                    );
                """
                )
                if result and result["exists"]:
                    logger.info("✓ AgentFlow schema exists")
                else:
                    logger.error("✗ AgentFlow schema does not exist")
                    return False

                # Check tables exist
                tables = [
                    "embeddings",
                    "documents",
                    "agent_configs",
                    "execution_logs",
                    "knowledge_bases",
                    "approvals",
                ]

                for table in tables:
                    result = await conn.fetchrow(
                        f"""
                        SELECT EXISTS (
                            SELECT 1 FROM information_schema.tables
                            WHERE table_schema = 'agentflow'
                            AND table_name = '{table}'
                        );
                    """
                    )
                    if result and result["exists"]:
                        logger.info(f"✓ Table 'agentflow.{table}' exists")
                    else:
                        logger.error(f"✗ Table 'agentflow.{table}' does not exist")
                        return False

                logger.info("Database verification completed successfully")
                return True

            finally:
                await conn.close()

        except Exception as e:
            logger.error(f"Database verification failed: {e}")
            return False


async def main():
    """Main migration runner"""
    logger.info("Starting AgentFlow database migration...")

    # Check if we should skip migrations
    if os.getenv("SKIP_MIGRATIONS") == "true":
        logger.info("SKIP_MIGRATIONS=true, skipping database migrations")
        return 0

    # Initialize migration handler
    migration = DatabaseMigration()

    # Run migrations
    success = await migration.run_migrations()

    if not success:
        logger.error("Migrations failed")
        return 1

    # Verify setup
    if os.getenv("VERIFY_DATABASE") != "false":
        verified = await migration.verify_setup()
        if not verified:
            logger.error("Database verification failed")
            return 1

    logger.info("Database migration completed successfully")
    return 0


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
