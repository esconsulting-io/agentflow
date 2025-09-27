#!/usr/bin/env python3
"""
Script to automatically add pytest markers to all test files based on their
location, characteristics, and content analysis.

This script analyzes each test file and adds appropriate markers based on:
- Directory structure (unit, core, integration, api, etc.)
- File content analysis (async tests, API calls, external dependencies)
- Existing markers and test patterns
- Performance characteristics

Usage:
    python tests/add_pytest_markers.py [--dry-run] [--verbose]
"""

import argparse
import re
import sys
from pathlib import Path


class TestMarkerAnalyzer:
    """Analyzes test files and determines appropriate pytest markers."""

    def __init__(self):
        # Define marker rules based on directory structure
        self.directory_markers = {
            "unit": ["unit", "smoke"],
            "core": ["core"],
            "integration": ["integration"],
            "api": ["api"],
            "knowledge": ["knowledge"],
            "evaluation": ["evaluation"],
        }

        # Content-based marker rules
        self.content_patterns = {
            "slow": [
                r"@pytest\.mark\.asyncio.*\n.*async def.*test.*\(",  # Async tests often slower
                r"time\.sleep\(",  # Tests with sleep calls
                r"subprocess\.",  # Subprocess calls
                r"requests\.",  # HTTP requests
                r"knowledge.*base",  # Knowledge base operations
                r"vector.*search",  # Vector operations
                r"embedding",  # Embedding operations
            ],
            "real_api": [
                r"openai",  # OpenAI API usage
                r"anthropic",  # Anthropic API usage
                r"OPENAI_API_KEY",  # API key usage
                r"ANTHROPIC_API_KEY",
                r"api_key",
                r"@pytest\.mark\.skipif.*API.*KEY",  # Skip if no API key
            ],
            "streaming": [
                r"stream",
                r"async def.*event",
                r"EventType",
                r"tool.*event",
                r"sub.*agent.*event",
            ],
            "sub_agents": [
                r"sub.*agent",
                r"SubAgent",
                r"master.*agent",
                r"agent.*delegation",
            ],
            "flaky": [
                r"retry",
                r"attempt",
                r"random",
                r"timing",
                r"race.*condition",
            ],
            "critical": [
                r"production",
                r"deploy",
                r"critical",
                r"security",
                r"auth",
            ],
            "mock_only": [
                r"mock",
                r"Mock",
                r"patch",
                r"stub",
            ],
        }

        # Speed classification patterns
        self.speed_patterns = {
            "fast": [
                r"unit",
                r"validation",
                r"serialization",
                r"model.*test",
            ],
            "medium": [
                r"core",
                r"framework",
                r"agent.*test",
            ],
            "slow": [
                r"integration",
                r"knowledge",
                r"search",
                r"retrieval",
                r"async def.*test.*\(",
            ],
            "very_slow": [
                r"evaluation",
                r"benchmark",
                r"performance",
                r"load.*test",
                r"e2e",
                r"end.*to.*end",
            ],
        }

    def analyze_file(self, file_path: Path) -> tuple[list[str], str]:
        """
        Analyze a test file and determine appropriate markers.

        Returns:
            Tuple of (markers_list, speed_category)
        """
        markers = set()
        speed = "medium"  # default

        # Read file content
        try:
            content = file_path.read_text(encoding="utf-8")
        except Exception as e:
            print(f"Warning: Could not read {file_path}: {e}")
            return [], speed

        # Skip if markers already exist comprehensively
        if self._has_comprehensive_markers(content):
            return [], speed

        # Determine markers based on directory structure
        directory_markers = self._get_directory_markers(file_path)
        markers.update(directory_markers)

        # Analyze content for additional markers
        content_markers = self._analyze_content(content)
        markers.update(content_markers)

        # Determine speed category
        speed = self._determine_speed(file_path, content)

        # Add speed marker if not fast (fast is default)
        if speed != "fast":
            markers.add(speed)

        # Remove contradictory markers
        markers = self._clean_markers(markers)

        return sorted(list(markers)), speed

    def _has_comprehensive_markers(self, content: str) -> bool:
        """Check if file already has comprehensive marker coverage."""
        # Check for pytestmark with multiple markers
        if re.search(
            r"pytestmark\s*=\s*\[.*pytest\.mark\.\w+.*,.*pytest\.mark\.\w+.*\]", content
        ):
            return True

        # Check for multiple individual markers
        marker_count = len(
            re.findall(r"@pytest\.mark\.(?!asyncio|skipif|parametrize)\w+", content)
        )
        return marker_count >= 2

    def _get_directory_markers(self, file_path: Path) -> set[str]:
        """Determine markers based on file directory structure."""
        markers = set()

        parts = file_path.parts
        for part in parts:
            if part in self.directory_markers:
                markers.update(self.directory_markers[part])
                break

        # Root level tests - analyze filename for category
        if (
            "tests" in parts
            and len([p for p in parts if p in self.directory_markers]) == 0
        ):
            filename = file_path.name
            if "integration" in filename:
                markers.update(["integration"])
            elif (
                "real" in filename
                or "e2e" in filename
                or "end_to_end" in filename
                or "production" in filename
            ):
                markers.update(["real_api", "critical"])
            elif "salesforce" in filename:
                markers.update(["integration"])
            elif "openai" in filename:
                markers.update(["real_api"])

        return markers

    def _analyze_content(self, content: str) -> set[str]:
        """Analyze file content to determine additional markers."""
        markers = set()

        for marker, patterns in self.content_patterns.items():
            for pattern in patterns:
                if re.search(pattern, content, re.IGNORECASE | re.MULTILINE):
                    markers.add(marker)
                    break

        return markers

    def _determine_speed(self, file_path: Path, content: str) -> str:
        """Determine speed category based on file characteristics."""
        # Check directory structure first
        parts = file_path.parts

        if "unit" in parts:
            return "fast"
        elif "evaluation" in parts:
            return "very_slow"
        elif "integration" in parts or "api" in parts or "knowledge" in parts:
            return "slow"

        # Analyze content patterns
        for speed, patterns in self.speed_patterns.items():
            for pattern in patterns:
                if re.search(pattern, content, re.IGNORECASE):
                    return speed

        # Check for async tests (typically slower)
        if re.search(r"@pytest\.mark\.asyncio", content):
            return "slow"

        return "medium"

    def _clean_markers(self, markers: set[str]) -> set[str]:
        """Remove contradictory or redundant markers."""
        # Remove speed duplicates (keep only the slowest)
        speed_hierarchy = ["fast", "medium", "slow", "very_slow"]
        speed_markers = [m for m in markers if m in speed_hierarchy]

        if len(speed_markers) > 1:
            # Keep only the slowest speed marker
            slowest_idx = max(speed_hierarchy.index(m) for m in speed_markers)
            slowest_speed = speed_hierarchy[slowest_idx]

            # Remove all speed markers except the slowest
            for speed_marker in speed_markers:
                if speed_marker != slowest_speed:
                    markers.discard(speed_marker)

        return markers

    def add_markers_to_file(
        self,
        file_path: Path,
        markers: list[str],
        dry_run: bool = False,
        verbose: bool = False,
    ) -> bool:
        """Add pytest markers to a test file."""
        if not markers:
            return False

        try:
            content = file_path.read_text(encoding="utf-8")

            # Find where to insert markers
            insertion_point = self._find_insertion_point(content)
            if insertion_point is None:
                if verbose:
                    print(f"Could not find insertion point in {file_path}")
                return False

            # Create marker line
            marker_imports = ", ".join(f"pytest.mark.{m}" for m in markers)
            marker_line = (
                f"\n# Mark all tests in this module\npytestmark = [{marker_imports}]\n"
            )

            # Insert markers
            lines = content.split("\n")
            lines.insert(insertion_point, marker_line.strip())
            new_content = "\n".join(lines)

            if verbose:
                print(f"Adding markers to {file_path}: {markers}")

            if not dry_run:
                file_path.write_text(new_content, encoding="utf-8")

            return True

        except Exception as e:
            print(f"Error processing {file_path}: {e}")
            return False

    def _find_insertion_point(self, content: str) -> int:
        """Find the best place to insert pytest markers."""
        lines = content.split("\n")

        # Look for existing pytest import
        pytest_import_line = None
        last_import_line = None

        for i, line in enumerate(lines):
            if re.match(r"import pytest", line) or re.match(r"from.*pytest", line):
                pytest_import_line = i
            elif re.match(r"(import|from)\s+\w+", line):
                last_import_line = i

        # Insert after pytest import if it exists
        if pytest_import_line is not None:
            return pytest_import_line + 1

        # Insert after last import
        if last_import_line is not None:
            return last_import_line + 1

        # Look for class or function definitions
        for i, line in enumerate(lines):
            if re.match(r"(class|def|@pytest\.mark)", line.strip()):
                return i

        return None


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Add pytest markers to test files")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done without making changes",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Verbose output")
    parser.add_argument("--path", default="tests", help="Path to search for test files")
    args = parser.parse_args()

    # Initialize analyzer
    analyzer = TestMarkerAnalyzer()

    # Find all test files
    test_files = []
    test_path = Path(args.path)

    if not test_path.exists():
        print(f"Error: Path {test_path} does not exist")
        return 1

    # Find test files
    for pattern in ["test_*.py", "*_test.py"]:
        test_files.extend(test_path.rglob(pattern))

    # Remove non-test files
    test_files = [f for f in test_files if f.name not in ["conftest.py", "__init__.py"]]

    print(f"Found {len(test_files)} test files")

    if args.dry_run:
        print("DRY RUN - No changes will be made")

    # Process each file
    processed_count = 0
    added_count = 0

    for test_file in sorted(test_files):
        processed_count += 1

        # Analyze file
        markers, speed = analyzer.analyze_file(test_file)

        if markers:
            success = analyzer.add_markers_to_file(
                test_file, markers, args.dry_run, args.verbose
            )
            if success:
                added_count += 1
        elif args.verbose:
            print(f"Skipping {test_file} - no markers needed")

    print(f"\nProcessed {processed_count} files")
    print(f"Added markers to {added_count} files")

    if args.dry_run:
        print("Run without --dry-run to apply changes")

    return 0


if __name__ == "__main__":
    sys.exit(main())
