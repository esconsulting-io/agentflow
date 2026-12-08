from framework.database import clock as database_clock
from framework.utils.datetime_utils import as_utc_naive, utc_now_naive


async def stamp(row, session, value):
    row.updated_at = utc_now_naive()  # expect: DATA-2/naive-clock
    row.seen_at = as_utc_naive(value)  # expect: DATA-2/naive-clock
    row.fire_at = await database_clock.now_naive(session)  # expect: DATA-2/naive-clock
