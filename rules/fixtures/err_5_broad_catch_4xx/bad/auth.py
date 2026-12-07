from fastapi import HTTPException


def verify(token: str, verifier) -> dict:
    try:
        return verifier.decode(token)
    except Exception as exc:
        raise HTTPException(401, "invalid token") from exc  # expect: ERR-5/broad-catch-4xx
