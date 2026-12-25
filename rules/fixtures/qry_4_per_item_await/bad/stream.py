# path: agentflow_core/app/endpoints/stream.py
async def stream(ids, artifact_service):
    items = [await artifact_service.get_artifact(i) for i in ids]  # expect: QRY-4/per-item-await
    for i in ids:
        await ArtifactService.get_artifact(i)  # expect: QRY-4/per-item-await
    return items
