from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine


def build(url: str):
    create_async_engine(url, pool_size=5)  # expect: ERR-4/engine-hide-parameters
    return create_engine(url, hide_parameters=False)  # expect: ERR-4/engine-hide-parameters
