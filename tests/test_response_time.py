"""Response times saved with each reply, for the facility pilot's analysis.

    docker compose exec app pytest tests/test_response_time.py -v

  test_record_message_saves_both_times
      The time until the first words appeared and until the whole reply had
      appeared go into the INSERT with the reply.

  test_times_are_optional
      Questions (user turns) carry no times; they are saved as empty.

  test_view_and_migrations_match_schema
      schema.sql only runs on a brand-new database. Existing ones (the online
      server, laptops) get the new columns and the view from app/db/pool.py at
      startup, so both copies of the view must be identical, and the columns
      must be added before the view that reads them.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path
from uuid import uuid4

from app.db import pool as db_pool
from app.db import queries

ROOT = Path(__file__).resolve().parents[1]


class _FakeConn:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple]] = []

    async def fetchval(self, sql: str, *args):
        self.calls.append((sql, args))
        return uuid4()


class _FakePool:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    def acquire(self):
        conn = self.conn

        class _Acquired:
            async def __aenter__(self):
                return conn

            async def __aexit__(self, *exc):
                return False

        return _Acquired()


def _record(monkeypatch, **kwargs) -> tuple[str, tuple]:
    conn = _FakeConn()

    async def fake_get_pool():
        return _FakePool(conn)

    monkeypatch.setattr(queries, "get_pool", fake_get_pool)
    asyncio.run(queries.record_message(conversation_id=uuid4(), role="assistant", content="Steps", **kwargs))
    assert len(conn.calls) == 1
    return conn.calls[0]


def _norm(sql: str) -> str:
    return " ".join(sql.split())


def test_record_message_saves_both_times(monkeypatch) -> None:
    sql, args = _record(monkeypatch, outcome="answered", first_words_ms=2400, response_ms=6100)
    assert "first_words_ms, response_ms" in _norm(sql)
    assert args[-3:] == ("answered", 2400, 6100)


def test_times_are_optional(monkeypatch) -> None:
    _, args = _record(monkeypatch)
    assert args[-2:] == (None, None)


def test_view_and_migrations_match_schema() -> None:
    schema = (ROOT / "app" / "db" / "schema.sql").read_text(encoding="utf-8")
    view = re.search(r"CREATE OR REPLACE VIEW question_log AS.*?WHERE a\.role = 'assistant'", schema, re.S)
    assert view is not None
    view_sql = _norm(view.group(0))
    assert "AS first_words_s" in view_sql and "AS response_s" in view_sql

    migrations = [_norm(s) for s in db_pool._MIGRATIONS]
    assert view_sql in migrations, "app/db/pool.py's question_log view differs from schema.sql's"
    for col in ("first_words_ms", "response_ms"):
        assert re.search(rf"^\s+{col}\s+integer,", schema, re.M), f"{col} missing from schema.sql"
        alter = f"ALTER TABLE messages ADD COLUMN IF NOT EXISTS {col} integer"
        assert alter in migrations, f"{col} missing from the migrations"
        assert migrations.index(alter) < migrations.index(view_sql), f"{col} must be added before the view"
