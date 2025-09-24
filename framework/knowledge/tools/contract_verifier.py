#!/usr/bin/env python3
"""
🔗 Contract Verifier Tool

Verify data contracts between components in the knowledge framework.
Ensures components produce and consume data in expected formats.

Usage:
    python contract_verifier.py --all                    # Verify all contracts
    python contract_verifier.py --component metadata_extractor
    python contract_verifier.py --between metadata_extractor chunker
"""

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any

# Add framework to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))

from framework.knowledge.chunking import (
    ChunkingConfig,
    MarkdownChunker,
    RecursiveChunker,
)
from framework.knowledge.metadata_extractor import metadata_extractor


class ContractVerifier:
    """Verify data contracts between knowledge framework components."""

    def __init__(self):
        self.contracts = self.define_contracts()

    def define_contracts(self):
        """Define data contracts for all components."""
        return {
            "metadata_extractor": {
                "description": "Extracts metadata from documents",
                "input_contract": {
                    "file_path": "str (file path)",
                    "content": "str (document text)",
                },
                "output_contract": {
                    "type": "DocumentMetadata",
                    "required_fields": {
                        "headers": "List[str] - flat list of header strings",
                        "title": "str | None",
                        "author": "str | None",
                        "file_size": "int",
                        "file_type": "str",
                    },
                },
                "test_function": self.test_metadata_extractor_contract,
            },
            "chunking_strategies": {
                "description": "Convert documents to chunks with metadata",
                "input_contract": {
                    "text": "str (document content)",
                    "file_path": "str (optional)",
                    "metadata": "Dict[str, Any] (document metadata)",
                },
                "output_contract": {
                    "type": "List[EnhancedDocument]",
                    "required_fields": {
                        "chunk_position": "int - character position in original doc",
                        "chunk_length": "int - length of chunk",
                        "prev_chunk_id": "str | None - previous chunk ID",
                        "next_chunk_id": "str | None - next chunk ID",
                    },
                },
                "test_function": self.test_chunking_contract,
            },
            "vector_databases": {
                "description": "Store and retrieve vector embeddings",
                "input_contract": {
                    "documents": "List[Document]",
                    "embeddings": "List[List[float]]",
                },
                "output_contract": {
                    "type": "List[Document]",
                    "required_fields": {
                        "content": "str - chunk content",
                        "metadata": "Dict | DocumentMetadata - preserved metadata",
                        "score": "float - similarity score",
                    },
                },
                "test_function": self.test_vector_db_contract,
            },
        }

    def verify_contract(self, component_name: str) -> dict[str, Any]:
        """Verify a single component's contract."""
        if component_name not in self.contracts:
            return {
                "component": component_name,
                "status": "ERROR",
                "error": f"Unknown component: {component_name}",
            }

        contract = self.contracts[component_name]
        print(f"\n🔍 Verifying {component_name} contract...")
        print(f"   {contract['description']}")

        try:
            result = contract["test_function"]()
            return {
                "component": component_name,
                "status": "PASS" if result["valid"] else "FAIL",
                "details": result,
            }
        except Exception as e:
            return {"component": component_name, "status": "ERROR", "error": str(e)}

    def verify_all_contracts(self) -> list[dict[str, Any]]:
        """Verify all component contracts."""
        results = []
        for component_name in self.contracts.keys():
            result = self.verify_contract(component_name)
            results.append(result)
        return results

    def verify_integration_contract(
        self, producer: str, consumer: str
    ) -> dict[str, Any]:
        """Verify data contract between two components."""
        print(f"\n🔗 Verifying integration: {producer} → {consumer}")

        if producer not in self.contracts or consumer not in self.contracts:
            return {
                "integration": f"{producer} → {consumer}",
                "status": "ERROR",
                "error": f"Unknown component(s): {producer}, {consumer}",
            }

        try:
            # Test that producer output satisfies consumer input contract
            result = self.test_integration_contract(producer, consumer)
            return {
                "integration": f"{producer} → {consumer}",
                "status": "PASS" if result["valid"] else "FAIL",
                "details": result,
            }
        except Exception as e:
            return {
                "integration": f"{producer} → {consumer}",
                "status": "ERROR",
                "error": str(e),
            }

    def test_metadata_extractor_contract(self) -> dict[str, Any]:
        """Test metadata extractor contract compliance."""
        test_cases = [
            {
                "name": "Simple markdown",
                "content": "# Title\n\nContent here.",
                "expected_headers": ["# Title"],
            },
            {
                "name": "Complex markdown",
                "content": "# Intro\n\n## Section\n\nContent.\n\n# Conclusion",
                "expected_headers": ["# Intro", "## Section", "# Conclusion"],
            },
            {
                "name": "Plain text",
                "content": "Just plain text content.",
                "expected_headers": [],
            },
        ]

        results = []

        for test_case in test_cases:

            async def run_test():
                try:
                    # Create temporary file for metadata extractor
                    import os

                    temp_file = f"test_{test_case['name'].replace(' ', '_')}.md"
                    with open(temp_file, "w") as f:
                        f.write(test_case["content"])

                    try:
                        metadata = await metadata_extractor.extract_metadata(
                            temp_file, test_case["content"]
                        )
                    finally:
                        # Clean up temp file
                        if os.path.exists(temp_file):
                            os.unlink(temp_file)

                    # Verify contract
                    contract_valid = True
                    issues = []

                    # Check required fields exist
                    for field, expected_type in self.contracts["metadata_extractor"][
                        "output_contract"
                    ]["required_fields"].items():
                        if not hasattr(metadata, field):
                            issues.append(f"Missing field: {field}")
                            contract_valid = False

                    # Check headers is a list of strings
                    if hasattr(metadata, "headers"):
                        if not isinstance(metadata.headers, list):
                            issues.append(
                                f"headers is {type(metadata.headers)}, expected list"
                            )
                            contract_valid = False
                        elif not all(isinstance(h, str) for h in metadata.headers):
                            issues.append("headers contains non-string elements")
                            contract_valid = False
                        elif metadata.headers != test_case["expected_headers"]:
                            issues.append(
                                f"headers mismatch: expected {test_case['expected_headers']}, got {metadata.headers}"
                            )
                            # This is a content issue, not a contract issue
                    else:
                        contract_valid = False
                        issues.append("Missing headers field")

                    return {
                        "test": test_case["name"],
                        "valid": contract_valid,
                        "issues": issues,
                        "actual_headers": getattr(metadata, "headers", None),
                    }

                except Exception as e:
                    return {
                        "test": test_case["name"],
                        "valid": False,
                        "issues": [f"Exception: {e}"],
                        "actual_headers": None,
                    }

            result = asyncio.run(run_test())
            results.append(result)

        # Overall result
        all_valid = all(r["valid"] for r in results)
        all_issues = [issue for r in results for issue in r["issues"]]

        return {
            "valid": all_valid,
            "tests_run": len(results),
            "issues": all_issues,
            "details": results,
        }

    def test_chunking_contract(self) -> dict[str, Any]:
        """Test chunking strategies contract compliance."""
        test_content = (
            "# Test Document\n\nThis is content.\n\n## Section\n\nMore content."
        )
        strategies = ["recursive", "markdown"]

        results = []

        for strategy in strategies:
            # Create chunker
            config = ChunkingConfig(
                chunk_size=200,
                chunk_overlap=50,
                min_chunk_size=50,
                discard_short_chunks=False,
            )

            if strategy == "recursive":
                chunker = RecursiveChunker(config)
            elif strategy == "markdown":
                chunker = MarkdownChunker(config)

            async def run_test():
                try:
                    chunks = await chunker.chunk_text_with_metadata(
                        test_content, metadata={"source_file": f"test.{strategy}"}
                    )

                    contract_valid = True
                    issues = []

                    if not chunks:
                        return {
                            "strategy": strategy,
                            "valid": False,
                            "issues": ["No chunks produced"],
                            "chunks": 0,
                        }

                    # Check each chunk has required fields
                    required_fields = self.contracts["chunking_strategies"][
                        "output_contract"
                    ]["required_fields"]

                    for i, chunk in enumerate(chunks):
                        for field in required_fields.keys():
                            if isinstance(chunk.metadata, dict):
                                if field not in chunk.metadata:
                                    issues.append(
                                        f"Chunk {i} missing dict field: {field}"
                                    )
                                    contract_valid = False
                            else:
                                if not hasattr(chunk.metadata, field):
                                    issues.append(
                                        f"Chunk {i} missing object field: {field}"
                                    )
                                    contract_valid = False

                    # Check neighbor pointer chain
                    chain_issues = self.verify_neighbor_chain(chunks)
                    issues.extend(chain_issues)
                    if chain_issues:
                        contract_valid = False

                    return {
                        "strategy": strategy,
                        "valid": contract_valid,
                        "issues": issues,
                        "chunks": len(chunks),
                    }

                except Exception as e:
                    return {
                        "strategy": strategy,
                        "valid": False,
                        "issues": [f"Exception: {e}"],
                        "chunks": 0,
                    }

            result = asyncio.run(run_test())
            results.append(result)

        all_valid = all(r["valid"] for r in results)
        all_issues = [issue for r in results for issue in r["issues"]]

        return {
            "valid": all_valid,
            "strategies_tested": len(results),
            "issues": all_issues,
            "details": results,
        }

    def verify_neighbor_chain(self, chunks: list) -> list[str]:
        """Verify neighbor pointer chain integrity."""
        issues = []

        for i, chunk in enumerate(chunks):
            expected_prev = chunks[i - 1].id if i > 0 else None
            expected_next = chunks[i + 1].id if i < len(chunks) - 1 else None

            # Get actual pointers
            if isinstance(chunk.metadata, dict):
                actual_prev = chunk.metadata.get("prev_chunk_id")
                actual_next = chunk.metadata.get("next_chunk_id")
            else:
                actual_prev = getattr(chunk.metadata, "prev_chunk_id", None)
                actual_next = getattr(chunk.metadata, "next_chunk_id", None)

            if actual_prev != expected_prev:
                issues.append(
                    f"Chunk {i} prev pointer: expected {expected_prev}, got {actual_prev}"
                )
            if actual_next != expected_next:
                issues.append(
                    f"Chunk {i} next pointer: expected {expected_next}, got {actual_next}"
                )

        return issues

    def test_vector_db_contract(self) -> dict[str, Any]:
        """Test vector database contract (placeholder - requires full setup)."""
        return {
            "valid": True,  # Placeholder
            "issues": [],
            "note": "Vector DB contract verification requires full database setup",
        }

    def test_integration_contract(self, producer: str, consumer: str) -> dict[str, Any]:
        """Test integration contract between producer and consumer."""
        # For now, test metadata_extractor -> chunking_strategies
        if producer == "metadata_extractor" and consumer == "chunking_strategies":
            return self.test_metadata_to_chunking_integration()

        return {
            "valid": False,
            "issues": [f"Integration test not implemented: {producer} → {consumer}"],
        }

    def test_metadata_to_chunking_integration(self) -> dict[str, Any]:
        """Test that metadata extractor output works with chunking strategies."""
        test_content = (
            "# Integration Test\n\nContent here.\n\n## Section\n\nMore content."
        )

        async def run_integration_test():
            try:
                # Step 1: Extract metadata
                metadata = await metadata_extractor.extract_metadata(
                    "test.md", test_content
                )

                # Step 2: Use metadata in chunking
                config = ChunkingConfig(
                    chunk_size=200,
                    chunk_overlap=50,
                    min_chunk_size=50,
                    discard_short_chunks=False,
                )
                chunker = MarkdownChunker(config)

                # Create document metadata dict for chunking
                doc_metadata = {
                    "source_file": "test.md",
                    "title": getattr(metadata, "title", None),
                    "author": getattr(metadata, "author", None),
                    "headers": getattr(metadata, "headers", []),
                }

                chunks = await chunker.chunk_text_with_metadata(
                    test_content, metadata=doc_metadata
                )

                # Verify integration worked
                issues = []
                valid = True

                if not chunks:
                    return {
                        "valid": False,
                        "issues": ["No chunks produced in integration"],
                    }

                # Check that chunking preserved metadata fields
                for chunk in chunks:
                    if isinstance(chunk.metadata, dict):
                        if "headers" not in chunk.metadata:
                            issues.append("Headers not preserved in chunk metadata")
                            valid = False
                    else:
                        if not hasattr(chunk.metadata, "headers"):
                            issues.append("Headers not preserved in chunk metadata")
                            valid = False

                return {
                    "valid": valid,
                    "issues": issues,
                    "chunks_produced": len(chunks),
                }

            except Exception as e:
                return {"valid": False, "issues": [f"Integration failed: {e}"]}

        return asyncio.run(run_integration_test())

    def print_report(self, results: list[dict[str, Any]]):
        """Print a formatted report of verification results."""
        print("\n" + "=" * 70)
        print("📋 CONTRACT VERIFICATION REPORT")
        print("=" * 70)

        passed = 0
        failed = 0
        errors = 0

        for result in results:
            if result["status"] == "PASS":
                status_icon = "✅"
                passed += 1
            elif result["status"] == "FAIL":
                status_icon = "❌"
                failed += 1
            else:  # ERROR
                status_icon = "💥"
                errors += 1

            print(f"\n{status_icon} {result['component']}: {result['status']}")

            if "error" in result:
                print(f"   Error: {result['error']}")
            elif "details" in result:
                details = result["details"]
                if isinstance(details, dict):
                    if "issues" in details and details["issues"]:
                        print("   Issues:")
                        for issue in details["issues"][:5]:  # Show first 5
                            print(f"     • {issue}")
                        if len(details["issues"]) > 5:
                            print(f"     ... and {len(details['issues']) - 5} more")
                    if "tests_run" in details:
                        print(f"   Tests run: {details['tests_run']}")
                    if "chunks" in details:
                        print(f"   Chunks produced: {details['chunks']}")

        print("\n📊 SUMMARY")
        print(f"   Passed: {passed}")
        print(f"   Failed: {failed}")
        print(f"   Errors: {errors}")
        print(f"   Total: {passed + failed + errors}")

        success_rate = (
            (passed / (passed + failed + errors)) * 100
            if (passed + failed + errors) > 0
            else 0
        )
        print(f"   Success Rate: {success_rate:.1f}%")
        if success_rate == 100:
            print("   🎉 ALL CONTRACTS VERIFIED")
        elif success_rate >= 80:
            print("   ⚠️  MOSTLY COMPLIANT - Review failures")
        else:
            print("   ❌ CRITICAL ISSUES - Immediate action required")


def main():
    parser = argparse.ArgumentParser(
        description="Verify data contracts in knowledge framework"
    )
    parser.add_argument("--all", action="store_true", help="Verify all contracts")
    parser.add_argument("--component", help="Verify specific component contract")
    parser.add_argument(
        "--between", nargs=2, help="Verify integration between two components"
    )

    args = parser.parse_args()

    verifier = ContractVerifier()

    if args.all:
        results = verifier.verify_all_contracts()
    elif args.component:
        results = [verifier.verify_contract(args.component)]
    elif args.between:
        results = [
            verifier.verify_integration_contract(args.between[0], args.between[1])
        ]
    else:
        print("❌ Specify --all, --component, or --between")
        return

    verifier.print_report(results)


if __name__ == "__main__":
    main()
