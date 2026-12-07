from fastapi import HTTPException


def missing(name: str):
    raise HTTPException(status_code=404, detail={"code": "not_found", "message": name})  # expect: ERR-1/detail-code-dict


def busy():
    raise HTTPException(409, detail={"error_code": "busy"})  # expect: ERR-1/detail-code-dict
