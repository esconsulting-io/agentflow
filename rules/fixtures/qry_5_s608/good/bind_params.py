from sqlalchemy import text


async def load(session, user_id: str):
    return await session.execute(text("SELECT * FROM agents WHERE user_id = :user_id"), {"user_id": user_id})
