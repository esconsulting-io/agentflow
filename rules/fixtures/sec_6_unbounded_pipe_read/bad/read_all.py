# path: agentflow_core/rules_fixture.py
async def run(proc):
    out = await proc.stdout.read()  # expect: SEC-6/unbounded-pipe-read
    stdout, stderr = await proc.communicate()  # expect: SEC-6/unbounded-pipe-read
    return out, stdout, stderr
