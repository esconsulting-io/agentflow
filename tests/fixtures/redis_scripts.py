"""Registered-script protocol for Redis doubles whose domain behavior lives in eval."""

import inspect


class RegisteredScriptRedis:
    def register_script(self, source):
        async def execute(*, keys=(), args=(), client=None):
            target = self if client is None else client
            result = target.eval(source, len(keys), *keys, *args)
            return await result if inspect.isawaitable(result) else result

        return execute
