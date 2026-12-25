# path: agentflow_core/things.py
@router.get("/things", response_model=list[Thing])
async def list_things():
    return []
