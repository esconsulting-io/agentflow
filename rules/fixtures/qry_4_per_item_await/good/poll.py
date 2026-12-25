# path: agentflow_core/app/endpoints/stop.py
import asyncio


async def wait_for_terminal(run_id, ConversationService):
    for _ in range(4):
        run = await ConversationService.get_run(run_id)
        if run is not None and run.status == "cancelled":
            return run
        await asyncio.sleep(0.25)
    return None
