# path: agentflow_core/app/endpoints/stream.py
async def stream(ids, artifact_service):
    bulk = await artifact_service.get_artifacts_by_ids(ids)
    for item in bulk:
        await emit(item)
