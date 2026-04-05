"""
Artifact lifecycle package.

Importing this package triggers registration of all artifact type specs
via side-effect import of ``specs``.
"""

import framework.artifacts.specs  # noqa: F401 — side-effect registration
from framework.artifacts.artifact import ARTIFACTS as ARTIFACTS
from framework.artifacts.artifact import Artifact as Artifact
from framework.artifacts.artifact import artifact as artifact
from framework.artifacts.artifact import derive_status as derive_status
