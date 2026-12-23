"""asyncpg connection pool tuned for Render Free (<120 MB) + Supabase (PgBouncer-compatible)."""

from __future__ import annotations

import json

import asyncpg

from .config import Settings


async def _init_connection(conn: asyncpg.Connection) -> None:
    for type_name in ("json", "jsonb"):
        await conn.set_type_codec(type_name, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(settings: Settings) -> asyncpg.Pool:
    # statement_cache_size=0 keeps us compatible with Supabase's transaction-mode pooler.
    return await asyncpg.create_pool(
        dsn=settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        statement_cache_size=settings.db_statement_cache_size,
        max_inactive_connection_lifetime=120,
        command_timeout=15,
        init=_init_connection,
        server_settings={"application_name": "ytc-cloud-api", "timezone": "UTC"},
    )
