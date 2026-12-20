-- =============================================================================
-- PostgreSQL Init Script - Extensions Setup
-- Runs on container initialization
-- =============================================================================

-- Enable pgvector extension on the default database
CREATE EXTENSION IF NOT EXISTS vector;

-- Enable additional useful extensions
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS pg_trgm;
