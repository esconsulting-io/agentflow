#!/usr/bin/env python3
"""
RAG Analytics API Test Suite

This test suite validates the RAG analytics and evaluation endpoints in the AgentFlow framework.

Key Features Tested:
1. Evaluation overview and summaries
2. Configuration comparison analysis
3. Question-level analysis and details
4. Performance trends over time
5. Baseline comparison functionality
6. Optimization insights generation
7. Evaluation triggering and management
8. Data export functionality
9. RAG evaluation development endpoints

Test Architecture:
- Tests actual HTTP endpoints with real server
- Validates analytics and evaluation functionality
- Tests data export and visualization endpoints
- Comprehensive coverage of RAG evaluation scenarios
"""

import json
import os
import sys
import time
from typing import Any, Dict
import uuid

import pytest
import requests

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.evaluation,
    pytest.mark.slow,
]

# Test configuration
BASE_URL = "http://localhost:8000"
TIMEOUT = 30
LONG_TIMEOUT = 120  # For evaluation operations


class TestRAGAnalyticsAPI:
    """Test suite for RAG analytics API endpoints."""

    def test_get_evaluation_overview(self):
        """Test GET /api/rag-analytics/overview - Get evaluation overview."""
        print("\n🧪 Testing GET /api/rag-analytics/overview...")

        response = requests.get(f"{BASE_URL}/api/rag-analytics/overview", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG analytics endpoints not implemented yet, skipping test")
            pytest.skip("RAG analytics overview endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Overview should be a dict"

        # Check for expected overview fields
        expected_fields = ["total_evaluations", "avg_score", "recent_evaluations", "summary"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ Evaluation overview retrieved: {found_fields if found_fields else list(data.keys())}")

        # Validate numeric fields
        numeric_fields = ["total_evaluations", "avg_score"]
        for field in numeric_fields:
            if field in data:
                assert isinstance(data[field], (int, float)), f"Field '{field}' should be numeric"

    def test_get_configuration_comparison(self):
        """Test GET /api/rag-analytics/configurations - Get configuration comparison."""
        print("\n🧪 Testing GET /api/rag-analytics/configurations...")

        # Optional query parameters for filtering
        params = {
            "limit": 10,
            "include_metrics": True
        }

        response = requests.get(f"{BASE_URL}/api/rag-analytics/configurations", params=params, timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG configuration comparison endpoint not implemented yet, skipping test")
            pytest.skip("RAG configuration comparison endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, (list, dict)), "Configuration comparison should be list or dict"

        if isinstance(data, list):
            print(f"✅ Configuration comparison: {len(data)} configurations")
            if data:
                config = data[0]
                expected_fields = ["id", "name", "metrics", "parameters"]
                found_fields = [field for field in expected_fields if field in config]
                print(f"  Sample config fields: {found_fields}")
        else:
            print(f"✅ Configuration comparison: {list(data.keys())}")

    def test_get_question_analysis(self):
        """Test GET /api/rag-analytics/questions - Get question-level analysis."""
        print("\n🧪 Testing GET /api/rag-analytics/questions...")

        # Optional filtering parameters
        params = {
            "evaluation_id": "test-evaluation-123",
            "score_threshold": 0.7,
            "limit": 20
        }

        response = requests.get(f"{BASE_URL}/api/rag-analytics/questions", params=params, timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG question analysis endpoint not implemented yet, skipping test")
            pytest.skip("RAG question analysis endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, (list, dict)), "Question analysis should be list or dict"

        if isinstance(data, list):
            print(f"✅ Question analysis: {len(data)} questions")
            if data:
                question = data[0]
                expected_fields = ["question", "score", "answer", "evaluation_id"]
                found_fields = [field for field in expected_fields if field in question]
                print(f"  Sample question fields: {found_fields}")
        else:
            questions = data.get("questions", [])
            print(f"✅ Question analysis: {len(questions)} questions in response")

    def test_get_question_detail(self):
        """Test GET /api/rag-analytics/question/{question_id} - Get specific question detail."""
        print("\n🧪 Testing GET /api/rag-analytics/question/{question_id}...")

        test_question_id = "test-question-123"
        response = requests.get(f"{BASE_URL}/api/rag-analytics/question/{test_question_id}", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG question detail endpoint not implemented yet, skipping test")
            pytest.skip("RAG question detail endpoint not implemented")

        # Should return 200 for found question, 404 for not found
        assert response.status_code in [200, 404], f"Expected 200/404, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Question detail should be a dict"

            expected_fields = ["id", "question", "answer", "score", "metadata"]
            found_fields = [field for field in expected_fields if field in data]
            print(f"✅ Question detail retrieved: {found_fields if found_fields else list(data.keys())}")
        else:
            print(f"ℹ️  Question '{test_question_id}' not found (expected)")

    def test_get_performance_trends(self):
        """Test GET /api/rag-analytics/performance-trends - Get performance trends."""
        print("\n🧪 Testing GET /api/rag-analytics/performance-trends...")

        # Optional time range parameters
        params = {
            "time_range": "30d",
            "metric": "avg_score",
            "granularity": "daily"
        }

        response = requests.get(f"{BASE_URL}/api/rag-analytics/performance-trends", params=params, timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG performance trends endpoint not implemented yet, skipping test")
            pytest.skip("RAG performance trends endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Performance trends should be a dict"

        # Check for trend data structure
        expected_fields = ["trends", "data_points", "time_series", "summary"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ Performance trends retrieved: {found_fields if found_fields else list(data.keys())}")

        # Validate time series data if present
        if "data_points" in data:
            data_points = data["data_points"]
            if isinstance(data_points, list) and data_points:
                point = data_points[0]
                if isinstance(point, dict):
                    print(f"  Sample data point fields: {list(point.keys())}")

    def test_get_baseline_comparison(self):
        """Test GET /api/rag-analytics/baseline-comparison - Compare against baselines."""
        print("\n🧪 Testing GET /api/rag-analytics/baseline-comparison...")

        # Optional comparison parameters
        params = {
            "baseline_type": "industry_standard",
            "metric": "all"
        }

        response = requests.get(f"{BASE_URL}/api/rag-analytics/baseline-comparison", params=params, timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG baseline comparison endpoint not implemented yet, skipping test")
            pytest.skip("RAG baseline comparison endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Baseline comparison should be a dict"

        # Check for comparison data
        expected_fields = ["your_score", "baseline_score", "comparison", "percentile"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ Baseline comparison retrieved: {found_fields if found_fields else list(data.keys())}")

        # Validate score fields
        score_fields = ["your_score", "baseline_score"]
        for field in score_fields:
            if field in data:
                assert isinstance(data[field], (int, float)), f"Field '{field}' should be numeric"

    def test_get_optimization_insights(self):
        """Test GET /api/rag-analytics/insights - Get optimization insights."""
        print("\n🧪 Testing GET /api/rag-analytics/insights...")

        response = requests.get(f"{BASE_URL}/api/rag-analytics/insights", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG optimization insights endpoint not implemented yet, skipping test")
            pytest.skip("RAG optimization insights endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Optimization insights should be a dict"

        # Check for insight data structure
        expected_fields = ["insights", "recommendations", "priority", "impact"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ Optimization insights retrieved: {found_fields if found_fields else list(data.keys())}")

        # Check insights structure if present
        if "insights" in data:
            insights = data["insights"]
            if isinstance(insights, list) and insights:
                insight = insights[0]
                if isinstance(insight, dict):
                    print(f"  Sample insight fields: {list(insight.keys())}")

    def test_trigger_new_evaluation(self):
        """Test POST /api/rag-analytics/run-evaluation - Trigger new evaluation."""
        print("\n🧪 Testing POST /api/rag-analytics/run-evaluation...")

        evaluation_data = {
            "configuration_id": "test-config-123",
            "evaluation_name": f"Test Evaluation {int(time.time())}",
            "parameters": {
                "dataset": "test_dataset",
                "metrics": ["accuracy", "relevance"]
            }
        }

        response = requests.post(
            f"{BASE_URL}/api/rag-analytics/run-evaluation",
            json=evaluation_data,
            timeout=LONG_TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  RAG evaluation trigger endpoint not implemented yet, skipping test")
            pytest.skip("RAG evaluation trigger endpoint not implemented")

        # May return 202 for async processing or 200 for immediate completion
        assert response.status_code in [200, 202], f"Expected 200/202, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Evaluation trigger response should be a dict"

        # Check for evaluation status information
        if "evaluation_id" in data:
            evaluation_id = data["evaluation_id"]
            print(f"✅ Evaluation triggered: {evaluation_id}")
        elif "status" in data:
            print(f"✅ Evaluation status: {data['status']}")
        else:
            print(f"✅ Evaluation response: {data}")

    def test_export_evaluation_data(self):
        """Test GET /api/rag-analytics/export/{format} - Export evaluation data."""
        print("\n🧪 Testing GET /api/rag-analytics/export/{format}...")

        # Test different export formats
        export_formats = ["json", "csv", "xlsx"]

        for export_format in export_formats:
            print(f"  Testing export format: {export_format}")

            # Optional export parameters
            params = {
                "evaluation_id": "test-evaluation-123",
                "include_details": True
            }

            response = requests.get(
                f"{BASE_URL}/api/rag-analytics/export/{export_format}",
                params=params,
                timeout=TIMEOUT
            )

            if response.status_code == 404:
                print(f"  ℹ️  Export {export_format} endpoint not implemented")
                if export_format == "json":  # Only skip if first format fails
                    pytest.skip("RAG export endpoints not implemented")
                continue

            # Should return data or 404 for no data
            assert response.status_code in [200, 404], f"Expected 200/404, got {response.status_code}"

            if response.status_code == 200:
                content_type = response.headers.get('content-type', '')
                print(f"  ✅ {export_format} export: {content_type}")

                # Validate content type
                if export_format == "json":
                    assert "application/json" in content_type, f"JSON export should return JSON content type"
                elif export_format == "csv":
                    assert "text/csv" in content_type or "application" in content_type, f"CSV export content type issue"
                elif export_format == "xlsx":
                    assert "spreadsheet" in content_type or "application" in content_type, f"Excel export content type issue"

        print("✅ Export format tests completed")


class TestRAGEvaluationDevAPI:
    """Test suite for RAG evaluation development API endpoints."""

    def test_run_evaluation_dev(self):
        """Test POST /api/rag-evaluation-dev/run-evaluation - Run configurable evaluation."""
        print("\n🧪 Testing POST /api/rag-evaluation-dev/run-evaluation...")

        evaluation_config = {
            "knowledge_base_id": "test-kb-123",
            "benchmark_file": "test_benchmark.json",
            "evaluation_name": f"Dev Evaluation {int(time.time())}",
            "config": {
                "chunk_size": 500,
                "top_k": 3,
                "search_type": "semantic"
            }
        }

        response = requests.post(
            f"{BASE_URL}/api/rag-evaluation-dev/run-evaluation",
            json=evaluation_config,
            timeout=LONG_TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  RAG evaluation dev endpoints not implemented yet, skipping test")
            pytest.skip("RAG evaluation dev endpoint not implemented")

        # May return 202 for async processing
        assert response.status_code in [200, 202], f"Expected 200/202, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Evaluation response should be a dict"

        # Check for evaluation tracking information
        if "evaluation_id" in data:
            self._test_evaluation_id = data["evaluation_id"]
            print(f"✅ Dev evaluation started: {self._test_evaluation_id}")
        elif "status" in data:
            print(f"✅ Dev evaluation status: {data['status']}")

    def test_get_evaluation_status(self):
        """Test GET /api/rag-evaluation-dev/status/{evaluation_id} - Get evaluation status."""
        print("\n🧪 Testing GET /api/rag-evaluation-dev/status/{evaluation_id}...")

        test_evaluation_id = getattr(self, '_test_evaluation_id', 'test-evaluation-123')
        response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/status/{test_evaluation_id}", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG evaluation status endpoint not implemented yet, skipping test")
            pytest.skip("RAG evaluation status endpoint not implemented")

        # Should return status or 404 for non-existent evaluation
        assert response.status_code in [200, 404], f"Expected 200/404, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Evaluation status should be a dict"

            expected_fields = ["status", "progress", "started_at", "evaluation_id"]
            found_fields = [field for field in expected_fields if field in data]
            print(f"✅ Evaluation status: {found_fields if found_fields else list(data.keys())}")
        else:
            print(f"ℹ️  Evaluation '{test_evaluation_id}' not found (expected)")

    def test_list_available_benchmarks(self):
        """Test GET /api/rag-evaluation-dev/benchmarks - List available benchmarks."""
        print("\n🧪 Testing GET /api/rag-evaluation-dev/benchmarks...")

        response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/benchmarks", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG benchmarks listing endpoint not implemented yet, skipping test")
            pytest.skip("RAG benchmarks endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, list), "Benchmarks should be a list"

        print(f"✅ Available benchmarks: {len(data)} benchmarks")

        if data:
            benchmark = data[0]
            if isinstance(benchmark, dict):
                expected_fields = ["name", "description", "question_count"]
                found_fields = [field for field in expected_fields if field in benchmark]
                print(f"  Sample benchmark fields: {found_fields}")

    def test_list_knowledge_bases(self):
        """Test GET /api/rag-evaluation-dev/knowledge-bases - List available knowledge bases."""
        print("\n🧪 Testing GET /api/rag-evaluation-dev/knowledge-bases...")

        response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/knowledge-bases", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG KB listing endpoint not implemented yet, skipping test")
            pytest.skip("RAG KB listing endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, list), "Knowledge bases should be a list"

        print(f"✅ Available knowledge bases: {len(data)} KBs")

        if data:
            kb = data[0]
            if isinstance(kb, dict):
                expected_fields = ["id", "name", "description"]
                found_fields = [field for field in expected_fields if field in kb]
                print(f"  Sample KB fields: {found_fields}")

    def test_run_parameter_sweep(self):
        """Test POST /api/rag-evaluation-dev/run-sweep - Run parameter sweep."""
        print("\n🧪 Testing POST /api/rag-evaluation-dev/run-sweep...")

        sweep_config = {
            "knowledge_base_id": "test-kb-123",
            "benchmark_file": "test_benchmark.json",
            "parameter_grid": {
                "chunk_size": [250, 500, 1000],
                "top_k": [3, 5, 10],
                "search_type": ["semantic", "hybrid"]
            }
        }

        response = requests.post(
            f"{BASE_URL}/api/rag-evaluation-dev/run-sweep",
            json=sweep_config,
            timeout=LONG_TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  RAG parameter sweep endpoint not implemented yet, skipping test")
            pytest.skip("RAG parameter sweep endpoint not implemented")

        assert response.status_code in [200, 202], f"Expected 200/202, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Sweep response should be a dict"

        if "sweep_id" in data:
            print(f"✅ Parameter sweep started: {data['sweep_id']}")
        elif "status" in data:
            print(f"✅ Sweep status: {data['status']}")

    def test_list_past_evaluations(self):
        """Test GET /api/rag-evaluation-dev/evaluations - List saved evaluations."""
        print("\n🧪 Testing GET /api/rag-evaluation-dev/evaluations...")

        # Optional filtering parameters
        params = {
            "limit": 20,
            "status": "completed"
        }

        response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/evaluations", params=params, timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  RAG evaluations listing endpoint not implemented yet, skipping test")
            pytest.skip("RAG evaluations listing endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, list), "Past evaluations should be a list"

        print(f"✅ Past evaluations: {len(data)} evaluations")

        if data:
            evaluation = data[0]
            if isinstance(evaluation, dict):
                expected_fields = ["id", "name", "status", "created_at", "score"]
                found_fields = [field for field in expected_fields if field in evaluation]
                print(f"  Sample evaluation fields: {found_fields}")

    def test_rag_dev_error_handling(self):
        """Test error handling for RAG evaluation dev endpoints."""
        print("\n🧪 Testing RAG evaluation dev error handling...")

        # Test invalid evaluation configuration
        invalid_config = {
            "knowledge_base_id": "",  # Empty required field
            "config": {
                "chunk_size": -1,  # Invalid chunk size
                "top_k": 0  # Invalid top_k
            }
        }

        response = requests.post(
            f"{BASE_URL}/api/rag-evaluation-dev/run-evaluation",
            json=invalid_config,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  RAG dev endpoints not implemented, skipping error handling test")
            pytest.skip("RAG dev endpoints not implemented")

        assert response.status_code in [400, 422], f"Expected 400/422 for invalid config, got {response.status_code}"

        # Test invalid sweep configuration
        invalid_sweep = {
            "parameter_grid": {}  # Empty parameter grid
        }

        response = requests.post(
            f"{BASE_URL}/api/rag-evaluation-dev/run-sweep",
            json=invalid_sweep,
            timeout=TIMEOUT
        )

        if response.status_code not in [404]:
            assert response.status_code in [400, 422], f"Expected 400/422 for invalid sweep config"

        print("✅ Error handling tests completed")

    @pytest.mark.slow
    def test_evaluation_lifecycle(self):
        """Test complete evaluation lifecycle."""
        print("\n🧪 Testing evaluation lifecycle...")

        # 1. List available resources
        benchmarks_response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/benchmarks", timeout=TIMEOUT)
        kbs_response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/knowledge-bases", timeout=TIMEOUT)

        if benchmarks_response.status_code == 404:
            print("ℹ️  RAG dev endpoints not implemented, skipping lifecycle test")
            pytest.skip("RAG dev endpoints not implemented")

        # 2. Check past evaluations
        evaluations_response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/evaluations", timeout=TIMEOUT)
        if evaluations_response.status_code == 200:
            past_evaluations = evaluations_response.json()
            print(f"  Past evaluations count: {len(past_evaluations)}")

        # 3. Check active evaluations
        active_response = requests.get(f"{BASE_URL}/api/rag-evaluation-dev/active-evaluations", timeout=TIMEOUT)
        if active_response.status_code == 200:
            active_evaluations = active_response.json()
            print(f"  Active evaluations count: {len(active_evaluations)}")

        print("✅ Evaluation lifecycle test completed")


if __name__ == "__main__":
    # Run the tests
    import pytest
    pytest.main([__file__, "-v", "--tb=short"])