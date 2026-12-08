"""QRY-5/S608: SQL text built from runtime values (ruff S608)."""

from __future__ import annotations

from rules.engine.api import Ruff, Rule

RULE = Rule(
    id="QRY-5/S608",
    title="SQL text built from runtime values",
    mode="ratchet",
    detector=Ruff("S608"),
    fix=(
        "Make every runtime value a bind parameter (text(...) with :name params). Interpolate identifiers only from "
        "a closed allowlist checked at the site. A true false positive (module constant) gets "
        "`# noqa: S608  # QRY-5: <reason>`."
    ),
    example="framework/knowledge/vectordb/pgvector_db.py:135",
    rationale="String-built SQL is an injection risk and defeats plan caching; bind parameters are neither.",
)
