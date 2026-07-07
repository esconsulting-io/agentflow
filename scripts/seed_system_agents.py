#!/usr/bin/env python3
"""Compatibility wrapper for deploy-safe system catalog sync.

Historically this script seeded agents after migrations. The catalog now also
includes tools, KB metadata/assignments, skills, artifacts, prompt defaults, and
scheduled jobs, while source-backed system KB indexing lives in
``scripts/reindex_system_kbs.py``.
"""

import asyncio
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parent.parent))

from scripts.sync_system_catalog import (  # noqa: E402
    _resolve_tenant_name,
    _sync_system_catalog as _bootstrap_system_data,
    main,
)

__all__ = ["_bootstrap_system_data", "_resolve_tenant_name", "main"]


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
