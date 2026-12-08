# path: framework/tools/sandbox/example_worker.py
import time

from framework.tools.sandbox.channel import ChannelLimits, WorkerResourceLimits, spawn_channel_worker


def call(argv, env, request):
    process, channel = spawn_channel_worker(argv, env=env, limits=ChannelLimits(), resources=WorkerResourceLimits())
    channel.send(request)
    return channel.receive(deadline=time.monotonic() + 10)
