"""Async Postgres connection pool, shared across the whole app process.

Every module that needs DB access calls `get_pool()` and acquires a connection
via `async with pool.acquire() as conn:`. There is exactly one pool per process,
created lazily on first use and reused thereafter.

Why a singleton: asyncpg pools are cheap to acquire from but expensive to
create. Chainlit spawns short-lived handlers per chat message; making each
handler create its own pool would blow out Postgres connection limits and add
~200 ms of TCP/TLS overhead per message.

The pool registers the pgvector codec on every new connection so that
`vector(1024)` columns serialize to/from Python lists of floats without manual
casting.
"""
from __future__ import annotations

import logging
from typing import Optional

import asyncpg
from pgvector.asyncpg import register_vector

from app.config import settings

log = logging.getLogger(__name__)

_pool: Optional[asyncpg.Pool] = None


async def _init_connection(conn: asyncpg.Connection) -> None:
    """Per-connection setup. Called by asyncpg for every new connection in the pool."""
    # Register pgvector's codec so we can pass/receive Python lists for vector columns.
    await register_vector(conn)


async def get_pool() -> asyncpg.Pool:
    """Return the process-wide asyncpg pool, creating it on first call.

    Subsequent calls return the same pool instance. Concurrent callers during
    the first call will both await the same coroutine — there is no race here
    because `_pool` is a module-level variable assigned only once.
    """
    global _pool
    if _pool is None:
        log.info("Creating asyncpg pool for %s", _redacted_dsn(settings.database_url))
        pool = await asyncpg.create_pool(
            dsn=settings.database_url,
            min_size=1,
            max_size=10,
            command_timeout=30,
            init=_init_connection,
        )
        log.info("asyncpg pool ready (size 1..10)")
        # Migrate before publishing the pool, so no caller can reach a table
        # that is still missing a column.
        try:
            await _apply_migrations(pool)
        except Exception:
            log.exception("Schema migration failed; continuing with the existing schema")
        _pool = pool
    return _pool


# schema.sql only runs on a brand-new data directory, so anything added to it
# after a deployment was first started must also be applied here. Every
# statement is idempotent; keep them identical to their schema.sql twins.
_MIGRATIONS = (
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS outcome text",
    # Response times (2026-11-19). Added before the view, which reads them.
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS first_words_ms integer",
    "ALTER TABLE messages ADD COLUMN IF NOT EXISTS response_ms integer",
    """
    CREATE OR REPLACE VIEW question_log AS
    SELECT a.created_at  AS asked_at,
           c.user_id,
           q.content     AS question,
           a.outcome,
           a.content     AS answer,
           round(a.first_words_ms / 1000.0, 1) AS first_words_s,
           round(a.response_ms / 1000.0, 1)    AS response_s
    FROM messages a
    JOIN conversations c ON c.id = a.conversation_id
    LEFT JOIN LATERAL (
        SELECT u.content
        FROM messages u
        WHERE u.conversation_id = a.conversation_id
          AND u.role = 'user'
          AND u.created_at <= a.created_at
        ORDER BY u.created_at DESC
        LIMIT 1
    ) q ON true
    WHERE a.role = 'assistant'
    """,
    """
    CREATE TABLE IF NOT EXISTS app_users (
        username              text PRIMARY KEY,
        full_name             text NOT NULL DEFAULT '',
        role                  text NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'super_user')),
        password_hash         text NOT NULL,
        must_change_password  boolean NOT NULL DEFAULT true,
        active                boolean NOT NULL DEFAULT true,
        created_at            timestamptz NOT NULL DEFAULT now(),
        created_by            text,
        updated_at            timestamptz NOT NULL DEFAULT now(),
        updated_by            text,
        last_login_at         timestamptz
    )
    """,
)


async def _apply_migrations(pool: asyncpg.Pool) -> None:
    """Bring an existing database up to the current schema.sql."""
    async with pool.acquire() as conn:
        for statement in _MIGRATIONS:
            await conn.execute(statement)
    log.info("Schema migrations applied (%d statement(s))", len(_MIGRATIONS))


async def close_pool() -> None:
    """Tear down the pool. Call on process shutdown to drain connections cleanly."""
    global _pool
    if _pool is not None:
        log.info("Closing asyncpg pool")
        await _pool.close()
        _pool = None


def _redacted_dsn(dsn: str) -> str:
    """Strip the password from a DSN for safe logging."""
    # postgresql://user:password@host:port/db -> postgresql://user:***@host:port/db
    import re
    return re.sub(r"://([^:]+):[^@]+@", r"://\1:***@", dsn)
