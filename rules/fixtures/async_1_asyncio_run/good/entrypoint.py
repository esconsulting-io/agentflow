# path: framework/document_parsing/parser_worker.py
import asyncio


def main() -> None:
    asyncio.run(serve())


async def serve() -> None: ...
