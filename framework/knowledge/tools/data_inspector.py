#!/usr/bin/env python3
"""
🔍 Data Inspector Tool

A utility for inspecting data structures and flows in the knowledge framework.
Use this to understand what data components actually produce and consume.

Usage:
    python data_inspector.py --component metadata_extractor --input "test.md"
    python data_inspector.py --component chunker --strategy markdown --input "content"
    python data_inspector.py --pipeline --input "test_document.md"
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


class DataInspector:
    """Inspect data structures and flows in the knowledge framework."""

    def __init__(self):
        self.components = {
            "metadata_extractor": self.inspect_metadata_extractor,
            "chunker": self.inspect_chunker,
            "pipeline": self.inspect_pipeline,
        }

    def inspect(self, component: str, **kwargs):
        """Inspect a specific component."""
        if component not in self.components:
            print(f"❌ Unknown component: {component}")
            print(f"Available: {list(self.components.keys())}")
            return

        print(f"🔍 Inspecting {component}...")
        return self.components[component](**kwargs)

    def inspect_metadata_extractor(self, input_file: str = None, content: str = None):
        """Inspect metadata extractor output."""
        if not input_file and not content:
            print("❌ Need either --input_file or --content")
            return

        if input_file and not content:
            # Read file
            try:
                with open(input_file) as f:
                    content = f.read()
            except Exception as e:
                print(f"❌ Could not read file {input_file}: {e}")
                return

        print(f"📄 Input content ({len(content)} chars):")
        print(content[:200] + "..." if len(content) > 200 else content)
        print()

        async def run_extraction():
            try:
                # Create a temporary file for the metadata extractor
                import os
                import tempfile

                with tempfile.NamedTemporaryFile(
                    mode="w", suffix=".md", delete=False
                ) as f:
                    f.write(content)
                    temp_file_path = f.name

                try:
                    metadata = await metadata_extractor.extract_metadata(
                        temp_file_path, content
                    )
                finally:
                    # Clean up temp file
                    os.unlink(temp_file_path)

                print("📊 Metadata Extractor Output:")
                print("=" * 50)

                # Analyze the metadata object
                self.analyze_object(metadata, "DocumentMetadata")

                return metadata

            except Exception as e:
                print(f"❌ Extraction failed: {e}")
                return None

        return asyncio.run(run_extraction())

    def inspect_chunker(
        self, strategy: str = "recursive", input_text: str = None, **kwargs
    ):
        """Inspect chunker output."""
        if not input_text:
            input_text = "# Test Document\n\nThis is test content.\n\n## Section\n\nMore content."

        print(f"📄 Input text ({len(input_text)} chars):")
        print(input_text)
        print()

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
        else:
            print(f"❌ Unsupported strategy: {strategy}")
            return

        async def run_chunking():
            try:
                chunks = await chunker.chunk_text_with_metadata(
                    input_text, metadata={"source_file": f"test.{strategy}"}
                )

                print(f"📦 {strategy.upper()} Chunker Output:")
                print("=" * 50)
                print(f"Created {len(chunks)} chunks")

                for i, chunk in enumerate(chunks):
                    print(f"\n🔹 Chunk {i+1}:")
                    print(f"   Content: {chunk.content[:100]}...")
                    print("   Metadata:")
                    self.analyze_metadata(chunk.metadata)

                return chunks

            except Exception as e:
                print(f"❌ Chunking failed: {e}")
                import traceback

                traceback.print_exc()
                return None

        return asyncio.run(run_chunking())

    def inspect_pipeline(self, input_file: str = None, content: str = None, **kwargs):
        """Inspect complete pipeline."""
        print("🔄 Pipeline Inspection")
        print("=" * 50)

        # Step 1: Metadata extraction
        print("\n1️⃣ Metadata Extraction:")
        metadata = self.inspect_metadata_extractor(
            input_file=input_file, content=content
        )
        if not metadata:
            return

        # Step 2: Chunking (try multiple strategies)
        print("\n2️⃣ Chunking Strategies:")
        strategies = ["recursive", "markdown"]

        for strategy in strategies:
            print(f"\n--- {strategy.upper()} Strategy ---")
            chunks = self.inspect_chunker(
                strategy=strategy, input_text=content or "Default test content"
            )

            if chunks:
                # Analyze chunk metadata consistency
                self.analyze_chunk_consistency(chunks, strategy)

    def analyze_object(self, obj: Any, name: str):
        """Analyze any object and print its structure."""
        print(f"🔍 {name} Analysis:")
        print(f"   Type: {type(obj)}")

        if hasattr(obj, "__dict__"):
            attrs = {k: v for k, v in obj.__dict__.items() if not k.startswith("_")}
            print(f"   Attributes ({len(attrs)}):")
            for key, value in attrs.items():
                value_type = type(value).__name__
                if isinstance(value, (list, dict)):
                    value_type += f"[{len(value)}]"
                value_repr = repr(value)
                if len(value_repr) > 50:
                    value_repr = value_repr[:47] + "..."
                print(f"     {key}: {value_type} = {value_repr}")

        elif isinstance(obj, dict):
            print(f"   Keys ({len(obj)}):")
            for key, value in obj.items():
                value_type = type(value).__name__
                if isinstance(value, (list, dict)):
                    value_type += f"[{len(value)}]"
                value_repr = repr(value)
                if len(value_repr) > 50:
                    value_repr = value_repr[:47] + "..."
                print(f"     {key}: {value_type} = {value_repr}")

        elif isinstance(obj, list):
            print(f"   List ({len(obj)} items):")
            for i, item in enumerate(obj[:3]):  # Show first 3
                item_type = type(item).__name__
                item_repr = repr(item)
                if len(item_repr) > 50:
                    item_repr = item_repr[:47] + "..."
                print(f"     [{i}]: {item_type} = {item_repr}")
            if len(obj) > 3:
                print(f"     ... and {len(obj) - 3} more items")

        else:
            print(f"   Value: {repr(obj)}")

    def analyze_metadata(self, metadata: Any):
        """Analyze chunk metadata specifically."""
        if isinstance(metadata, dict):
            # Dict-style metadata
            keys = list(metadata.keys())
            print(f"   Dict with {len(keys)} keys: {keys}")

            # Check for key provenance fields
            provenance_fields = [
                "chunk_position",
                "chunk_end_position",
                "chunk_length",
                "page_number",
                "prev_chunk_id",
                "next_chunk_id",
            ]
            present = [f for f in provenance_fields if f in metadata]
            missing = [f for f in provenance_fields if f not in metadata]

            if present:
                print(f"   ✅ Provenance fields present: {present}")
            if missing:
                print(f"   ⚠️  Provenance fields missing: {missing}")

        else:
            # Object-style metadata
            attrs = [
                attr
                for attr in dir(metadata)
                if not attr.startswith("_") and hasattr(metadata, attr)
            ]
            print(f"   Object with {len(attrs)} attributes: {attrs[:10]}...")

            # Check for provenance attributes
            provenance_fields = [
                "chunk_position",
                "chunk_end_position",
                "chunk_length",
                "page_number",
                "prev_chunk_id",
                "next_chunk_id",
            ]
            present = [f for f in provenance_fields if hasattr(metadata, f)]
            missing = [f for f in provenance_fields if not hasattr(metadata, f)]

            if present:
                print(f"   ✅ Provenance attributes present: {present}")
            if missing:
                print(f"   ⚠️  Provenance attributes missing: {missing}")

    def analyze_chunk_consistency(self, chunks: list, strategy: str):
        """Analyze consistency across chunks."""
        if not chunks:
            return

        print(f"🔍 {strategy} Strategy Consistency Check:")

        # Check that all chunks have required fields
        required_fields = [
            "chunk_position",
            "chunk_length",
            "prev_chunk_id",
            "next_chunk_id",
        ]

        for i, chunk in enumerate(chunks):
            missing = []
            for field in required_fields:
                if isinstance(chunk.metadata, dict):
                    if field not in chunk.metadata:
                        missing.append(field)
                else:
                    if not hasattr(chunk.metadata, field):
                        missing.append(field)

            if missing:
                print(f"   ❌ Chunk {i} missing: {missing}")
            else:
                print(f"   ✅ Chunk {i} has all required fields")

        # Check neighbor pointer chain
        valid_chain = True
        for i, chunk in enumerate(chunks):
            expected_prev = chunks[i - 1].id if i > 0 else None
            expected_next = chunks[i + 1].id if i < len(chunks) - 1 else None

            actual_prev = None
            actual_next = None

            if isinstance(chunk.metadata, dict):
                actual_prev = chunk.metadata.get("prev_chunk_id")
                actual_next = chunk.metadata.get("next_chunk_id")
            else:
                actual_prev = getattr(chunk.metadata, "prev_chunk_id", None)
                actual_next = getattr(chunk.metadata, "next_chunk_id", None)

            if actual_prev != expected_prev or actual_next != expected_next:
                print(f"   ❌ Chunk {i} neighbor pointers incorrect")
                print(f"      Expected: prev={expected_prev}, next={expected_next}")
                print(f"      Actual:   prev={actual_prev}, next={actual_next}")
                valid_chain = False

        if valid_chain:
            print("   ✅ Neighbor pointer chain is valid")
        print()


def main():
    parser = argparse.ArgumentParser(
        description="Inspect data structures in knowledge framework"
    )
    parser.add_argument(
        "--component",
        required=True,
        choices=["metadata_extractor", "chunker", "pipeline"],
        help="Component to inspect",
    )
    parser.add_argument("--input", help="Input file path or content")
    parser.add_argument("--input_file", help="Input file path")
    parser.add_argument(
        "--strategy",
        default="recursive",
        choices=["recursive", "markdown"],
        help="Chunking strategy (for chunker component)",
    )

    args = parser.parse_args()

    inspector = DataInspector()

    # Build component-specific kwargs
    if args.component == "metadata_extractor":
        kwargs = {}
        if args.input:
            kwargs["content"] = args.input
        if args.input_file:
            kwargs["input_file"] = args.input_file
    elif args.component == "chunker":
        kwargs = {}
        if args.input:
            kwargs["input_text"] = args.input
        if args.strategy:
            kwargs["strategy"] = args.strategy
    elif args.component == "pipeline":
        kwargs = {}
        if args.input:
            kwargs["content"] = args.input
        if args.input_file:
            kwargs["input_file"] = args.input_file

    inspector.inspect(args.component, **kwargs)


if __name__ == "__main__":
    main()
