"""Execution guards for agent-generated SELECTs: read-only + time limit.

The sqlglot rewriter decides WHAT a query may read. These helpers bound
HOW it runs, at the database level, so a query that slips past the
rewriter still cannot write and cannot run forever:

- SQLite: ``PRAGMA query_only`` makes the connection refuse any write for
  the duration of the query, and a progress handler aborts the statement
  once the deadline passes (a recursive CTE or a cross join of large
  tables otherwise blocks the worker thread indefinitely). The progress
  handler cannot interrupt a single function call, so the maximum size
  of a string or blob is also capped for the query: nested ``REPLACE``
  calls can otherwise build a gigabyte string from a short query.
  When the caller passes ``readable_tables``, SQLite's authorizer also
  refuses to read any other table (and any PRAGMA, ATTACH or write): the
  demo data shares its file with the control plane (users, tenants,
  connection settings), and this keeps those out of reach of an agent
  query even if the SQL rewriter is ever bypassed.
- Postgres: the query runs in a ``READ ONLY`` transaction with a
  ``statement_timeout``. Both are ``SET LOCAL``-scoped, so they end with
  the transaction and never leak to other users of the pool.
"""

from __future__ import annotations

import sqlite3
import time
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# SQLite calls the progress handler every N virtual-machine instructions.
_SQLITE_PROGRESS_STEPS = 10_000

# Largest string or blob an agent query may build (SQLite default: 1 GB).
_SQLITE_MAX_VALUE_BYTES = 10 * 1024 * 1024


# Never callable from an agent query, whatever the SQL layer allowed.
_SQLITE_DENIED_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}
)


def _sqlite_authorizer(readable_tables: frozenset[str], real_tables: frozenset[str]):
    """Authorizer that only lets a SELECT read ``readable_tables``.

    SQLite reports a read with no database name in two cases: a CTE
    reference, and a real table read without any column (``COUNT(*)``,
    ``EXISTS (SELECT 1 ...)``). The name tells them apart: any real table
    of the file (``real_tables``) outside ``readable_tables`` is refused.
    """

    def authorize(action: int, arg1: str | None, arg2: str | None,
                  db: str | None, _trigger: str | None) -> int:
        if action == sqlite3.SQLITE_READ:
            name = (arg1 or "").lower()
            if name in readable_tables and db in (None, "main"):
                return sqlite3.SQLITE_OK
            if db is None and name not in real_tables:
                return sqlite3.SQLITE_OK  # a CTE
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            if (arg2 or "").lower() in _SQLITE_DENIED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


class QueryTimeoutError(Exception):
    """Raised when a read query exceeds its time budget."""


def _timeout_seconds() -> float:
    from app.config import get_settings

    return float(get_settings().sql_timeout_seconds)


async def run_readonly_sqlite(
    engine: AsyncEngine,
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    readable_tables: set[str] | frozenset[str] | None = None,
) -> tuple[list[str], list[list[Any]]]:
    """Run ``sql`` on SQLite in query-only mode with a deadline.

    ``readable_tables``: when given, SQLite refuses to read any other table.
    """
    timeout = _timeout_seconds()
    async with engine.connect() as conn:
        raw = await conn.get_raw_connection()
        driver = raw.driver_connection  # aiosqlite.Connection
        deadline = time.monotonic() + timeout

        def _abort_when_late() -> int:
            # Non-zero tells SQLite to interrupt the running statement.
            return 1 if time.monotonic() > deadline else 0

        await conn.execute(text("PRAGMA query_only = 1"))
        await driver.set_progress_handler(_abort_when_late, _SQLITE_PROGRESS_STEPS)
        # aiosqlite has no public setlimit(); run it on the connection's own
        # thread the way aiosqlite runs every other call.
        previous_length_limit = await driver._execute(
            driver._conn.setlimit, sqlite3.SQLITE_LIMIT_LENGTH, _SQLITE_MAX_VALUE_BYTES
        )
        if readable_tables is not None:
            allowed = frozenset(t.lower() for t in readable_tables)
            listed = await conn.execute(text(
                "SELECT lower(name) FROM sqlite_master WHERE type IN ('table', 'view') "
                "UNION ALL SELECT lower(name) FROM sqlite_temp_master "
                "WHERE type IN ('table', 'view')"
            ))
            real = frozenset(r[0] for r in listed.fetchall()) | {
                "sqlite_master", "sqlite_schema", "sqlite_temp_master",
                "sqlite_temp_schema", "sqlite_sequence",
            }
            await driver._execute(
                driver._conn.set_authorizer, _sqlite_authorizer(allowed, real)
            )
        try:
            result = await conn.execute(text(sql), params or {})
            columns = list(result.keys())
            rows = [list(r) for r in result.fetchall()]
        except Exception as exc:
            if time.monotonic() > deadline and "interrupt" in str(exc).lower():
                raise QueryTimeoutError(
                    f"query exceeded the {timeout:g}s time limit"
                ) from exc
            raise
        finally:
            # The engine is shared with the app's own writes: restore it.
            await driver.set_progress_handler(None, _SQLITE_PROGRESS_STEPS)
            if readable_tables is not None:
                await driver._execute(driver._conn.set_authorizer, None)
            await driver._execute(
                driver._conn.setlimit, sqlite3.SQLITE_LIMIT_LENGTH, previous_length_limit
            )
            await conn.execute(text("PRAGMA query_only = 0"))
    return columns, rows


async def run_readonly_postgres(
    engine: AsyncEngine, sql: str, params: dict[str, Any] | None = None
) -> tuple[list[str], list[list[Any]]]:
    """Run ``sql`` on Postgres in a read-only transaction with a timeout."""
    timeout_ms = int(_timeout_seconds() * 1000)
    async with engine.connect() as conn:
        async with conn.begin() as tx:
            await conn.execute(text("SET TRANSACTION READ ONLY"))
            await conn.execute(text(f"SET LOCAL statement_timeout = {timeout_ms}"))
            try:
                result = await conn.execute(text(sql), params or {})
                columns = list(result.keys())
                rows = [list(r) for r in result.fetchall()]
            except Exception as exc:
                if "statement timeout" in str(exc).lower():
                    raise QueryTimeoutError(
                        f"query exceeded the {timeout_ms / 1000:g}s time limit"
                    ) from exc
                raise
            finally:
                await tx.rollback()
    return columns, rows
