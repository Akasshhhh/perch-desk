"""Postgres bootstrap: pool + idempotent schema apply. asyncpg only — no ORM."""
import importlib.resources

import asyncpg

from app.config import settings


def dsn(database_url: str = "") -> str:
    """Accept the `postgresql+asyncpg://` form from env/compose; asyncpg wants plain dsn."""
    url = database_url or settings.database_url
    return url.replace("+asyncpg", "", 1)


async def connect(database_url: str = "") -> asyncpg.Connection:
    return await asyncpg.connect(dsn(database_url))


async def create_pool(database_url: str = "", min_size: int = 1, max_size: int = 5) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn(database_url), min_size=min_size, max_size=max_size)


async def apply_schema(conn: asyncpg.Connection) -> None:
    schema = importlib.resources.files("app").joinpath("schema.sql").read_text()
    await conn.execute(schema)


async def init_db(database_url: str = "") -> asyncpg.Pool:
    """Pool with schema applied. Safe to call repeatedly."""
    pool = await create_pool(database_url)
    async with pool.acquire() as conn:
        await apply_schema(conn)
    return pool


__all__ = ["apply_schema", "connect", "create_pool", "dsn", "init_db"]
