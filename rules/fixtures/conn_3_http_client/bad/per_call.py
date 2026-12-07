import boto3
import httpx
from httpx import AsyncClient as Client


async def fetch(url: str) -> bytes:
    async with httpx.AsyncClient() as client:  # expect: CONN-3/http-client
        return (await client.get(url)).content


async def fetch_aliased(url: str) -> bytes:
    async with Client() as client:  # expect: CONN-3/http-client
        return (await client.get(url)).content


def s3():
    return boto3.client("s3")  # expect: CONN-3/http-client
