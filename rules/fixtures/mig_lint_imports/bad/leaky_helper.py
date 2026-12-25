# path: agentflow_core/migrations/leaky_helper_v1.py
"""A shared helper revisions import: it must not read live code either."""


def chunker_identity() -> dict[str, str]:
    from agentflow_core.knowledge import chunking  # expect: MIG-5/imports

    return {"semantic_chunking": chunking.semantic_chunking_fingerprint()}
