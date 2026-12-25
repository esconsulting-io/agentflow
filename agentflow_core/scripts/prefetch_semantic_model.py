"""Prefetch the pinned semantic-chunking boundary model into the HF cache.

Run at Docker build time so production containers place semantic chunk
boundaries without network access or a first-request download stall. Imports
only the pin constants (not the knowledge framework) so it runs in a bare
dependency image.
"""

from huggingface_hub import snapshot_download

from agentflow_core.knowledge.constants import (
    SEMANTIC_BOUNDARY_MODEL,
    SEMANTIC_BOUNDARY_MODEL_IGNORE_PATTERNS,
    SEMANTIC_BOUNDARY_MODEL_REVISION,
)


def main() -> None:
    path = snapshot_download(
        SEMANTIC_BOUNDARY_MODEL,
        revision=SEMANTIC_BOUNDARY_MODEL_REVISION,
        ignore_patterns=list(SEMANTIC_BOUNDARY_MODEL_IGNORE_PATTERNS),
    )
    print(f"Prefetched {SEMANTIC_BOUNDARY_MODEL}@{SEMANTIC_BOUNDARY_MODEL_REVISION} -> {path}")


if __name__ == "__main__":
    main()
