def on_failure(exc: Exception) -> dict:
    return {"type": "error", "message": str(exc)}  # expect: ERR-2/error-frame
