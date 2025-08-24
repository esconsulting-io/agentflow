### Postgres (pgvector) for local testing

Requirements: Docker Desktop installed and running.

Start Postgres with pgvector:



If you previously used a different Postgres image and see restart loops due to version mismatch, reset the data volume:

agentflow-postgres
agentflow_postgres_data

Wait for readiness:

/var/run/postgresql:5432 - no response

Environment for tests:



Run PGVector tests:


🚀 Starting AgentFlow Test Suite
============================================================
============================= test session starts ==============================
platform darwin -- Python 3.11.13, pytest-8.4.1, pluggy-1.6.0
rootdir: /Users/justinswansburg/syncly/agent/agentflow
configfile: pyproject.toml
plugins: anyio-4.9.0, langsmith-0.4.4, cov-6.2.1, pytest_httpserver-1.1.3, asyncio-1.0.0
asyncio: mode=Mode.AUTO, asyncio_default_fixture_loop_scope=None, asyncio_default_test_loop_scope=function
collected 2 items

tests/core/test_pgvector_filters.py F                                    [ 50%]
tests/core/test_pgvector_execution.py .                                  [100%]
============================================================
❌ Some tests failed.
🏁 Test suite completed


=================================== FAILURES ===================================
____________________ test_pgvector_json_dsl_and_filters_sql ____________________
tests/core/test_pgvector_filters.py:63: in test_pgvector_json_dsl_and_filters_sql
    assert "a1" in ids1 and "a2" not in ids1
E   AssertionError: assert ('a1' in set())
---------------------------- Captured stderr setup -----------------------------
{"timestamp": "2025-08-11T16:53:51.135258+00:00", "level": "INFO", "logger": "agent_framework", "message": "Log level set to INFO"}
{"timestamp": "2025-08-11T16:53:51.404282+00:00", "level": "INFO", "logger": "agent_framework", "message": "Enhanced documentation routes added successfully"}
----------------------------- Captured stderr call -----------------------------
{"timestamp": "2025-08-11T16:53:51.410864+00:00", "level": "INFO", "logger": "agent_framework", "message": "Initialized knowledge base: test_pg_kb"}
{"timestamp": "2025-08-11T16:53:51.411028+00:00", "level": "INFO", "logger": "agent_framework", "message": "Registered knowledge base: test_pg_kb (ID: 67a6e898-a817-466f-987e-4801a7af5caf)"}
=============================== warnings summary ===============================
.venv/lib/python3.11/site-packages/pydantic/_internal/_config.py:323: 18 warnings
tests/core/test_pgvector_filters.py: 2 warnings
  /Users/justinswansburg/syncly/agent/agentflow/.venv/lib/python3.11/site-packages/pydantic/_internal/_config.py:323: PydanticDeprecatedSince20: Support for class-based `config` is deprecated, use ConfigDict instead. Deprecated in Pydantic V2.0 to be removed in V3.0. See Pydantic V2 Migration Guide at https://errors.pydantic.dev/2.11/migration/
    warnings.warn(DEPRECATION_MESSAGE, DeprecationWarning)

framework/knowledge/base/document.py:61
  /Users/justinswansburg/syncly/agent/agentflow/framework/knowledge/base/document.py:61: PydanticDeprecatedSince20: Pydantic V1 style `@validator` validators are deprecated. You should migrate to Pydantic V2 style `@field_validator` validators, see the migration guide for more details. Deprecated in Pydantic V2.0 to be removed in V3.0. See Pydantic V2 Migration Guide at https://errors.pydantic.dev/2.11/migration/
    @validator('bbox')

framework/knowledge/metadata_extractor.py:23
  /Users/justinswansburg/syncly/agent/agentflow/framework/knowledge/metadata_extractor.py:23: LangChainDeprecationWarning: Importing UnstructuredPDFLoader from langchain.document_loaders is deprecated. Please replace deprecated imports:
  
  >> from langchain.document_loaders import UnstructuredPDFLoader
  
  with new imports of:
  
  >> from langchain_community.document_loaders import UnstructuredPDFLoader
  You can use the langchain cli to **automatically** upgrade many imports. Please see documentation here <https://python.langchain.com/docs/versions/v0_2/>
    from langchain.document_loaders import UnstructuredPDFLoader

<frozen importlib._bootstrap>:241
<frozen importlib._bootstrap>:241
<frozen importlib._bootstrap>:241
  <frozen importlib._bootstrap>:241: DeprecationWarning: builtin type SwigPyPacked has no __module__ attribute

<frozen importlib._bootstrap>:241
<frozen importlib._bootstrap>:241
<frozen importlib._bootstrap>:241
  <frozen importlib._bootstrap>:241: DeprecationWarning: builtin type SwigPyObject has no __module__ attribute

<frozen importlib._bootstrap>:241
<frozen importlib._bootstrap>:241
  <frozen importlib._bootstrap>:241: DeprecationWarning: builtin type swigvarlink has no __module__ attribute

tests/core/test_pgvector_execution.py::test_pgvector_semantic_executes_without_placeholder_error
tests/core/test_pgvector_execution.py::test_pgvector_semantic_executes_without_placeholder_error
  /Users/justinswansburg/syncly/agent/agentflow/framework/knowledge/search_models.py:173: PydanticDeprecatedSince20: The `copy` method is deprecated; use `model_copy` instead. See the docstring of `BaseModel.copy` for details about how to handle `include` and `exclude`. Deprecated in Pydantic V2.0 to be removed in V3.0. See Pydantic V2 Migration Guide at https://errors.pydantic.dev/2.11/migration/
    metadata = self.document.metadata.copy()

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
=========================== short test summary info ============================
FAILED tests/core/test_pgvector_filters.py::test_pgvector_json_dsl_and_filters_sql
=================== 1 failed, 1 passed, 32 warnings in 5.34s ===================

Troubleshooting:
- If extension errors occur, ensure the image is  in  and that  exists.
- If connection refused, wait a few seconds or run the readiness check.
- To inspect table rows:  id |                                                                                                                                                                                               metadata                                                                                                                                                                                                
----+-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------
 a1 | {"title": null, "author": null, "custom": {"region": "US", "category": "finance", "created_date": "2023-03-31"}, "language": null, "file_hash": null, "file_size": null, "mime_type": null, "page_count": null, "source_url": null, "word_count": null, "source_file": null, "creation_date": null, "document_type": null, "quality_score": null, "character_count": null, "modification_date": null}
 a2 | {"title": null, "author": null, "custom": {"region": "EU", "category": "finance", "created_date": "2024-06-30"}, "language": null, "file_hash": null, "file_size": null, "mime_type": null, "page_count": null, "source_url": null, "word_count": null, "source_file": null, "creation_date": null, "document_type": null, "quality_score": null, "character_count": null, "modification_date": null}
 b1 | {"title": null, "author": null, "custom": {"region": "US", "category": "product", "created_date": "2024-02-01"}, "language": null, "file_hash": null, "file_size": null, "mime_type": null, "page_count": null, "source_url": null, "word_count": null, "source_file": null, "creation_date": null, "document_type": null, "quality_score": null, "character_count": null, "modification_date": null}
 p1 | {"title": null, "author": null, "custom": {"category": "finance"}, "language": null, "file_hash": null, "file_size": null, "mime_type": null, "page_count": null, "source_url": null, "word_count": null, "source_file": null, "creation_date": null, "document_type": null, "quality_score": null, "character_count": null, "modification_date": null}
 p2 | {"title": null, "author": null, "custom": {"category": "product"}, "language": null, "file_hash": null, "file_size": null, "mime_type": null, "page_count": null, "source_url": null, "word_count": null, "source_file": null, "creation_date": null, "document_type": null, "quality_score": null, "character_count": null, "modification_date": null}
(5 rows)
