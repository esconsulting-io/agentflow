"""
Artifact lifecycle package.

Importing this package triggers filesystem discovery of every
``artifacts/<type>/ARTIFACT.py`` file at the repo root. Each decorated
function registers an artifact type + teaching prompt block via the
``@artifact`` decorator in ``framework.artifacts.artifact``.
"""

from framework.artifacts.artifact import (
    ARTIFACTS as ARTIFACTS,
    Artifact as Artifact,
    artifact as artifact,
    derive_status as derive_status,
)
from framework.artifacts.discovery import default_artifact_root, discover_artifacts
from framework.content_paths import customer_artifact_roots

for _root in [default_artifact_root(), *customer_artifact_roots()]:
    discover_artifacts(_root)
