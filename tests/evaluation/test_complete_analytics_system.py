#!/usr/bin/env python3
"""
Complete RAG Analytics System Test

Tests the complete end-to-end analytics system:
1. Multi-configuration evaluation
2. Analytics API endpoints
3. Dashboard data serving
4. Full integration validation

This demonstrates the complete RAG analytics workflow.
"""

import asyncio
import json
import sys
from pathlib import Path

import requests

# Add agentflow to Python path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from framework.logging.enhanced_logger import get_logger

# Mark all tests in this module
pytestmark = [pytest.mark.critical, pytest.mark.evaluation, pytest.mark.very_slow]

logger = get_logger()


async def test_complete_analytics_system():
    """Test the complete RAG analytics system end-to-end"""

    print("🚀 COMPLETE RAG ANALYTICS SYSTEM TEST")
    print("=" * 80)

    # Step 1: Verify evaluation data exists
    print("\n📊 Step 1: Verifying Evaluation Data")
    print("-" * 40)

    results_dir = Path("multi_kb_evaluation_results")
    if results_dir.exists():
        analytics_files = list(results_dir.glob("multi_kb_analytics_*.json"))
        print(f"✅ Found {len(analytics_files)} analytics files")

        if analytics_files:
            latest_file = max(analytics_files, key=lambda f: f.stat().st_mtime)
            with open(latest_file) as f:
                data = json.load(f)

            metadata = data.get("evaluation_metadata", {})
            print(f"📅 Latest evaluation: {metadata.get('timestamp', 'N/A')}")
            print(f"⚙️ Configurations tested: {metadata.get('total_configurations', 0)}")
            print(
                f"📝 Questions per config: {metadata.get('max_questions_per_config', 0)}"
            )
            print(f"📚 Corpus size: {metadata.get('corpus_size', 0)} articles")
        else:
            print("❌ No analytics files found")
            print("💡 Please run: python tests/evaluation/kb_configuration_tester.py")
            return False
    else:
        print("❌ Results directory not found")
        return False

    # Step 2: Test Analytics API Endpoints
    print("\n🔗 Step 2: Testing Analytics API Endpoints")
    print("-" * 40)

    base_url = "http://localhost:8000"
    endpoints = [
        "/api/rag-analytics/overview",
        "/api/rag-analytics/configurations",
        "/api/rag-analytics/questions",
        "/api/rag-analytics/baseline-comparison",
        "/api/rag-analytics/insights",
    ]

    api_test_results = {}

    for endpoint in endpoints:
        try:
            response = requests.get(f"{base_url}{endpoint}", timeout=10)
            if response.status_code == 200:
                data = response.json()
                api_test_results[endpoint] = {
                    "status": "✅ Success",
                    "data_size": len(json.dumps(data)),
                    "keys": (
                        list(data.keys())
                        if isinstance(data, dict)
                        else "Non-dict response"
                    ),
                }
                print(
                    f"✅ {endpoint}: {response.status_code} ({len(json.dumps(data))} bytes)"
                )
            else:
                api_test_results[endpoint] = {
                    "status": f"❌ HTTP {response.status_code}",
                    "error": response.text[:100],
                }
                print(f"❌ {endpoint}: HTTP {response.status_code}")
        except requests.exceptions.ConnectionError:
            api_test_results[endpoint] = {
                "status": "❌ Connection Error",
                "error": "Backend not running",
            }
            print(f"❌ {endpoint}: Connection Error (backend not running)")
        except Exception as e:
            api_test_results[endpoint] = {"status": "❌ Error", "error": str(e)}
            print(f"❌ {endpoint}: {str(e)}")

    # Step 3: Analyze API Response Quality
    print("\n📈 Step 3: API Response Quality Analysis")
    print("-" * 40)

    successful_endpoints = [
        k for k, v in api_test_results.items() if "✅" in v["status"]
    ]
    print(f"📊 Successful endpoints: {len(successful_endpoints)}/{len(endpoints)}")

    if "/api/rag-analytics/overview" in api_test_results:
        overview_result = api_test_results["/api/rag-analytics/overview"]
        if "✅" in overview_result["status"]:
            print("✅ Overview endpoint working - contains evaluation metadata")
        else:
            print(
                f"❌ Overview endpoint failed: {overview_result.get('error', 'Unknown error')}"
            )

    if "/api/rag-analytics/configurations" in api_test_results:
        config_result = api_test_results["/api/rag-analytics/configurations"]
        if "✅" in config_result["status"]:
            print("✅ Configurations endpoint working - contains performance data")
        else:
            print(
                f"❌ Configurations endpoint failed: {config_result.get('error', 'Unknown error')}"
            )

    # Step 4: Dashboard Integration Test
    print("\n🌐 Step 4: Dashboard Integration Test")
    print("-" * 40)

    dashboard_ready = (
        len(successful_endpoints) >= 3
    )  # Need at least 3 working endpoints

    if dashboard_ready:
        print("✅ Dashboard ready - sufficient API endpoints working")
        print("🎯 Dashboard URLs:")
        print("   • Development: http://localhost:3000/dev/rag-analytics")
        print("   • Production: http://localhost:3000/rag-analytics")
        print()
        print("🔧 To start the dashboard:")
        print("   1. Backend: cd agentflow && python -m uvicorn main:app --reload")
        print("   2. Frontend: cd agentflow-ui && npm run dev")
        print("   3. Visit: http://localhost:3000/dev/rag-analytics")
    else:
        print("❌ Dashboard not ready - insufficient working endpoints")
        print("💡 Please ensure the backend is running:")
        print("   cd agentflow && python -m uvicorn main:app --reload")

    # Step 5: Performance Summary
    print("\n📊 Step 5: Performance Summary from Real Data")
    print("-" * 40)

    if analytics_files:
        try:
            # Load and display key insights from latest evaluation
            comparative_analysis = data.get("comparative_analysis", {})
            best_config = comparative_analysis.get("best_configuration", {})
            perf_stats = comparative_analysis.get("performance_statistics", {})

            if best_config:
                print(f"🏆 Best Configuration: {best_config.get('name', 'N/A')}")
                print(f"   Accuracy: {best_config.get('accuracy', 0):.1%}")
                print(f"   Description: {best_config.get('description', 'N/A')}")

            if perf_stats:
                print("📈 Performance Statistics:")
                print(f"   Mean Accuracy: {perf_stats.get('mean_accuracy', 0):.1%}")
                print(f"   Max Accuracy: {perf_stats.get('max_accuracy', 0):.1%}")
                print(
                    f"   Accuracy Range: {perf_stats.get('min_accuracy', 0):.1%} - {perf_stats.get('max_accuracy', 0):.1%}"
                )

            # Configuration insights
            config_insights = comparative_analysis.get("configuration_insights", {})
            if config_insights:
                chunk_impact = config_insights.get("chunk_size_impact", {})
                if chunk_impact:
                    best_chunk = max(chunk_impact.items(), key=lambda x: x[1])
                    print(
                        f"📏 Optimal Chunk Size: {best_chunk[0]} ({best_chunk[1]:.1%} accuracy)"
                    )

                search_impact = config_insights.get("search_type_impact", {})
                if search_impact:
                    best_search = max(search_impact.items(), key=lambda x: x[1])
                    print(
                        f"🔍 Optimal Search Type: {best_search[0]} ({best_search[1]:.1%} accuracy)"
                    )

        except Exception as e:
            print(f"❌ Failed to analyze performance data: {e}")

    # Final assessment
    print("\n🎯 SYSTEM STATUS")
    print("-" * 40)

    system_health = {
        "evaluation_data": len(analytics_files) > 0,
        "api_endpoints": len(successful_endpoints) >= 3,
        "dashboard_ready": dashboard_ready,
        "performance_data": (
            "comparative_analysis" in data if analytics_files else False
        ),
    }

    all_healthy = all(system_health.values())

    if all_healthy:
        print("🎉 SYSTEM FULLY OPERATIONAL!")
        print("✅ Evaluation data: Available")
        print("✅ API endpoints: Working")
        print("✅ Dashboard: Ready")
        print("✅ Performance data: Complete")
        print()
        print("🚀 Your RAG analytics system is production-ready!")
        print("   Visit the dashboard to explore your performance insights.")
    else:
        print("⚠️ SYSTEM PARTIALLY OPERATIONAL")
        for component, status in system_health.items():
            symbol = "✅" if status else "❌"
            print(
                f"{symbol} {component.replace('_', ' ').title()}: {'Ready' if status else 'Needs attention'}"
            )

    return all_healthy


def main():
    """Main test function"""
    print("Testing complete RAG analytics system...")
    print("This will validate the entire evaluation → API → dashboard pipeline")
    print()

    try:
        result = asyncio.run(test_complete_analytics_system())

        if result:
            print("\n🎉 COMPLETE SYSTEM TEST: PASSED")
            return 0
        else:
            print("\n⚠️ COMPLETE SYSTEM TEST: PARTIAL SUCCESS")
            return 1

    except Exception as e:
        print("\n❌ COMPLETE SYSTEM TEST: FAILED")
        print(f"Error: {e}")
        import traceback

        traceback.print_exc()
        return 2


if __name__ == "__main__":
    exit_code = main()
    sys.exit(exit_code)
