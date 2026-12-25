# path: agentflow_core/app/endpoints/things.py
@router.get("/paged", response_model=list[Thing])
async def paged(limit: int = Query(50, le=200), cursor: str | None = None):
    return []


@router.get("/one", response_model=Thing)
async def one():
    return None
