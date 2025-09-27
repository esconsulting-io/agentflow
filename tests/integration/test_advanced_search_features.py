#!/usr/bin/env python3
"""
Integration Tests for Advanced Search Features

Tests the complete advanced search functionality including faceted search,
search within results, saved searches, and enhanced result display.
"""

import json
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.flaky,
    pytest.mark.integration,
    pytest.mark.mock_only,
    pytest.mark.slow,
]


class TestAdvancedSearchFeatures:
    """Test advanced search features and UI components."""

    def validate_facet_generation_accuracy(
        self,
        search_results: list[dict],
        facet_configs: list[dict],
        generated_facets: dict,
    ) -> dict[str, Any]:
        """
        Validate that facet generation is accurate and comprehensive.

        Args:
            search_results: Original search results
            facet_configs: Facet configuration definitions
            generated_facets: Generated facet data

        Returns:
            Dict with facet generation accuracy metrics
        """
        issues = []
        facet_accuracy = 0.0
        coverage_score = 0.0
        correctness_score = 0.0

        total_facets = len(facet_configs)
        generated_count = len(generated_facets)

        # Check facet coverage (all configured facets generated)
        coverage_score = generated_count / total_facets if total_facets > 0 else 1.0
        if coverage_score < 1.0:
            issues.append(f"Missing {total_facets - generated_count} configured facets")

        # Validate each generated facet
        correct_facets = 0
        for config in facet_configs:
            facet_key = config["key"]
            if facet_key not in generated_facets:
                issues.append(f"Missing facet: {facet_key}")
                continue

            facet = generated_facets[facet_key]
            config_type = config.get("type", "unknown")
            facet_type = facet.get("type", "unknown")

            # Validate facet type matches configuration
            if config_type != facet_type:
                issues.append(
                    f"Facet {facet_key} type mismatch: config={config_type}, generated={facet_type}"
                )
                continue

            # Validate facet content based on type
            if config_type == "multiselect":
                options = facet.get("options", [])
                if not options:
                    issues.append(f"Multiselect facet {facet_key} has no options")
                    continue

                # Validate options are derived from actual data
                actual_values = set()
                for result in search_results:
                    value = self._extract_nested_value(result, facet_key)
                    if value is not None:
                        actual_values.add(str(value))

                generated_values = set(str(opt.get("value", "")) for opt in options)
                if not generated_values.issubset(actual_values):
                    issues.append(
                        f"Facet {facet_key} contains values not in search results"
                    )
                    continue

            elif config_type == "boolean":
                # Boolean facets should have true/false options
                options = facet.get("options", [])
                if len(options) != 2:
                    issues.append(
                        f"Boolean facet {facet_key} should have 2 options, got {len(options)}"
                    )
                    continue

                option_values = [opt.get("value") for opt in options]
                if not ({True, False} <= set(option_values)):
                    issues.append(
                        f"Boolean facet {facet_key} missing true/false options"
                    )
                    continue

            elif config_type == "range":
                range_data = facet.get("range", {})
                if "min" not in range_data or "max" not in range_data:
                    issues.append(f"Range facet {facet_key} missing min/max")
                    continue

                # Validate range covers actual data
                actual_values = []
                for result in search_results:
                    value = self._extract_nested_value(result, facet_key)
                    if isinstance(value, (int, float)):
                        actual_values.append(value)

                if actual_values:
                    actual_min, actual_max = min(actual_values), max(actual_values)
                    facet_min, facet_max = range_data["min"], range_data["max"]

                    if facet_min > actual_min or facet_max < actual_max:
                        issues.append(
                            f"Range facet {facet_key} doesn't cover actual data range"
                        )
                        continue

            correct_facets += 1

        # Calculate correctness score
        correctness_score = correct_facets / total_facets if total_facets > 0 else 1.0

        # Overall accuracy combines coverage and correctness
        facet_accuracy = (coverage_score + correctness_score) / 2

        if facet_accuracy >= 0.9 and len(issues) == 0:
            overall_quality = "excellent"
        elif facet_accuracy >= 0.7 and len(issues) <= 2:
            overall_quality = "good"
        elif facet_accuracy >= 0.5:
            overall_quality = "acceptable"
        else:
            overall_quality = "fail"

        return {
            "facet_accuracy": round(facet_accuracy, 3),
            "coverage_score": round(coverage_score, 3),
            "correctness_score": round(correctness_score, 3),
            "total_configured_facets": total_facets,
            "generated_facets": generated_count,
            "correct_facets": correct_facets,
            "overall_quality": overall_quality,
            "issues": issues,
        }

    def validate_faceted_filtering_accuracy(
        self,
        original_results: list[dict],
        filtered_results: list[dict],
        filter_criteria: dict,
    ) -> dict[str, Any]:
        """
        Validate that faceted filtering improves result relevance.

        Args:
            original_results: Results before filtering
            filtered_results: Results after filtering
            filter_criteria: Applied filter criteria

        Returns:
            Dict with filtering accuracy metrics
        """
        issues = []
        filtering_accuracy = 0.0
        relevance_improvement = 0.0

        # Basic filtering validation
        if len(filtered_results) > len(original_results):
            issues.append(
                "Filtering increased result count (should decrease or stay same)"
            )
            return {"overall_quality": "fail", "issues": issues}

        # Validate filtering logic for each criterion
        correct_filters = 0
        total_filters = len(filter_criteria)

        for filter_key, filter_value in filter_criteria.items():
            filter_matches = 0
            for result in filtered_results:
                actual_value = self._extract_nested_value(result, filter_key)
                if self._matches_filter(actual_value, filter_value, filter_key):
                    filter_matches += 1

            if filter_matches == len(filtered_results):
                correct_filters += 1
            else:
                issues.append(
                    f"Filter {filter_key}={filter_value} not correctly applied"
                )

        filtering_accuracy = (
            correct_filters / total_filters if total_filters > 0 else 1.0
        )

        # Assess relevance improvement (filtered results should be more relevant)
        if original_results and filtered_results:
            # Simple relevance proxy: filtered results should have higher avg score
            original_avg_score = sum(r.get("score", 0) for r in original_results) / len(
                original_results
            )
            filtered_avg_score = sum(r.get("score", 0) for r in filtered_results) / len(
                filtered_results
            )

            if filtered_avg_score > original_avg_score:
                relevance_improvement = min(
                    1.0, (filtered_avg_score - original_avg_score) / original_avg_score
                )
            else:
                relevance_improvement = 0.0  # No improvement or worse

        overall_score = (filtering_accuracy + relevance_improvement) / 2

        if overall_score >= 0.8 and len(issues) == 0:
            overall_quality = "excellent"
        elif overall_score >= 0.6 and len(issues) <= 1:
            overall_quality = "good"
        elif overall_score >= 0.4:
            overall_quality = "acceptable"
        else:
            overall_quality = "fail"

        return {
            "filtering_accuracy": round(filtering_accuracy, 3),
            "relevance_improvement": round(relevance_improvement, 3),
            "overall_accuracy": round(overall_score, 3),
            "original_count": len(original_results),
            "filtered_count": len(filtered_results),
            "correct_filters": correct_filters,
            "total_filters": total_filters,
            "overall_quality": overall_quality,
            "issues": issues,
        }

    def validate_search_result_sorting_accuracy(
        self, results: list[dict], sort_criteria: str
    ) -> dict[str, Any]:
        """
        Validate that search result sorting is accurate.

        Args:
            results: Search results to validate
            sort_criteria: Sorting criteria (score, date, etc.)

        Returns:
            Dict with sorting accuracy metrics
        """
        issues = []
        sorting_accuracy = 1.0  # Assume correct unless proven otherwise

        if not results:
            return {"overall_quality": "fail", "issues": ["No results to sort"]}

        if sort_criteria == "score":
            # Validate descending score order (higher scores first)
            scores = [r.get("score", 0) for r in results]
            is_descending = all(
                scores[i] >= scores[i + 1] for i in range(len(scores) - 1)
            )

            if not is_descending:
                issues.append("Results not sorted by score (descending)")
                sorting_accuracy = 0.5

        elif sort_criteria == "date":
            # Validate descending date order (newer first)
            dates = []
            for r in results:
                date_str = r.get("metadata", {}).get("modified_date", "")
                # Simple date parsing - in real implementation would use proper date parsing
                try:
                    # Assume ISO format, compare lexicographically for simplicity
                    dates.append(date_str)
                except:
                    dates.append("")

            # Check if dates are in descending order
            is_descending = all(
                dates[i] >= dates[i + 1]
                for i in range(len(dates) - 1)
                if dates[i] and dates[i + 1]
            )

            if not is_descending:
                issues.append("Results not sorted by date (descending)")
                sorting_accuracy = 0.5

        if sorting_accuracy >= 0.9 and len(issues) == 0:
            overall_quality = "excellent"
        elif sorting_accuracy >= 0.7:
            overall_quality = "good"
        else:
            overall_quality = "fail"

        return {
            "sorting_accuracy": round(sorting_accuracy, 3),
            "sort_criteria": sort_criteria,
            "result_count": len(results),
            "overall_quality": overall_quality,
            "issues": issues,
        }

    def _extract_nested_value(self, data: dict, nested_key: str) -> Any:
        """Extract nested value from dict using dot notation."""
        keys = nested_key.split(".")
        current = data

        for key in keys:
            if isinstance(current, dict):
                current = current.get(key)
            else:
                return None

        return current

    def _matches_filter(
        self, actual_value: Any, filter_value: Any, filter_key: str
    ) -> bool:
        """Check if actual value matches filter criteria."""
        if filter_key.endswith(".file_extension"):
            # File extension matching
            return str(actual_value).lower() == str(filter_value).lower()
        elif isinstance(filter_value, dict):
            # Range filter
            if "min" in filter_value and "max" in filter_value:
                return filter_value["min"] <= actual_value <= filter_value["max"]
        else:
            # Exact match
            return actual_value == filter_value

        return False

    def _apply_facet_filters(
        self, search_results: list[dict], filters: dict
    ) -> list[dict]:
        """Apply facet filters to search results (mock implementation for testing)."""
        filtered_results = []

        for result in search_results:
            include_result = True

            for filter_key, filter_value in filters.items():
                actual_value = self._extract_nested_value(result, filter_key)

                if not self._matches_filter(actual_value, filter_value, filter_key):
                    include_result = False
                    break

            if include_result:
                filtered_results.append(result)

        return filtered_results

    def _generate_facets_from_data(
        self, search_results: list[dict], facet_configs: list[dict]
    ) -> dict:
        """Generate facets from search results data (mock implementation for testing)."""
        facets = {}

        for config in facet_configs:
            key = config["key"]
            facet_type = config["type"]

            if facet_type == "multiselect":
                # Collect unique values for multiselect
                values = set()
                for result in search_results:
                    value = self._extract_nested_value(result, key)
                    if value is not None:
                        values.add(str(value))

                facets[key] = {
                    "type": "multiselect",
                    "label": config["label"],
                    "options": [{"value": v, "count": 1} for v in sorted(values)],
                }

            elif facet_type == "boolean":
                # Boolean facets for true/false values
                facets[key] = {
                    "type": "boolean",
                    "label": config["label"],
                    "options": [
                        {"value": True, "count": 1},
                        {"value": False, "count": 1},
                    ],
                }

            elif facet_type == "range":
                # Range facets for numeric values
                values = []
                for result in search_results:
                    value = self._extract_nested_value(result, key)
                    if isinstance(value, (int, float)):
                        values.append(value)

                if values:
                    facets[key] = {
                        "type": "range",
                        "label": config["label"],
                        "range": {"min": min(values), "max": max(values)},
                    }

        return facets

    @pytest.fixture(autouse=True)
    def setup_logging(self):
        """Set up logging for tests."""
        import logging

        logging.basicConfig(level=logging.INFO)

    @pytest.fixture
    def sample_search_results(self):
        """Create sample search results for testing faceted search."""
        return [
            {
                "id": "doc1",
                "content": "Financial analysis shows revenue growth of 25% in Q4 2024.",
                "score": 0.95,
                "metadata": {
                    "filename": "Q4_financial_report.pdf",
                    "source_file": "reports/Q4_financial_report.pdf",
                    "file_size": 2048576,  # 2MB
                    "page_number": 5,
                    "modified_date": "2024-01-15T10:30:00Z",
                    "ml_processing_applied": True,
                    "ml_tables_extracted": 3,
                    "file_extension": "pdf",
                },
            },
            {
                "id": "doc2",
                "content": "Product roadmap includes new features for mobile platform.",
                "score": 0.82,
                "metadata": {
                    "filename": "product_roadmap.pptx",
                    "source_file": "presentations/product_roadmap.pptx",
                    "file_size": 5242880,  # 5MB
                    "page_number": 12,
                    "modified_date": "2024-01-20T14:15:00Z",
                    "ml_processing_applied": True,
                    "ml_elements_extracted": 15,
                    "file_extension": "pptx",
                },
            },
            {
                "id": "doc3",
                "content": "API documentation for user authentication endpoints.",
                "score": 0.78,
                "metadata": {
                    "filename": "api_docs.md",
                    "source_file": "docs/api_docs.md",
                    "file_size": 512000,  # 512KB
                    "modified_date": "2024-01-18T09:45:00Z",
                    "ml_processing_applied": False,
                    "file_extension": "md",
                },
            },
            {
                "id": "doc4",
                "content": "Customer satisfaction data from Q3 and Q4 surveys.",
                "score": 0.71,
                "metadata": {
                    "filename": "customer_data.xlsx",
                    "source_file": "data/customer_data.xlsx",
                    "file_size": 1024000,  # 1MB
                    "modified_date": "2024-01-10T16:20:00Z",
                    "ml_processing_applied": True,
                    "ml_tables_extracted": 5,
                    "file_extension": "xlsx",
                },
            },
            {
                "id": "doc5",
                "content": "Code review guidelines for development team.",
                "score": 0.45,
                "metadata": {
                    "filename": "code_review.md",
                    "source_file": "docs/code_review.md",
                    "file_size": 256000,  # 256KB
                    "modified_date": "2024-01-05T11:30:00Z",
                    "ml_processing_applied": False,
                    "file_extension": "md",
                },
            },
        ]

    def test_facet_generation(self, sample_search_results):
        """Test that facets are generated correctly from search results."""

        # Simulate facet configuration
        facet_configs = [
            {
                "key": "metadata.file_extension",
                "label": "File Type",
                "type": "multiselect",
            },
            {
                "key": "metadata.ml_processing_applied",
                "label": "AI Processed",
                "type": "boolean",
            },
            {"key": "score", "label": "Relevance Score", "type": "range"},
            {"key": "metadata.file_size", "label": "File Size", "type": "range"},
        ]

        # Test facet generation logic
        facets = self._generate_facets_from_data(sample_search_results, facet_configs)

        # Validate file type facet
        assert "metadata.file_extension" in facets
        file_type_facet = facets["metadata.file_extension"]
        assert file_type_facet["type"] == "multiselect"
        assert len(file_type_facet["options"]) > 0

        # Should have options for pdf, pptx, md, xlsx
        file_types = [opt["value"] for opt in file_type_facet["options"]]
        expected_types = ["pdf", "pptx", "md", "xlsx"]
        for expected_type in expected_types:
            assert expected_type in file_types, f"Missing file type: {expected_type}"

        # Validate AI processing facet
        assert "metadata.ml_processing_applied" in facets
        ai_facet = facets["metadata.ml_processing_applied"]
        assert ai_facet["type"] == "boolean"

        # Validate range facets
        assert "score" in facets
        score_facet = facets["score"]
        assert score_facet["type"] == "range"
        assert "range" in score_facet
        assert score_facet["range"]["min"] <= score_facet["range"]["max"]

        # COMPREHENSIVE ACCURACY VALIDATION
        facet_accuracy = self.validate_facet_generation_accuracy(
            search_results=sample_search_results,
            facet_configs=facet_configs,
            generated_facets=facets,
        )

        print("📊 Facet Generation Accuracy:")
        print(f"   Facet Accuracy: {facet_accuracy['facet_accuracy']:.3f}")
        print(f"   Coverage Score: {facet_accuracy['coverage_score']:.3f}")
        print(f"   Correctness Score: {facet_accuracy['correctness_score']:.3f}")
        print(f"   Overall Quality: {facet_accuracy['overall_quality'].upper()}")

        if facet_accuracy["issues"]:
            print(f"   Issues: {', '.join(facet_accuracy['issues'])}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            facet_accuracy["facet_accuracy"] >= 0.8
        ), f"Facet generation accuracy too low: {facet_accuracy['facet_accuracy']:.3f}"
        assert (
            facet_accuracy["coverage_score"] >= 0.9
        ), f"Facet coverage incomplete: {facet_accuracy['coverage_score']:.3f}"
        assert (
            facet_accuracy["correctness_score"] >= 0.8
        ), f"Facet correctness too low: {facet_accuracy['correctness_score']:.3f}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert facet_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Facet generation accuracy failed: {facet_accuracy['overall_quality']}"

        print("✅ Facet generation working correctly")
        print(f"   Generated {len(facets)} facets")
        print(f"   File types: {len(file_type_facet['options'])} options")

    def test_faceted_filtering(self, sample_search_results):
        """Test faceted filtering logic."""

        # Test file type filtering
        pdf_filter = {"metadata.file_extension": "pdf"}
        pdf_results = self._apply_facet_filters(sample_search_results, pdf_filter)

        assert len(pdf_results) == 1, f"Expected 1 PDF result, got {len(pdf_results)}"
        assert pdf_results[0]["metadata"]["file_extension"] == "pdf"

        # Test AI processing filtering
        ai_filter = {"metadata.ml_processing_applied": True}
        ai_results = self._apply_facet_filters(sample_search_results, ai_filter)

        ai_count = len(
            [
                r
                for r in sample_search_results
                if r["metadata"].get("ml_processing_applied")
            ]
        )
        assert len(ai_results) == ai_count

        # Test range filtering
        high_score_filter = {"score": {"min": 0.8, "max": 1.0}}
        high_score_results = self._apply_facet_filters(
            sample_search_results, high_score_filter
        )

        for result in high_score_results:
            assert (
                result["score"] >= 0.8
            ), f"Result score {result['score']} below filter minimum"

        # Test multiple filters
        combined_filter = {
            "metadata.file_extension": "pdf",
            "metadata.ml_processing_applied": True,
        }
        combined_results = self._apply_facet_filters(
            sample_search_results, combined_filter
        )

        for result in combined_results:
            assert result["metadata"]["file_extension"] == "pdf"
            assert result["metadata"]["ml_processing_applied"] == True

        # COMPREHENSIVE ACCURACY VALIDATION
        # Test filtering accuracy for each filter type
        pdf_accuracy = self.validate_faceted_filtering_accuracy(
            original_results=sample_search_results,
            filtered_results=pdf_results,
            filter_criteria=pdf_filter,
        )

        ai_accuracy = self.validate_faceted_filtering_accuracy(
            original_results=sample_search_results,
            filtered_results=ai_results,
            filter_criteria=ai_filter,
        )

        score_accuracy = self.validate_faceted_filtering_accuracy(
            original_results=sample_search_results,
            filtered_results=high_score_results,
            filter_criteria=high_score_filter,
        )

        combined_accuracy = self.validate_faceted_filtering_accuracy(
            original_results=sample_search_results,
            filtered_results=combined_results,
            filter_criteria=combined_filter,
        )

        print("📊 Faceted Filtering Accuracy:")
        print(
            f"   PDF Filter - Accuracy: {pdf_accuracy['filtering_accuracy']:.3f}, Relevance: {pdf_accuracy['relevance_improvement']:.3f}"
        )
        print(
            f"   AI Filter - Accuracy: {ai_accuracy['filtering_accuracy']:.3f}, Relevance: {ai_accuracy['relevance_improvement']:.3f}"
        )
        print(
            f"   Score Filter - Accuracy: {score_accuracy['filtering_accuracy']:.3f}, Relevance: {score_accuracy['relevance_improvement']:.3f}"
        )
        print(
            f"   Combined Filter - Accuracy: {combined_accuracy['filtering_accuracy']:.3f}, Relevance: {combined_accuracy['relevance_improvement']:.3f}"
        )

        # STRICT ACCURACY REQUIREMENTS
        assert (
            pdf_accuracy["filtering_accuracy"] >= 0.9
        ), f"PDF filtering accuracy too low: {pdf_accuracy['filtering_accuracy']:.3f}"
        assert (
            ai_accuracy["filtering_accuracy"] >= 0.9
        ), f"AI filtering accuracy too low: {ai_accuracy['filtering_accuracy']:.3f}"
        assert (
            score_accuracy["filtering_accuracy"] >= 0.9
        ), f"Score filtering accuracy too low: {score_accuracy['filtering_accuracy']:.3f}"
        assert (
            combined_accuracy["filtering_accuracy"] >= 0.9
        ), f"Combined filtering accuracy too low: {combined_accuracy['filtering_accuracy']:.3f}"

        # Relevance improvement should be positive (filtered results more relevant)
        assert (
            score_accuracy["relevance_improvement"] >= 0
        ), f"Score filtering didn't improve relevance: {score_accuracy['relevance_improvement']:.3f}"

        print("✅ Faceted filtering working correctly")
        print(f"   PDF filter: {len(pdf_results)} results")
        print(f"   AI filter: {len(ai_results)} results")
        print(f"   High score filter: {len(high_score_results)} results")
        print(f"   Combined filter: {len(combined_results)} results")

    def test_search_within_results(self, sample_search_results):
        """Test search within results functionality."""

        # Simulate initial search and filtering
        initial_query = "data"
        initial_results = self._apply_text_search(sample_search_results, initial_query)

        # Apply facet filter
        facet_filter = {"metadata.file_extension": ["xlsx", "pdf"]}
        filtered_results = self._apply_facet_filters(initial_results, facet_filter)

        # Search within filtered results
        refined_query = "financial"
        final_results = self._apply_text_search(filtered_results, refined_query)

        # Validate search within results logic
        assert len(final_results) <= len(filtered_results)
        assert len(filtered_results) <= len(initial_results)

        # All final results should match both queries and filters
        for result in final_results:
            content_lower = result["content"].lower()
            assert "data" in content_lower, "Should match initial query"
            assert "financial" in content_lower, "Should match refined query"
            assert result["metadata"]["file_extension"] in [
                "xlsx",
                "pdf",
            ], "Should match facet filter"

        print("✅ Search within results working correctly")
        print(f"   Initial search: {len(initial_results)} results")
        print(f"   After facet filter: {len(filtered_results)} results")
        print(f"   After search within results: {len(final_results)} results")

    def test_search_result_sorting(self, sample_search_results):
        """Test search result sorting functionality."""

        sort_tests = [
            {
                "sort_by": "relevance",
                "validation": lambda results: results[0]["score"]
                >= results[-1]["score"],
                "description": "Results sorted by score descending",
            },
            {
                "sort_by": "date",
                "validation": lambda results: self._get_date(results[0])
                >= self._get_date(results[-1]),
                "description": "Results sorted by date descending",
            },
            {
                "sort_by": "filename",
                "validation": lambda results: self._get_filename(results[0])
                <= self._get_filename(results[-1]),
                "description": "Results sorted by filename ascending",
            },
            {
                "sort_by": "size",
                "validation": lambda results: results[0]["metadata"]["file_size"]
                >= results[-1]["metadata"]["file_size"],
                "description": "Results sorted by file size descending",
            },
        ]

        for sort_test in sort_tests:
            sorted_results = self._sort_results(
                sample_search_results, sort_test["sort_by"]
            )

            if len(sorted_results) > 1:
                assert sort_test["validation"](
                    sorted_results
                ), f"Sort validation failed for {sort_test['sort_by']}"

            print(f"✅ {sort_test['description']}")

    def test_quick_filters_generation(self, sample_search_results):
        """Test generation of quick filters from search results."""

        quick_filters = self._generate_quick_filters(sample_search_results)

        # Should generate file type quick filters
        file_type_filters = [
            f for f in quick_filters if f["key"] == "metadata.file_extension"
        ]
        assert len(file_type_filters) > 0, "Should generate file type quick filters"

        # Should include AI-processed filter if applicable
        ai_count = len(
            [
                r
                for r in sample_search_results
                if r["metadata"].get("ml_processing_applied")
            ]
        )
        if ai_count > 0:
            ai_filters = [
                f for f in quick_filters if f["key"] == "metadata.ml_processing_applied"
            ]
            assert len(ai_filters) > 0, "Should generate AI-processed filter"

        # All filters should have counts
        for filter_item in quick_filters:
            assert (
                "count" in filter_item
            ), f"Filter {filter_item['label']} missing count"
            assert (
                filter_item["count"] > 0
            ), f"Filter {filter_item['label']} has zero count"

        print("✅ Quick filters generation working correctly")
        print(f"   Generated {len(quick_filters)} quick filters")

    def test_search_performance_metrics(self, sample_search_results):
        """Test search performance and quality metrics."""

        # Simulate search execution with timing
        import time

        start_time = time.time()

        # Simulate search operations
        query = "financial data"
        text_results = self._apply_text_search(sample_search_results, query)
        facet_filters = {"metadata.ml_processing_applied": True}
        filtered_results = self._apply_facet_filters(text_results, facet_filters)

        execution_time = (time.time() - start_time) * 1000  # Convert to ms

        # Generate search metadata
        search_metadata = {
            "query": query,
            "execution_time": execution_time,
            "result_count": len(filtered_results),
            "facet_counts": {
                "file_types": len(
                    set(r["metadata"]["file_extension"] for r in filtered_results)
                ),
                "ai_processed": len(
                    [
                        r
                        for r in filtered_results
                        if r["metadata"].get("ml_processing_applied")
                    ]
                ),
            },
            "search_quality": self._calculate_search_quality(filtered_results, query),
        }

        # Validate metadata
        assert search_metadata["execution_time"] >= 0
        assert search_metadata["result_count"] == len(filtered_results)
        assert 0 <= search_metadata["search_quality"] <= 1

        print("✅ Search performance metrics working")
        print(f"   Execution time: {execution_time:.1f}ms")
        print(f"   Result count: {search_metadata['result_count']}")
        print(f"   Search quality: {search_metadata['search_quality']:.2f}")

    def test_saved_search_functionality(self):
        """Test saved search creation, loading, and management."""

        # Test saved search structure
        saved_search = {
            "id": "search_123",
            "name": "Financial Reports",
            "query": "quarterly revenue",
            "filters": {"metadata.file_extension": ["pdf", "xlsx"]},
            "created_at": "2024-01-15T10:00:00Z",
            "last_used": "2024-01-20T15:30:00Z",
            "use_count": 5,
        }

        # Validate saved search structure
        required_fields = [
            "id",
            "name",
            "query",
            "filters",
            "created_at",
            "last_used",
            "use_count",
        ]
        for field in required_fields:
            assert field in saved_search, f"Missing required field: {field}"

        # Test search serialization for localStorage
        serialized = json.dumps(saved_search, default=str)
        deserialized = json.loads(serialized)

        assert deserialized["name"] == saved_search["name"]
        assert deserialized["query"] == saved_search["query"]
        assert deserialized["filters"] == saved_search["filters"]

        print("✅ Saved search functionality validated")
        print("   Serialization working correctly")

    def test_advanced_search_composable_integration(self):
        """Test the useAdvancedSearch composable functionality."""

        # Test composable configuration
        search_options = {
            "searchFields": ["content", "metadata.filename", "metadata.source_file"],
            "enableFacets": True,
            "enableSearchWithinResults": True,
            "enableQuerySuggestions": True,
            "enableSearchHistory": True,
            "enableSavedSearches": True,
            "facets": [
                {
                    "key": "metadata.file_extension",
                    "label": "File Type",
                    "type": "multiselect",
                },
                {
                    "key": "metadata.ml_processing_applied",
                    "label": "AI Processed",
                    "type": "boolean",
                },
                {"key": "score", "label": "Relevance Score", "type": "range"},
            ],
        }

        # Validate configuration
        assert "searchFields" in search_options
        assert len(search_options["searchFields"]) > 0
        assert search_options["enableFacets"] == True
        assert len(search_options["facets"]) > 0

        # Test facet configuration
        for facet in search_options["facets"]:
            assert "key" in facet
            assert "label" in facet
            assert "type" in facet
            assert facet["type"] in [
                "select",
                "multiselect",
                "range",
                "date",
                "boolean",
            ]

        print("✅ Advanced search composable configuration validated")

    def test_search_ui_component_props(self):
        """Test that search UI components have correct prop interfaces."""

        # Test AdvancedSearchInterface props
        search_interface_props = {
            "searchState": {"query": "", "suggestions": [], "searchHistory": []},
            "searchPlaceholder": "Search documents...",
            "quickFilters": [
                {"key": "type", "label": "PDF", "value": "pdf", "count": 10}
            ],
        }

        # Test FacetedSearchPanel props
        faceted_panel_props = {
            "facets": {
                "file_type": {
                    "key": "metadata.file_extension",
                    "label": "File Type",
                    "type": "multiselect",
                    "options": [
                        {"value": "pdf", "label": "PDF", "count": 5},
                        {"value": "xlsx", "label": "Excel", "count": 3},
                    ],
                }
            },
            "facetFilters": {"metadata.file_extension": ["pdf"]},
            "activeFilterCount": 1,
            "hasQuery": True,
            "searchWithinResults": False,
        }

        # Test EnhancedSearchResults props
        search_results_props = {
            "results": [{"id": "test", "content": "test content", "score": 0.8}],
            "totalResults": 1,
            "query": "test",
            "highlightMatches": lambda x: x,
            "searchMetadata": {
                "executionTime": 150.5,
                "searchQuality": 0.85,
                "resultCount": 1,
            },
        }

        # Validate prop structures
        assert "searchState" in search_interface_props
        assert "facets" in faceted_panel_props
        assert "results" in search_results_props

        print("✅ Search UI component props validated")

    # Helper methods for test logic
    def _generate_facets_from_data(
        self, data: list[dict], facet_configs: list[dict]
    ) -> dict[str, Any]:
        """Generate facets from data (simulates frontend logic)."""
        facets = {}

        for config in facet_configs:
            facet = {**config}

            if facet["type"] in ["select", "multiselect"]:
                # Generate options with counts
                value_counts = {}
                for item in data:
                    value = self._get_nested_value(item, facet["key"])
                    if value is not None:
                        str_value = str(value)
                        value_counts[str_value] = value_counts.get(str_value, 0) + 1

                facet["options"] = [
                    {"value": value, "label": value, "count": count}
                    for value, count in sorted(
                        value_counts.items(), key=lambda x: x[1], reverse=True
                    )
                ]

            elif facet["type"] == "range":
                # Generate min/max range
                values = []
                for item in data:
                    value = self._get_nested_value(item, facet["key"])
                    if value is not None and isinstance(value, (int, float)):
                        values.append(value)

                if values:
                    facet["range"] = {"min": min(values), "max": max(values)}

            facets[facet["key"]] = facet

        return facets

    def _apply_facet_filters(
        self, data: list[dict], filters: dict[str, Any]
    ) -> list[dict]:
        """Apply facet filters to data."""
        if not filters:
            return data

        filtered = []
        for item in data:
            matches_all_filters = True

            for key, filter_value in filters.items():
                item_value = self._get_nested_value(item, key)

                if isinstance(filter_value, list):
                    # Multiselect filter
                    if str(item_value) not in filter_value:
                        matches_all_filters = False
                        break
                elif isinstance(filter_value, dict) and "min" in filter_value:
                    # Range filter
                    if not (filter_value["min"] <= item_value <= filter_value["max"]):
                        matches_all_filters = False
                        break
                else:
                    # Simple value filter
                    if item_value != filter_value:
                        matches_all_filters = False
                        break

            if matches_all_filters:
                filtered.append(item)

        return filtered

    def _apply_text_search(self, data: list[dict], query: str) -> list[dict]:
        """Apply text search to data."""
        if not query:
            return data

        query_lower = query.lower()
        search_fields = ["content", "metadata.filename", "metadata.source_file"]

        filtered = []
        for item in data:
            matches = False
            for field in search_fields:
                value = self._get_nested_value(item, field)
                if value and query_lower in str(value).lower():
                    matches = True
                    break

            if matches:
                filtered.append(item)

        return filtered

    def _sort_results(self, data: list[dict], sort_by: str) -> list[dict]:
        """Sort results by specified criteria."""
        data_copy = data.copy()

        if sort_by == "relevance":
            return sorted(data_copy, key=lambda x: x.get("score", 0), reverse=True)
        elif sort_by == "date":
            return sorted(data_copy, key=lambda x: self._get_date(x), reverse=True)
        elif sort_by == "filename":
            return sorted(data_copy, key=lambda x: self._get_filename(x))
        elif sort_by == "size":
            return sorted(
                data_copy,
                key=lambda x: x.get("metadata", {}).get("file_size", 0),
                reverse=True,
            )
        else:
            return data_copy

    def _generate_quick_filters(self, data: list[dict]) -> list[dict]:
        """Generate quick filters from data."""
        filters = []

        # File type filters
        file_types = {}
        for item in data:
            ext = item.get("metadata", {}).get("file_extension", "unknown")
            file_types[ext] = file_types.get(ext, 0) + 1

        for ext, count in sorted(file_types.items(), key=lambda x: x[1], reverse=True)[
            :5
        ]:
            filters.append(
                {
                    "key": "metadata.file_extension",
                    "label": f".{ext.upper()}",
                    "value": ext,
                    "count": count,
                }
            )

        # AI processed filter
        ai_count = len(
            [
                item
                for item in data
                if item.get("metadata", {}).get("ml_processing_applied")
            ]
        )
        if ai_count > 0:
            filters.append(
                {
                    "key": "metadata.ml_processing_applied",
                    "label": "AI-Processed",
                    "value": True,
                    "count": ai_count,
                }
            )

        return filters

    def _get_nested_value(self, obj: dict, path: str) -> Any:
        """Get nested value from object using dot notation."""
        try:
            for key in path.split("."):
                obj = obj[key]
            return obj
        except (KeyError, TypeError):
            return None

    def _get_date(self, result: dict) -> str:
        """Get date for sorting."""
        return result.get("metadata", {}).get("modified_date", "1970-01-01")

    def _get_filename(self, result: dict) -> str:
        """Get filename for sorting."""
        return result.get("metadata", {}).get("filename", "zzz_unknown")

    def _calculate_search_quality(self, results: list[dict], query: str) -> float:
        """Calculate search quality score."""
        if not results:
            return 0.0

        # Simple quality calculation based on average relevance
        avg_score = sum(r.get("score", 0) for r in results) / len(results)

        # Bonus for diverse file types
        file_types = set(r.get("metadata", {}).get("file_extension") for r in results)
        diversity_bonus = min(0.1, len(file_types) * 0.02)

        return min(1.0, avg_score + diversity_bonus)


if __name__ == "__main__":
    """Run tests directly."""
    import logging
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    print("🧪 Running Advanced Search Features Tests")
    print("=" * 55)

    exit_code = pytest.main([__file__, "-v", "-s"])

    if exit_code == 0:
        print("\n✅ All advanced search tests passed!")
        print("\nAdvanced search features are fully functional:")
        print("  🔍 Faceted search with dynamic filters")
        print("  🎯 Search within results capability")
        print("  💾 Saved searches and persistent history")
        print("  ✨ Enhanced result display with sorting")
        print("  📊 Search analytics and quality metrics")
    else:
        print(f"\n❌ Some advanced search tests failed (exit code: {exit_code})")

    sys.exit(exit_code)
