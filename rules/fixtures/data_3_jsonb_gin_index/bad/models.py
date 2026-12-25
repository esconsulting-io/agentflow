# path: agentflow_core/database/migration_models.py
from sqlalchemy import Column, Index, Text
from sqlalchemy.dialects import postgresql


class ChunkModel(Base):
    id = Column(Text, primary_key=True)
    chunk_metadata = Column(postgresql.JSONB)

    __table_args__ = (Index("m", "chunk_metadata", postgresql_using="gin"),)  # expect: DATA-3/jsonb-gin-index
