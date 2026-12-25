# path: agentflow_core/app/endpoints/things.py
@router.get("/things", response_model=list[Thing])
async def list_things(user=Depends(auth)):  # expect: QRY-4/list-route-limit
    return []


@router.get("/annotated")
async def annotated() -> list[Thing]:  # expect: QRY-4/list-route-limit
    return []
