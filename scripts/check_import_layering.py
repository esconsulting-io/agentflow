"""Deprecated entry point for import layering (AF001, AF006, AF007).

The checks are rules `LAYER-1/app-dependency` and `LAYER-1/bundled-content` in rules/layer_1_import_layering.py. Run
them with `make rules`, or `python scripts/af_rules.py --rule LAYER-1/app-dependency --rule LAYER-1/bundled-content`;
`--explain LAYER-1` describes them.
"""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine.cli import legacy_gate  # noqa: E402 - the repo root must be importable first

if __name__ == "__main__":
    sys.exit(
        legacy_gate(
            ("LAYER-1/app-dependency", "LAYER-1/bundled-content"),
            description="Reject app-layer dependencies and new reusable-framework imports of bundled content.",
        )
    )
