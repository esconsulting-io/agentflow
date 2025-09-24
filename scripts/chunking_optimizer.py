#!/usr/bin/env python3
"""
Chunking Strategy Optimizer and Tester

This script helps users test and optimize different chunking strategies for their documents.
It provides analysis, benchmarking, and recommendations for the best chunking approach.
"""
import argparse
import asyncio
import json
import logging
import os

# Set up the path to import from the framework
import sys
import time
from typing import Any

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from framework.knowledge.chunking import (
    ChunkingConfig,
    ChunkingStrategy,
    DocumentSplitter,
    EnhancedDocument,
    LengthFunction,
    OverlapStrategy,
)
from framework.knowledge.utils import get_document_type_from_extension

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class ChunkingAnalyzer:
    """Analyzes and optimizes chunking strategies."""

    def __init__(self):
        self.results = {}

    async def analyze_file(
        self, file_path: str, configs: list[ChunkingConfig]
    ) -> dict[str, Any]:
        """Analyze a file with different chunking configurations."""
        results = {
            "file_path": file_path,
            "file_size": os.path.getsize(file_path),
            "file_type": self._get_file_type(file_path),
            "strategies": {},
        }

        # Read file content for analysis
        with open(file_path, encoding="utf-8") as f:
            content = f.read()

        results["original_length"] = len(content)
        results["original_word_count"] = len(content.split())

        for config in configs:
            strategy_name = f"{config.strategy.value}_{config.length_function.value}_{config.chunk_size}"
            logger.info(f"Testing strategy: {strategy_name}")

            try:
                start_time = time.time()

                # Create chunker and process
                chunker = DocumentSplitter.create_chunker(config)
                chunks = chunker.chunk_text(content, {"source_file": file_path})

                processing_time = time.time() - start_time

                # Analyze chunks
                strategy_results = self._analyze_chunks(chunks, config, processing_time)
                results["strategies"][strategy_name] = strategy_results

            except Exception as e:
                logger.error(f"Error testing strategy {strategy_name}: {e}")
                results["strategies"][strategy_name] = {"error": str(e)}

        return results

    def _analyze_chunks(
        self,
        chunks: list[EnhancedDocument],
        config: ChunkingConfig,
        processing_time: float,
    ) -> dict[str, Any]:
        """Analyze the quality and characteristics of chunks."""
        if not chunks:
            return {
                "chunk_count": 0,
                "processing_time": processing_time,
                "error": "No chunks produced",
            }

        # Calculate statistics
        chunk_sizes = [
            (
                chunk.quality_metrics.character_count
                if chunk.quality_metrics
                else len(chunk.content)
            )
            for chunk in chunks
        ]
        token_counts = [
            (
                chunk.quality_metrics.token_count
                if chunk.quality_metrics and chunk.quality_metrics.token_count
                else 0
            )
            for chunk in chunks
        ]
        word_counts = [
            (
                chunk.quality_metrics.word_count
                if chunk.quality_metrics
                else len(chunk.content.split())
            )
            for chunk in chunks
        ]

        return {
            "chunk_count": len(chunks),
            "processing_time": processing_time,
            "avg_chunk_size": sum(chunk_sizes) / len(chunk_sizes),
            "min_chunk_size": min(chunk_sizes),
            "max_chunk_size": max(chunk_sizes),
            "avg_token_count": (
                sum(token_counts) / len(token_counts) if any(token_counts) else 0
            ),
            "avg_word_count": sum(word_counts) / len(word_counts),
            "size_variance": self._calculate_variance(chunk_sizes),
            "empty_chunks": sum(1 for chunk in chunks if not chunk.content.strip()),
            "very_short_chunks": sum(
                1 for size in chunk_sizes if size < config.min_chunk_size
            ),
            "oversized_chunks": sum(
                1 for size in chunk_sizes if size > config.chunk_size * 1.2
            ),
            "quality_score": self._calculate_quality_score(chunks, config),
        }

    def _calculate_variance(self, values: list[float]) -> float:
        """Calculate variance of a list of values."""
        if not values:
            return 0
        mean = sum(values) / len(values)
        return sum((x - mean) ** 2 for x in values) / len(values)

    def _calculate_quality_score(
        self, chunks: list[EnhancedDocument], config: ChunkingConfig
    ) -> float:
        """Calculate an overall quality score for the chunking strategy."""
        if not chunks:
            return 0

        score = 100.0

        # Penalize empty chunks
        empty_ratio = sum(1 for chunk in chunks if not chunk.content.strip()) / len(
            chunks
        )
        score -= empty_ratio * 30

        # Penalize very short chunks
        short_ratio = sum(
            1 for chunk in chunks if len(chunk.content) < config.min_chunk_size
        ) / len(chunks)
        score -= short_ratio * 20

        # Penalize oversized chunks
        chunk_sizes = [len(chunk.content) for chunk in chunks]
        oversized_ratio = sum(
            1 for size in chunk_sizes if size > config.chunk_size * 1.2
        ) / len(chunks)
        score -= oversized_ratio * 15

        # Reward consistent sizing
        size_variance = self._calculate_variance(chunk_sizes)
        normalized_variance = (
            size_variance / (config.chunk_size**2) if config.chunk_size > 0 else 0
        )
        score -= min(normalized_variance * 10, 15)

        # Reward good token utilization (if available)
        token_counts = [
            chunk.quality_metrics.token_count
            for chunk in chunks
            if chunk.quality_metrics and chunk.quality_metrics.token_count
        ]
        if token_counts:
            avg_tokens = sum(token_counts) / len(token_counts)
            target_tokens = config.chunk_size / 4  # Rough estimate: 4 chars per token
            token_efficiency = (
                min(avg_tokens / target_tokens, target_tokens / avg_tokens)
                if target_tokens > 0
                else 0
            )
            score += token_efficiency * 10

        return max(0, min(100, score))

    def _get_file_type(self, file_path: str) -> str:
        """Determine file type from extension."""
        return get_document_type_from_extension(file_path)

    def generate_recommendations(
        self, analysis_results: dict[str, Any]
    ) -> dict[str, Any]:
        """Generate recommendations based on analysis results."""
        strategies = analysis_results.get("strategies", {})
        if not strategies:
            return {"error": "No strategy results to analyze"}

        # Find best strategy by quality score
        best_strategy = max(
            strategies.items(), key=lambda x: x[1].get("quality_score", 0)
        )
        fastest_strategy = min(
            strategies.items(), key=lambda x: x[1].get("processing_time", float("inf"))
        )
        most_balanced = self._find_most_balanced_strategy(strategies)

        file_type = analysis_results.get("file_type", "unknown")

        recommendations = {
            "best_overall": {
                "strategy": best_strategy[0],
                "quality_score": best_strategy[1].get("quality_score", 0),
                "reason": "Highest overall quality score considering chunk consistency, size distribution, and efficiency",
            },
            "fastest": {
                "strategy": fastest_strategy[0],
                "processing_time": fastest_strategy[1].get("processing_time", 0),
                "reason": "Fastest processing time for large document collections",
            },
            "most_balanced": {
                "strategy": most_balanced["strategy"],
                "reason": most_balanced["reason"],
            },
            "file_type_specific": self._get_file_type_recommendation(file_type),
            "general_advice": self._generate_general_advice(analysis_results),
        }

        return recommendations

    def _find_most_balanced_strategy(
        self, strategies: dict[str, Any]
    ) -> dict[str, str]:
        """Find the strategy with the best balance of speed and quality."""
        scored_strategies = []

        for name, results in strategies.items():
            if "error" in results:
                continue

            quality = results.get("quality_score", 0)
            speed = 1 / max(
                results.get("processing_time", 0.001), 0.001
            )  # Inverse of time
            balance_score = (quality * 0.7) + (
                speed * 0.3 * 100
            )  # Weight quality higher
            scored_strategies.append((name, balance_score))

        if scored_strategies:
            best = max(scored_strategies, key=lambda x: x[1])
            return {
                "strategy": best[0],
                "reason": f'Best balance of quality ({strategies[best[0]].get("quality_score", 0):.1f}) and speed ({strategies[best[0]].get("processing_time", 0):.3f}s)',
            }

        return {"strategy": "none", "reason": "No valid strategies found"}

    def _get_file_type_recommendation(self, file_type: str) -> dict[str, str]:
        """Get file type specific recommendations."""
        recommendations = {
            "text": {
                "strategy": "recursive_token",
                "reason": "Recursive chunking with token awareness works well for plain text",
            },
            "markdown": {
                "strategy": "markdown_token",
                "reason": "Markdown-aware chunking preserves document structure",
            },
            "code": {
                "strategy": "code_token",
                "reason": "Code-specific chunking maintains function and class boundaries",
            },
            "html": {
                "strategy": "html_token",
                "reason": "HTML-aware chunking preserves semantic structure",
            },
            "pdf": {
                "strategy": "recursive_token",
                "reason": "Recursive chunking with larger chunks works well for PDF content",
            },
            "docx": {
                "strategy": "recursive_token",
                "reason": "Recursive chunking preserves paragraph structure from Word documents",
            },
        }
        return recommendations.get(
            file_type,
            {
                "strategy": "recursive_token",
                "reason": "Recursive chunking is a good default for unknown file types",
            },
        )

    def _generate_general_advice(self, analysis_results: dict[str, Any]) -> list[str]:
        """Generate general advice based on analysis."""
        advice = []

        file_size = analysis_results.get("file_size", 0)
        if file_size > 1024 * 1024:  # > 1MB
            advice.append(
                "For large files, consider using larger chunk sizes (1000-1500) to reduce processing overhead"
            )

        original_length = analysis_results.get("original_length", 0)
        if original_length > 100000:  # > 100k characters
            advice.append(
                "Consider using semantic chunking for very long documents to maintain topical coherence"
            )

        strategies = analysis_results.get("strategies", {})
        if strategies:
            avg_processing_times = [
                s.get("processing_time", 0)
                for s in strategies.values()
                if "processing_time" in s
            ]
            if avg_processing_times and max(avg_processing_times) > 5:
                advice.append(
                    "Processing time is high - consider simpler chunking strategies for production use"
                )

        if not advice:
            advice.append(
                "Document appears well-suited for standard chunking approaches"
            )

        return advice


def create_test_configurations() -> list[ChunkingConfig]:
    """Create a comprehensive set of test configurations."""
    configs = []

    # Basic recursive strategies
    for size in [500, 1000, 1500]:
        for overlap_pct in [0.1, 0.15, 0.2]:
            configs.append(
                ChunkingConfig(
                    strategy=ChunkingStrategy.RECURSIVE,
                    length_function=LengthFunction.TOKEN,
                    chunk_size=size,
                    overlap_percentage=overlap_pct,
                    overlap_strategy=OverlapStrategy.PERCENTAGE,
                )
            )

    # Semantic chunking
    configs.append(
        ChunkingConfig(
            strategy=ChunkingStrategy.SEMANTIC,
            length_function=LengthFunction.TOKEN,
            chunk_size=800,
            semantic_similarity_threshold=0.75,
        )
    )

    configs.append(
        ChunkingConfig(
            strategy=ChunkingStrategy.SEMANTIC,
            length_function=LengthFunction.TOKEN,
            chunk_size=1200,
            semantic_similarity_threshold=0.8,
        )
    )

    # Character-based for comparison
    configs.append(
        ChunkingConfig(
            strategy=ChunkingStrategy.RECURSIVE,
            length_function=LengthFunction.CHARACTER,
            chunk_size=1000,
            overlap_percentage=0.15,
        )
    )

    return configs


def create_custom_config_from_args(args) -> ChunkingConfig | None:
    """Create a custom configuration from command line arguments."""
    if not args.custom_config:
        return None

    try:
        return ChunkingConfig(
            strategy=ChunkingStrategy(args.strategy),
            length_function=LengthFunction(args.length_function),
            chunk_size=args.chunk_size,
            chunk_overlap=args.chunk_overlap,
            overlap_percentage=args.overlap_percentage,
            min_tokens_per_chunk=args.min_tokens,
            max_tokens_per_chunk=args.max_tokens,
            semantic_similarity_threshold=args.semantic_threshold,
        )
    except Exception as e:
        logger.error(f"Error creating custom config: {e}")
        return None


async def main():
    """Main function to run the chunking optimizer."""
    parser = argparse.ArgumentParser(
        description="Optimize and test document chunking strategies"
    )
    parser.add_argument("files", nargs="+", help="Files to analyze")
    parser.add_argument("--output", "-o", help="Output file for results (JSON)")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Run quick analysis with fewer configurations",
    )
    parser.add_argument(
        "--custom-config", action="store_true", help="Use custom configuration"
    )

    # Custom configuration options
    parser.add_argument(
        "--strategy",
        default="recursive",
        choices=["recursive", "semantic", "character"],
    )
    parser.add_argument(
        "--length-function", default="token", choices=["token", "character", "word"]
    )
    parser.add_argument("--chunk-size", type=int, default=1000)
    parser.add_argument("--chunk-overlap", type=int, default=200)
    parser.add_argument("--overlap-percentage", type=float, default=0.15)
    parser.add_argument("--min-tokens", type=int, default=50)
    parser.add_argument("--max-tokens", type=int, default=1500)
    parser.add_argument("--semantic-threshold", type=float, default=0.76)

    args = parser.parse_args()

    # Create configurations to test
    if args.custom_config:
        custom_config = create_custom_config_from_args(args)
        if custom_config:
            configs = [custom_config]
        else:
            logger.error("Failed to create custom configuration")
            return
    elif args.quick:
        # Quick analysis with fewer configs
        configs = [
            ChunkingConfig(strategy=ChunkingStrategy.RECURSIVE, chunk_size=1000),
            ChunkingConfig(strategy=ChunkingStrategy.SEMANTIC, chunk_size=1000),
            ChunkingConfig(
                strategy=ChunkingStrategy.RECURSIVE,
                length_function=LengthFunction.CHARACTER,
                chunk_size=1000,
            ),
        ]
    else:
        configs = create_test_configurations()

    analyzer = ChunkingAnalyzer()
    all_results = {}

    for file_path in args.files:
        if not os.path.exists(file_path):
            logger.error(f"File not found: {file_path}")
            continue

        logger.info(f"Analyzing file: {file_path}")

        try:
            results = await analyzer.analyze_file(file_path, configs)
            recommendations = analyzer.generate_recommendations(results)

            all_results[file_path] = {
                "analysis": results,
                "recommendations": recommendations,
            }

            # Print summary
            print(f"\n{'='*50}")
            print(f"Analysis for: {file_path}")
            print(f"{'='*50}")
            print(f"File size: {results['file_size']:,} bytes")
            print(f"File type: {results['file_type']}")
            print(f"Original length: {results['original_length']:,} characters")
            print(f"Strategies tested: {len(results['strategies'])}")

            print(
                f"\nBest overall strategy: {recommendations['best_overall']['strategy']}"
            )
            print(
                f"Quality score: {recommendations['best_overall']['quality_score']:.1f}/100"
            )
            print(f"Reason: {recommendations['best_overall']['reason']}")

            print(f"\nFastest strategy: {recommendations['fastest']['strategy']}")
            print(
                f"Processing time: {recommendations['fastest']['processing_time']:.3f}s"
            )

            print(
                f"\nRecommended for {results['file_type']} files: {recommendations['file_type_specific']['strategy']}"
            )
            print(f"Reason: {recommendations['file_type_specific']['reason']}")

            if recommendations["general_advice"]:
                print("\nGeneral advice:")
                for advice in recommendations["general_advice"]:
                    print(f"  • {advice}")

        except Exception as e:
            logger.error(f"Error analyzing {file_path}: {e}")

    # Save results if output file specified
    if args.output:
        with open(args.output, "w") as f:
            json.dump(all_results, f, indent=2)
        print(f"\nDetailed results saved to: {args.output}")

    print(f"\n{'='*50}")
    print("Analysis complete!")
    print(f"{'='*50}")


if __name__ == "__main__":
    asyncio.run(main())
