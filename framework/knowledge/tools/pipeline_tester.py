#!/usr/bin/env python3
"""
🔄 Pipeline Integration Tester

Comprehensive end-to-end testing for the knowledge framework pipeline.
Tests complete data flow from document input to search results.

Usage:
    python pipeline_tester.py --all                    # Test all strategies
    python pipeline_tester.py --strategy markdown      # Test specific strategy
    python pipeline_tester.py --document test.md       # Test with custom document
"""

import argparse
import asyncio
import sys
import time
from pathlib import Path
from typing import Any

# Add framework to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))

from framework.knowledge.chunking import (
    ChunkingConfig,
    MarkdownChunker,
    RecursiveChunker,
)
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.metadata_extractor import metadata_extractor


class PipelineTester:
    """Comprehensive pipeline testing for the knowledge framework."""

    def __init__(self):
        self.test_documents = self.get_test_documents()

    def get_test_documents(self) -> dict[str, str]:
        """Get comprehensive test document suite."""
        return {
            "simple_markdown": """# Introduction

This is a simple markdown document with basic content.

## Section 1

Some content in the first section.

## Section 2

More content in the second section.

# Conclusion

This concludes the document.""",
            "complex_markdown": """# Main Title

This is an introduction with **bold text** and *italic text*.

## Background

### Subsection A

Detailed background information here.

### Subsection B

More background details with a list:
- Item 1
- Item 2
- Item 3

## Implementation

Here's the implementation section.

### Code Example

```python
def example():
    print("Hello, World!")
```

## Results

The results show that...

# Conclusion

In conclusion, this approach works well.""",
            "plain_text": """This is a plain text document.

It contains multiple paragraphs of content.

Each paragraph is separated by blank lines.

The content continues here with more text.

This should be sufficient for testing basic chunking.""",
            "empty_headers": """# First Header

Content here.

#

Empty header above.

## Valid Header

More content.""",
            "single_line": "This is just a single line of text.",
            "very_long": "Word " * 1000,  # 1000 words
        }

    async def run_comprehensive_test(
        self, strategies: list[str] = None
    ) -> dict[str, Any]:
        """Run comprehensive pipeline tests."""
        if strategies is None:
            strategies = ["recursive", "markdown"]

        print("🚀 Starting Comprehensive Pipeline Test")
        print("=" * 60)

        results = {}
        overall_start = time.time()

        for strategy in strategies:
            print(f"\n🔧 Testing {strategy.upper()} Strategy")
            print("-" * 40)

            strategy_results = {}
            strategy_start = time.time()

            for doc_name, content in self.test_documents.items():
                print(f"  📄 Testing {doc_name}...")
                doc_start = time.time()

                try:
                    result = await self.test_document_pipeline(
                        content, strategy, doc_name
                    )
                    result["duration"] = time.time() - doc_start
                    strategy_results[doc_name] = result

                    status = "✅" if result["success"] else "❌"
                    print(
                        f"  {status} {doc_name}: {result.get('chunks_created', 'ERROR')} chunks ({time.time() - doc_start:.2f}s)"
                    )
                except Exception as e:
                    error_result = {
                        "success": False,
                        "error": str(e),
                        "duration": time.time() - doc_start,
                        "stage": "unknown",
                    }
                    strategy_results[doc_name] = error_result
                    print(f"  ❌ {doc_name}: ERROR ({time.time() - doc_start:.2f}s)")
            strategy_results["_duration"] = time.time() - strategy_start
            results[strategy] = strategy_results

        results["_total_duration"] = time.time() - overall_start
        results["_summary"] = self.generate_summary(results)

        self.print_comprehensive_report(results)
        return results

    async def test_document_pipeline(
        self, content: str, strategy: str, doc_name: str
    ) -> dict[str, Any]:
        """Test complete pipeline for a single document."""
        try:
            # Stage 1: Metadata Extraction
            metadata = await metadata_extractor.extract_metadata(
                f"{doc_name}.md", content
            )

            # Stage 2: Knowledge Base Setup
            kb = KnowledgeBase(
                source_paths=[],  # No file sources for this test
                chunking_strategy=strategy,
                vector_db_type="faiss",  # Use FAISS for testing
            )

            await kb.initialize()

            # Stage 3: Document Processing (simulate adding document)
            # For testing, we'll manually create chunks and add them
            chunks = await self.create_chunks_with_strategy(content, strategy, metadata)

            if not chunks:
                return {
                    "success": False,
                    "error": "No chunks created",
                    "stage": "chunking",
                }

            # Stage 4: Simulate adding to vector DB
            # (In real KB this would happen automatically)
            await self.simulate_vector_db_addition(kb, chunks)

            # Stage 5: Search Testing
            search_results = await kb.search("content", top_k=5)

            # Stage 6: Validation
            validation = self.validate_pipeline_results(
                chunks, search_results, metadata
            )

            return {
                "success": validation["valid"],
                "chunks_created": len(chunks),
                "search_results": len(search_results),
                "metadata_fields": validation["metadata_fields"],
                "issues": validation["issues"],
                "stage": "complete",
            }

        except Exception as e:
            return {"success": False, "error": str(e), "stage": "pipeline_setup"}

    async def create_chunks_with_strategy(
        self, content: str, strategy: str, metadata: Any
    ) -> list:
        """Create chunks using specified strategy."""
        config = ChunkingConfig(chunk_size=200, chunk_overlap=50)

        if strategy == "recursive":
            chunker = RecursiveChunker(config)
        elif strategy == "markdown":
            chunker = MarkdownChunker(config)
        else:
            raise ValueError(f"Unsupported strategy: {strategy}")

        # Create document metadata dict
        doc_metadata = {
            "source_file": "test.md",
            "title": getattr(metadata, "title", None),
            "author": getattr(metadata, "author", None),
            "headers": getattr(metadata, "headers", []),
            "file_size": len(content),
            "mime_type": "text/markdown",
        }

        chunks = await chunker.chunk_text_with_metadata(content, metadata=doc_metadata)
        return chunks

    async def simulate_vector_db_addition(self, kb: KnowledgeBase, chunks: list):
        """Simulate adding chunks to vector database."""
        # In a real implementation, this would be handled by the KB
        # For testing, we just verify the vector DB is accessible
        if hasattr(kb, "_vector_db") and kb._vector_db:
            # Vector DB is initialized
            pass
        else:
            raise Exception("Vector database not properly initialized")

    def validate_pipeline_results(
        self, chunks: list, search_results: list, metadata: Any
    ) -> dict[str, Any]:
        """Validate that pipeline produced correct results."""
        issues = []
        valid = True

        # Check chunks have required metadata
        required_fields = [
            "chunk_position",
            "chunk_length",
            "prev_chunk_id",
            "next_chunk_id",
        ]

        for i, chunk in enumerate(chunks):
            for field in required_fields:
                if isinstance(chunk.metadata, dict):
                    if field not in chunk.metadata:
                        issues.append(f"Chunk {i} missing {field}")
                        valid = False
                else:
                    if not hasattr(chunk.metadata, field):
                        issues.append(f"Chunk {i} missing {field}")
                        valid = False

        # Check search results
        if not search_results:
            issues.append("No search results returned")
            valid = False
        else:
            # Check search results have metadata
            for result in search_results:
                if not hasattr(result, "metadata"):
                    issues.append("Search result missing metadata")
                    valid = False
                    break

        # Check metadata preservation
        metadata_fields = set()
        if chunks:
            first_chunk = chunks[0]
            if isinstance(first_chunk.metadata, dict):
                metadata_fields = set(first_chunk.metadata.keys())
            else:
                metadata_fields = {
                    attr
                    for attr in dir(first_chunk.metadata)
                    if not attr.startswith("_") and hasattr(first_chunk.metadata, attr)
                }

        return {
            "valid": valid,
            "issues": issues,
            "metadata_fields": len(metadata_fields),
            "metadata_field_names": list(metadata_fields),
        }

    async def run_strategy_comparison(
        self, strategies: list[str] = None
    ) -> dict[str, Any]:
        """Compare different chunking strategies."""
        if strategies is None:
            strategies = ["recursive", "markdown"]

        print("⚖️  Strategy Comparison Test")
        print("=" * 50)

        comparison_data = {}

        for strategy in strategies:
            print(f"\n🔧 Analyzing {strategy} strategy...")

            strategy_stats = {
                "total_chunks": 0,
                "total_metadata_fields": 0,
                "success_rate": 0,
                "avg_chunk_size": 0,
                "issues": [],
            }

            successful_tests = 0

            for doc_name, content in self.test_documents.items():
                try:
                    result = await self.test_document_pipeline(
                        content, strategy, doc_name
                    )

                    if result["success"]:
                        successful_tests += 1
                        strategy_stats["total_chunks"] += result["chunks_created"]
                        strategy_stats["total_metadata_fields"] += result[
                            "metadata_fields"
                        ]
                    else:
                        strategy_stats["issues"].extend(result.get("issues", []))

                except Exception as e:
                    strategy_stats["issues"].append(f"{doc_name}: {e}")

            strategy_stats["success_rate"] = (
                successful_tests / len(self.test_documents)
            ) * 100
            if successful_tests > 0:
                strategy_stats["avg_chunk_size"] = (
                    strategy_stats["total_chunks"] / successful_tests
                )

            comparison_data[strategy] = strategy_stats

        self.print_strategy_comparison(comparison_data)
        return comparison_data

    def generate_summary(self, results: dict[str, Any]) -> dict[str, Any]:
        """Generate overall test summary."""
        summary = {
            "strategies_tested": len([k for k in results if not k.startswith("_")]),
            "documents_tested": len(self.test_documents),
            "total_tests": 0,
            "successful_tests": 0,
            "total_duration": results.get("_total_duration", 0),
            "issues": [],
        }

        for strategy, docs in results.items():
            if strategy.startswith("_"):
                continue

            for doc_name, result in docs.items():
                if doc_name.startswith("_"):
                    continue

                summary["total_tests"] += 1
                if result.get("success", False):
                    summary["successful_tests"] += 1
                else:
                    issues = result.get("issues", [])
                    if issues:
                        summary["issues"].extend(issues)

        summary["success_rate"] = (
            (summary["successful_tests"] / summary["total_tests"] * 100)
            if summary["total_tests"] > 0
            else 0
        )

        return summary

    def print_comprehensive_report(self, results: dict[str, Any]):
        """Print detailed test report."""
        summary = results["_summary"]

        print("\n" + "=" * 70)
        print("📊 COMPREHENSIVE PIPELINE TEST REPORT")
        print("=" * 70)

        print("\n🎯 OVERVIEW")
        print(f"   Strategies tested: {summary['strategies_tested']}")
        print(f"   Documents tested: {summary['documents_tested']}")
        print(f"   Total tests: {summary['total_tests']}")
        print(f"   Success rate: {summary['success_rate']:.1f}%")
        print(f"   Total duration: {summary['total_duration']:.2f}s")
        if summary["success_rate"] >= 95:
            print("   ✅ EXCELLENT: Pipeline is robust")
        elif summary["success_rate"] >= 80:
            print("   ⚠️  GOOD: Minor issues to address")
        else:
            print("   ❌ CRITICAL: Major pipeline issues detected")

        # Strategy breakdown
        print("\n🔧 STRATEGY BREAKDOWN")
        for strategy, docs in results.items():
            if strategy.startswith("_"):
                continue

            successful = sum(
                1
                for r in docs.values()
                if isinstance(r, dict) and r.get("success", False)
            )
            total = len(
                [
                    r
                    for r in docs.values()
                    if isinstance(r, dict) and not r.get("doc_name", "").startswith("_")
                ]
            )
            success_rate = (successful / total * 100) if total > 0 else 0

            print(
                f"   {strategy.upper()}: {successful}/{total} tests passed ({success_rate:.1f}%)"
            )

            # Show failures
            failures = [
                (name, r)
                for name, r in docs.items()
                if isinstance(r, dict)
                and not r.get("success", False)
                and not name.startswith("_")
            ]
            if failures:
                print("     ❌ Failures:")
                for name, result in failures[:3]:  # Show first 3
                    error = result.get("error", "Unknown error")
                    print(f"        • {name}: {error[:50]}...")
                if len(failures) > 3:
                    print(f"        ... and {len(failures) - 3} more")

        # Issues summary
        if summary["issues"]:
            print(f"\n⚠️  TOP ISSUES ({len(summary['issues'])})")
            # Group issues
            issue_counts = {}
            for issue in summary["issues"]:
                issue_counts[issue] = issue_counts.get(issue, 0) + 1

            for issue, count in sorted(
                issue_counts.items(), key=lambda x: x[1], reverse=True
            )[:5]:
                print(f"   {count}x: {issue[:60]}...")

    def print_strategy_comparison(self, comparison_data: dict[str, Any]):
        """Print strategy comparison report."""
        print("\n" + "=" * 50)
        print("⚖️  STRATEGY COMPARISON REPORT")
        print("=" * 50)

        print("<15")
        print("-" * 50)

        for strategy, stats in comparison_data.items():
            success_rate = stats["success_rate"]
            avg_chunks = stats["avg_chunk_size"]
            issues = len(stats["issues"])

            print(f"{strategy:<15} {success_rate:>6.1f}% {avg_chunks:>8.1f} avg chunks")
            if issues > 0:
                print(f"     Issues: {issues}")

        print("\n💡 RECOMMENDATIONS")
        best_strategy = max(comparison_data.items(), key=lambda x: x[1]["success_rate"])

        print(f"   Best performer: {best_strategy[0].upper()}")
        print(f"   Success rate: {best_strategy[1]['success_rate']:.1f}%")
        if best_strategy[1]["success_rate"] < 80:
            print("   ⚠️  All strategies need improvement")


async def run_quick_test(strategy: str = "recursive", document: str = None):
    """Run a quick test with specified parameters."""
    tester = PipelineTester()

    if document:
        # Test single document
        print(f"🧪 Quick test: {strategy} strategy on custom document")
        try:
            result = await tester.test_document_pipeline(document, strategy, "custom")
            if result["success"]:
                print("✅ Test passed")
                print(f"   Chunks: {result['chunks_created']}")
                print(f"   Search results: {result['search_results']}")
            else:
                print("❌ Test failed")
                print(f"   Error: {result.get('error', 'Unknown')}")
        except Exception as e:
            print(f"❌ Test failed with exception: {e}")
    else:
        # Test all documents with one strategy
        results = await tester.run_comprehensive_test([strategy])
        return results


def main():
    parser = argparse.ArgumentParser(description="Test knowledge framework pipeline")
    parser.add_argument(
        "--all", action="store_true", help="Run comprehensive test on all strategies"
    )
    parser.add_argument("--strategy", help="Test specific chunking strategy")
    parser.add_argument("--document", help="Path to document file to test")
    parser.add_argument("--compare", action="store_true", help="Compare all strategies")

    args = parser.parse_args()

    async def run():
        tester = PipelineTester()

        if args.all:
            await tester.run_comprehensive_test()
        elif args.compare:
            await tester.run_strategy_comparison()
        elif args.strategy:
            if args.document:
                # Read document
                try:
                    with open(args.document) as f:
                        content = f.read()
                    await run_quick_test(args.strategy, content)
                except Exception as e:
                    print(f"❌ Could not read document: {e}")
            else:
                await tester.run_comprehensive_test([args.strategy])
        else:
            print("❌ Specify --all, --strategy, or --compare")
            return

    asyncio.run(run())


if __name__ == "__main__":
    main()
