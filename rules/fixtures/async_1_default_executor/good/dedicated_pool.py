# path: agentflow_core/storage/bucket_lifecycle.py
from agentflow_core.utils.executors import get_s3_executor, run_in_executor_with_context
from agentflow_core.utils.timeout_utils import run_with_timeout


async def upload(client, body) -> None:
    await run_in_executor_with_context(get_s3_executor(), client.put_object, body)


async def head(client) -> None:
    await run_with_timeout(client.head_object, wrap_errors=False, _executor=get_s3_executor())
