"""
RAG Analytics API Endpoints

Provides API endpoints for the RAG evaluation analytics dashboard.
Serves evaluation results, configuration comparisons, and detailed insights.
"""

import json
from datetime import datetime
from pathlib import Path as FilePath

import pandas as pd
from fastapi import APIRouter, HTTPException, Path, Query

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

router = APIRouter(prefix="/api/rag-analytics", tags=["RAG Analytics"])

# Data storage paths
EVALUATION_RESULTS_DIR = FilePath("multi_kb_evaluation_results")
FRAMES_RESULTS_DIR = FilePath("filtered_frames_results")


@router.get("/overview")
async def get_evaluation_overview():
    """
    Get overview of all RAG evaluation results

    Returns:
        Overview statistics and available evaluations
    """
    try:
        overview_data = {
            "available_evaluations": [],
            "latest_evaluation": None,
            "total_configurations": 0,
            "total_questions_evaluated": 0,
            "evaluation_summary": {},
        }

        # Find available evaluation files
        if EVALUATION_RESULTS_DIR.exists():
            analytics_files = list(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json")
            )

            for analytics_file in sorted(analytics_files, reverse=True):
                try:
                    with open(analytics_file) as f:
                        data = json.load(f)

                    metadata = data.get("evaluation_metadata", {})
                    evaluation_info = {
                        "filename": analytics_file.name,
                        "timestamp": metadata.get("timestamp"),
                        "total_configurations": metadata.get("total_configurations", 0),
                        "corpus_size": metadata.get("corpus_size", 0),
                        "max_questions": metadata.get("max_questions_per_config", 0),
                        "created_date": analytics_file.stat().st_mtime,
                    }

                    overview_data["available_evaluations"].append(evaluation_info)

                    # Set latest evaluation
                    if overview_data["latest_evaluation"] is None:
                        overview_data["latest_evaluation"] = evaluation_info
                        overview_data["total_configurations"] = evaluation_info[
                            "total_configurations"
                        ]
                        overview_data["total_questions_evaluated"] = evaluation_info[
                            "max_questions"
                        ]

                        # Get summary from latest evaluation
                        comparative_analysis = data.get("comparative_analysis", {})
                        if "best_configuration" in comparative_analysis:
                            overview_data["evaluation_summary"] = {
                                "best_config": comparative_analysis[
                                    "best_configuration"
                                ],
                                "performance_stats": comparative_analysis.get(
                                    "performance_statistics", {}
                                ),
                                "optimization_insights": data.get(
                                    "optimization_insights", []
                                )[:5],
                            }

                except Exception as e:
                    logger.warning(f"Failed to parse {analytics_file}: {e}")
                    continue

        return overview_data

    except Exception as e:
        logger.error(f"Failed to get evaluation overview: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/configurations")
async def get_configuration_comparison(evaluation_file: str | None = None):
    """
    Get detailed comparison of KB configurations

    Args:
        evaluation_file: Specific evaluation file to load (optional, uses latest if not provided)
    """
    try:
        # Find the evaluation file to use
        if evaluation_file:
            analytics_file = EVALUATION_RESULTS_DIR / evaluation_file
        else:
            # Use latest file
            analytics_files = list(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json")
            )
            if not analytics_files:
                raise HTTPException(
                    status_code=404, detail="No evaluation results found"
                )
            analytics_file = max(analytics_files, key=lambda f: f.stat().st_mtime)

        if not analytics_file.exists():
            raise HTTPException(status_code=404, detail="Evaluation file not found")

        # Load evaluation data
        with open(analytics_file) as f:
            data = json.load(f)

        # Extract configuration comparison data
        config_results = data.get("configuration_results", {})
        comparative_analysis = data.get("comparative_analysis", {})

        # Prepare data for dashboard
        configurations = []
        for config_name, result_data in config_results.items():
            config_details = result_data.get("config_details", {})

            config_info = {
                "name": config_name,
                "description": config_details.get("description", ""),
                "settings": {
                    "chunk_size": config_details.get("chunk_size", 0),
                    "chunk_overlap": config_details.get("chunk_overlap", 0),
                    "vector_db_type": config_details.get("vector_db_type", ""),
                    "search_type": config_details.get("search_type", ""),
                    "similarity_threshold": config_details.get(
                        "similarity_threshold", 0
                    ),
                    "enable_reranking": config_details.get("enable_reranking", False),
                    "enable_query_rewriting": config_details.get(
                        "enable_query_rewriting", False
                    ),
                },
                "performance": {
                    "overall_accuracy": result_data.get("overall_score", 0),
                    "context_relevance": result_data.get("context_relevance_score", 0),
                    "generation_quality": result_data.get("generation_quality", 0),
                    "retrieval_precision": result_data.get("retrieval_precision", 0),
                },
                "timing": {
                    "kb_creation_time": result_data.get("kb_creation_time", 0),
                    "evaluation_time": result_data.get("evaluation_time", 0),
                },
                "insights": {
                    "best_reasoning_types": result_data.get(
                        "best_performing_reasoning_types", []
                    ),
                    "worst_reasoning_types": result_data.get(
                        "worst_performing_reasoning_types", []
                    ),
                    "recommendations": result_data.get(
                        "improvement_recommendations", []
                    ),
                },
            }

            configurations.append(config_info)

        # Sort by performance
        configurations.sort(
            key=lambda x: x["performance"]["overall_accuracy"], reverse=True
        )

        response_data = {
            "configurations": configurations,
            "comparative_analysis": comparative_analysis,
            "evaluation_metadata": data.get("evaluation_metadata", {}),
            "baseline_comparisons": {
                "frames_naive_prompting": 40.8,
                "frames_bm25_retrieval": 47.4,
                "frames_multi_step": 66.0,
                "frames_oracle": 72.9,
            },
        }

        return response_data

    except Exception as e:
        logger.error(f"Failed to get configuration comparison: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/questions")
async def get_question_analysis(
    evaluation_file: str | None = None,
    config_name: str | None = None,
    reasoning_type: str | None = None,
    min_accuracy: float | None = None,
    max_accuracy: float | None = None,
):
    """
    Get detailed question-level analysis with filtering options

    Args:
        evaluation_file: Specific evaluation file (optional)
        config_name: Filter by configuration name (optional)
        reasoning_type: Filter by reasoning type (optional)
        min_accuracy: Minimum accuracy threshold (optional)
        max_accuracy: Maximum accuracy threshold (optional)
    """
    try:
        # Load evaluation data
        if evaluation_file:
            analytics_file = EVALUATION_RESULTS_DIR / evaluation_file
        else:
            analytics_files = list(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json")
            )
            if not analytics_files:
                raise HTTPException(
                    status_code=404, detail="No evaluation results found"
                )
            analytics_file = max(analytics_files, key=lambda f: f.stat().st_mtime)

        with open(analytics_file) as f:
            data = json.load(f)

        # Extract question-level data
        question_analysis = data.get("question_level_analysis", {}).get(
            "detailed_question_data", {}
        )

        # Filter and format questions
        filtered_questions = []

        for question_id, question_data in question_analysis.items():
            question_info = {
                "id": question_id,
                "question": question_data.get("question", ""),
                "gold_answer": question_data.get("gold_answer", ""),
                "reasoning_types": question_data.get("reasoning_types", []),
                "wiki_links": question_data.get("wiki_links", []),
                "config_performances": question_data.get("config_performances", {}),
            }

            # Apply filters
            if config_name and config_name not in question_info["config_performances"]:
                continue

            if reasoning_type:
                if not any(
                    reasoning_type.lower() in rt.lower()
                    for rt in question_info["reasoning_types"]
                ):
                    continue

            # Calculate metrics for filtering
            if question_info["config_performances"]:
                if config_name:
                    # Filter by specific config
                    config_perf = question_info["config_performances"].get(
                        config_name, {}
                    )
                    accuracy = config_perf.get("answer_correctness", 0)
                else:
                    # Use best performance across all configs
                    accuracies = [
                        perf.get("answer_correctness", 0)
                        for perf in question_info["config_performances"].values()
                    ]
                    accuracy = max(accuracies) if accuracies else 0

                if min_accuracy is not None and accuracy < min_accuracy:
                    continue
                if max_accuracy is not None and accuracy > max_accuracy:
                    continue

            filtered_questions.append(question_info)

        # Sort by performance (best first)
        def get_best_accuracy(q):
            if q["config_performances"]:
                return max(
                    perf.get("answer_correctness", 0)
                    for perf in q["config_performances"].values()
                )
            return 0

        filtered_questions.sort(key=get_best_accuracy, reverse=True)

        return {
            "questions": filtered_questions,
            "total_questions": len(question_analysis),
            "filtered_questions": len(filtered_questions),
            "filters_applied": {
                "config_name": config_name,
                "reasoning_type": reasoning_type,
                "min_accuracy": min_accuracy,
                "max_accuracy": max_accuracy,
            },
        }

    except Exception as e:
        logger.error(f"Failed to get question analysis: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/question/{question_id}")
async def get_question_detail(question_id: str, evaluation_file: str | None = None):
    """
    Get detailed analysis for a specific question across all configurations
    """
    try:
        # Load evaluation data
        if evaluation_file:
            analytics_file = EVALUATION_RESULTS_DIR / evaluation_file
        else:
            analytics_files = list(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json")
            )
            if not analytics_files:
                raise HTTPException(
                    status_code=404, detail="No evaluation results found"
                )
            analytics_file = max(analytics_files, key=lambda f: f.stat().st_mtime)

        with open(analytics_file) as f:
            data = json.load(f)

        # Find the specific question
        question_analysis = data.get("question_level_analysis", {}).get(
            "detailed_question_data", {}
        )

        if question_id not in question_analysis:
            raise HTTPException(
                status_code=404, detail=f"Question {question_id} not found"
            )

        question_data = question_analysis[question_id]

        # Enhance with additional analysis
        config_performances = question_data.get("config_performances", {})

        # Calculate statistics across configurations
        if config_performances:
            accuracies = [
                perf.get("answer_correctness", 0)
                for perf in config_performances.values()
            ]
            relevances = [
                perf.get("context_relevance", 0)
                for perf in config_performances.values()
            ]

            stats = {
                "best_accuracy": max(accuracies),
                "worst_accuracy": min(accuracies),
                "avg_accuracy": sum(accuracies) / len(accuracies),
                "accuracy_variance": sum(
                    (x - sum(accuracies) / len(accuracies)) ** 2 for x in accuracies
                )
                / len(accuracies),
                "best_context_relevance": max(relevances),
                "avg_context_relevance": sum(relevances) / len(relevances),
                "configs_with_correct_answer": sum(
                    1
                    for perf in config_performances.values()
                    if perf.get("answer_correctness", 0) > 0.7
                ),
                "configs_with_good_retrieval": sum(
                    1
                    for perf in config_performances.values()
                    if perf.get("retrieved_chunks", 0) > 0
                ),
            }
        else:
            stats = {}

        # Find best and worst performing configurations
        best_config = None
        worst_config = None

        if config_performances:
            best_config = max(
                config_performances.items(),
                key=lambda x: x[1].get("answer_correctness", 0),
            )
            worst_config = min(
                config_performances.items(),
                key=lambda x: x[1].get("answer_correctness", 0),
            )

        return {
            "question_id": question_id,
            "question": question_data.get("question", ""),
            "gold_answer": question_data.get("gold_answer", ""),
            "reasoning_types": question_data.get("reasoning_types", []),
            "wiki_links": question_data.get("wiki_links", []),
            "config_performances": config_performances,
            "statistics": stats,
            "best_config": (
                {"name": best_config[0], "performance": best_config[1]}
                if best_config
                else None
            ),
            "worst_config": (
                {"name": worst_config[0], "performance": worst_config[1]}
                if worst_config
                else None
            ),
            "analysis": {
                "difficulty_level": (
                    "high"
                    if stats.get("best_accuracy", 0) < 0.3
                    else "medium" if stats.get("best_accuracy", 0) < 0.7 else "low"
                ),
                "configuration_sensitivity": (
                    "high"
                    if stats.get("accuracy_variance", 0) > 0.1
                    else "medium" if stats.get("accuracy_variance", 0) > 0.05 else "low"
                ),
                "retrieval_success_rate": (
                    stats.get("configs_with_good_retrieval", 0)
                    / len(config_performances)
                    if config_performances
                    else 0
                ),
            },
        }

    except Exception as e:
        logger.error(f"Failed to get question detail: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/performance-trends")
async def get_performance_trends():
    """
    Get performance trends across different evaluations over time
    """
    try:
        trends_data = {
            "accuracy_trend": [],
            "context_relevance_trend": [],
            "configuration_popularity": {},
            "improvement_over_time": [],
        }

        # Find all evaluation files sorted by date
        if EVALUATION_RESULTS_DIR.exists():
            analytics_files = sorted(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json"),
                key=lambda f: f.stat().st_mtime,
            )

            for analytics_file in analytics_files:
                try:
                    with open(analytics_file) as f:
                        data = json.load(f)

                    metadata = data.get("evaluation_metadata", {})
                    comparative_analysis = data.get("comparative_analysis", {})

                    timestamp = metadata.get("timestamp", "")
                    best_config = comparative_analysis.get("best_configuration", {})

                    if best_config:
                        trends_data["accuracy_trend"].append(
                            {
                                "timestamp": timestamp,
                                "accuracy": best_config.get("accuracy", 0),
                                "config_name": best_config.get("name", ""),
                            }
                        )

                    # Track configuration usage
                    config_results = data.get("configuration_results", {})
                    for config_name in config_results.keys():
                        if config_name not in trends_data["configuration_popularity"]:
                            trends_data["configuration_popularity"][config_name] = 0
                        trends_data["configuration_popularity"][config_name] += 1

                except Exception as e:
                    logger.warning(f"Failed to parse trends from {analytics_file}: {e}")
                    continue

        return trends_data

    except Exception as e:
        logger.error(f"Failed to get performance trends: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/baseline-comparison")
async def get_baseline_comparison(evaluation_file: str | None = None):
    """
    Get detailed comparison against industry baselines
    """
    try:
        # Load latest evaluation
        if evaluation_file:
            analytics_file = EVALUATION_RESULTS_DIR / evaluation_file
        else:
            analytics_files = list(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json")
            )
            if not analytics_files:
                raise HTTPException(
                    status_code=404, detail="No evaluation results found"
                )
            analytics_file = max(analytics_files, key=lambda f: f.stat().st_mtime)

        with open(analytics_file) as f:
            data = json.load(f)

        # Extract baseline comparison data
        config_results = data.get("configuration_results", {})

        # FRAMES baselines
        frames_baselines = {
            "naive_prompting": {
                "score": 40.8,
                "description": "Direct prompting without retrieval",
            },
            "bm25_retrieval": {
                "score": 47.4,
                "description": "BM25 keyword retrieval (4 docs)",
            },
            "multi_step_retrieval": {
                "score": 66.0,
                "description": "Multi-step retrieval and reasoning",
            },
            "oracle_retrieval": {
                "score": 72.9,
                "description": "Perfect retrieval (upper bound)",
            },
        }

        # Get our best performance
        our_best_score = 0
        our_best_config = None

        for config_name, result_data in config_results.items():
            score = result_data.get("overall_score", 0) * 100  # Convert to percentage
            if score > our_best_score:
                our_best_score = score
                our_best_config = config_name

        # Create comparison data
        comparison_data = {
            "our_best_performance": {
                "score": our_best_score,
                "config_name": our_best_config,
                "description": f"Best performing configuration: {our_best_config}",
            },
            "baseline_comparisons": [],
            "performance_ranking": [],
            "improvement_opportunities": [],
        }

        # Compare to each baseline
        for baseline_name, baseline_data in frames_baselines.items():
            baseline_score = baseline_data["score"]
            difference = our_best_score - baseline_score

            comparison = {
                "baseline_name": baseline_name,
                "baseline_score": baseline_score,
                "our_score": our_best_score,
                "difference": difference,
                "percentage_improvement": (
                    (difference / baseline_score * 100) if baseline_score > 0 else 0
                ),
                "performance_level": (
                    "excellent"
                    if difference > 10
                    else "good" if difference > 0 else "needs_improvement"
                ),
                "description": baseline_data["description"],
            }

            comparison_data["baseline_comparisons"].append(comparison)

        # Create performance ranking
        all_systems = [
            {"name": "Oracle Retrieval", "score": 72.9, "type": "baseline"},
            {"name": "Multi-step Retrieval", "score": 66.0, "type": "baseline"},
            {
                "name": f"Our System ({our_best_config})",
                "score": our_best_score,
                "type": "ours",
            },
            {"name": "BM25 Retrieval", "score": 47.4, "type": "baseline"},
            {"name": "Naive Prompting", "score": 40.8, "type": "baseline"},
        ]

        all_systems.sort(key=lambda x: x["score"], reverse=True)
        comparison_data["performance_ranking"] = all_systems

        # Generate improvement opportunities
        if our_best_score < 66.0:
            comparison_data["improvement_opportunities"].append(
                {
                    "opportunity": "Reach multi-step retrieval performance",
                    "target_score": 66.0,
                    "improvement_needed": 66.0 - our_best_score,
                    "priority": "high",
                }
            )

        if our_best_score < 47.4:
            comparison_data["improvement_opportunities"].append(
                {
                    "opportunity": "Surpass BM25 baseline",
                    "target_score": 47.4,
                    "improvement_needed": 47.4 - our_best_score,
                    "priority": "critical",
                }
            )

        return comparison_data

    except Exception as e:
        logger.error(f"Failed to get baseline comparison: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/insights")
async def get_optimization_insights(evaluation_file: str | None = None):
    """
    Get optimization insights and recommendations
    """
    try:
        # Load evaluation data
        if evaluation_file:
            analytics_file = EVALUATION_RESULTS_DIR / evaluation_file
        else:
            analytics_files = list(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json")
            )
            if not analytics_files:
                raise HTTPException(
                    status_code=404, detail="No evaluation results found"
                )
            analytics_file = max(analytics_files, key=lambda f: f.stat().st_mtime)

        with open(analytics_file) as f:
            data = json.load(f)

        # Extract insights
        optimization_insights = data.get("optimization_insights", [])
        comparative_analysis = data.get("comparative_analysis", {})

        # Generate actionable recommendations
        recommendations = []

        # Analyze configuration impact
        config_insights = comparative_analysis.get("configuration_insights", {})

        if "chunk_size_impact" in config_insights:
            chunk_impact = config_insights["chunk_size_impact"]
            best_chunk_size = max(chunk_impact.items(), key=lambda x: x[1])
            recommendations.append(
                {
                    "category": "Chunking Strategy",
                    "recommendation": f"Use {best_chunk_size[0]} for optimal performance",
                    "impact": "medium",
                    "rationale": f"Achieved {best_chunk_size[1]:.1%} accuracy vs others",
                }
            )

        if "search_type_impact" in config_insights:
            search_impact = config_insights["search_type_impact"]
            best_search_type = max(search_impact.items(), key=lambda x: x[1])
            recommendations.append(
                {
                    "category": "Search Strategy",
                    "recommendation": f"Use {best_search_type[0]} search for best results",
                    "impact": "high",
                    "rationale": f"Achieved {best_search_type[1]:.1%} accuracy",
                }
            )

        if "reranking_impact" in config_insights:
            rerank_impact = config_insights["reranking_impact"]
            if (
                "with_reranking" in rerank_impact
                and "without_reranking" in rerank_impact
            ):
                with_rerank = rerank_impact["with_reranking"]
                without_rerank = rerank_impact["without_reranking"]
                if with_rerank > without_rerank:
                    improvement = (with_rerank - without_rerank) / without_rerank * 100
                    recommendations.append(
                        {
                            "category": "Result Quality",
                            "recommendation": "Enable reranking for better results",
                            "impact": "medium",
                            "rationale": f"Reranking improves accuracy by {improvement:.1f}%",
                        }
                    )

        return {
            "optimization_insights": optimization_insights,
            "actionable_recommendations": recommendations,
            "configuration_insights": config_insights,
            "summary": {
                "total_insights": len(optimization_insights),
                "total_recommendations": len(recommendations),
                "evaluation_timestamp": data.get("evaluation_metadata", {}).get(
                    "timestamp"
                ),
                "configurations_tested": len(data.get("configuration_results", {})),
            },
        }

    except Exception as e:
        logger.error(f"Failed to get optimization insights: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/run-evaluation")
async def trigger_new_evaluation(
    max_articles: int = Query(100, description="Maximum Wikipedia articles to use"),
    max_questions: int = Query(20, description="Maximum questions per configuration"),
    configurations_to_test: list[str] | None = Query(
        None, description="Specific configurations to test"
    ),
):
    """
    Trigger a new multi-configuration evaluation
    """
    try:
        logger.info("🚀 Starting new multi-configuration evaluation")

        # Import the tester
        from tests.evaluation.kb_configuration_tester import MultiKBConfigurationTester

        # Initialize tester
        tester = MultiKBConfigurationTester(
            max_articles=max_articles, max_questions=max_questions
        )

        # Run evaluation (this will take some time)
        results = await tester.run_all_configurations()

        # Return summary of what was started
        return {
            "status": "completed",
            "message": f"Evaluation completed with {len(results)} configurations",
            "configurations_tested": list(results.keys()),
            "results_available": True,
            "timestamp": datetime.now().isoformat(),
        }

    except Exception as e:
        logger.error(f"Failed to run evaluation: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/export/{format}")
async def export_evaluation_data(
    format: str = Path(..., description="Export format: json, csv, or xlsx"),
    evaluation_file: str | None = None,
):
    """
    Export evaluation data in various formats
    """
    try:
        if format not in ["json", "csv", "xlsx"]:
            raise HTTPException(
                status_code=400, detail="Invalid format. Use: json, csv, or xlsx"
            )

        # Load evaluation data
        if evaluation_file:
            analytics_file = EVALUATION_RESULTS_DIR / evaluation_file
        else:
            analytics_files = list(
                EVALUATION_RESULTS_DIR.glob("multi_kb_analytics_*.json")
            )
            if not analytics_files:
                raise HTTPException(
                    status_code=404, detail="No evaluation results found"
                )
            analytics_file = max(analytics_files, key=lambda f: f.stat().st_mtime)

        with open(analytics_file) as f:
            data = json.load(f)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        if format == "json":
            export_file = (
                EVALUATION_RESULTS_DIR / f"rag_analytics_export_{timestamp}.json"
            )
            with open(export_file, "w") as f:
                json.dump(data, f, indent=2)

        elif format == "csv":
            # Create summary CSV
            config_results = data.get("configuration_results", {})
            summary_data = []

            for config_name, result_data in config_results.items():
                config_details = result_data.get("config_details", {})
                summary_data.append(
                    {
                        "configuration": config_name,
                        "description": config_details.get("description", ""),
                        "chunk_size": config_details.get("chunk_size", 0),
                        "search_type": config_details.get("search_type", ""),
                        "enable_reranking": config_details.get(
                            "enable_reranking", False
                        ),
                        "overall_accuracy": result_data.get("overall_score", 0),
                        "context_relevance": result_data.get(
                            "context_relevance_score", 0
                        ),
                        "generation_quality": result_data.get("generation_quality", 0),
                        "kb_creation_time": result_data.get("kb_creation_time", 0),
                        "evaluation_time": result_data.get("evaluation_time", 0),
                    }
                )

            export_file = (
                EVALUATION_RESULTS_DIR / f"rag_analytics_export_{timestamp}.csv"
            )
            pd.DataFrame(summary_data).to_csv(export_file, index=False)

        elif format == "xlsx":
            # Create multi-sheet Excel file
            export_file = (
                EVALUATION_RESULTS_DIR / f"rag_analytics_export_{timestamp}.xlsx"
            )

            with pd.ExcelWriter(export_file, engine="openpyxl") as writer:
                # Configuration summary sheet
                config_results = data.get("configuration_results", {})
                config_summary = []

                for config_name, result_data in config_results.items():
                    config_details = result_data.get("config_details", {})
                    config_summary.append(
                        {
                            "Configuration": config_name,
                            "Description": config_details.get("description", ""),
                            "Chunk Size": config_details.get("chunk_size", 0),
                            "Search Type": config_details.get("search_type", ""),
                            "Reranking": config_details.get("enable_reranking", False),
                            "Overall Accuracy": result_data.get("overall_score", 0),
                            "Context Relevance": result_data.get(
                                "context_relevance_score", 0
                            ),
                            "Generation Quality": result_data.get(
                                "generation_quality", 0
                            ),
                        }
                    )

                pd.DataFrame(config_summary).to_sheet(
                    writer, sheet_name="Configuration Summary", index=False
                )

                # Question analysis sheet (if available)
                question_data = data.get("question_level_analysis", {}).get(
                    "detailed_question_data", {}
                )
                if question_data:
                    question_summary = []
                    for q_id, q_info in question_data.items():
                        question_summary.append(
                            {
                                "Question ID": q_id,
                                "Question": q_info.get("question", "")[:100] + "...",
                                "Gold Answer": q_info.get("gold_answer", ""),
                                "Reasoning Types": "|".join(
                                    q_info.get("reasoning_types", [])
                                ),
                                "Config Count": len(
                                    q_info.get("config_performances", {})
                                ),
                            }
                        )

                    pd.DataFrame(question_summary).to_sheet(
                        writer, sheet_name="Question Analysis", index=False
                    )

        return {
            "status": "success",
            "export_file": str(export_file),
            "format": format,
            "timestamp": timestamp,
            "download_url": f"/api/rag-analytics/download/{export_file.name}",
        }

    except Exception as e:
        logger.error(f"Failed to export data: {e}")
        raise HTTPException(status_code=500, detail=str(e))
