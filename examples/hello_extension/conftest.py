"""Example addition: import this source tree, so Core's test suite runs the tests without installing it."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
