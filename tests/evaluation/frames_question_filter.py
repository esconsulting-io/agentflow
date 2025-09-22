#!/usr/bin/env python3
"""
FRAMES Question Filter

Filters FRAMES benchmark questions to only include those that can be answered
with our downloaded Wikipedia articles. This ensures high context relevance
and meaningful evaluation results.
"""

import json
import re

# Add agentflow to Python path
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class FramesQuestionFilter:
    """
    Filters FRAMES questions based on available Wikipedia articles
    """

    def __init__(
        self,
        benchmark_file: str = "frames_benchmark.tsv",
        corpus_dir: str = "frames_wikipedia_corpus",
    ):
        """
        Initialize the question filter

        Args:
            benchmark_file: Path to FRAMES benchmark TSV file
            corpus_dir: Directory containing Wikipedia corpus
        """
        self.benchmark_file = Path(benchmark_file)
        self.corpus_dir = Path(corpus_dir)

        # Load data
        self.questions_df = None
        self.available_articles = None
        self.load_data()

    def load_data(self):
        """Load FRAMES questions and available Wikipedia articles"""

        # Load FRAMES benchmark
        logger.info(f"Loading FRAMES benchmark from {self.benchmark_file}")
        self.questions_df = pd.read_csv(self.benchmark_file, sep="\t")
        logger.info(f"Loaded {len(self.questions_df)} total questions")

        # Parse wiki links for each question
        self.questions_df["wiki_links_list"] = self.questions_df["wiki_links"].apply(
            self.safe_parse_wiki_links
        )

        # Load available Wikipedia articles
        text_corpus_dir = self.corpus_dir / "text_corpus"
        if text_corpus_dir.exists():
            txt_files = list(text_corpus_dir.glob("*.txt"))
            self.available_articles = set()

            for txt_file in txt_files:
                # Extract article name from filename
                article_name = txt_file.stem

                # Read the title from the file content
                try:
                    with open(txt_file, encoding="utf-8") as f:
                        first_line = f.readline()
                        if first_line.startswith("Title: "):
                            article_title = first_line.replace("Title: ", "").strip()
                            self.available_articles.add(article_title)
                        else:
                            # Fallback to filename
                            self.available_articles.add(article_name.replace("_", " "))
                except Exception as e:
                    logger.warning(f"Could not read title from {txt_file}: {e}")
                    self.available_articles.add(article_name.replace("_", " "))

            logger.info(
                f"Found {len(self.available_articles)} available Wikipedia articles"
            )

            # Save available articles list for reference
            available_articles_file = self.corpus_dir / "available_articles.json"
            with open(available_articles_file, "w") as f:
                json.dump(sorted(list(self.available_articles)), f, indent=2)

            logger.info(f"Saved available articles list to: {available_articles_file}")
        else:
            logger.error(f"Wikipedia corpus directory not found: {text_corpus_dir}")
            self.available_articles = set()

    def safe_parse_wiki_links(self, wiki_links_str) -> list[str]:
        """Safely parse wiki links from FRAMES data"""
        if pd.isna(wiki_links_str):
            return []

        try:
            if isinstance(wiki_links_str, str) and wiki_links_str.startswith("["):
                return json.loads(wiki_links_str)
            else:
                # Handle malformed entries
                return [wiki_links_str] if wiki_links_str else []
        except json.JSONDecodeError:
            return [wiki_links_str] if wiki_links_str else []

    def extract_article_title_from_url(self, wikipedia_url: str) -> str:
        """Extract clean article title from Wikipedia URL"""
        try:
            if "/wiki/" in wikipedia_url:
                title = wikipedia_url.split("/wiki/")[-1]
                # Handle URL fragments
                if "#" in title:
                    title = title.split("#")[0]
                # URL decode
                title = unquote(title)
                # Convert underscores to spaces
                title = title.replace("_", " ")
                return title
            else:
                return wikipedia_url
        except Exception:
            return wikipedia_url

    def calculate_article_overlap(
        self, question_articles: list[str]
    ) -> dict[str, float]:
        """
        Calculate how many of the question's required articles we have

        Args:
            question_articles: List of Wikipedia URLs needed for the question

        Returns:
            Dictionary with overlap statistics
        """
        if not question_articles:
            return {
                "overlap_count": 0,
                "total_required": 0,
                "overlap_ratio": 0.0,
                "missing_articles": [],
            }

        # Extract article titles from URLs
        required_titles = [
            self.extract_article_title_from_url(url) for url in question_articles
        ]

        # Find matches with available articles (fuzzy matching)
        matched_articles = []
        missing_articles = []

        for required_title in required_titles:
            # Try exact match first
            if required_title in self.available_articles:
                matched_articles.append(required_title)
            else:
                # Try fuzzy matching (remove punctuation, case insensitive)
                required_normalized = self.normalize_title(required_title)
                found_match = False

                for available_title in self.available_articles:
                    available_normalized = self.normalize_title(available_title)

                    # Check for fuzzy match
                    if (
                        required_normalized == available_normalized
                        or required_normalized in available_normalized
                        or available_normalized in required_normalized
                    ):
                        matched_articles.append(available_title)
                        found_match = True
                        break

                if not found_match:
                    missing_articles.append(required_title)

        overlap_count = len(matched_articles)
        total_required = len(required_titles)
        overlap_ratio = overlap_count / total_required if total_required > 0 else 0.0

        return {
            "overlap_count": overlap_count,
            "total_required": total_required,
            "overlap_ratio": overlap_ratio,
            "matched_articles": matched_articles,
            "missing_articles": missing_articles,
        }

    def normalize_title(self, title: str) -> str:
        """Normalize article title for fuzzy matching"""
        # Convert to lowercase
        normalized = title.lower()
        # Remove punctuation and special characters
        normalized = re.sub(r"[^\w\s]", " ", normalized)
        # Remove extra whitespace
        normalized = re.sub(r"\s+", " ", normalized).strip()
        return normalized

    def filter_questions(
        self,
        min_overlap_ratio: float = 0.5,
        min_overlap_count: int = 1,
        max_questions: int = None,
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        """
        Filter FRAMES questions based on article availability

        Args:
            min_overlap_ratio: Minimum fraction of required articles we must have
            min_overlap_count: Minimum number of required articles we must have
            max_questions: Maximum number of questions to return

        Returns:
            Tuple of (filtered_questions_df, filter_statistics)
        """
        logger.info("Filtering FRAMES questions...")
        logger.info(
            f"Criteria: min_overlap_ratio={min_overlap_ratio}, min_overlap_count={min_overlap_count}"
        )

        # Calculate overlap for each question
        overlap_data = []

        for idx, row in self.questions_df.iterrows():
            wiki_links = row["wiki_links_list"]
            overlap = self.calculate_article_overlap(wiki_links)

            overlap_data.append(
                {
                    "question_idx": idx,
                    "overlap_count": overlap["overlap_count"],
                    "total_required": overlap["total_required"],
                    "overlap_ratio": overlap["overlap_ratio"],
                    "matched_articles": overlap["matched_articles"],
                    "missing_articles": overlap["missing_articles"],
                }
            )

        # Add overlap data to dataframe
        overlap_df = pd.DataFrame(overlap_data)
        questions_with_overlap = pd.concat([self.questions_df, overlap_df], axis=1)

        # Apply filters
        filtered_questions = questions_with_overlap[
            (questions_with_overlap["overlap_ratio"] >= min_overlap_ratio)
            & (questions_with_overlap["overlap_count"] >= min_overlap_count)
        ]

        # Sort by overlap quality (highest overlap first)
        filtered_questions = filtered_questions.sort_values(
            ["overlap_ratio", "overlap_count", "total_required"],
            ascending=[False, False, True],
        )

        # Limit number of questions if specified
        if max_questions:
            filtered_questions = filtered_questions.head(max_questions)

        # Calculate statistics
        stats = {
            "total_questions": len(self.questions_df),
            "available_articles": len(self.available_articles),
            "filtered_questions": len(filtered_questions),
            "filter_ratio": len(filtered_questions) / len(self.questions_df),
            "avg_overlap_ratio": (
                filtered_questions["overlap_ratio"].mean()
                if len(filtered_questions) > 0
                else 0
            ),
            "avg_overlap_count": (
                filtered_questions["overlap_count"].mean()
                if len(filtered_questions) > 0
                else 0
            ),
            "reasoning_type_distribution": (
                filtered_questions["reasoning_types"].value_counts().to_dict()
                if len(filtered_questions) > 0
                else {}
            ),
            "min_overlap_ratio": min_overlap_ratio,
            "min_overlap_count": min_overlap_count,
        }

        logger.info(
            f"✅ Filtered to {len(filtered_questions)} questions ({stats['filter_ratio']:.1%} of total)"
        )
        logger.info(f"📊 Average overlap ratio: {stats['avg_overlap_ratio']:.1%}")
        logger.info(
            f"📊 Average articles per question: {stats['avg_overlap_count']:.1f}"
        )

        return filtered_questions, stats

    def save_filtered_benchmark(
        self,
        filtered_questions: pd.DataFrame,
        output_file: str = "frames_benchmark_filtered.tsv",
        include_overlap_data: bool = True,
    ):
        """Save filtered questions as a new benchmark file"""

        if include_overlap_data:
            # Include overlap analysis in the saved file
            filtered_questions.to_csv(output_file, sep="\t", index=False)
        else:
            # Save only original FRAMES columns
            original_columns = ["Prompt", "Answer", "reasoning_types", "wiki_links"]
            # Add individual wiki link columns if they exist
            wiki_cols = [
                col
                for col in filtered_questions.columns
                if col.startswith("wikipedia_link_")
            ]
            output_columns = original_columns + wiki_cols

            # Only include columns that exist
            existing_columns = [
                col for col in output_columns if col in filtered_questions.columns
            ]
            filtered_questions[existing_columns].to_csv(
                output_file, sep="\t", index=False
            )

        logger.info(f"💾 Saved filtered benchmark to: {output_file}")
        logger.info(f"📊 Questions in filtered benchmark: {len(filtered_questions)}")


def main():
    """Main function for filtering FRAMES questions"""
    import argparse

    parser = argparse.ArgumentParser(
        description="Filter FRAMES questions based on available Wikipedia articles"
    )

    parser.add_argument(
        "--benchmark-file", default="frames_benchmark.tsv", help="FRAMES benchmark file"
    )
    parser.add_argument(
        "--corpus-dir",
        default="frames_wikipedia_corpus",
        help="Wikipedia corpus directory",
    )
    parser.add_argument(
        "--min-overlap-ratio",
        type=float,
        default=0.5,
        help="Minimum overlap ratio (0.0-1.0)",
    )
    parser.add_argument(
        "--min-overlap-count", type=int, default=1, help="Minimum overlap count"
    )
    parser.add_argument(
        "--max-questions", type=int, help="Maximum questions to include"
    )
    parser.add_argument(
        "--output-file",
        default="frames_benchmark_filtered.tsv",
        help="Output filtered benchmark file",
    )
    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")

    args = parser.parse_args()

    if args.verbose:
        import logging

        logging.getLogger().setLevel(logging.INFO)

    try:
        # Initialize filter
        filter_system = FramesQuestionFilter(
            benchmark_file=args.benchmark_file, corpus_dir=args.corpus_dir
        )

        # Filter questions
        filtered_questions, stats = filter_system.filter_questions(
            min_overlap_ratio=args.min_overlap_ratio,
            min_overlap_count=args.min_overlap_count,
            max_questions=args.max_questions,
        )

        # Save filtered benchmark
        filter_system.save_filtered_benchmark(
            filtered_questions, output_file=args.output_file, include_overlap_data=True
        )

        # Display summary
        print("📊 FRAMES QUESTION FILTERING RESULTS")
        print("=" * 50)
        print(f"📥 Total FRAMES questions: {stats['total_questions']}")
        print(f"📚 Available Wikipedia articles: {stats['available_articles']}")
        print(f"✅ Filtered questions: {stats['filtered_questions']}")
        print(f"📈 Filter success rate: {stats['filter_ratio']:.1%}")
        print(f"🎯 Average overlap ratio: {stats['avg_overlap_ratio']:.1%}")
        print(f"📊 Average articles per question: {stats['avg_overlap_count']:.1f}")
        print()

        # Show reasoning type distribution
        if stats["reasoning_type_distribution"]:
            print("🧠 Reasoning Types in Filtered Set:")
            for reasoning_type, count in stats["reasoning_type_distribution"].items():
                print(f"  • {reasoning_type}: {count} questions")
            print()

        # Show sample filtered questions
        if len(filtered_questions) > 0:
            print("📝 Sample Filtered Questions:")
            for i, (_, row) in enumerate(filtered_questions.head(3).iterrows()):
                print(f"  {i+1}. Question: {row['Prompt'][:80]}...")
                print(f"     Answer: {row['Answer']}")
                print(f"     Articles needed: {row['total_required']}")
                print(
                    f"     Articles available: {row['overlap_count']} ({row['overlap_ratio']:.1%})"
                )
                print(f"     Reasoning: {row['reasoning_types']}")
                print()

        print(f"💾 Filtered benchmark saved to: {args.output_file}")
        print(
            f"🚀 Ready for high-quality evaluation with {stats['filtered_questions']} questions!"
        )

        return 0

    except Exception as e:
        logger.error(f"Failed to filter questions: {e}")
        import traceback

        traceback.print_exc()
        return 1


if __name__ == "__main__":
    exit_code = main()
    sys.exit(exit_code)
