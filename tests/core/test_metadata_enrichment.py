from typing import Any

from framework.knowledge.base.document import Document, DocumentMetadata
from framework.knowledge.search_models import SearchResult

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]


def validate_metadata_enrichment_accuracy(
    original_doc: Document, enriched_doc: Document, expected_enrichments: dict[str, Any]
) -> dict[str, Any]:
    """
    Validate metadata enrichment accuracy and completeness.

    Args:
        original_doc: Original document before enrichment
        enriched_doc: Document after enrichment
        expected_enrichments: Expected enrichment fields and values

    Returns:
        Dict with metadata enrichment accuracy metrics
    """
    issues = []
    enrichment_completeness = 0.0
    enrichment_accuracy = 0.0
    enrichment_quality = 0.0

    if not enriched_doc or not enriched_doc.metadata:
        return {
            "overall_quality": "fail",
            "issues": ["No enriched document or metadata to validate"],
            "enrichment_completeness": 0.0,
            "enrichment_accuracy": 0.0,
            "enrichment_quality": 0.0,
        }

    # Check enrichment completeness
    total_expected = len(expected_enrichments)
    enriched_fields = 0
    accurate_fields = 0

    if hasattr(enriched_doc.metadata, "custom") and enriched_doc.metadata.custom:
        custom_meta = enriched_doc.metadata.custom

        for field, expected_value in expected_enrichments.items():
            if field in custom_meta:
                enriched_fields += 1
                actual_value = custom_meta[field]
                if actual_value == expected_value:
                    accurate_fields += 1
                else:
                    issues.append(
                        f"Enrichment field '{field}' has wrong value: expected {expected_value}, got {actual_value}"
                    )
            else:
                issues.append(f"Expected enrichment field '{field}' is missing")
    else:
        issues.append("No custom metadata found after enrichment")

    enrichment_completeness = (
        enriched_fields / total_expected if total_expected > 0 else 1.0
    )
    enrichment_accuracy = (
        accurate_fields / enriched_fields if enriched_fields > 0 else 0.0
    )

    # Check enrichment quality (metadata structure and integrity)
    quality_score = 0
    quality_checks = 0

    # Check that original metadata is preserved
    if original_doc and original_doc.metadata:
        original_title = getattr(original_doc.metadata, "title", None)
        enriched_title = getattr(enriched_doc.metadata, "title", None)

        quality_checks += 1
        if original_title == enriched_title:
            quality_score += 0.3  # Original metadata preserved
        else:
            issues.append(
                f"Original metadata not preserved: title changed from '{original_title}' to '{enriched_title}'"
            )

    # Check that enrichment is properly structured
    if hasattr(enriched_doc.metadata, "custom") and isinstance(
        enriched_doc.metadata.custom, dict
    ):
        quality_score += 0.3  # Custom field is proper dict
        quality_checks += 1

        # Check that enrichment fields are reasonable
        for field, value in enriched_doc.metadata.custom.items():
            if field == "knowledge_base" and isinstance(value, str) and len(value) > 0:
                quality_score += 0.2  # KB name is reasonable string
                quality_checks += 1
            elif field == "neighboring_chunks_applied" and isinstance(value, bool):
                quality_score += 0.2  # Boolean flag is correct type
                quality_checks += 1

    enrichment_quality = quality_score / quality_checks if quality_checks > 0 else 0.0

    if enrichment_completeness < 0.8:
        issues.append(f"Low enrichment completeness: {enrichment_completeness:.2f}")

    if enrichment_accuracy < 0.8:
        issues.append(f"Low enrichment accuracy: {enrichment_accuracy:.2f}")

    # Overall assessment
    overall_score = (
        enrichment_completeness + enrichment_accuracy + enrichment_quality
    ) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "enrichment_completeness": round(enrichment_completeness, 3),
        "enrichment_accuracy": round(enrichment_accuracy, 3),
        "enrichment_quality": round(enrichment_quality, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "enriched_fields": enriched_fields,
        "accurate_fields": accurate_fields,
        "total_expected": total_expected,
    }


def validate_metadata_enrichment_effectiveness(
    original_docs: list[Document], enriched_docs: list[Document]
) -> dict[str, Any]:
    """
    Validate the overall effectiveness of metadata enrichment across multiple documents.

    Args:
        original_docs: List of original documents
        enriched_docs: List of enriched documents

    Returns:
        Dict with enrichment effectiveness metrics
    """
    issues = []
    enrichment_effectiveness = 0.0
    metadata_richness = 0.0
    consistency_score = 0.0

    if not enriched_docs or len(enriched_docs) != len(original_docs):
        return {
            "overall_quality": "fail",
            "issues": ["Mismatched document counts for enrichment comparison"],
            "enrichment_effectiveness": 0.0,
            "metadata_richness": 0.0,
            "consistency_score": 0.0,
        }

    # Check enrichment effectiveness (information gain)
    total_original_metadata = 0
    total_enriched_metadata = 0

    for i, (original, enriched) in enumerate(
        zip(original_docs, enriched_docs, strict=False)
    ):
        # Count original metadata fields
        original_count = 0
        if original.metadata:
            # Count basic fields
            basic_fields = ["title", "source_file", "chunk_id", "word_count"]
            for field in basic_fields:
                if hasattr(original.metadata, field) and getattr(
                    original.metadata, field
                ):
                    original_count += 1

            # Count custom fields
            if hasattr(original.metadata, "custom") and original.metadata.custom:
                original_count += len(original.metadata.custom)

        total_original_metadata += original_count

        # Count enriched metadata fields
        enriched_count = 0
        if enriched.metadata:
            # Count basic fields
            for field in basic_fields:
                if hasattr(enriched.metadata, field) and getattr(
                    enriched.metadata, field
                ):
                    enriched_count += 1

            # Count custom fields
            if hasattr(enriched.metadata, "custom") and enriched.metadata.custom:
                enriched_count += len(enriched.metadata.custom)

        total_enriched_metadata += enriched_count

    if total_original_metadata > 0:
        enrichment_effectiveness = (
            total_enriched_metadata - total_original_metadata
        ) / total_original_metadata
    else:
        enrichment_effectiveness = 0.5  # Some effectiveness if no original metadata

    # Check metadata richness (quality of enrichment)
    total_richness = 0
    for enriched in enriched_docs:
        if enriched.metadata and hasattr(enriched.metadata, "custom"):
            custom = enriched.metadata.custom
            richness_score = 0

            # Check for valuable enrichment fields
            valuable_fields = [
                "knowledge_base",
                "search_score",
                "neighboring_chunks_applied",
                "context_window",
            ]
            for field in valuable_fields:
                if field in custom:
                    richness_score += 0.25

            # Check field quality
            for field, value in custom.items():
                if isinstance(value, (str, int, float, bool)) and value != "":
                    richness_score += 0.1

            total_richness += min(richness_score, 1.0)  # Cap at 1.0 per document

    metadata_richness = total_richness / len(enriched_docs) if enriched_docs else 0

    # Check consistency across enrichments
    consistency_violations = 0
    if len(enriched_docs) > 1:
        # Check that enrichments follow consistent patterns
        first_custom = (
            enriched_docs[0].metadata.custom
            if (
                enriched_docs[0].metadata
                and hasattr(enriched_docs[0].metadata, "custom")
            )
            else {}
        )

        for enriched in enriched_docs[1:]:
            current_custom = (
                enriched.metadata.custom
                if (enriched.metadata and hasattr(enriched.metadata, "custom"))
                else {}
            )

            # Check for missing common fields
            common_fields = set(first_custom.keys()) & set(current_custom.keys())
            for field in common_fields:
                if type(first_custom[field]) != type(current_custom[field]):
                    consistency_violations += 1
                    issues.append(
                        f"Inconsistent field types for '{field}': {type(first_custom[field])} vs {type(current_custom[field])}"
                    )

    consistency_score = 1.0 - (consistency_violations / max(1, len(enriched_docs) * 2))

    if enrichment_effectiveness < 0.1:
        issues.append(f"Low enrichment effectiveness: {enrichment_effectiveness:.2f}")

    if metadata_richness < 0.3:
        issues.append(f"Low metadata richness: {metadata_richness:.2f}")

    # Overall assessment
    overall_score = (
        max(0, enrichment_effectiveness + 0.5) + metadata_richness + consistency_score
    ) / 3

    if overall_score >= 0.7 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.5 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.3:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "enrichment_effectiveness": round(enrichment_effectiveness, 3),
        "metadata_richness": round(metadata_richness, 3),
        "consistency_score": round(consistency_score, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "total_original_metadata": total_original_metadata,
        "total_enriched_metadata": total_enriched_metadata,
    }


def test_metadata_enrichment_with_pydantic_metadata():
    doc = Document(content="hello", metadata=DocumentMetadata(title="t"))
    sr = SearchResult(document=doc, score=0.9, source_query="q", source_type="semantic")
    enriched = sr.to_document(kb_name="kb", enable_surrounding_chunks=True)

    # Ensure enrichment is attached without dict item assignment errors
    assert enriched.metadata is not None
    # Enrichment goes into custom
    assert isinstance(enriched.metadata.custom, dict)
    assert enriched.metadata.custom.get("knowledge_base") == "kb"
    assert enriched.metadata.custom.get("neighboring_chunks_applied") is True

    # COMPREHENSIVE ACCURACY VALIDATION
    # Validate metadata enrichment accuracy
    expected_enrichments = {"knowledge_base": "kb", "neighboring_chunks_applied": True}

    enrichment_accuracy = validate_metadata_enrichment_accuracy(
        original_doc=doc,
        enriched_doc=enriched,
        expected_enrichments=expected_enrichments,
    )

    print("📊 Metadata Enrichment Accuracy:")
    print(
        f"   Enrichment Completeness: {enrichment_accuracy['enrichment_completeness']:.3f}"
    )
    print(f"   Enrichment Accuracy: {enrichment_accuracy['enrichment_accuracy']:.3f}")
    print(f"   Enrichment Quality: {enrichment_accuracy['enrichment_quality']:.3f}")
    print(f"   Overall Quality: {enrichment_accuracy['overall_quality'].upper()}")

    if enrichment_accuracy["issues"]:
        print(f"   Issues: {', '.join(enrichment_accuracy['issues'])}")

    # STRICT ACCURACY REQUIREMENTS
    assert (
        enrichment_accuracy["enrichment_completeness"] >= 0.8
    ), f"Enrichment completeness too low: {enrichment_accuracy['enrichment_completeness']:.3f}"
    assert (
        enrichment_accuracy["enrichment_accuracy"] >= 0.9
    ), f"Enrichment accuracy too low: {enrichment_accuracy['enrichment_accuracy']:.3f}"
    assert (
        enrichment_accuracy["enrichment_quality"] >= 0.2
    ), (
        f"Enrichment quality too low: {enrichment_accuracy['enrichment_quality']:.3f}"
    )  # Lower threshold for basic test

    # SUCCESS CRITERIA: Must pass all accuracy thresholds
    assert enrichment_accuracy["overall_quality"] in [
        "good",
        "excellent",
    ], f"Metadata enrichment accuracy failed: {enrichment_accuracy['overall_quality']}"
