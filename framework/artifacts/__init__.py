"""
Artifact lifecycle package.

Importing this package triggers registration of all artifact type specs
via side-effect import of ``specs``.
"""

import framework.artifacts.specs  # noqa: F401 — side-effect registration
from framework.artifacts.artifact import ARTIFACTS, Artifact, artifact, derive_status
