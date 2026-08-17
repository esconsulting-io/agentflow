"""Canonical HTTP validation for knowledge-base creation idempotency keys."""

from fastapi import HTTPException, status


def require_idempotency_key(value: str | None) -> str:
    if value is None or not value or value != value.strip() or len(value) > 255:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Idempotency-Key must be a non-empty value of at most 255 characters",
        )
    return value
