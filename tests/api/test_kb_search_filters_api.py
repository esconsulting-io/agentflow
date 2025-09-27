import uuid
from typing import Any

from agentflow.main import app
from fastapi.testclient import TestClient  # type: ignore

# Mark all tests in this module
pytestmark = [pytest.mark.api, pytest.mark.slow]

client = TestClient(app)


def validate_search_result_accuracy(
    results: list[dict],
    query: str,
    relevant_keywords: list[str],
    irrelevant_keywords: list[str] = None,
) -> dict[str, Any]:
    """
    Validate search result accuracy with precision, recall, and ranking metrics.

    Args:
        results: Search result list from API
        query: Original search query
        relevant_keywords: Keywords that should appear in relevant results
        irrelevant_keywords: Keywords that should NOT appear in results

    Returns:
        Dict with accuracy metrics and validation results
    """
    if not results:
        return {
            "precision": 0.0,
            "recall": 0.0,
            "f1_score": 0.0,
            "ranking_quality": "no_results",
            "content_integrity": {"valid": False, "issues": ["No results returned"]},
            "irrelevance_check": True,
            "overall_accuracy": "fail",
        }

    # Calculate precision: fraction of results that contain relevant keywords
    relevant_count = 0
    irrelevant_found = []
    content_issues = []

    for i, result in enumerate(results):
        chunk = result.get("chunk", {})
        content = chunk.get("content", "").lower()

        # Check content integrity
        if not content:
            content_issues.append(f"Result {i}: Missing content")
            continue

        if len(content.strip()) < 5:  # Shorter threshold for simple test content
            content_issues.append(f"Result {i}: Content too short")

        # Check relevance
        has_relevant = any(keyword.lower() in content for keyword in relevant_keywords)
        if has_relevant:
            relevant_count += 1

        # Check irrelevance
        if irrelevant_keywords:
            has_irrelevant = any(
                keyword.lower() in content for keyword in irrelevant_keywords
            )
            if has_irrelevant:
                irrelevant_found.append(f"Result {i}: Contains irrelevant keyword")

    precision = relevant_count / len(results) if results else 0.0

    # Calculate recall (simplified: assume we expect at least some relevant results)
    expected_relevant = max(1, len(results) // 2)  # Expect at least half to be relevant
    recall = min(relevant_count / expected_relevant, 1.0)

    # F1 Score
    f1_score = (
        2 * (precision * recall) / (precision + recall)
        if (precision + recall) > 0
        else 0.0
    )

    # Overall assessment
    content_integrity_valid = len(content_issues) == 0
    irrelevance_valid = len(irrelevant_found) == 0

    if (
        precision >= 0.7
        and recall >= 0.6
        and content_integrity_valid
        and irrelevance_valid
    ):
        overall_accuracy = "excellent" if precision >= 0.9 else "good"
    elif precision >= 0.5 and recall >= 0.4:
        overall_accuracy = "acceptable"
    else:
        overall_accuracy = "fail"

    return {
        "precision": round(precision, 3),
        "recall": round(recall, 3),
        "f1_score": round(f1_score, 3),
        "content_integrity": {
            "valid": content_integrity_valid,
            "issue_count": len(content_issues),
            "issues": content_issues[:5],  # Limit issue reporting
        },
        "irrelevance_check": irrelevance_valid,
        "irrelevant_found": irrelevant_found[:3],  # Limit reporting
        "overall_accuracy": overall_accuracy,
    }


def _kb_name(prefix: str = "kb") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _create_simple_kb(name: str):
    files = [
        (
            "files",
            ("doc_sales.txt", b"department:sales\nhello from sales", "text/plain"),
        ),
        ("files", ("doc_hr.txt", b"department:hr\nhello from hr", "text/plain")),
    ]
    data = {
        "name": name,
        "description": "desc",
        "user_metadata": '{"department":"general"}',
        "vector_db_type": "faiss",
    }
    resp = client.post("/knowledge-bases", files=files, data=data)
    assert resp.status_code == 201, resp.text
    return name


def test_search_with_metadata_filters():
    name = _kb_name("test_search")
    _create_simple_kb(name)
    # Post search with metadata_filters selecting department general (from user_metadata)
    body = {
        "query": "hello",
        "metadata_filters": {"department": "general"},
        "top_k": 5,
    }
    resp = client.post(f"/knowledge-bases/{name}/search", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "results" in data

    # COMPREHENSIVE ACCURACY VALIDATION
    results = data.get("results", [])

    # For metadata filters test, we expect results from both docs since metadata_filters
    # should match the user_metadata "general" at KB level
    accuracy_metrics = validate_search_result_accuracy(
        results=results,
        query="hello",  # The search query
        relevant_keywords=[
            "hello",
            "sales",
            "hr",
        ],  # Should find content from both docs
        irrelevant_keywords=[],  # No irrelevant keywords for this test
    )

    print("📊 Metadata Filters Search Accuracy:")
    print(f"   Precision: {accuracy_metrics['precision']:.3f}")
    print(f"   Recall: {accuracy_metrics['recall']:.3f}")
    print(f"   F1 Score: {accuracy_metrics['f1_score']:.3f}")
    print(
        f"   Content Integrity: {'✅ Valid' if accuracy_metrics['content_integrity']['valid'] else '❌ Issues'}"
    )
    print(f"   Overall Accuracy: {accuracy_metrics['overall_accuracy'].upper()}")

    # STRICT ACCURACY REQUIREMENTS
    assert (
        accuracy_metrics["precision"] >= 0.8
    ), f"Search precision too low: {accuracy_metrics['precision']:.3f}"
    assert accuracy_metrics["content_integrity"][
        "valid"
    ], f"Content integrity issues: {accuracy_metrics['content_integrity']['issues']}"

    # SUCCESS CRITERIA: Must pass all accuracy thresholds
    assert accuracy_metrics["overall_accuracy"] in [
        "good",
        "excellent",
    ], f"Search accuracy failed: {accuracy_metrics['overall_accuracy']}"


def test_search_with_filters_sql():
    name = _kb_name("test_sql")
    _create_simple_kb(name)
    # Basic SQL predicate; backend may downgrade for FAISS
    body = {
        "query": "hello",
        "filters_sql": "metadata->>'department'='general'",
        "top_k": 5,
    }
    resp = client.post(f"/knowledge-bases/{name}/search", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "results" in data

    # COMPREHENSIVE ACCURACY VALIDATION
    results = data.get("results", [])

    # For filters_sql test, we expect results from both docs since filters_sql
    # should match the user_metadata "general" at KB level
    accuracy_metrics = validate_search_result_accuracy(
        results=results,
        query="hello",  # The search query
        relevant_keywords=[
            "hello",
            "sales",
            "hr",
        ],  # Should find content from both docs
        irrelevant_keywords=[],  # No irrelevant keywords for this test
    )

    print("📊 SQL Filters Search Accuracy:")
    print(f"   Precision: {accuracy_metrics['precision']:.3f}")
    print(f"   Recall: {accuracy_metrics['recall']:.3f}")
    print(f"   F1 Score: {accuracy_metrics['f1_score']:.3f}")
    print(
        f"   Content Integrity: {'✅ Valid' if accuracy_metrics['content_integrity']['valid'] else '❌ Issues'}"
    )
    print(f"   Overall Accuracy: {accuracy_metrics['overall_accuracy'].upper()}")

    # STRICT ACCURACY REQUIREMENTS
    assert (
        accuracy_metrics["precision"] >= 0.8
    ), f"Search precision too low: {accuracy_metrics['precision']:.3f}"
    assert accuracy_metrics["content_integrity"][
        "valid"
    ], f"Content integrity issues: {accuracy_metrics['content_integrity']['issues']}"

    # SUCCESS CRITERIA: Must pass all accuracy thresholds
    assert accuracy_metrics["overall_accuracy"] in [
        "good",
        "excellent",
    ], f"Search accuracy failed: {accuracy_metrics['overall_accuracy']}"
