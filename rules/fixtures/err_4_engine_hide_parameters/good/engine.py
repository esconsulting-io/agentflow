from sqlalchemy.ext.asyncio import create_async_engine


def build(url: str):
    return create_async_engine(url, pool_size=5, hide_parameters=True)
