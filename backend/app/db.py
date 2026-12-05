"""Postgres bootstrap: pool + idempotent schema apply. asyncpg only — no ORM."""
import asyncio
import importlib.resources
from collections.abc import Awaitable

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


async def wait_for_db(database_url: str = "", timeout_s: float = 30.0) -> None:
    """Wait for postgres at startup (docker compose db healthcheck race)."""
    async def _try() -> bool:
        try:
            conn = await connect(database_url)
            await conn.close()
            return True
        except (OSError, asyncpg.PostgresError):
            return False

    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        if await _try():
            return
        await asyncio.sleep(0.5)
    raise TimeoutError("postgres not reachable")


async def fetchval(pool: asyncpg.Pool, sql: str, *args: object) -> object:
    async with pool.acquire() as conn:
        return await conn.fetchval(sql, *args)


async def fetch(pool: asyncpg.Pool, sql: str, *args: object) -> list[asyncpg.Record]:
    async with pool.acquire() as conn:
        return await conn.fetch(sql, *args)


async def execute(pool: asyncpg.Pool, sql: str, *args: object) -> str:
    async with pool.acquire() as conn:
        return await conn.execute(sql, *args)


def run(coro: Awaitable[object]) -> object:
    return asyncio.run(coro)
