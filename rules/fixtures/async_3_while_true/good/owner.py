# path: agentflow_core/workers/supervision.py
async def run_periodic(step) -> None:
    while True:
        await step()
