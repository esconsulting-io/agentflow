"""
Artifact lifecycle package.

Importing this package triggers registration of all artifact type specs
via side-effect import of ``specs``.
"""

from framework.artifacts.artifact import ARTIFACTS, Artifact, Summarizer, artifact, derive_status

import framework.artifacts.specs  # noqa: F401 — side-effect registration
