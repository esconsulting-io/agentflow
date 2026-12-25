# path: agentflow_core/tools/sandbox/example_worker.py
from agentflow_core.tools.sandbox.sugarbun_sdk import import_sugarbun


async def call(bundle, export_name, args):
    worker = await import_sugarbun().AsyncWorker.spawn(memory_mb=128, max_stdout_bytes=1 << 20, max_stderr_bytes=65536)
    await worker.load(bundle)
    return (await worker.call(export_name, args, timeout_s=10)).value
