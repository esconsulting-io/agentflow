# path: agentflow_core/database/migration_models.py
from sqlalchemy import Column, Index, Text
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import TSVECTOR


class ChunkModel(Base):
    id = Column(Text, primary_key=True)
    chunk_metadata = Column(postgresql.JSONB)
    content_tsvector = Column(TSVECTOR)

    __table_args__ = (
        Index("idx_chunk_fts", "content_tsvector", postgresql_using="gin"),
        Index("idx_chunk_id", "id"),
    )
