"""Regression tests for the "Étape 0" security fixes.

Unlike ``test_sql_security.py`` (which inspects the rewritten SQL), these
tests EXECUTE the rewritten SQL on a real SQLite database holding two
producers (42 = the caller, 99 = someone else) and assert on the rows that
come back. A rewrite that "looks right" but still returns producer 99's
rows fails here.

Covered:
1. ``OR 1=1`` next to a correct scope predicate.
2. Self-joins / comma joins of a scoped table.
3. The ``producers`` table (scoped through ``scope_column_aliases``).
4. LEFT JOIN semantics kept, other producers' rows still hidden.
5. Fail-closed on tables that cannot be scoped.
6. Function allowlist (``set_config``, ``randomblob``, unknown functions).
7. Database-level guards: time limit, read-only mode, value size cap.
8. Legacy body identity: off by default, refused in production.
9. CTEs: a WITH clause nested in a subquery cannot hide a real table.
11. SQLite itself refuses tables outside the schema, even for SQL that
    skipped the rewriter.
10. Endpoints that used to trust ``?admin=true`` or had no auth at all.
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.auth.dependencies import require_legacy_identity_allowed
from app.config import Settings, get_settings
from app.connectors.query_guard import QueryTimeoutError
from app.connectors.sqlite_connector import SqliteConnector
from app.tools.sql_tool import SqlReadTool, SqlSecurityError

ME, OTHER = 42, 99

SCHEMA: dict[str, Any] = {
    "metadata": {"default_limit": 1000},
    "tables": [
        {"name": "producers", "tenant_scope_column": "id",
         "scope_column_aliases": {"producer_id": "id"}},
        {"name": "products", "tenant_scope_column": "producer_id"},
        {"name": "orders", "tenant_scope_column": "producer_id"},
        {"name": "order_items", "tenant_scope_column": "producer_id"},
        {"name": "regions", "tenant_scope_column": None},
        {"name": "categories", "tenant_scope_column": None, "shared": True},
    ],
    "forbidden_tables": ["users"],
}
ALLOWED = ["producers", "products", "orders", "order_items", "regions", "categories"]

_SEED = [
    "CREATE TABLE producers (id INTEGER PRIMARY KEY, email TEXT)",
    "CREATE TABLE products (id INTEGER PRIMARY KEY, producer_id INTEGER, name TEXT)",
    "CREATE TABLE orders (id INTEGER PRIMARY KEY, producer_id INTEGER, total REAL)",
    "CREATE TABLE order_items (id INTEGER PRIMARY KEY, producer_id INTEGER, product_id INTEGER)",
    "CREATE TABLE regions (id INTEGER PRIMARY KEY, name TEXT)",
    "CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT)",
    "CREATE TABLE users (id INTEGER PRIMARY KEY, password_hash TEXT)",
    f"INSERT INTO producers VALUES ({ME}, 'me@x.fr'), ({OTHER}, 'other@x.fr')",
    f"INSERT INTO products VALUES (1, {ME}, 'oeufs'), (2, {ME}, 'miel'), (3, {OTHER}, 'vin')",
    f"INSERT INTO orders VALUES (10, {ME}, 5.0), (11, {OTHER}, 7.0), (12, {OTHER}, 9.0)",
    f"INSERT INTO order_items VALUES (100, {ME}, 1), (101, {OTHER}, 3), (102, {OTHER}, 2)",
    "INSERT INTO regions VALUES (1, 'Savoie')",
    "INSERT INTO categories VALUES (1, 'legumes')",
    "INSERT INTO users VALUES (1, 'secret-hash')",
]


@pytest_asyncio.fixture
async def connector() -> SqliteConnector:
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        for stmt in _SEED:
            await conn.execute(text(stmt))
    yield SqliteConnector(engine=engine, schema=SCHEMA)
    await engine.dispose()


def _tool(connector: SqliteConnector) -> SqlReadTool:
    return SqlReadTool(
        connector=connector, schema=SCHEMA, allowed_tables=ALLOWED,
        scope_column="producer_id", scope_value=ME, role="producer",
        generator=object(),  # never called: tests use validate_and_rewrite
    )


async def _rows(connector: SqliteConnector, sql: str) -> list[list[Any]]:
    safe = _tool(connector).validate_and_rewrite(sql)
    return (await connector.execute_readonly_query(safe)).rows


# ── 1-4. Row-level scoping, checked on executed rows ─────────────────────────


@pytest.mark.asyncio
async def test_or_true_next_to_scope_predicate_returns_only_my_rows(connector) -> None:
    rows = await _rows(connector, f"SELECT producer_id FROM orders WHERE producer_id = {ME} OR 1 = 1")
    assert rows and {r[0] for r in rows} == {ME}


@pytest.mark.asyncio
async def test_self_join_cannot_reach_other_producer(connector) -> None:
    rows = await _rows(
        connector,
        f"SELECT o2.producer_id FROM orders o JOIN orders o2 ON 1 = 1 WHERE o.producer_id = {ME}",
    )
    assert rows and {r[0] for r in rows} == {ME}


@pytest.mark.asyncio
async def test_comma_join_cannot_reach_other_producer(connector) -> None:
    rows = await _rows(connector, "SELECT p2.email FROM producers p, producers p2")
    assert rows == [["me@x.fr"]]


@pytest.mark.asyncio
async def test_producers_table_is_scoped_by_its_id(connector) -> None:
    rows = await _rows(connector, "SELECT id, email FROM producers")
    assert rows == [[ME, "me@x.fr"]]


@pytest.mark.asyncio
async def test_left_join_keeps_unmatched_rows_but_hides_others(connector) -> None:
    rows = await _rows(
        connector,
        "SELECT p.name, oi.id FROM products p "
        "LEFT JOIN order_items oi ON oi.product_id = p.id ORDER BY p.id",
    )
    # 'miel' (product 2) was only bought through producer 99's item 102:
    # it must show up with no item instead of disappearing or leaking 102.
    assert rows == [["oeufs", 100], ["miel", None]]


@pytest.mark.asyncio
async def test_subquery_and_cte_are_scoped(connector) -> None:
    rows = await _rows(
        connector,
        "WITH t AS (SELECT * FROM orders) SELECT COUNT(*) FROM t "
        "WHERE id IN (SELECT id FROM orders)",
    )
    assert rows == [[1]]


# ── 5. Fail-closed on unscopable tables ──────────────────────────────────────


@pytest.mark.asyncio
async def test_unscopable_table_is_refused(connector) -> None:
    with pytest.raises(SqlSecurityError, match="cannot be restricted"):
        _tool(connector).validate_and_rewrite("SELECT * FROM regions")


@pytest.mark.asyncio
async def test_table_marked_shared_is_allowed(connector) -> None:
    assert await _rows(connector, "SELECT name FROM categories") == [["legumes"]]


# ── 6. Function allowlist ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "call",
    ["set_config('app.tenant', '99', false)", "randomblob(1000000000)",
     "load_extension('x')", "some_unknown_udf(id)",
     "printf('%.*c', 200000000, 'x')"],
)
def test_functions_outside_allowlist_are_refused(connector, call: str) -> None:
    with pytest.raises(SqlSecurityError):
        _tool(connector).validate_and_rewrite(f"SELECT {call} FROM orders")


@pytest.mark.asyncio
async def test_common_functions_still_work(connector) -> None:
    rows = await _rows(
        connector,
        "SELECT ROUND(SUM(total), 1), COUNT(*), strftime('%Y', 'now'), "
        "COALESCE(MAX(total), 0), UPPER('a') FROM orders",
    )
    assert rows[0][0] == 5.0 and rows[0][1] == 1


# ── 7. Database-level guards ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_runaway_query_is_aborted(connector, monkeypatch) -> None:
    monkeypatch.setenv("SQL_TIMEOUT_SECONDS", "0.5")
    get_settings.cache_clear()
    try:
        sql = _tool(connector).validate_and_rewrite(
            "WITH RECURSIVE n AS (SELECT 1 AS x UNION ALL SELECT x + 1 FROM n) "
            "SELECT COUNT(*) FROM n"
        )
        with pytest.raises(QueryTimeoutError):
            await connector.execute_readonly_query(sql)
    finally:
        get_settings.cache_clear()
    # The shared connection is usable again and back in read-write mode.
    async with connector.engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA query_only"))).scalar() == 0
    assert (await connector.execute_readonly_query("SELECT COUNT(*) FROM orders")).rows == [[3]]


# ── 8. Legacy body identity ──────────────────────────────────────────────────


def _request(headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "headers": raw})


def test_body_identity_refused_by_default(monkeypatch) -> None:
    monkeypatch.delenv("ALLOW_LEGACY_BODY_IDENTITY", raising=False)
    monkeypatch.setattr(
        "app.config.get_settings", lambda: Settings(allow_legacy_body_identity=False)
    )
    with pytest.raises(Exception) as exc:
        require_legacy_identity_allowed(_request())
    assert getattr(exc.value, "status_code", None) == 401


def test_bad_token_never_falls_back_to_body(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.config.get_settings", lambda: Settings(allow_legacy_body_identity=True)
    )
    with pytest.raises(Exception) as exc:
        require_legacy_identity_allowed(_request({"Authorization": "Bearer not-a-jwt"}))
    assert getattr(exc.value, "status_code", None) == 401


def test_body_identity_allowed_only_when_opted_in(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.config.get_settings", lambda: Settings(allow_legacy_body_identity=True)
    )
    require_legacy_identity_allowed(_request())  # no raise


def test_production_refuses_legacy_body_identity() -> None:
    cfg = Settings(
        env="production", jwt_secret="x" * 44, cors_origins="https://app.example.com",
        enable_demo_seed=False, allow_legacy_body_identity=True,
    )
    assert any("ALLOW_LEGACY_BODY_IDENTITY" in e for e in cfg.validate_production_settings())


# ── 9. CTE names ─────────────────────────────────────────────────────────────
# SQLite accepts a WITH clause inside a subquery. Looking CTE names up
# without regard to scope made the OUTER real table look like the CTE, so
# it skipped both the allowlist and the scoping: every producer's orders,
# and even the forbidden users table, came back.


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM orders WHERE 1 IN "
        "(WITH orders AS (SELECT 1 AS x) SELECT x FROM orders)",
        "SELECT COUNT(*) FROM users WHERE 1 IN "
        "(WITH users AS (SELECT 1 AS x) SELECT x FROM users)",
        "WITH ORDERS AS (SELECT 1 AS x) SELECT * FROM ORDERS",
        "WITH t AS (SELECT 1 AS x), t AS (SELECT 2 AS x) SELECT * FROM t",
    ],
)
def test_cte_cannot_shadow_a_real_table(connector, sql: str) -> None:
    with pytest.raises(SqlSecurityError):
        _tool(connector).validate_and_rewrite(sql)


def test_cte_name_is_not_visible_outside_its_query(connector) -> None:
    # ``t`` exists only inside the subquery: the outer ``FROM t`` is a real
    # (unknown) table and must be checked as one.
    with pytest.raises(SqlSecurityError):
        _tool(connector).validate_and_rewrite(
            "SELECT * FROM t WHERE 1 IN (WITH t AS (SELECT 1 AS x) SELECT x FROM t)"
        )


@pytest.mark.asyncio
async def test_nested_and_recursive_ctes_still_work(connector) -> None:
    rows = await _rows(
        connector,
        "WITH a AS (SELECT * FROM orders), b AS (SELECT COUNT(*) AS c FROM a) "
        "SELECT c FROM b",
    )
    assert rows == [[1]]
    rows = await _rows(
        connector,
        "WITH RECURSIVE n AS (SELECT 1 AS x UNION ALL SELECT x + 1 FROM n WHERE x < 3) "
        "SELECT COUNT(*) FROM n",
    )
    assert rows == [[3]]


@pytest.mark.asyncio
async def test_exists_subquery_is_allowed_and_scoped(connector) -> None:
    # Products without any sale: the inner order_items must be scoped too,
    # otherwise producer 99's sale of product 2 would hide "miel".
    rows = await _rows(
        connector,
        "SELECT name FROM products p WHERE NOT EXISTS "
        "(SELECT 1 FROM order_items oi WHERE oi.product_id = p.id) ORDER BY name",
    )
    assert rows == [["miel"]]


@pytest.mark.asyncio
async def test_oversized_string_is_refused_and_limit_restored(connector) -> None:
    blowup = "'xxxxxxxxxx'"
    for _ in range(8):  # 10 ** 9 bytes if nothing stops it
        blowup = f"REPLACE({blowup}, 'x', 'xxxxxxxxxx')"
    sql = _tool(connector).validate_and_rewrite(f"SELECT LENGTH({blowup}) FROM orders")
    with pytest.raises(Exception, match="too big"):
        await connector.execute_readonly_query(sql)
    # The cap only applies to agent queries: the shared connection is back
    # to SQLite's default limit for the app's own statements.
    async with connector.engine.connect() as conn:
        n = (await conn.execute(text("SELECT LENGTH(zeroblob(20000000))"))).scalar()
    assert n == 20_000_000


# ── 10. Endpoints ────────────────────────────────────────────────────────────


def _api_client(monkeypatch, *, allow_legacy: bool) -> TestClient:
    from app.api.chat import router as chat_router
    from app.tenants.routes import router as tenants_router

    settings = Settings(allow_legacy_body_identity=allow_legacy)
    monkeypatch.setattr("app.config.get_settings", lambda: settings)
    api = FastAPI()
    api.include_router(chat_router, prefix="/api")
    api.include_router(tenants_router, prefix="/api")
    api.dependency_overrides[get_settings] = lambda: settings
    return TestClient(api)


@pytest.mark.parametrize(
    "path",
    ["/api/tenants/dp/onboarding/status?admin=true",
     "/api/tenants/dp/example-questions?admin=true"],
)
def test_admin_query_param_refused_by_default(monkeypatch, path: str) -> None:
    client = _api_client(monkeypatch, allow_legacy=False)
    assert client.get(path).status_code == 401


@pytest.mark.parametrize("path", ["/api/traces", "/api/traces/some-id"])
def test_traces_require_authentication(monkeypatch, path: str) -> None:
    client = _api_client(monkeypatch, allow_legacy=True)
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


# ── 11. Database-enforced table allowlist ────────────────────────────────────
# These queries are sent straight to the connector, as if a future bug let
# them through the rewriter: SQLite's authorizer must still refuse them.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql",
    [
        "SELECT password_hash FROM users",
        "SELECT COUNT(*) FROM users",
        "SELECT COUNT(*) FROM orders WHERE EXISTS (SELECT 1 FROM users)",
        "SELECT * FROM (SELECT password_hash FROM users)",
        "SELECT * FROM main.users",
        "SELECT name FROM sqlite_master",
        "SELECT * FROM pragma_table_info('users')",
    ],
)
async def test_sqlite_refuses_tables_outside_the_schema(connector, sql: str) -> None:
    with pytest.raises(Exception, match="not authorized|prohibited"):
        await connector.execute_readonly_query(sql)


@pytest.mark.asyncio
async def test_authorizer_keeps_ctes_working_and_is_removed_afterwards(connector) -> None:
    rows = (await connector.execute_readonly_query(
        "WITH RECURSIVE n AS (SELECT 1 AS x UNION ALL SELECT x + 1 FROM n WHERE x < 3) "
        "SELECT COUNT(*) FROM n"
    )).rows
    assert rows == [[3]]
    with pytest.raises(Exception):
        await connector.execute_readonly_query("SELECT * FROM users")
    # The app's own connection can still read its tables afterwards.
    async with connector.engine.connect() as conn:
        assert (await conn.execute(text("SELECT COUNT(*) FROM users"))).scalar() == 1
