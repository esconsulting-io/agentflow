# path: agentflow_core/rules_fixture.py
MAX_BYTES = 1_000_000


async def run(proc, response):
    chunk = await proc.stdout.read(MAX_BYTES)
    body = await response.read()
    return chunk, body
