"""Frozen migration inputs reproduce the reviewed runtime's fingerprint and settings semantics."""

import importlib

import pytest

from agentflow_core._migration_imports import migration_imports

with migration_imports():
    from agentflow_core.migrations import frozen_0367_kb_settings_v1, frozen_kb_fingerprint_v1, kb_cache_fingerprint_v1
from tests.fixtures.legacy_kb_rows import legacy_config


@migration_imports()
def test_frozen_kb_contract_matches_reviewed_fingerprint_graph():
    original = importlib.import_module("agentflow_core.migrations.versions.0367_kb_exact_settings")
    enrichments = [None, {"fields": [{"name": "approved", "type": "boolean", "prompt": "Approved?"}]}]
    for source_type in ("file", "pdf", "docx", "powerpoint", "excel", "website", "url"):
        for strategy in (None, "recursive", "semantic", "token", "not-a-strategy"):
            for enrichment in enrichments:
                config = legacy_config(
                    source_type=source_type, chunking_strategy=strategy, enrichment_schema=enrichment
                )
                try:
                    expected = kb_cache_fingerprint_v1.payload(
                        config, {"topic": "contract"}, "openai/text-embedding-3-small"
                    )
                except ValueError as error:
                    with pytest.raises(ValueError) as frozen_error:
                        frozen_kb_fingerprint_v1.payload(config, {"topic": "contract"}, "openai/text-embedding-3-small")
                    assert str(frozen_error.value) == str(error)
                else:
                    actual = frozen_kb_fingerprint_v1.payload(
                        config, {"topic": "contract"}, "openai/text-embedding-3-small"
                    )
                    assert actual == expected
                    assert frozen_kb_fingerprint_v1.fingerprint_of(actual) == kb_cache_fingerprint_v1.fingerprint_of(
                        expected
                    )
                assert frozen_0367_kb_settings_v1._exact_settings(
                    config, "openai/text-embedding-3-small"
                ) == original._exact_settings(config, "openai/text-embedding-3-small")
