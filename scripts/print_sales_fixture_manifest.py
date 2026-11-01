"""Print the data-view sales fixture manifest (exact expected totals, peaks and per-region sums) as JSON.

Usage: uv run python scripts/print_sales_fixture_manifest.py > tests/fixtures/data_views/sales_fixture_manifest.json
"""

import json
import sys

from tools.dev_fixtures.sales import sales_fixture_manifest

if __name__ == "__main__":
    json.dump(sales_fixture_manifest(), sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
