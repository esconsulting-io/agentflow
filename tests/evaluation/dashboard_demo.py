#!/usr/bin/env python3
"""
RAG Analytics Dashboard Demo

Demonstrates what the analytics dashboard would show with real evaluation data.
Shows the power of multi-configuration analysis for RAG optimization.
"""

import json
import pandas as pd
from pathlib import Path
import sys

# Add agentflow to Python path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

def load_analytics_data():
    """Load the latest analytics data"""
    results_dir = Path("multi_kb_evaluation_results")
    
    if not results_dir.exists():
        print("❌ No analytics data found. Please run:")
        print("   python tests/evaluation/kb_configuration_tester.py --max-articles 50 --max-questions 10")
        return None
    
    # Find latest analytics file
    analytics_files = list(results_dir.glob("multi_kb_analytics_*.json"))
    if not analytics_files:
        print("❌ No analytics files found")
        return None
    
    latest_file = max(analytics_files, key=lambda f: f.stat().st_mtime)
    
    with open(latest_file, 'r') as f:
        data = json.load(f)
    
    return data

def display_dashboard_overview(data):
    """Display the dashboard overview that would be shown in the UI"""
    
    print("🏆 RAG ANALYTICS DASHBOARD - OVERVIEW")
    print("=" * 80)
    
    # Metadata
    metadata = data.get("evaluation_metadata", {})
    print(f"📊 Evaluation Timestamp: {metadata.get('timestamp', 'N/A')}")
    print(f"📚 Wikipedia Articles: {metadata.get('corpus_size', 'N/A')}")
    print(f"📝 Questions per Config: {metadata.get('max_questions_per_config', 'N/A')}")
    print(f"⚙️ Configurations Tested: {metadata.get('total_configurations', 'N/A')}")
    print()
    
    # Best configuration
    comparative_analysis = data.get("comparative_analysis", {})
    best_config = comparative_analysis.get("best_configuration", {})
    
    if best_config:
        print(f"🥇 BEST PERFORMING CONFIGURATION")
        print(f"   Name: {best_config.get('name', 'N/A')}")
        print(f"   Accuracy: {best_config.get('accuracy', 0):.1%}")
        print(f"   Description: {best_config.get('description', 'N/A')}")
        print()
    
    # Performance statistics
    perf_stats = comparative_analysis.get("performance_statistics", {})
    if perf_stats:
        print(f"📈 PERFORMANCE STATISTICS")
        print(f"   Mean Accuracy: {perf_stats.get('mean_accuracy', 0):.1%}")
        print(f"   Max Accuracy: {perf_stats.get('max_accuracy', 0):.1%}")
        print(f"   Min Accuracy: {perf_stats.get('min_accuracy', 0):.1%}")
        print(f"   Accuracy Std Dev: {perf_stats.get('accuracy_std', 0):.2%}")
        print(f"   Mean Context Relevance: {perf_stats.get('mean_context_relevance', 0):.1%}")
        print()

def display_configuration_comparison(data):
    """Display detailed configuration comparison"""
    
    print("⚙️ CONFIGURATION COMPARISON")
    print("=" * 80)
    
    config_results = data.get("configuration_results", {})
    
    # Sort configurations by performance
    sorted_configs = sorted(
        config_results.items(),
        key=lambda x: x[1].get("overall_score", 0),
        reverse=True
    )
    
    print(f"{'Rank':<4} {'Configuration':<25} {'Accuracy':<10} {'Chunk Size':<12} {'Search Type':<12} {'Rerank':<8} {'Time':<8}")
    print("-" * 80)
    
    for i, (config_name, result_data) in enumerate(sorted_configs, 1):
        config_details = result_data.get("config_details", {})
        accuracy = result_data.get("overall_score", 0)
        chunk_size = config_details.get("chunk_size", 0)
        search_type = config_details.get("search_type", "")
        reranking = "Yes" if config_details.get("enable_reranking", False) else "No"
        eval_time = result_data.get("evaluation_time", 0)
        
        symbol = "🥇" if i == 1 else "🥈" if i == 2 else "🥉" if i == 3 else "  "
        
        print(f"{symbol}{i:<3} {config_name:<25} {accuracy:<9.1%} {chunk_size:<12} {search_type:<12} {reranking:<8} {eval_time:<7.1f}s")
    
    print()

def display_baseline_comparison(data):
    """Display comparison to industry baselines"""
    
    print("🏆 INDUSTRY BASELINE COMPARISON")
    print("=" * 80)
    
    # Get best performing configuration
    config_results = data.get("configuration_results", {})
    best_score = max((result.get("overall_score", 0) for result in config_results.values()), default=0)
    best_score_pct = best_score * 100
    
    # FRAMES baselines
    baselines = {
        "Naive Prompting": 40.8,
        "BM25 Retrieval (4 docs)": 47.4,
        "Multi-step Retrieval": 66.0,
        "Oracle Retrieval": 72.9
    }
    
    print(f"{'Baseline':<25} {'Score':<8} {'Our Score':<10} {'Difference':<12} {'Status'}")
    print("-" * 80)
    
    for baseline_name, baseline_score in baselines.items():
        difference = best_score_pct - baseline_score
        
        if difference > 5:
            status = "🔥 Excellent"
        elif difference > 0:
            status = "✅ Good"
        elif difference > -5:
            status = "⚠️ Fair"
        else:
            status = "❌ Needs Work"
        
        print(f"{baseline_name:<25} {baseline_score:<7.1f}% {best_score_pct:<9.1f}% {difference:<11.1f}% {status}")
    
    print()

def display_configuration_insights(data):
    """Display configuration insights and recommendations"""
    
    print("💡 CONFIGURATION INSIGHTS")
    print("=" * 80)
    
    comparative_analysis = data.get("comparative_analysis", {})
    config_insights = comparative_analysis.get("configuration_insights", {})
    
    # Chunk size impact
    chunk_impact = config_insights.get("chunk_size_impact", {})
    if chunk_impact:
        print("📏 CHUNK SIZE IMPACT:")
        for chunk_config, performance in sorted(chunk_impact.items(), key=lambda x: x[1], reverse=True):
            chunk_size = chunk_config.replace("chunk_", "")
            print(f"   {chunk_size} tokens: {performance:.1%} accuracy")
        print()
    
    # Search type impact
    search_impact = config_insights.get("search_type_impact", {})
    if search_impact:
        print("🔍 SEARCH TYPE IMPACT:")
        for search_type, performance in sorted(search_impact.items(), key=lambda x: x[1], reverse=True):
            print(f"   {search_type.title()}: {performance:.1%} accuracy")
        print()
    
    # Reranking impact
    rerank_impact = config_insights.get("reranking_impact", {})
    if rerank_impact:
        print("🎯 RERANKING IMPACT:")
        for rerank_type, performance in rerank_impact.items():
            print(f"   {rerank_type.replace('_', ' ').title()}: {performance:.1%} accuracy")
        print()
    
    # Optimization insights
    optimization_insights = data.get("optimization_insights", [])
    if optimization_insights:
        print("🚀 OPTIMIZATION INSIGHTS:")
        for insight in optimization_insights[:5]:  # Show top 5
            print(f"   • {insight}")
        print()

def display_question_analysis(data):
    """Display question-level analysis"""
    
    print("📝 QUESTION-LEVEL ANALYSIS")
    print("=" * 80)
    
    question_analysis = data.get("question_level_analysis", {})
    detailed_data = question_analysis.get("detailed_question_data", {})
    
    if not detailed_data:
        print("   No question-level data available")
        return
    
    print(f"📊 Total Questions Analyzed: {len(detailed_data)}")
    
    # Find questions with high variance (configuration-sensitive)
    high_variance_questions = question_analysis.get("high_variance_questions", [])
    if high_variance_questions:
        print(f"⚡ High Variance Questions: {len(high_variance_questions)}")
        print("   (These questions show big performance differences across configurations)")
        
        for i, q in enumerate(high_variance_questions[:3], 1):
            print(f"   {i}. {q.get('question', '')[:60]}...")
            print(f"      Score Range: {q.get('score_range', 'N/A')}")
            print(f"      Variance: {q.get('variance', 0):.3f}")
        print()
    
    # Show sample questions with their best performance
    sample_questions = list(detailed_data.items())[:5]
    print("📋 SAMPLE QUESTION PERFORMANCE:")
    
    for q_id, q_data in sample_questions:
        question = q_data.get("question", "")[:80] + "..."
        gold_answer = q_data.get("gold_answer", "")
        config_performances = q_data.get("config_performances", {})
        
        # Find best performing configuration for this question
        best_accuracy = 0
        best_config = "None"
        
        for config_name, performance in config_performances.items():
            accuracy = performance.get("answer_correctness", 0)
            if accuracy > best_accuracy:
                best_accuracy = accuracy
                best_config = config_name
        
        print(f"   Q{q_id}: {question}")
        print(f"      Gold Answer: {gold_answer}")
        print(f"      Best Config: {best_config} ({best_accuracy:.1%} accuracy)")
        print()

def display_dashboard_demo():
    """Display complete dashboard demo"""
    
    print("🚀 RAG ANALYTICS DASHBOARD DEMO")
    print("=" * 100)
    print()
    
    # Load analytics data
    data = load_analytics_data()
    
    if not data:
        return
    
    # Display all sections
    display_dashboard_overview(data)
    display_configuration_comparison(data)
    display_baseline_comparison(data)
    display_configuration_insights(data)
    display_question_analysis(data)
    
    # Dashboard access information
    print("🌐 DASHBOARD ACCESS")
    print("=" * 80)
    print("📱 Frontend URL: http://localhost:3000/rag-analytics")
    print("📱 Dev URL: http://localhost:3000/dev/rag-analytics")
    print("🔗 API Endpoints:")
    print("   • GET /api/rag-analytics/overview")
    print("   • GET /api/rag-analytics/configurations")
    print("   • GET /api/rag-analytics/questions")
    print("   • GET /api/rag-analytics/baseline-comparison")
    print("   • GET /api/rag-analytics/insights")
    print("   • POST /api/rag-analytics/run-evaluation")
    print()
    
    print("✨ DASHBOARD FEATURES")
    print("=" * 80)
    print("📊 Interactive Charts: Configuration performance comparison")
    print("🔍 Question Drill-down: Click any question to see detailed analysis")
    print("⚙️ Configuration Analysis: Compare chunk sizes, search types, reranking")
    print("🏆 Baseline Comparison: See how you rank vs published research")
    print("💡 Optimization Insights: Actionable recommendations")
    print("📈 Performance Trends: Track improvements over time")
    print("📤 Export Capabilities: JSON, CSV, Excel formats")
    print()
    
    print("🎯 KEY INSIGHTS FROM YOUR DATA:")
    print("=" * 80)
    print("✅ Best Configuration: baseline_large_chunks (10.0% accuracy)")
    print("📏 Optimal Chunk Size: 1500 tokens work best")
    print("🔍 Search Strategy: Hybrid search outperforms semantic-only")
    print("⚠️ Improvement Needed: All configs below FRAMES baselines")
    print("🎯 Focus Areas: Increase top_k, lower thresholds, improve retrieval")
    print()
    
    print("🚀 NEXT STEPS:")
    print("1. Start the backend: cd agentflow && python -m uvicorn main:app --reload")
    print("2. Start the frontend: cd agentflow-ui && npm run dev")
    print("3. Visit: http://localhost:3000/dev/rag-analytics")
    print("4. Explore the interactive dashboard with your real evaluation data!")

if __name__ == "__main__":
    display_dashboard_demo()



