"""
Integration Tests for Content Enrichment

Real tests with actual LLM calls to verify end-to-end functionality.
No mocks - these make real API calls and cost ~$0.002 total.
"""

import pytest
from fastapi.testclient import TestClient

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
]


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
def setup_llm_service():
    """Initialize LLM service for each test."""
    import os

    # Check for API key
    if not os.getenv("OPENAI_API_KEY"):
        pytest.skip("OPENAI_API_KEY not set - skipping real integration tests")

    from framework.llm.litellm_service import LiteLLMService
    from framework.services import ServiceRegistry

    # Always register LLM service for each test
    llm_service = LiteLLMService(default_model="openai/gpt-4o")
    ServiceRegistry.register("llm_service", llm_service)

    yield

    # Cleanup
    ServiceRegistry.clear()


@pytest.mark.integration
class TestEnrichmentEndToEnd:
    """End-to-end tests with real LLM calls."""

    def test_email_single_select_categories(self, client):
        """Test email categorization with single-select."""
        request_data = {
            "content": """
            Hi Support Team,

            I'm trying to upgrade my subscription but the payment keeps failing.
            This is urgent - I need Pro features for a client demo tomorrow.
            Can someone please help ASAP?

            Thanks, Sarah
            """,
            "fields": [
                {
                    "name": "category",
                    "type": "category",
                    "categories": ["Sales", "Support", "Billing"],
                    "category_mode": "single",
                },
                {
                    "name": "urgency",
                    "type": "category",
                    "categories": ["Critical", "High", "Normal", "Low"],
                    "category_mode": "single",
                },
                {"name": "sentiment", "type": "sentiment"},
            ],
        }

        response = client.post("/api/enrichment/enrich", json=request_data)
        assert response.status_code == 200

        result = response.json()
        assert result["success"] is True
        assert len(result["failed_fields"]) == 0

        # Verify schema worked - LLM picked from our categories
        metadata = result["metadata"]
        assert metadata["category"] in ["Sales", "Support", "Billing"]
        assert metadata["urgency"] in ["Critical", "High", "Normal", "Low"]
        assert metadata["sentiment"] in ["positive", "negative", "neutral"]

    def test_meeting_multi_select_topics(self, client):
        """Test meeting enrichment with multi-select categories."""
        request_data = {
            "content": """
            Q4 Planning Meeting

            - Product roadmap review
            - Engineering needs 2 new developers
            - Finance approved $200K budget
            - Sales team expansion plans

            Action: Update roadmap by Friday
            """,
            "fields": [
                {
                    "name": "topics",
                    "type": "category",
                    "categories": ["Product", "Engineering", "Sales", "Finance"],
                    "category_mode": "multi",  # Multi-select!
                },
                {
                    "name": "has_action_items",
                    "type": "boolean",
                    "prompt": "Are there action items mentioned?",
                },
            ],
        }

        response = client.post("/api/enrichment/enrich", json=request_data)
        assert response.status_code == 200

        result = response.json()
        assert result["success"] is True

        # Verify multi-select returns array
        topics = result["metadata"]["topics"]
        assert isinstance(topics, list)
        assert len(topics) >= 2  # Should identify multiple topics

    def test_runtime_categories(self, client):
        """Test specifying categories at prediction time."""
        request_data = {
            "content": "Production database is down!",
            "fields": [
                {
                    "name": "severity",
                    "type": "category",
                    "category_mode": "single",
                }
            ],
            "runtime_categories": {"severity": ["P0", "P1", "P2", "P3"]},
        }

        response = client.post("/api/enrichment/enrich", json=request_data)
        assert response.status_code == 200

        result = response.json()
        assert result["success"] is True
        assert result["metadata"]["severity"] in ["P0", "P1", "P2", "P3"]

    def test_custom_extraction(self, client):
        """Test custom information extraction."""
        request_data = {
            "content": """
            Project Budget: $125,000
            Deadline: December 15th
            Team: Jennifer (Design), David (Tech), Alex (PM)
            """,
            "fields": [
                {
                    "name": "budget",
                    "type": "extraction",
                    "prompt": "Extract the budget amount",
                },
                {
                    "name": "deadline",
                    "type": "extraction",
                    "prompt": "Extract the deadline",
                },
            ],
        }

        response = client.post("/api/enrichment/enrich", json=request_data)
        assert response.status_code == 200

        result = response.json()
        assert result["success"] is True

        # Verify extractions
        assert "125" in str(result["metadata"]["budget"])
        assert "December" in str(result["metadata"]["deadline"])

    def test_all_enrichment_types_combined(self, client):
        """Test all enrichment types working together."""
        request_data = {
            "content": """
            Customer feedback: Mobile app is slow (5-10 second page loads).
            We need this fixed by October 31st for our board review.
            Happy to provide more details if needed.
            """,
            "fields": [
                {
                    "name": "category",
                    "type": "category",
                    "categories": ["Bug", "Feature", "Performance"],
                    "category_mode": "single",
                },
                {"name": "summary", "type": "summary"},
                {"name": "sentiment", "type": "sentiment"},
                {
                    "name": "has_deadline",
                    "type": "boolean",
                    "prompt": "Is a deadline mentioned?",
                },
            ],
        }

        response = client.post("/api/enrichment/enrich", json=request_data)
        assert response.status_code == 200

        result = response.json()
        assert result["success"] is True

        # All fields should be present (schema enforced)
        metadata = result["metadata"]
        assert "category" in metadata
        assert "summary" in metadata
        assert "sentiment" in metadata
        assert "has_deadline" in metadata


@pytest.mark.integration
class TestEnrichmentAPI:
    """Test API-level functionality."""

    def test_health_endpoint(self, client):
        """Test health check returns service status."""
        response = client.get("/api/enrichment/health")
        assert response.status_code == 200

        data = response.json()
        assert "status" in data
        assert "llm_service_available" in data
        assert "default_model" in data

    def test_empty_content_rejected(self, client):
        """Test that empty content is rejected by Pydantic."""
        request_data = {
            "content": "",
            "fields": [{"name": "category", "type": "category"}],
        }

        response = client.post("/api/enrichment/enrich", json=request_data)
        assert response.status_code == 422  # Pydantic validation error
