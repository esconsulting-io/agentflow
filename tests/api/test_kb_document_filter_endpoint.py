"""
API Test for KB Document Filtering Endpoint

Tests the HTTP endpoint as a real client would use it.
"""

import os
import shutil
import tempfile
import zipfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def app():
    """Get FastAPI app instance."""
    from main import app
    return app


@pytest.fixture(scope="module")
def client(app):
    """Create test client."""
    return TestClient(app)


@pytest.fixture(scope="function", autouse=True)
def setup_services():
    """Initialize services for tests."""
    # Load .env
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    
    if not os.getenv("OPENAI_API_KEY"):
        pytest.skip("OPENAI_API_KEY not set - skipping real integration tests")

    from framework.llm.litellm_service import LiteLLMService
    from framework.services import ServiceRegistry

    llm_service = LiteLLMService(default_model="openai/gpt-4o")
    ServiceRegistry.register("llm_service", llm_service)

    yield

    # Cleanup
    ServiceRegistry.clear()
    
    # Clear KBs
    try:
        from framework.knowledge import KnowledgeBase
        KnowledgeBase.clear()
    except:
        pass


def create_test_docx_files(temp_dir: str) -> dict[str, str]:
    """Create sample DOCX files for testing."""
    try:
        from docx import Document as DocxDocument
    except ImportError:
        pytest.skip("python-docx not installed")

    files = {}

    # Support ticket
    doc1 = DocxDocument()
    doc1.add_paragraph("Urgent support issue - system is down and customers are impacted!")
    path1 = os.path.join(temp_dir, "support.docx")
    doc1.save(path1)
    files["support"] = path1

    # Sales inquiry
    doc2 = DocxDocument()
    doc2.add_paragraph("Interested in enterprise pricing. Great product!")
    path2 = os.path.join(temp_dir, "sales.docx")
    doc2.save(path2)
    files["sales"] = path2

    # Billing question
    doc3 = DocxDocument()
    doc3.add_paragraph("Question about my invoice charges.")
    path3 = os.path.join(temp_dir, "billing.docx")
    doc3.save(path3)
    files["billing"] = path3

    return files


@pytest.mark.api
@pytest.mark.integration
class TestKBDocumentFilterEndpoint:
    """Test the document filter API endpoint."""

    def test_filter_endpoint_with_category_filter(self, client):
        """Test filtering documents by category via HTTP endpoint."""
        import uuid
        from framework.knowledge import KnowledgeBase
        
        temp_dir = tempfile.mkdtemp()
        
        try:
            # Create test KB with enrichment
            files = create_test_docx_files(temp_dir)
            zip_path = os.path.join(temp_dir, "test.zip")
            
            with zipfile.ZipFile(zip_path, 'w') as zf:
                for name, path in files.items():
                    zf.write(path, os.path.basename(path))

            enrichment_schema = {
                "fields": [
                    {"name": "category", "type": "category", 
                     "categories": ["Sales", "Support", "Billing"]},
                    {"name": "sentiment", "type": "sentiment"}
                ]
            }

            kb_id = str(uuid.uuid4())
            kb = KnowledgeBase(
                name=f"test_filter_api_{kb_id[:8]}",
                description="Test KB for filter endpoint",
                source_paths=[zip_path],
                source_type="file",
                vector_db_type="faiss",
                enrichment_schema=enrichment_schema,
            )
            
            # Register KB so endpoint can find it
            import asyncio
            asyncio.run(KnowledgeBase.register(kb, auto_initialize=True))
            
            # Test the endpoint
            print(f"\n🌐 Testing HTTP POST /api/knowledge-bases/{kb.id}/documents/filter")
            
            # Test 1: Filter by category
            response = client.post(
                f"/api/knowledge-bases/{kb.id}/documents/filter",
                json={
                    "metadata_filters": {"category": "Support"},
                    "limit": 10
                }
            )
            
            assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"
            
            data = response.json()
            print(f"   ✓ Response received: {data.keys()}")
            print(f"   ✓ Documents returned: {data['total_returned']}")
            
            assert "documents" in data
            assert "total_returned" in data
            assert "pagination" in data
            assert data["total_returned"] == 1, f"Should find 1 Support document, found {data['total_returned']}"
            
            # Debug: print actual metadata structure
            doc_metadata = data["documents"][0]["metadata"]
            print(f"   Metadata type: {type(doc_metadata)}")
            print(f"   Metadata keys: {list(doc_metadata.keys())[:10] if isinstance(doc_metadata, dict) else 'Not a dict'}")
            
            # Check if category is in metadata or custom
            if "category" in doc_metadata:
                assert doc_metadata["category"] == "Support"
            elif "custom" in doc_metadata and "category" in doc_metadata["custom"]:
                assert doc_metadata["custom"]["category"] == "Support"
            else:
                raise AssertionError(f"Category not found in metadata: {list(doc_metadata.keys())}")
            
            print(f"   ✓ Filter worked: Found Support document")

            # Test 2: Filter with IN operator
            response2 = client.post(
                f"/api/knowledge-bases/{kb.id}/documents/filter",
                json={
                    "metadata_filters": {"category": ["Sales", "Billing"]},
                    "limit": 10
                }
            )
            
            assert response2.status_code == 200
            data2 = response2.json()
            assert data2["total_returned"] == 2, "Should find Sales + Billing"
            print(f"   ✓ IN filter worked: Found {data2['total_returned']} documents")

            # Test 3: Combined filter with $and
            response3 = client.post(
                f"/api/knowledge-bases/{kb.id}/documents/filter",
                json={
                    "metadata_filters": {
                        "$and": [
                            {"category": "Support"},
                            {"sentiment": "negative"}
                        ]
                    }
                }
            )
            
            assert response3.status_code == 200
            data3 = response3.json()
            print(f"   ✓ Combined filter worked: Found {data3['total_returned']} documents")

            # Test 4: Pagination
            response4 = client.post(
                f"/api/knowledge-bases/{kb.id}/documents/filter",
                json={"limit": 2, "offset": 0}
            )
            
            assert response4.status_code == 200
            data4 = response4.json()
            assert data4["total_returned"] == 2
            assert data4["pagination"]["offset"] == 0
            assert data4["pagination"]["limit"] == 2
            print(f"   ✓ Pagination worked")

            print("\n✅ HTTP ENDPOINT TEST PASSED!")
            print("   All filter types work via HTTP API")

        finally:
            try:
                KnowledgeBase.clear()
            except:
                pass
            try:
                shutil.rmtree(temp_dir)
            except:
                pass

    def test_filter_endpoint_error_handling(self, client):
        """Test error handling for invalid KB ID."""
        response = client.post(
            "/api/knowledge-bases/nonexistent-kb-id/documents/filter",
            json={"metadata_filters": {"category": "Test"}}
        )
        
        assert response.status_code == 404
        print("\n✅ Error handling works: Returns 404 for invalid KB")
