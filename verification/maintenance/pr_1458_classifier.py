from __future__ import annotations

from framework.memory.maintenance_progress import ClaimEvidence, ParkedClaim


def classify_parked_claim(claim: ParkedClaim, evidence: ClaimEvidence) -> str:
    if evidence.foreign_conversation:
        return "unresolved"
    if claim.review_digest is None:
        if evidence.settled or evidence.rejected:
            return "unresolved"
        return "release_undispatched"
    if evidence.settled:
        return "complete_settled"
    return "unresolved"
