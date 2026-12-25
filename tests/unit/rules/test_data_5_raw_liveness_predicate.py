"""DATA-5/raw-liveness-predicate reads raw SQL by table name: the rule's table map follows the models."""

from __future__ import annotations

from agentflow_core.database import migration_models
from rules.data_5_raw_liveness_predicate import PAIRED_LIFECYCLE_COLUMNS, PAIRED_LIFECYCLE_TABLES


def test_every_paired_model_names_its_table() -> None:
    assert PAIRED_LIFECYCLE_TABLES.keys() == PAIRED_LIFECYCLE_COLUMNS.keys()
    for model_name, table in PAIRED_LIFECYCLE_TABLES.items():
        assert getattr(migration_models, model_name).__tablename__ == table, model_name
