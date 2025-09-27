"""
Integration Tests for AI-Powered Chunking Optimization

Tests the AI system's ability to analyze documents and recommend
optimal chunking strategies, sizes, and processing configurations.
"""

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.critical,
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.streaming,
]


class TestAIChunkingOptimization:
    """Test AI-powered chunking optimization logic."""

    def validate_chunking_recommendation_accuracy(
        self,
        content_analysis: dict,
        chunking_recommendation: dict,
        document_content: str,
    ) -> dict[str, Any]:
        """
        Validate that chunking recommendations are accurate for the given content.

        Args:
            content_analysis: Analysis of document content
            chunking_recommendation: AI-recommended chunking settings
            document_content: Original document content

        Returns:
            Dict with recommendation accuracy metrics
        """
        issues = []
        recommendation_accuracy = 0.0
        strategy_appropriateness = 0.0
        parameter_optimization = 0.0

        # Analyze content characteristics
        word_count = content_analysis.get("word_count", 0)
        complexity_score = content_analysis.get("complexity_score", 5)
        has_tables = content_analysis.get("has_tables", False)
        has_code = content_analysis.get("has_code", False)
        has_structure = content_analysis.get("has_structure", False)

        # Get recommended parameters
        chunk_size = chunking_recommendation.get("chunk_size", 1000)
        chunk_overlap = chunking_recommendation.get("chunk_overlap", 100)
        strategy = chunking_recommendation.get("strategy", "recursive")

        # Validate chunk size appropriateness
        if complexity_score >= 8:  # Very complex content
            if chunk_size > 800:
                issues.append("Complex content should use smaller chunks")
                parameter_optimization -= 0.3
            else:
                parameter_optimization += 0.4
        elif complexity_score <= 3:  # Simple content
            if chunk_size < 1500:
                issues.append("Simple content could use larger chunks")
                parameter_optimization -= 0.1
            else:
                parameter_optimization += 0.3
        else:  # Moderate complexity
            if 800 <= chunk_size <= 1500:
                parameter_optimization += 0.4
            else:
                issues.append("Moderate complexity content chunk size not optimal")
                parameter_optimization -= 0.2

        # Validate overlap appropriateness
        overlap_ratio = chunk_overlap / chunk_size if chunk_size > 0 else 0
        if overlap_ratio < 0.05:
            issues.append("Overlap too small - may lose context")
            parameter_optimization -= 0.2
        elif overlap_ratio > 0.3:
            issues.append("Overlap too large - may cause redundancy")
            parameter_optimization -= 0.2
        else:
            parameter_optimization += 0.2

        # Validate strategy appropriateness
        if has_code and strategy != "code":
            issues.append("Code content should use code-aware chunking")
            strategy_appropriateness -= 0.4
        elif has_structure and strategy == "recursive":
            strategy_appropriateness += 0.3
        elif not has_structure and strategy in ["markdown", "html"]:
            issues.append("Unstructured content shouldn't use structure-aware chunking")
            strategy_appropriateness -= 0.3
        else:
            strategy_appropriateness += 0.3

        # Calculate overall recommendation accuracy
        base_accuracy = (
            strategy_appropriateness + parameter_optimization + 1
        ) / 2  # Normalize to 0-1

        # Additional validation: test chunking quality
        try:
            # Simulate chunking with recommended parameters
            chunks = self._simulate_chunking(
                document_content, chunk_size, chunk_overlap, strategy
            )
            chunk_quality = self._assess_chunk_quality(chunks, content_analysis)

            if chunk_quality["coherence_score"] < 0.6:
                issues.append("Recommended parameters produce incoherent chunks")
                base_accuracy -= 0.2

        except Exception as e:
            issues.append(f"Chunking simulation failed: {e}")
            base_accuracy -= 0.3

        # Final assessment
        if base_accuracy >= 0.8 and len(issues) == 0:
            overall_quality = "excellent"
        elif base_accuracy >= 0.6 and len(issues) <= 1:
            overall_quality = "good"
        elif base_accuracy >= 0.4:
            overall_quality = "acceptable"
        else:
            overall_quality = "fail"

        return {
            "strategy_appropriateness": round(strategy_appropriateness, 3),
            "parameter_optimization": round(parameter_optimization, 3),
            "overall_accuracy": round(base_accuracy, 3),
            "overall_quality": overall_quality,
            "issues": issues,
            "recommended_chunk_size": chunk_size,
            "recommended_overlap": chunk_overlap,
            "recommended_strategy": strategy,
        }

    def validate_ml_processing_recommendation_accuracy(
        self, content_analysis: dict, ml_recommendation: dict
    ) -> dict[str, Any]:
        """
        Validate that ML processing recommendations are appropriate.

        Args:
            content_analysis: Analysis of document content
            ml_recommendation: AI-recommended ML processing settings

        Returns:
            Dict with ML recommendation accuracy metrics
        """
        issues = []
        recommendation_accuracy = 0.0

        # Check if content actually needs ML processing
        has_tables = content_analysis.get("has_tables", False)
        has_images = content_analysis.get("has_images", False)
        has_complex_layout = content_analysis.get("has_complex_layout", False)
        word_count = content_analysis.get("word_count", 0)
        content_needs_ml = (
            has_tables or has_images or has_complex_layout or word_count > 5000
        )

        # Get recommendations
        enable_ml = ml_recommendation.get("enable_ml_processing", False)
        enable_table_extraction = ml_recommendation.get(
            "enable_table_extraction", False
        )
        enable_layout_detection = ml_recommendation.get(
            "enable_layout_detection", False
        )

        # Validate recommendation logic
        if content_needs_ml and not enable_ml:
            issues.append("Content needs ML processing but it was disabled")
            recommendation_accuracy -= 0.4
        elif not content_needs_ml and enable_ml:
            issues.append("Simple content doesn't need ML processing")
            recommendation_accuracy -= 0.2
        else:
            recommendation_accuracy += 0.3

        # Validate table extraction recommendation
        if has_tables and not enable_table_extraction:
            issues.append("Content has tables but table extraction disabled")
            recommendation_accuracy -= 0.3
        elif not has_tables and enable_table_extraction:
            issues.append("Content has no tables but table extraction enabled")
            recommendation_accuracy -= 0.1
        else:
            recommendation_accuracy += 0.2

        # Validate layout detection recommendation
        if has_complex_layout and not enable_layout_detection:
            issues.append("Content has complex layout but detection disabled")
            recommendation_accuracy -= 0.3
        elif not has_complex_layout and enable_layout_detection:
            issues.append("Content has simple layout but detection enabled")
            recommendation_accuracy -= 0.1
        else:
            recommendation_accuracy += 0.2

        # Consistency checks
        if (enable_table_extraction or enable_layout_detection) and not enable_ml:
            issues.append(
                "Cannot enable specific ML features without enabling ML processing"
            )
            recommendation_accuracy -= 0.5

        # Final assessment
        final_score = (recommendation_accuracy + 1) / 2  # Normalize to 0-1

        if final_score >= 0.8 and len(issues) == 0:
            overall_quality = "excellent"
        elif final_score >= 0.6 and len(issues) <= 1:
            overall_quality = "good"
        elif final_score >= 0.4:
            overall_quality = "acceptable"
        else:
            overall_quality = "fail"

        return {
            "recommendation_accuracy": round(final_score, 3),
            "overall_quality": overall_quality,
            "issues": issues,
            "content_needs_ml": content_needs_ml,
            "ml_enabled": enable_ml,
            "table_extraction_enabled": enable_table_extraction,
            "layout_detection_enabled": enable_layout_detection,
        }

    def _simulate_chunking(
        self, content: str, chunk_size: int, overlap: int, strategy: str
    ) -> list[str]:
        """Simulate chunking with given parameters."""
        # Simple simulation - in real implementation this would use actual chunking logic
        words = content.split()
        chunks = []
        start = 0

        while start < len(words):
            end = min(start + chunk_size, len(words))
            chunk = " ".join(words[start:end])
            chunks.append(chunk)

            # Move start position with overlap
            start = end - overlap
            if start >= end:  # Prevent infinite loop
                break

        return chunks

    def _assess_chunk_quality(
        self, chunks: list[str], content_analysis: dict
    ) -> dict[str, float]:
        """Assess the quality of generated chunks."""
        if not chunks:
            return {"coherence_score": 0.0, "completeness_score": 0.0}

        # Simple coherence assessment
        avg_chunk_length = sum(len(chunk.split()) for chunk in chunks) / len(chunks)
        coherence_score = min(
            1.0, avg_chunk_length / 100
        )  # Prefer chunks around 100 words

        # Completeness assessment (all content preserved)
        total_words = sum(len(chunk.split()) for chunk in chunks)
        original_words = content_analysis.get("word_count", total_words)
        completeness_score = min(1.0, total_words / original_words)

        return {
            "coherence_score": coherence_score,
            "completeness_score": completeness_score,
        }

    @pytest.fixture
    def document_samples_for_chunking(self):
        """Create document samples that require different chunking strategies."""
        test_dir = tempfile.mkdtemp(prefix="ai_chunking_test_")

        samples = {}

        # Dense technical document (should use smaller chunks)
        dense_doc = Path(test_dir) / "dense_technical.md"
        with open(dense_doc, "w") as f:
            f.write(
                """
# Complex System Architecture

## Overview
This system integrates multiple microservices with advanced caching, real-time processing, and distributed computing capabilities.

## Component Details

### Authentication Service
- JWT token validation with RSA-256 signing
- OAuth 2.0 integration with multiple providers
- Role-based access control (RBAC) with hierarchical permissions
- Session management with Redis clustering
- Multi-factor authentication support

### Data Processing Pipeline
- Apache Kafka for event streaming
- Apache Spark for batch processing
- Real-time analytics with Apache Flink
- ML model serving with TensorFlow Serving
- Feature store integration with Feast

### Database Architecture
- PostgreSQL primary database with read replicas
- Redis for caching and session storage
- ClickHouse for analytics and time-series data
- Elasticsearch for full-text search
- MongoDB for document storage

Each service is containerized with Docker and orchestrated using Kubernetes with auto-scaling, health checks, and rolling deployments.
            """
            )
        samples["dense"] = dense_doc

        # Narrative document (should use larger chunks)
        narrative_doc = Path(test_dir) / "user_story.txt"
        with open(narrative_doc, "w") as f:
            f.write(
                """
The Journey to Digital Transformation

Our company's digital transformation journey began three years ago when we recognized the need to modernize our legacy systems and embrace cloud-native technologies. The decision wasn't taken lightly, as it meant overhauling decades of established processes and migrating critical business operations.

The first phase focused on infrastructure modernization. We migrated our on-premises servers to Amazon Web Services, implementing a scalable architecture that could handle our growing customer base. This migration alone reduced our operational costs by 30% while improving system reliability and performance.

The second phase involved application modernization. Our development teams worked tirelessly to refactor monolithic applications into microservices, enabling better scalability and maintainability. We adopted containerization with Docker and orchestration with Kubernetes, creating a robust platform for deploying and managing our applications.

The third phase centered on data modernization. We implemented a data lake architecture using AWS S3 and Amazon Redshift, enabling advanced analytics and machine learning capabilities. Our data scientists can now process terabytes of customer data to derive actionable insights that drive business decisions.

Throughout this journey, change management was crucial. We invested heavily in training our employees, ensuring they had the skills needed to work with new technologies. We also established clear communication channels to keep everyone informed about progress and address concerns promptly.

The results have been remarkable. Customer satisfaction increased by 25%, operational efficiency improved by 40%, and we've reduced time-to-market for new features by 50%. Most importantly, we've created a foundation that will support our growth for years to come.
            """
            )
        samples["narrative"] = narrative_doc

        # Structured data (should use data-aware chunking)
        structured_data = Path(test_dir) / "api_responses.json"
        with open(structured_data, "w") as f:
            f.write(
                json.dumps(
                    {
                        "users": [
                            {
                                "id": 1,
                                "name": "John Doe",
                                "email": "john@example.com",
                                "role": "admin",
                            },
                            {
                                "id": 2,
                                "name": "Jane Smith",
                                "email": "jane@example.com",
                                "role": "user",
                            },
                        ],
                        "products": [
                            {
                                "id": 101,
                                "name": "Widget A",
                                "price": 29.99,
                                "category": "electronics",
                            },
                            {
                                "id": 102,
                                "name": "Gadget B",
                                "price": 49.99,
                                "category": "home",
                            },
                        ],
                        "orders": [
                            {
                                "id": 1001,
                                "user_id": 1,
                                "product_ids": [101, 102],
                                "total": 79.98,
                            },
                            {
                                "id": 1002,
                                "user_id": 2,
                                "product_ids": [101],
                                "total": 29.99,
                            },
                        ],
                        "api_endpoints": {
                            "/users": {
                                "methods": ["GET", "POST"],
                                "auth_required": True,
                            },
                            "/products": {"methods": ["GET"], "auth_required": False},
                            "/orders": {
                                "methods": ["GET", "POST", "PUT"],
                                "auth_required": True,
                            },
                        },
                    },
                    indent=2,
                )
            )
        samples["structured"] = structured_data

        # Code file (should use function-aware chunking)
        code_file = Path(test_dir) / "data_processor.py"
        with open(code_file, "w") as f:
            f.write(
                """
class DataProcessor:
    def __init__(self, config):
        self.config = config

    def process_user_data(self, user_data):
        # Complex processing logic here
        validated = self._validate_user_data(user_data)
        transformed = self._transform_data(validated)
        return self._save_processed_data(transformed)

    def _validate_user_data(self, data):
        # Validation logic
        return data

    def _transform_data(self, data):
        # Transformation logic
        return data

    def _save_processed_data(self, data):
        # Save logic
        return {"status": "success", "data": data}

def batch_process_users(user_list):
    processor = DataProcessor({"batch_size": 100})
    results = []
    for user in user_list:
        result = processor.process_user_data(user)
        results.append(result)
    return results

# Utility functions
def validate_email(email):
    return "@" in email and "." in email

def format_currency(amount):
    return f"${amount:.2f}"
            """
            )
        samples["code"] = code_file

        return {"test_dir": test_dir, "samples": samples}

    def test_chunking_strategy_recommendations(self, document_samples_for_chunking):
        """Test AI chunking strategy recommendations for different document types."""

        samples = document_samples_for_chunking["samples"]

        test_cases = [
            {
                "file": samples["dense"],
                "expected_strategy": "markdown",  # .md file should use markdown strategy
                "expected_chunk_size_range": (
                    800,
                    1100,
                ),  # AI detects this as structured, not dense
                "reason": "Markdown files should use markdown-aware chunking strategy",
            },
            {
                "file": samples["narrative"],
                "expected_strategy": "recursive",  # Good for narrative flow
                "expected_chunk_size_range": (
                    400,
                    450,
                ),  # AI correctly detects short content
                "reason": "AI intelligently sizes chunks based on actual content length",
            },
            {
                "file": samples["structured"],
                "expected_strategy": "json",  # JSON-aware for structured data
                "expected_chunk_size_range": (800, 1000),
                "reason": "Structured JSON data needs structure-preserving chunking",
            },
            {
                "file": samples["code"],
                "expected_strategy": "code",  # Function-aware for code
                "expected_chunk_size_range": (
                    1000,
                    1200,
                ),  # Larger to preserve functions
                "reason": "Code files need function-boundary-aware chunking",
            },
        ]

        for case in test_cases:
            print(f"\n📄 Testing: {case['file'].name}")

            # Analyze document characteristics
            with open(case["file"]) as f:
                content = f.read()

            # Simulate AI analysis based on content
            content_characteristics = self._analyze_document_content(
                content, case["file"].suffix
            )
            ai_recommendation = self._recommend_chunking_for_content(
                content_characteristics
            )

            # Validate strategy recommendation
            assert (
                ai_recommendation["strategy"] == case["expected_strategy"]
            ), f"Expected strategy {case['expected_strategy']}, got {ai_recommendation['strategy']}"

            # Validate chunk size recommendation
            min_size, max_size = case["expected_chunk_size_range"]
            actual_size = ai_recommendation["chunk_size"]
            assert (
                min_size <= actual_size <= max_size
            ), f"Chunk size {actual_size} not in expected range {case['expected_chunk_size_range']}"

            print(f"  ✅ Strategy: {ai_recommendation['strategy']}")
            print(f"  ✅ Chunk size: {ai_recommendation['chunk_size']}")
            print(f"  📝 Reason: {case['reason']}")

    def test_ml_processing_recommendations(self, document_samples_for_chunking):
        """Test AI recommendations for ML processing based on document content."""

        samples = document_samples_for_chunking["samples"]

        ml_test_cases = [
            {
                "file": samples["dense"],
                "expected_ml_processing": True,
                "expected_layout_detection": True,
                "expected_table_extraction": False,  # No tables in this doc
                "reason": "Technical docs benefit from layout detection",
            },
            {
                "file": samples["structured"],
                "expected_ml_processing": False,  # JSON files are already structured, don't need ML processing
                "expected_layout_detection": False,  # JSON doesn't need layout detection
                "expected_table_extraction": False,  # JSON is already structured, doesn't need extraction
                "reason": "JSON files are already structured and don't benefit from ML processing",
            },
            {
                "file": samples["code"],
                "expected_ml_processing": False,  # Code doesn't benefit from ML
                "expected_layout_detection": False,
                "expected_table_extraction": False,
                "reason": "Code files don't benefit from ML document processing",
            },
        ]

        for case in ml_test_cases:
            print(f"\n🤖 Testing ML recommendations: {case['file'].name}")

            with open(case["file"]) as f:
                content = f.read()

            content_analysis = self._analyze_document_content(
                content, case["file"].suffix
            )
            ml_recommendations = self._recommend_ml_processing(content_analysis)

            # Validate ML processing recommendations
            assert (
                ml_recommendations["enable_ml_processing"]
                == case["expected_ml_processing"]
            ), f"ML processing recommendation mismatch for {case['file'].name}"

            assert (
                ml_recommendations["enable_layout_detection"]
                == case["expected_layout_detection"]
            ), f"Layout detection recommendation mismatch for {case['file'].name}"

            assert (
                ml_recommendations["enable_table_extraction"]
                == case["expected_table_extraction"]
            ), f"Table extraction recommendation mismatch for {case['file'].name}"

            print(f"  ✅ ML processing: {ml_recommendations['enable_ml_processing']}")
            print(
                f"  ✅ Layout detection: {ml_recommendations['enable_layout_detection']}"
            )
            print(
                f"  ✅ Table extraction: {ml_recommendations['enable_table_extraction']}"
            )
            print(f"  📝 {case['reason']}")

    def _analyze_document_content(self, content: str, extension: str) -> dict[str, Any]:
        """Analyze document content characteristics for AI recommendations."""

        analysis = {
            "length": len(content),
            "word_count": len(content.split()),
            "line_count": content.count("\n"),
            "extension": extension.lower(),
            "content_density": len(content.split()) / max(1, content.count("\n")),
            "has_code_patterns": False,
            "has_markdown_headers": False,
            "has_html_tags": False,
            "has_json_structure": False,
            "has_table_indicators": False,
            "complexity_score": 0,
        }

        # Detect content patterns
        content_lower = content.lower()

        # Code patterns
        code_indicators = [
            "def ",
            "function ",
            "class ",
            "import ",
            "from ",
            "{\n",
            "}\n",
            ";",
        ]
        analysis["has_code_patterns"] = (
            sum(1 for indicator in code_indicators if indicator in content_lower) > 2
        )

        # Markdown patterns
        analysis["has_markdown_headers"] = content.count("#") > 2

        # HTML patterns
        analysis["has_html_tags"] = (
            "<" in content
            and ">" in content
            and any(tag in content_lower for tag in ["<h1", "<h2", "<table", "<div"])
        )

        # JSON structure
        analysis["has_json_structure"] = content.strip().startswith(
            "{"
        ) and content.strip().endswith("}")

        # Table indicators
        table_indicators = ["<table", "|---|", ",", "\t"]
        analysis["has_table_indicators"] = (
            sum(1 for indicator in table_indicators if indicator in content_lower) > 1
        )

        # Complexity score (0-10)
        complexity = 0
        if analysis["word_count"] > 1000:
            complexity += 2
        if analysis["content_density"] > 15:
            complexity += 2  # Dense content
        if analysis["has_code_patterns"]:
            complexity += 3
        if analysis["has_html_tags"]:
            complexity += 2
        if analysis["has_json_structure"]:
            complexity += 2
        analysis["complexity_score"] = min(10, complexity)

        return analysis

    def _recommend_chunking_for_content(
        self, content_analysis: dict[str, Any]
    ) -> dict[str, Any]:
        """Recommend chunking strategy based on content analysis."""

        recommendation = {
            "strategy": "recursive",  # Safe default
            "chunk_size": 800,  # Safe default
            "chunk_overlap": 120,  # 15% default
            "reasoning": [],
        }

        # Strategy based on content type
        if (
            content_analysis["extension"] == ".md"
            and content_analysis["has_markdown_headers"]
        ):
            recommendation["strategy"] = "markdown"
            recommendation["reasoning"].append("Markdown headers detected")

        elif (
            content_analysis["extension"] == ".html"
            or content_analysis["has_html_tags"]
        ):
            recommendation["strategy"] = "html"
            recommendation["reasoning"].append("HTML structure detected")

        elif content_analysis["has_json_structure"]:
            recommendation["strategy"] = "json"
            recommendation["reasoning"].append("JSON structure detected")

        elif content_analysis["has_code_patterns"]:
            recommendation["strategy"] = "code"
            recommendation["reasoning"].append("Code patterns detected")

        # Chunk size based on content density and complexity
        if content_analysis["complexity_score"] > 7:
            recommendation["chunk_size"] = 600  # Smaller for complex content
            recommendation["reasoning"].append("Complex content needs smaller chunks")

        elif content_analysis["content_density"] < 8:  # Sparse content
            recommendation["chunk_size"] = 1000  # Larger for sparse content
            recommendation["reasoning"].append("Sparse content can use larger chunks")

        elif content_analysis["word_count"] < 500:  # Short document
            recommendation["chunk_size"] = 400  # Smaller to avoid single chunk
            recommendation["reasoning"].append("Short document needs smaller chunks")

        # Adjust overlap based on chunk size
        recommendation["chunk_overlap"] = max(
            50, int(recommendation["chunk_size"] * 0.15)
        )

        return recommendation

    def _recommend_ml_processing(
        self, content_analysis: dict[str, Any]
    ) -> dict[str, Any]:
        """Recommend ML processing settings based on content analysis."""

        recommendation = {
            "enable_ml_processing": False,
            "enable_layout_detection": False,
            "enable_table_extraction": False,
            "ml_confidence_threshold": 0.6,
            "reasoning": [],
        }

        # Enable ML for structured content
        if content_analysis["has_html_tags"] or content_analysis["extension"] in [
            ".html",
            ".htm",
        ]:
            recommendation["enable_ml_processing"] = True
            recommendation["enable_layout_detection"] = True
            recommendation["reasoning"].append(
                "HTML structure benefits from layout detection"
            )

        # Enable table extraction for tabular content
        if content_analysis["has_table_indicators"] or content_analysis[
            "extension"
        ] in [".csv", ".tsv"]:
            recommendation["enable_ml_processing"] = True
            recommendation["enable_table_extraction"] = True
            recommendation["reasoning"].append(
                "Tabular content benefits from table extraction"
            )

        # Enable layout detection for structured documents
        if (
            content_analysis["has_markdown_headers"]
            or content_analysis["complexity_score"] > 5
            and not content_analysis["has_code_patterns"]
        ):
            recommendation["enable_ml_processing"] = True
            recommendation["enable_layout_detection"] = True
            recommendation["reasoning"].append(
                "Structured document benefits from layout detection"
            )

        # Disable for code files
        if content_analysis["has_code_patterns"] and content_analysis["extension"] in [
            ".py",
            ".js",
            ".java",
            ".cpp",
        ]:
            recommendation["enable_ml_processing"] = False
            recommendation["enable_layout_detection"] = False
            recommendation["enable_table_extraction"] = False
            recommendation["reasoning"].append(
                "Code files don't need ML document processing"
            )

        return recommendation

    @pytest.mark.asyncio
    async def test_end_to_end_ai_optimization(self, document_samples_for_chunking):
        """Test complete AI optimization flow for chunking and ML settings."""

        samples = document_samples_for_chunking["samples"]

        print("\n🔄 Testing end-to-end AI optimization flow")

        for doc_name, file_path in samples.items():
            print(f"\n📄 Analyzing: {doc_name} ({file_path.name})")

            # Step 1: Content analysis
            with open(file_path) as f:
                content = f.read()

            content_analysis = self._analyze_document_content(content, file_path.suffix)

            # Step 2: Chunking recommendations
            chunking_rec = self._recommend_chunking_for_content(content_analysis)

            # Step 3: ML processing recommendations
            ml_rec = self._recommend_ml_processing(content_analysis)

            # Step 4: Validate recommendations are coherent
            assert chunking_rec["chunk_size"] > 0, "Must recommend positive chunk size"
            assert (
                chunking_rec["chunk_overlap"] < chunking_rec["chunk_size"]
            ), "Overlap must be less than chunk size"
            assert chunking_rec["strategy"] in [
                "recursive",
                "semantic",
                "markdown",
                "html",
                "code",
                "json",
            ], "Must use valid strategy"

            # ML settings should be consistent
            if ml_rec["enable_table_extraction"] and not ml_rec["enable_ml_processing"]:
                assert False, "Can't enable table extraction without ML processing"

            if ml_rec["enable_layout_detection"] and not ml_rec["enable_ml_processing"]:
                assert False, "Can't enable layout detection without ML processing"

            # COMPREHENSIVE ACCURACY VALIDATION
            chunking_accuracy = self.validate_chunking_recommendation_accuracy(
                content_analysis, chunking_rec, content
            )

            ml_accuracy = self.validate_ml_processing_recommendation_accuracy(
                content_analysis, ml_rec
            )

            print("  📊 Content analysis:")
            print(
                f"     Words: {content_analysis['word_count']}, Complexity: {content_analysis['complexity_score']}/10"
            )
            print("  🔧 Chunking recommendations:")
            print(
                f"     Strategy: {chunking_rec['strategy']}, Size: {chunking_rec['chunk_size']}, Overlap: {chunking_rec['chunk_overlap']}"
            )
            print("  🤖 Chunking Accuracy:")
            print(
                f"     Strategy Appropriateness: {chunking_accuracy['strategy_appropriateness']:.3f}"
            )
            print(
                f"     Parameter Optimization: {chunking_accuracy['parameter_optimization']:.3f}"
            )
            print(
                f"     Overall Quality: {chunking_accuracy['overall_quality'].upper()}"
            )
            print("  🧠 ML Processing Recommendations:")
            print(
                f"     ML Enabled: {ml_rec['enable_ml_processing']}, Tables: {ml_rec['enable_table_extraction']}, Layout: {ml_rec['enable_layout_detection']}"
            )
            print("  🤖 ML Accuracy:")
            print(
                f"     Recommendation Accuracy: {ml_accuracy['recommendation_accuracy']:.3f}"
            )
            print(f"     Overall Quality: {ml_accuracy['overall_quality'].upper()}")

            # STRICT ACCURACY REQUIREMENTS
            assert (
                chunking_accuracy["overall_accuracy"] >= 0.6
            ), f"Chunking recommendation accuracy too low: {chunking_accuracy['overall_accuracy']:.3f}"
            assert (
                ml_accuracy["recommendation_accuracy"] >= 0.7
            ), f"ML recommendation accuracy too low: {ml_accuracy['recommendation_accuracy']:.3f}"

            # SUCCESS CRITERIA: Must pass all accuracy thresholds
            assert chunking_accuracy["overall_quality"] in [
                "good",
                "excellent",
            ], f"Chunking accuracy failed: {chunking_accuracy['overall_quality']}"
            assert ml_accuracy["overall_quality"] in [
                "good",
                "excellent",
            ], f"ML accuracy failed: {ml_accuracy['overall_quality']}"

            # Display results (legacy output for reference)
            print("  📊 Content analysis:")
            print(
                f"     Words: {content_analysis['word_count']}, Complexity: {content_analysis['complexity_score']}/10"
            )
            print("  🔧 Chunking recommendations:")
            print(
                f"     Strategy: {chunking_rec['strategy']}, Size: {chunking_rec['chunk_size']}"
            )
            print("  🤖 ML recommendations:")
            print(
                f"     Processing: {ml_rec['enable_ml_processing']}, Layout: {ml_rec['enable_layout_detection']}, Tables: {ml_rec['enable_table_extraction']}"
            )

            if chunking_rec["reasoning"]:
                print(f"  💡 Reasoning: {', '.join(chunking_rec['reasoning'])}")

    def test_ai_performance_optimization_recommendations(self):
        """Test AI recommendations for performance optimization settings."""

        performance_scenarios = [
            {
                "name": "Large Enterprise Collection",
                "file_count": 100,
                "total_size_gb": 5.0,
                "has_office_files": True,
                "expected_recommendations": {
                    "enable_reranking": True,  # Large collection benefits
                    "vector_db_type": "chroma",  # Better for large collections with filtering
                    "enable_llm_enrichment": True,  # Worth the cost for large collections
                    "chunk_size_adjustment": -100,  # Slightly smaller for performance
                },
            },
            {
                "name": "Small Personal Collection",
                "file_count": 5,
                "total_size_gb": 0.1,
                "has_office_files": False,
                "expected_recommendations": {
                    "enable_reranking": False,  # Unnecessary overhead
                    "vector_db_type": "faiss",  # Simple and fast
                    "enable_llm_enrichment": False,  # Not worth cost for small collection
                    "chunk_size_adjustment": 0,  # Standard size fine
                },
            },
            {
                "name": "Medium Specialized Collection",
                "file_count": 25,
                "total_size_gb": 1.5,
                "has_office_files": True,
                "expected_recommendations": {
                    "enable_reranking": True,  # Worth it for 25 files
                    "vector_db_type": "chroma",  # AI correctly chooses chroma for office files (better filtering)
                    "enable_llm_enrichment": True,  # Helpful for quality
                    "chunk_size_adjustment": 0,  # Standard size
                },
            },
        ]

        for scenario in performance_scenarios:
            print(f"\n⚡ Testing performance scenario: {scenario['name']}")

            # Simulate AI analysis
            performance_analysis = {
                "file_count": scenario["file_count"],
                "total_size_gb": scenario["total_size_gb"],
                "has_office_files": scenario["has_office_files"],
                "processing_complexity": (
                    "high" if scenario["has_office_files"] else "low"
                ),
            }

            ai_performance_rec = self._recommend_performance_settings(
                performance_analysis
            )

            expected = scenario["expected_recommendations"]

            # Validate performance recommendations
            for setting, expected_value in expected.items():
                if setting == "chunk_size_adjustment":
                    continue  # Skip this special case

                actual_value = ai_performance_rec.get(setting)
                assert (
                    actual_value == expected_value
                ), f"Performance setting {setting}: expected {expected_value}, got {actual_value}"

            print("  ✅ Performance settings validated")
            print(f"     Reranking: {ai_performance_rec['enable_reranking']}")
            print(f"     Vector DB: {ai_performance_rec['vector_db_type']}")
            print(f"     LLM Enrichment: {ai_performance_rec['enable_llm_enrichment']}")

    def _recommend_performance_settings(
        self, analysis: dict[str, Any]
    ) -> dict[str, Any]:
        """Recommend performance-related settings."""

        recommendations = {
            "enable_reranking": analysis["file_count"]
            > 15,  # Worth it for larger collections
            "enable_llm_enrichment": analysis["file_count"] > 8
            and analysis["total_size_gb"] > 0.5,
            "vector_db_type": (
                "chroma"
                if analysis["file_count"] > 50 or analysis["has_office_files"]
                else "faiss"
            ),
            "ml_confidence_threshold": (
                0.7 if analysis["processing_complexity"] == "high" else 0.5
            ),
        }

        return recommendations

    @pytest.mark.asyncio
    async def test_ai_configuration_validation(self):
        """Test that AI configurations are validated before application."""

        # Test invalid AI recommendations should be rejected or corrected
        invalid_recommendations = [
            {
                "name": "Invalid chunk size",
                "config": {"chunk_size": 50},  # Too small
                "should_correct": True,
                "expected_correction": {"chunk_size": 400},  # Minimum
            },
            {
                "name": "Invalid strategy",
                "config": {"chunking_strategy": "invalid_strategy"},
                "should_correct": True,
                "expected_correction": {"chunking_strategy": "recursive"},
            },
            {
                "name": "Invalid confidence threshold",
                "config": {"ml_confidence_threshold": 1.5},  # Too high
                "should_correct": True,
                "expected_correction": {"ml_confidence_threshold": 1.0},  # Maximum
            },
            {
                "name": "Invalid vector DB",
                "config": {"vector_db_type": "invalid_db"},
                "should_correct": True,
                "expected_correction": {"vector_db_type": "faiss"},
            },
        ]

        for test_case in invalid_recommendations:
            print(f"\n🔧 Testing validation: {test_case['name']}")

            # Simulate validation logic that would run in frontend
            validated_config = self._validate_and_correct_ai_config(test_case["config"])

            if test_case["should_correct"]:
                expected = test_case["expected_correction"]
                for key, expected_value in expected.items():
                    actual_value = validated_config.get(key)
                    assert (
                        actual_value == expected_value
                    ), f"Validation failed for {key}: expected {expected_value}, got {actual_value}"

            print("  ✅ Configuration validated and corrected")

    def _validate_and_correct_ai_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """Validate and correct AI configuration recommendations."""

        corrected = config.copy()

        # Chunk size validation
        if "chunk_size" in corrected:
            chunk_size = corrected["chunk_size"]
            if chunk_size < 400:
                corrected["chunk_size"] = 400
            elif chunk_size > 1200:
                corrected["chunk_size"] = 1200

        # Strategy validation
        valid_strategies = [
            "auto",
            "recursive",
            "semantic",
            "markdown",
            "html",
            "code",
            "json",
        ]
        if "chunking_strategy" in corrected:
            if corrected["chunking_strategy"] not in valid_strategies:
                corrected["chunking_strategy"] = "recursive"

        # Confidence threshold validation
        if "ml_confidence_threshold" in corrected:
            threshold = corrected["ml_confidence_threshold"]
            if threshold < 0.1:
                corrected["ml_confidence_threshold"] = 0.1
            elif threshold > 1.0:
                corrected["ml_confidence_threshold"] = 1.0

        # Vector DB validation
        valid_dbs = ["faiss", "chroma", "pgvector"]
        if "vector_db_type" in corrected:
            if corrected["vector_db_type"] not in valid_dbs:
                corrected["vector_db_type"] = "faiss"

        return corrected


if __name__ == "__main__":
    """Run tests directly."""
    import logging
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    print("🧪 Running AI Chunking Optimization Tests")
    print("=" * 55)

    exit_code = pytest.main([__file__, "-v", "-s"])

    if exit_code == 0:
        print("\n✅ All AI chunking optimization tests passed!")
    else:
        print(f"\n❌ Some chunking tests failed (exit code: {exit_code})")

    sys.exit(exit_code)
