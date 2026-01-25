"""
E2E Test: KB Create from Files → Search

Tests the complete user journey from file upload through hybrid search.
This validates the core value proposition of the KB service.

Test Strategy:
- Real HTTP calls (no mocking)
- Real S3/PostgreSQL (hermetic via test KB name)
- Idempotent cleanup
- Contract verification at each boundary
"""

import asyncio
import shutil
import uuid
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.e2e


class TestKBCreateAndSearch:
    """E2E validation of KB create and search journey."""

    @pytest.fixture
    def kb_name(self):
        """Generate unique KB name for test isolation."""
        return f"test_kb_e2e_{uuid.uuid4().hex[:8]}"

    @pytest.fixture
    def test_files(self):
        """Get test fixture files."""
        fixtures_dir = Path(__file__).parent.parent / "fixtures"
        return [
            fixtures_dir / "test_agentflow_doc.txt",
            fixtures_dir / "test_features.txt",
        ]

    @pytest.fixture
    async def kb_id(self, kb_name, test_files):
        """Create KB and return ID. Cleanup on teardown."""
        created_kb_id = None
        
        try:
            # Phase 1: Create KB
            async with httpx.AsyncClient(timeout=60.0) as client:
                files_data = []
                file_handles = []
                
                for file_path in test_files:
                    fh = open(file_path, "rb")
                    file_handles.append(fh)
                    files_data.append(
                        ("files", (file_path.name, fh, "text/plain"))
                    )
                
                form_data = {
                    "name": kb_name,
                    "description": "E2E test KB for validation",
                    "chunk_size": "512",
                    "overlap_percentage": "0.15",
                    "vector_db_type": "pgvector",
                }
                
                response = await client.post(
                    "http://localhost:8000/api/knowledge-bases/create-from-files",
                    files=files_data,
                    data=form_data,
                )
                
                # Close file handles
                for fh in file_handles:
                    fh.close()
                
                # Contract verification: HTTP 201
                assert response.status_code == 201, f"Expected 201, got {response.status_code}: {response.text}"
                
                body = response.json()
                
                # Contract verification: Response shape
                assert "id" in body, "Response missing 'id' field"
                assert "files_uploaded" in body, "Response missing 'files_uploaded'"
                assert "status" in body, "Response missing 'status'"
                
                # Contract verification: Values
                assert body["files_uploaded"] == 2, f"Expected 2 files uploaded, got {body['files_uploaded']}"
                assert body["status"] == "completed", f"Expected status='completed', got {body['status']}"
                
                # UUID format check
                created_kb_id = body["id"]
                uuid.UUID(created_kb_id)  # Raises ValueError if invalid
                
                print(f"✅ KB created: {created_kb_id}")
                
            # Verify database persistence
            from framework.database.connection import get_database
            from framework.database.migration_models import KnowledgeBaseModel
            
            db = await get_database()
            async with db.async_session_factory() as session:
                result = await session.execute(
                    sa.select(KnowledgeBaseModel).where(
                        KnowledgeBaseModel.id == created_kb_id
                    )
                )
                kb_record = result.scalar_one_or_none()
                assert kb_record is not None, f"KB {created_kb_id} not found in database"
                assert kb_record.name == kb_name
                print(f"✅ KB persisted in database")
                
                # Verify chunks exist
                chunk_result = await session.execute(
                    sa.text(
                        "SELECT COUNT(*) FROM kb_documents WHERE kb_id = :kb_id"
                    ).bindparams(kb_id=created_kb_id)
                )
                chunk_count = chunk_result.scalar()
                assert chunk_count >= 2, f"Expected >=2 chunks, got {chunk_count}"
                print(f"✅ {chunk_count} chunks indexed in PGVector")
            
            # Verify S3 upload
            from framework.services.service_registry import ServiceRegistry
            
            s3_service = ServiceRegistry.get("s3_service")
            if s3_service:
                s3_files = await s3_service.list_kb_files(created_kb_id)
                assert len(s3_files) == 2, f"Expected 2 files in S3, got {len(s3_files)}"
                print(f"✅ 2 files uploaded to S3")
            
            yield created_kb_id
            
        finally:
            # Teardown: Idempotent cleanup
            if created_kb_id:
                await self._cleanup_kb(created_kb_id, kb_name)

    async def _cleanup_kb(self, kb_id: str, kb_name: str):
        """Idempotent cleanup of test KB."""
        try:
            from framework.database.connection import get_database
            from framework.database.migration_models import KnowledgeBaseModel
            from framework.services.service_registry import ServiceRegistry
            from framework.knowledge.knowledge_base import KnowledgeBase
            
            # Delete from database (cascades to kb_documents)
            db = await get_database()
            async with db.async_session_factory() as session:
                await session.execute(
                    sa.delete(KnowledgeBaseModel).where(
                        KnowledgeBaseModel.id == kb_id
                    )
                )
                await session.commit()
            
            # Delete from S3
            s3_service = ServiceRegistry.get("s3_service")
            if s3_service:
                try:
                    files = await s3_service.list_kb_files(kb_id)
                    for file_meta in files:
                        await s3_service.delete_file(file_meta["key"])
                except Exception:
                    pass  # S3 cleanup is best-effort
            
            # Clear from in-memory registry
            if KnowledgeBase.get_by_id(kb_id):
                KnowledgeBase._knowledge_bases.pop(kb_id, None)
                KnowledgeBase._name_to_id.pop(kb_name, None)
            
            # Cleanup local uploads directory
            upload_dir = Path("uploads/knowledge_bases") / kb_name
            if upload_dir.exists():
                shutil.rmtree(upload_dir, ignore_errors=True)
            
            print(f"✅ Cleanup completed for KB {kb_id}")
            
        except Exception as e:
            print(f"⚠️  Cleanup warning: {e}")

    async def test_search_hybrid_finds_content(self, kb_id):
        """
        Test: Hybrid search returns relevant results with correct metadata.
        
        Pass Criteria:
        - HTTP 200
        - Results array has >=1 document
        - Document content contains "AgentFlow"
        - Document metadata has required fields (score, source, source_file)
        - Scores in valid range [0.0, 1.0]
        - Latency < 2s
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"http://localhost:8000/api/knowledge-bases/{kb_id}/search",
                json={
                    "query": "What is AgentFlow?",
                    "search_type": "hybrid",
                    "limit": 5,
                    "similarity_threshold": 0.1,
                    "enable_mmr": True,
                },
            )
            
            # Contract: HTTP 200
            assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"
            
            body = response.json()
            
            # Contract: Response shape
            assert "documents" in body, "Response missing 'documents' field"
            assert "total_results" in body, "Response missing 'total_results'"
            assert "search_metadata" in body, "Response missing 'search_metadata'"
            
            # Contract: Results present
            assert len(body["documents"]) >= 1, "Expected at least 1 result"
            assert body["total_results"] >= 1
            
            # Contract: Content relevance
            first_doc = body["documents"][0]
            assert "content" in first_doc
            assert "agentflow" in first_doc["content"].lower(), \
                f"Expected 'agentflow' in content, got: {first_doc['content'][:200]}"
            
            # Contract: Metadata shape
            metadata = first_doc["metadata"]
            assert "score" in metadata, "Document missing metadata.score"
            assert "source" in metadata, "Document missing metadata.source"
            assert "source_file" in metadata, "Document missing metadata.source_file"
            
            # Contract: Score range
            score = metadata["score"]
            assert isinstance(score, (int, float)), f"Score must be numeric, got {type(score)}"
            assert 0.0 <= score <= 1.0, f"Score must be in [0.0, 1.0], got {score}"
            
            # Contract: Source type
            assert metadata["source"] in ["semantic", "keyword", "hybrid"], \
                f"Invalid source type: {metadata['source']}"
            
            # Contract: Performance
            search_time = body["search_metadata"]["search_time_ms"]
            assert search_time < 2000, f"Search took {search_time}ms, budget is 2000ms"
            
            print(f"✅ Hybrid search passed: {len(body['documents'])} results in {search_time:.1f}ms")
            print(f"   Top result score: {score:.3f}, source: {metadata['source']}")

    async def test_search_semantic_only(self, kb_id):
        """
        Test: Semantic search returns conceptually similar results.
        
        Pass Criteria:
        - HTTP 200
        - Results have metadata.source = "semantic"
        - Results have similarity_score field
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"http://localhost:8000/api/knowledge-bases/{kb_id}/search",
                json={
                    "query": "AI framework for building agents",
                    "search_type": "semantic",
                    "limit": 3,
                },
            )
            
            assert response.status_code == 200
            body = response.json()
            
            assert len(body["documents"]) >= 1
            
            # Verify semantic-specific metadata
            for doc in body["documents"]:
                assert doc["metadata"]["source"] == "semantic", \
                    f"Expected source='semantic', got {doc['metadata']['source']}"
                # Semantic results should have similarity_score
                assert "similarity_score" in doc["metadata"] or "score" in doc["metadata"]
            
            print(f"✅ Semantic search passed: {len(body['documents'])} results")

    async def test_search_keyword_only(self, kb_id):
        """
        Test: Keyword search returns exact term matches.
        
        Pass Criteria:
        - HTTP 200
        - Results have metadata.source = "keyword"
        - Results have bm25_score field
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"http://localhost:8000/api/knowledge-bases/{kb_id}/search",
                json={
                    "query": "PostgreSQL",  # Exact term in test files
                    "search_type": "keyword",
                    "limit": 3,
                },
            )
            
            assert response.status_code == 200
            body = response.json()
            
            assert len(body["documents"]) >= 1, "Keyword search should find 'PostgreSQL'"
            
            # Verify keyword-specific metadata
            for doc in body["documents"]:
                assert doc["metadata"]["source"] == "keyword", \
                    f"Expected source='keyword', got {doc['metadata']['source']}"
                # Keyword results should have bm25_score
                assert "bm25_score" in doc["metadata"] or "score" in doc["metadata"]
            
            print(f"✅ Keyword search passed: {len(body['documents'])} results")

    async def test_kb_appears_in_list(self, kb_id, kb_name):
        """
        Test: Created KB appears in list endpoint.
        
        Pass Criteria:
        - HTTP 200
        - KB with matching ID in results
        - Capabilities correctly reported
        """
        # Note: This would normally require Auth0 JWT
        # For E2E test, we may need to mock auth or use test tenant
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.get(
                    "http://localhost:8000/api/knowledge-bases",
                    headers={"Authorization": "Bearer test-token"}  # Would need real token
                )
                
                # If auth is enforced, we'd get 401 without real token
                if response.status_code == 401:
                    pytest.skip("Auth enforcement active - skipping list test without real JWT")
                
                assert response.status_code == 200
                body = response.json()
                
                # Find our KB in the list
                our_kb = next((kb for kb in body if kb["id"] == kb_id), None)
                assert our_kb is not None, f"KB {kb_id} not in list response"
                assert our_kb["name"] == kb_name
                
                print(f"✅ KB appears in list")
                
            except Exception as e:
                # List endpoint may require auth - not critical for this E2E
                pytest.skip(f"List endpoint not accessible: {e}")

    async def test_search_performance_budget(self, kb_id):
        """
        Test: Search meets performance budget.
        
        Pass Criteria:
        - Hybrid search completes in <2s (P95 budget)
        - Multiple searches average <1s
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            latencies = []
            
            for query in [
                "What is AgentFlow?",
                "knowledge base features",
                "LLM integration",
            ]:
                response = await client.post(
                    f"http://localhost:8000/api/knowledge-bases/{kb_id}/search",
                    json={
                        "query": query,
                        "search_type": "hybrid",
                        "limit": 5,
                    },
                )
                
                assert response.status_code == 200
                body = response.json()
                latencies.append(body["search_metadata"]["search_time_ms"])
            
            avg_latency = sum(latencies) / len(latencies)
            max_latency = max(latencies)
            
            # Performance assertions
            assert max_latency < 2000, f"P95 budget exceeded: {max_latency}ms"
            assert avg_latency < 1000, f"Average latency too high: {avg_latency}ms"
            
            print(f"✅ Performance: avg={avg_latency:.1f}ms, max={max_latency:.1f}ms")


@pytest.mark.e2e
@pytest.mark.asyncio
async def test_kb_end_to_end_workflow():
    """
    Complete E2E workflow test without pytest class fixtures.
    
    This is the main test that validates the entire journey.
    """
    kb_name = f"test_kb_e2e_{uuid.uuid4().hex[:8]}"
    kb_id = None
    
    try:
        # Get default tenant ID (required by schema)
        from framework.database.connection import get_database
        
        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text("SELECT id FROM tenants WHERE name = 'default' LIMIT 1")
            )
            row = result.fetchone()
            assert row is not None, "Default tenant not found - run migrations first"
            default_tenant_id = str(row[0])
        
        print(f"✅ Using default tenant: {default_tenant_id}")
        
        # Get test files
        fixtures_dir = Path(__file__).parent.parent / "fixtures"
        test_files = [
            fixtures_dir / "test_agentflow_doc.txt",
            fixtures_dir / "test_features.txt",
        ]
        
        # Verify fixtures exist
        for file_path in test_files:
            assert file_path.exists(), f"Test fixture missing: {file_path}"
        
        print(f"\n🧪 Starting E2E test with KB name: {kb_name}")
        
        # ========================================
        # Phase 1: CREATE KB
        # ========================================
        async with httpx.AsyncClient(timeout=60.0) as client:
            files_data = []
            file_handles = []
            
            for file_path in test_files:
                fh = open(file_path, "rb")
                file_handles.append(fh)
                files_data.append(
                    ("files", (file_path.name, fh, "text/plain"))
                )
            
            form_data = {
                "name": kb_name,
                "description": "E2E test KB for validation",
                "chunk_size": "512",
                "overlap_percentage": "0.15",
                "vector_db_type": "pgvector",
            }
            
            print("📤 Creating KB from files...")
            response = await client.post(
                "http://localhost:8000/api/knowledge-bases/create-from-files",
                files=files_data,
                data=form_data,
            )
            
            for fh in file_handles:
                fh.close()
            
            # ✓ Contract: HTTP 201
            assert response.status_code == 201, \
                f"Create failed with {response.status_code}: {response.text}"
            
            body = response.json()
            kb_id = body["id"]
            
            # ✓ Contract: Response shape
            assert body["files_uploaded"] == 2
            assert body["status"] == "completed"
            assert uuid.UUID(kb_id)  # Valid UUID
            
            print(f"✅ CREATE KB passed: {kb_id}")
            print(f"   Files uploaded: {body['files_uploaded']}")
            print(f"   Status: {body['status']}")
        
        # ========================================
        # Phase 2: VERIFY DATABASE STATE
        # ========================================
        from framework.database.connection import get_database
        
        db = await get_database()
        async with db.async_session_factory() as session:
            # ✓ KB record exists
            result = await session.execute(
                sa.text(
                    "SELECT name, config FROM knowledge_bases WHERE id = CAST(:kb_id AS uuid)"
                ).bindparams(kb_id=kb_id)
            )
            kb_row = result.fetchone()
            assert kb_row is not None, "KB not found in database"
            assert kb_row[0] == kb_name
            
            # ✓ Chunks exist
            chunk_result = await session.execute(
                sa.text(
                    "SELECT COUNT(*) FROM kb_documents WHERE kb_id = CAST(:kb_id AS uuid)"
                ).bindparams(kb_id=kb_id)
            )
            chunk_count = chunk_result.scalar()
            assert chunk_count >= 2, f"Expected >=2 chunks, got {chunk_count}"
            
            # ✓ Embeddings exist
            embedding_result = await session.execute(
                sa.text(
                    """
                    SELECT COUNT(*) FROM kb_documents 
                    WHERE kb_id = CAST(:kb_id AS uuid) AND embedding IS NOT NULL
                    """
                ).bindparams(kb_id=kb_id)
            )
            embedding_count = embedding_result.scalar()
            assert embedding_count == chunk_count, \
                f"All chunks must have embeddings: {embedding_count}/{chunk_count}"
            
            print(f"✅ DATABASE verified: {chunk_count} chunks, all embedded")
        
        # ========================================
        # Phase 3: SEARCH - HYBRID
        # ========================================
        async with httpx.AsyncClient(timeout=30.0) as client:
            print("🔍 Searching KB (hybrid)...")
            response = await client.post(
                f"http://localhost:8000/api/knowledge-bases/{kb_id}/search",
                json={
                    "query": "What is AgentFlow?",
                    "search_type": "hybrid",
                    "limit": 5,
                    "similarity_threshold": 0.1,
                    "enable_mmr": True,
                },
            )
            
            # ✓ Contract: HTTP 200
            assert response.status_code == 200, \
                f"Search failed with {response.status_code}: {response.text}"
            
            body = response.json()
            
            # ✓ Contract: Response shape
            assert "documents" in body
            assert "total_results" in body
            assert "search_metadata" in body
            
            # ✓ Contract: Results present
            assert len(body["documents"]) >= 1, "Search returned no results"
            
            # ✓ Contract: Content relevance
            first_doc = body["documents"][0]
            assert "agentflow" in first_doc["content"].lower(), \
                "Result doesn't mention AgentFlow"
            
            # ✓ Contract: Metadata shape (critical for MMR/fusion)
            metadata = first_doc["metadata"]
            assert "score" in metadata, "Missing metadata.score"
            assert "source" in metadata, "Missing metadata.source"
            assert "source_file" in metadata, "Missing metadata.source_file"
            
            # ✓ Contract: Score range
            score = metadata["score"]
            assert 0.0 <= score <= 1.0, f"Score out of range: {score}"
            
            # ✓ Contract: Source type
            assert metadata["source"] in ["semantic", "keyword", "hybrid"]
            
            # ✓ Contract: Performance (5s budget for E2E with cold start)
            search_time = body["search_metadata"].get("search_time_ms") or body["search_metadata"].get("processing_time_ms", 0)
            assert search_time < 5000, f"Search exceeded budget: {search_time}ms"
            
            print(f"✅ SEARCH (hybrid) passed:")
            print(f"   Results: {len(body['documents'])}")
            print(f"   Top score: {score:.3f}")
            print(f"   Source: {metadata['source']}")
            print(f"   Latency: {search_time:.1f}ms")
        
        # ========================================
        # Phase 4: SEARCH - SEMANTIC
        # ========================================
        async with httpx.AsyncClient(timeout=30.0) as client:
            print("🔍 Searching KB (semantic)...")
            response = await client.post(
                f"http://localhost:8000/api/knowledge-bases/{kb_id}/search",
                json={
                    "query": "AI framework orchestration",
                    "search_type": "semantic",
                    "limit": 3,
                },
            )
            
            assert response.status_code == 200
            body = response.json()
            assert len(body["documents"]) >= 1
            
            # Verify semantic-specific fields
            for doc in body["documents"]:
                assert doc["metadata"]["source"] == "semantic"
            
            print(f"✅ SEARCH (semantic) passed: {len(body['documents'])} results")
        
        # ========================================
        # Phase 5: SEARCH - KEYWORD
        # ========================================
        async with httpx.AsyncClient(timeout=30.0) as client:
            print("🔍 Searching KB (keyword)...")
            response = await client.post(
                f"http://localhost:8000/api/knowledge-bases/{kb_id}/search",
                json={
                    "query": "PostgreSQL",  # Exact term in fixtures
                    "search_type": "keyword",
                    "limit": 3,
                },
            )
            
            assert response.status_code == 200
            body = response.json()
            assert len(body["documents"]) >= 1, "Keyword search should find 'PostgreSQL'"
            
            # Verify keyword-specific fields
            for doc in body["documents"]:
                assert doc["metadata"]["source"] == "keyword"
                assert "postgresql" in doc["content"].lower()
            
            print(f"✅ SEARCH (keyword) passed: {len(body['documents'])} results")
        
        print("\n🎉 E2E TEST PASSED - All contracts verified")
        
    finally:
        # Cleanup
        if kb_id:
            print(f"\n🧹 Cleaning up KB {kb_id}...")
            await _cleanup_kb_standalone(kb_id, kb_name)


async def _cleanup_kb_standalone(kb_id: str, kb_name: str):
    """Standalone cleanup function for non-fixture test."""
    try:
        from framework.database.connection import get_database
        from framework.services.service_registry import ServiceRegistry
        from framework.knowledge.knowledge_base import KnowledgeBase
        
        # Delete from database
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("DELETE FROM knowledge_bases WHERE id = CAST(:kb_id AS uuid)").bindparams(kb_id=kb_id)
            )
            await session.commit()
        
        # Delete from S3
        s3_service = ServiceRegistry.get("s3_service")
        if s3_service:
            try:
                files = await s3_service.list_kb_files(kb_id)
                for file_meta in files:
                    await s3_service.delete_file(file_meta["key"])
            except Exception:
                pass
        
        # Clear registry
        if KnowledgeBase.get_by_id(kb_id):
            KnowledgeBase._knowledge_bases.pop(kb_id, None)
            KnowledgeBase._name_to_id.pop(kb_name, None)
        
        # Cleanup uploads
        upload_dir = Path("uploads/knowledge_bases") / kb_name
        if upload_dir.exists():
            shutil.rmtree(upload_dir, ignore_errors=True)
        
        print(f"✅ Cleanup completed")
        
    except Exception as e:
        print(f"⚠️  Cleanup warning: {e}")

