# path: framework/knowledge/parser_worker.py
import asyncio


def main() -> None:
    asyncio.run(serve())


async def serve() -> None: ...
