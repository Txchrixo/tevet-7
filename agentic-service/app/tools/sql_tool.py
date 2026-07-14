"""SqlReadTool - the most important tool in Tevet-7.

SECURITY NOTES
==============

We **never trust the LLM** for security. The LLM is asked to produce SQL, but
that SQL is **parsed, validated, and rewritten** by `sqlglot` *before* it is
ever sent to the database. This is the row-level security guarantee per
tenant.

The rewriting pipeline (see ``validate_and_rewrite``) enforces:

1. **Statement kind.** Only ``SELECT`` (and ``WITH ... SELECT``) is allowed.
   ``INSERT`` / ``UPDATE`` / ``DELETE`` / ``DROP`` / ``TRUNCATE`` / ``ALTER``
   / any DDL is rejected.
2. **Table allowlist.** Only tables in ``allowed_tables`` may be referenced,
   anywhere in the query (including subqueries, JOINs, CTEs). The forbidden
   list (``users``, ``audit_logs``, ...) is rejected even for admins.
3. **Row-level scoping.** For every producer-scoped table referenced, the
   query must include ``WHERE {scope_column} = {scope_value}`` at every
   SELECT that touches the table (top-level + subqueries + CTEs). If the
   LLM produced a query missing the filter (or with a wrong value), the
   rewriter injects the correct one and logs a ``SECURITY WARNING`` - the
   attempt is treated as a security event for audit purposes.
4. **Result limit.** ``LIMIT {default_limit}`` is appended if not present.
5. **Function allowlist.** Only the functions in ``_ALLOWED_FUNCTIONS``
   (aggregates, maths, dates, simple strings, window functions) may be
   called; ``set_config``, ``load_extension``, ``randomblob``, ``printf``,
   unknown UDFs and the rest are rejected.
6. **CTE names** may not reuse a table name, and a reference counts as a
   CTE only where its WITH clause is in scope.

The connector then runs the query read-only with a time limit (and, on
SQLite, a cap on the size of any string the query builds): see
``app/connectors/query_guard.py``.

Limits, stated plainly: this is a rewriter, not a database-enforced policy.
It has been tested against the bypasses listed in
``tests/test_rls_hardening.py``, and a bypass found during review (a CTE
nested in a subquery) is now one of them. There is no per-tenant database
role: a Postgres connection is only put in a ``READ ONLY`` transaction.
Real Postgres row-level security policies would be the stronger guarantee.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

import sqlglot
from sqlglot import exp

from app.connectors.base import Connector, QueryResult

logger = logging.getLogger("tevet7.sql_tool")

# ─────────────────────────────────────────────────────────────────────────────
# Result type returned to the orchestrator
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ToolResult:
    """Structured result returned by SqlReadTool.run() to the agent.

    Fields mirror what the Producer Copilot prompt expects in its response
    schema (``sql_used``, ``sources``, etc.).
    """

    success: bool
    query_result: QueryResult | None = None
    error: str | None = None
    # The natural-language question that triggered this tool call - useful
    # for Langfuse attribution and for the agent to cite back to the user.
    question: str | None = None
    # The post-rewrite SQL that was executed (or None if generation failed).
    sql_used: str | None = None
    # The scope clause that the rewriter injected (or preserved), e.g.
    # ``WHERE oi.producer_id = 42``. Null for admin / unscoped queries.
    scope_clause: str | None = None
    # Tables this query actually touched (post-rewrite). Used to populate
    # the agent's `sources` field.
    tables_touched: list[str] = field(default_factory=list)
    # Number of times the rewriter had to fix the LLM's SQL (e.g. inject
    # scope, add LIMIT, drop forbidden table). Non-zero => log a warning.
    rewrites_applied: int = 0
    # True if the rewriter caught an attempt to bypass row-level security.
    security_incident: bool = False


# ─────────────────────────────────────────────────────────────────────────────
# Exceptions
# ─────────────────────────────────────────────────────────────────────────────


class SqlSecurityError(Exception):
    """Raised when the LLM-generated SQL violates a security rule.

    The orchestrator turns this into a polite refusal to the user, and we
    log it as a security event for audit.
    """


class SqlGenerationError(Exception):
    """Raised when the SQL generator fails to produce parseable SQL."""


# ─────────────────────────────────────────────────────────────────────────────
# SQL generator protocol (swappable LLM/rule-based)
# ─────────────────────────────────────────────────────────────────────────────


class SQLGenerator(Protocol):
    """Protocol every SQL generator must satisfy.

    Phase 1 ships ``RuleBasedSQLGenerator`` (deterministic, keyword-driven).
    Phase 2 will swap in ``LLMSQLGenerator`` that calls OpenAI with the
    rendered schema + few-shot examples. The orchestrator and tool do not
    need to change.
    """

    def generate(
        self,
        question: str,
        role: str,
        scope_column: str | None,
        scope_value: int | str | None,
    ) -> str | None:
        """Translate a natural-language question into a SQL SELECT.

        Returns ``None`` if no rule matches (or the LLM declined). Raises
        ``SqlGenerationError`` for unrecoverable failures.

        ``scope_column`` / ``scope_value`` are provided for context but the
        generator is NOT required to include the scope clause - the
        ``validate_and_rewrite`` step will inject it if missing.
        """
        ...


# Sentinel the generator returns to ask the tool to refuse the question
# (e.g. a producer asking a cross-producer question).
REFUSE_MARKER = "__REFUSE__"

# Sentinel for greetings / non-data questions - the orchestrator returns a
# friendly message instead of running SQL.
GREETING_MARKER = "__GREETING__"


class RuleBasedSQLGenerator:
    """Deterministic keyword-driven SQL generator.

    Phase 1: 5 hardcoded patterns for the DP demo tenant (backward compat).
    Phase 6+: generic schema-aware patterns that read the tenant's
    schema_config and generate SQL for ANY table/column names.

    The generator tries DP-specific patterns first, then falls back to
    generic patterns based on the schema.
    """

    def __init__(self, schema: dict | None = None) -> None:
        """Optional schema dict for generic generation.

        When provided, the generator can match table names mentioned in the
        question and generate SQL for non-DP tenants.
        """
        self._schema = schema or {}

    # ── helpers ────────────────────────────────────────────────────────────
    @staticmethod
    def _has_any(text: str, needles: list[str]) -> bool:
        t = text.lower()
        return any(n in t for n in needles)

    # ── generic schema-aware generation ────────────────────────────────────
    def _find_table_in_question(self, q: str) -> tuple[str, dict] | None:
        """Find which table the question refers to.

        Matches the table name (or a singular/plural variant) in the
        question text. Returns (table_name, table_config) or None.
        If the schema has only one table, use it as default.
        """
        tables = self._schema.get("tables", [])
        if not tables:
            return None
        # If only one table, use it as default (most CSV tenants).
        if len(tables) == 1:
            return tables[0]["name"], tables[0]
        q_lower = q.lower()
        # Sort by name length desc so longer names match first.
        for t in sorted(tables, key=lambda x: len(x.get("name", "")), reverse=True):
            name = t.get("name", "").lower()
            if not name:
                continue
            # Match exact, plural (s), or singular (strip trailing s) -
            # as WHOLE WORDS. A substring check would match the table
            # "products" inside the French word "producteurs" and answer
            # a producer-enumeration question with a product count.
            variants = {name, name + "s", name.rstrip("s"), name.replace("_", " "), name.replace("-", " ")}
            for v in variants:
                if len(v) >= 3 and re.search(rf"\b{re.escape(v)}\b", q_lower):
                    return t["name"], t
        return None

    def _find_numeric_column(self, table_config: dict) -> str | None:
        """Find the first numeric column in a table (for SUM/AVG).

        Skips identifier columns by SHAPE (``id`` or any ``*_id`` suffix)
        rather than a hardcoded list: tenant schemas have arbitrary key
        names (``delivery_id``, ``invoice_id``, ...) and summing an ID
        produces a meaningless number.
        """
        for c in table_config.get("columns", []):
            ctype = c.get("type", "").lower()
            if any(k in ctype for k in ("decimal", "float", "double", "integer", "int", "numeric", "real")):
                cname = c.get("name", "").lower()
                if cname != "id" and not cname.endswith("_id"):
                    return c["name"]
        return None

    def _find_group_column(self, table_config: dict) -> str | None:
        """Find a good GROUP BY column (text/categorical, not ID).

        Priority: categor/type/status > name/label > first text column.
        """
        # Priority 1: categorical columns (category, type, status, genre).
        for c in table_config.get("columns", []):
            ctype = c.get("type", "").lower()
            cname = c.get("name", "").lower()
            if any(k in ctype for k in ("varchar", "text", "char", "string")):
                if cname not in ("id", "email", "password", "siret", "phone"):
                    if any(k in cname for k in ("categor", "type", "status", "genre", "city", "country")):
                        return c["name"]
        # Priority 2: name/label/title columns.
        for c in table_config.get("columns", []):
            ctype = c.get("type", "").lower()
            cname = c.get("name", "").lower()
            if any(k in ctype for k in ("varchar", "text", "char", "string")):
                if cname not in ("id", "email", "password", "siret", "phone"):
                    if any(k in cname for k in ("name", "label", "title")):
                        return c["name"]
        # Fallback: first text column that's not an ID/email.
        for c in table_config.get("columns", []):
            ctype = c.get("type", "").lower()
            cname = c.get("name", "").lower()
            if any(k in ctype for k in ("varchar", "text", "char", "string")):
                if cname not in ("id", "email", "password", "siret", "phone"):
                    return c["name"]
        return None

    def _find_date_column(self, table_config: dict) -> str | None:
        """Find a date/timestamp column for time-based queries."""
        for c in table_config.get("columns", []):
            ctype = c.get("type", "").lower()
            if any(k in ctype for k in ("date", "timestamp", "time", "datetime")):
                return c["name"]
        return None

    def _generic_generate(self, question: str, role: str) -> str | None:
        """Generic schema-aware SQL generation for non-DP tenants."""
        q = question.lower()
        match = self._find_table_in_question(q)
        if match is None:
            return None
        table_name, table_config = match
        columns = table_config.get("columns", [])
        if not columns:
            return None
        # Collect column names for reference.
        col_names = [c["name"] for c in columns]
        numeric_col = self._find_numeric_column(table_config)
        group_col = self._find_group_column(table_config)
        date_col = self._find_date_column(table_config)

        # Try to find a column name mentioned in the question (for GROUP BY
        # when it's a text column, for SUM/AVG/MIN/MAX when it's numeric).
        mentioned_col = None
        mentioned_col_type = ""
        for c in columns:
            if c["name"].lower() in q and c["name"].lower() not in ("id",):
                mentioned_col = c["name"]
                mentioned_col_type = c.get("type", "").lower()
                break
        if mentioned_col:
            if any(k in mentioned_col_type for k in ("text", "varchar", "char", "string")):
                # Text column → use it for GROUP BY.
                group_col = mentioned_col
            elif any(k in mentioned_col_type for k in ("decimal", "float", "double", "integer", "int", "numeric", "real")):
                # Numeric column explicitly named ("le total des price_eur")
                # → aggregate THAT column, not the first numeric one found.
                if mentioned_col.lower() != "id" and not mentioned_col.lower().endswith("_id"):
                    numeric_col = mentioned_col

        # Pattern 1: min/max (check before total/somme to avoid conflicts)
        if numeric_col and self._has_any(q, ["minimum", "plus bas", "plus petit", "min "]):
            return f"SELECT MIN({numeric_col}) AS min_{numeric_col} FROM {table_name}"
        if numeric_col and self._has_any(q, ["maximum", "plus haut", "plus grand", "plus élevé", "max "]):
            return f"SELECT MAX({numeric_col}) AS max_{numeric_col} FROM {table_name}"

        # Pattern 2: moyenne / average (check before total to avoid conflicts)
        if numeric_col and self._has_any(q, ["moyenne", "average", "avg", "mean"]):
            if group_col and self._has_any(q, ["par", "by"]):
                return f"SELECT {group_col}, ROUND(AVG({numeric_col}), 2) AS avg_{numeric_col} FROM {table_name} GROUP BY {group_col} ORDER BY avg_{numeric_col} DESC LIMIT 20"
            return f"SELECT ROUND(AVG({numeric_col}), 2) AS avg_{numeric_col} FROM {table_name}"

        # Pattern 3a: "combien de X" / "nombre de X" without an explicitly
        # named numeric column → COUNT of rows. Checked BEFORE the SUM
        # pattern because "Combien de livraisons au total ?" contains both
        # "combien de" and "total" - it counts objects, it doesn't sum a
        # numeric column. When a numeric column IS named ("combien de
        # price_eur au total"), the SUM pattern below takes over.
        if (
            self._has_any(q, ["combien de", "combien d'", "nombre de", "how many"])
            and mentioned_col != numeric_col
        ):
            if group_col and self._has_any(q, ["par", "by"]):
                return f"SELECT {group_col}, COUNT(*) AS count FROM {table_name} GROUP BY {group_col} ORDER BY count DESC LIMIT 20"
            return f"SELECT COUNT(*) AS total FROM {table_name}"

        # Pattern 3: total / somme / sum + numeric column → SUM
        if numeric_col and self._has_any(q, ["total", "somme", "sum", "chiffre"]):
            if group_col and self._has_any(q, ["par", "by"]):
                return f"SELECT {group_col}, ROUND(SUM({numeric_col}), 2) AS total_{numeric_col} FROM {table_name} GROUP BY {group_col} ORDER BY total_{numeric_col} DESC LIMIT 20"
            return f"SELECT ROUND(SUM({numeric_col}), 2) AS total_{numeric_col} FROM {table_name}"

        # Pattern 4: combien / count / nombre → COUNT(*)
        if self._has_any(q, ["combien", "count", "nombre", "how many"]):
            if group_col and self._has_any(q, ["par", "by"]):
                return f"SELECT {group_col}, COUNT(*) AS count FROM {table_name} GROUP BY {group_col} ORDER BY count DESC LIMIT 20"
            return f"SELECT COUNT(*) AS total FROM {table_name}"

        # Pattern 5: top / meilleur / plus → top 5
        if self._has_any(q, ["top", "meilleur", "plus", "best", "fréquent", "frequent", "populaire"]):
            name_col = next((c["name"] for c in columns if "name" in c["name"].lower() or "label" in c["name"].lower() or "title" in c["name"].lower()), col_names[0])
            if numeric_col:
                return f"SELECT {name_col}, ROUND(SUM({numeric_col}), 2) AS total FROM {table_name} GROUP BY {name_col} ORDER BY total DESC LIMIT 5"
            return f"SELECT {name_col}, COUNT(*) AS count FROM {table_name} GROUP BY {name_col} ORDER BY count DESC LIMIT 5"

        # Pattern 6: liste / affiche / montre / voir → SELECT * LIMIT 20
        if self._has_any(q, ["liste", "list", "affiche", "montre", "voir", "show", "display", "tous", "all", "dernier", "recent"]):
            return f"SELECT * FROM {table_name} LIMIT 20"

        # Pattern 7: 7 derniers jours + date column → date filter
        if date_col and self._has_any(q, ["7 jours", "7 derniers", "semaine", "recent", "récent", "last 7"]):
            return f"SELECT * FROM {table_name} WHERE {date_col} >= DATE('now', '-7 days') ORDER BY {date_col} DESC LIMIT 20"

        # Pattern 8: default - select all columns, limit 20
        select_cols = ", ".join(col_names[:10]) if len(col_names) > 10 else "*"
        return f"SELECT {select_cols} FROM {table_name} LIMIT 20"

    # ── entry point ────────────────────────────────────────────────────────
    async def generate(
        self,
        question: str,
        role: str,
        scope_column: str | None,
        scope_value: int | str | None,
    ) -> str | None:
        q = question.lower()

        # 1. Cross-producer ranking - admin-only.
        #    "Quels producteurs ont le plus de commandes ?"
        if self._has_any(q, ["producteur"]) and self._has_any(q, ["commande", "vente"]):
            if role != "admin":
                # Producer asking a cross-producer question → refuse.
                return REFUSE_MARKER
            # Admin: aggregate across all producers, current month.
            return (
                "SELECT p.display_name AS producer_name, "
                "COUNT(DISTINCT o.id) AS order_count, "
                "COALESCE(SUM(o.total_amount), 0) AS revenue_eur "
                "FROM producers p "
                "LEFT JOIN orders o ON o.producer_id = p.id "
                "AND o.created_at >= '2024-07-01' "
                "AND o.status != 'cancelled' "
                "GROUP BY p.id, p.display_name "
                "ORDER BY order_count DESC"
            )

        # 2. Top products this month.
        #    "Quels sont mes 5 produits les plus vendus ce mois-ci ?"
        #    "se vend" covers the reflexive phrasing "Qu'est-ce qui se vend
        #    le plus chez moi ?" (kept in sync with classify_question).
        if self._has_any(q, ["produit", "vendu", "vente", "se vend"]) and self._has_any(q, ["top", "plus", "plus vendu", "best", "meilleur"]):
            return (
                "SELECT p.name AS name, "
                "SUM(oi.quantity) AS units_sold, "
                "ROUND(SUM(oi.line_total_eur), 2) AS revenue "
                "FROM order_items oi "
                "JOIN products p ON oi.product_id = p.id "
                "JOIN orders o ON oi.order_id = o.id "
                "WHERE o.status != 'cancelled' "
                "AND o.created_at >= '2024-07-01' "
                "GROUP BY p.id, p.name "
                "ORDER BY units_sold DESC "
                "LIMIT 5"
            )

        # 3. Stock shortfall.
        #    "Quels produits risquent de me manquer samedi ?"
        if self._has_any(q, ["stock", "manqu", "rupture", "samedi", "épuis"]):
            return (
                "SELECT p.name AS name, "
                "p.category AS category, "
                "s.quantity AS stock_quantity, "
                "s.reserved AS reserved, "
                "s.available AS available, "
                "ROUND(s.available, 2) AS available_display "
                "FROM stocks s "
                "JOIN products p ON s.product_id = p.id "
                "WHERE s.available < 10 "
                "ORDER BY s.available ASC"
            )

        # 4. Net revenue (current month or named month, e.g. June).
        #    "Combien ai-je gagné en juin ?"
        if self._has_any(q, ["gagné", "gagne", "net", "commission", "chiffre", "ca ", "revenu", "recette"]):
            # Determine the month from the question; default = current month.
            month_start, month_end, month_label = self._resolve_month(q)
            return (
                f"SELECT "
                f"COUNT(DISTINCT o.id) AS order_count, "
                f"ROUND(COALESCE(SUM(o.total_amount), 0), 2) AS gross_revenue, "
                f"ROUND(COALESCE(SUM(o.total_amount), 0) * {1 - 0.12:.4f}, 2) AS net_revenue, "
                f"'{month_label}' AS month_label "
                f"FROM orders o "
                f"WHERE o.status != 'cancelled' "
                f"AND o.created_at >= '{month_start}' "
                f"AND o.created_at <= '{month_end}'"
            )

        # 5. Weekly sales summary.
        #    "Résumé de mes ventes cette semaine ?"
        if self._has_any(q, ["résumé", "resume", "semaine", "synthèse", "synthese"]):
            return (
                "SELECT DATE(o.created_at) AS day, "
                "COUNT(DISTINCT o.id) AS order_count, "
                "ROUND(COALESCE(SUM(o.total_amount), 0), 2) AS revenue "
                "FROM orders o "
                "WHERE o.status != 'cancelled' "
                "AND o.created_at >= DATE('2024-07-08') "
                "AND o.created_at <= DATE('2024-07-15') "
                "GROUP BY DATE(o.created_at) "
                "ORDER BY day ASC"
            )

        # No DP rule matched - try generic schema-aware generation.
        return self._generic_generate(question, role)

    @staticmethod
    def _resolve_month(q: str) -> tuple[str, str, str]:
        """Pick the SQL date window for the revenue question.

        Defaults to the current demo month (July 2024). Recognises "juin",
        "juillet", "mai", "avril", "mars", "février", "janvier".
        """
        months = [
            ("janvier", "2024-01-01", "2024-01-31 23:59:59", "janvier 2024"),
            ("février", "2024-02-01", "2024-02-29 23:59:59", "février 2024"),
            ("fevrier", "2024-02-01", "2024-02-29 23:59:59", "février 2024"),
            ("mars", "2024-03-01", "2024-03-31 23:59:59", "mars 2024"),
            ("avril", "2024-04-01", "2024-04-30 23:59:59", "avril 2024"),
            ("mai", "2024-05-01", "2024-05-31 23:59:59", "mai 2024"),
            ("juin", "2024-06-01", "2024-06-30 23:59:59", "juin 2024"),
            ("juillet", "2024-07-01", "2024-07-31 23:59:59", "juillet 2024"),
        ]
        for keyword, start, end, label in months:
            if keyword in q:
                return start, end, label
        # Default to current month (July 2024 in the demo).
        return "2024-07-01", "2024-07-31 23:59:59", "ce mois-ci"


# ─────────────────────────────────────────────────────────────────────────────
# The tool
# ─────────────────────────────────────────────────────────────────────────────


# Functions that must NEVER appear in a generated query (SQLite + Postgres).
_FORBIDDEN_FUNCTIONS = {
    "pg_sleep",
    "lo_import",
    "lo_export",
    "pg_read_file",
    "pg_write_file",
    "pg_ls_dir",
    "copy",
    "load_extension",
    "writefile",
    "readfile",
    "unlink",
    "fsync",
    "set_config",
    "current_setting",
    "randomblob",
    "zeroblob",
    "fts3_tokenizer",
}

# Functions a generated query MAY call, by sqlglot ``sql_name()`` (typed
# functions) or upper-cased name (unknown "anonymous" functions). Anything
# else is refused. An allowlist, not a denylist: a denylist always misses
# one (``set_config`` rewrote a Postgres RLS setting from inside a plain
# SELECT; ``randomblob(1e9)`` exhausts memory). Pure, side-effect-free
# functions only: aggregates, math, strings, dates, conditionals, windows.
_ALLOWED_FUNCTIONS = {
    # aggregates
    "SUM", "AVG", "MIN", "MAX", "COUNT", "TOTAL", "GROUP_CONCAT", "MEDIAN",
    "STDDEV", "STDDEV_POP", "STDDEV_SAMP", "VARIANCE", "VARIANCE_POP",
    # math
    "ROUND", "ABS", "SIGN", "CEIL", "FLOOR", "POWER", "SQRT", "EXP", "LN",
    "LOG", "GREATEST", "LEAST",
    # conditionals / casts
    "COALESCE", "NULLIF", "IF", "CASE", "CAST", "TRY_CAST", "TYPEOF",
    "EXISTS",
    # strings
    "LOWER", "UPPER", "LENGTH", "SUBSTRING", "TRIM", "REPLACE",
    "STR_POSITION", "CONCAT", "CHR", "UNICODE",
    # dates (SQLite + the nodes sqlglot maps strftime/date maths onto)
    "DATE", "DATETIME", "TIME", "JULIANDAY", "UNIXEPOCH", "TIME_TO_STR",
    "TS_OR_DS_TO_TIMESTAMP", "TS_OR_DS_TO_DATE", "STR_TO_TIME", "STR_TO_DATE",
    "TIME_STR_TO_TIME", "UNIX_TO_TIME", "CURRENT_DATE", "CURRENT_TIMESTAMP",
    "CURRENT_TIME", "DATE_ADD", "DATE_SUB", "DATE_DIFF", "DATE_TRUNC",
    "EXTRACT",
    # window functions
    "ROW_NUMBER", "RANK", "DENSE_RANK", "PERCENT_RANK", "CUME_DIST", "NTILE",
    "LAG", "LEAD", "FIRST_VALUE", "LAST_VALUE", "NTH_VALUE",
}


def _is_cte_reference(table: exp.Table) -> bool:
    """True if ``table`` names a CTE that is in scope where it is used.

    A WITH clause is visible to the query it is attached to and to the
    queries nested inside it, never to the queries around it. So the
    reference is a CTE only if a WITH on the reference itself or on one of
    its ancestors defines that name. A schema-qualified name
    (``main.orders``) is always a real table.
    """
    if table.args.get("db") or table.args.get("catalog"):
        return False
    name = (table.name or "").lower()
    node: exp.Expression | None = table
    while node is not None:
        with_ = node.args.get("with") if isinstance(node, exp.Query) else None
        if with_ is not None and any(
            (cte.alias_or_name or "").lower() == name for cte in with_.expressions
        ):
            return True
        node = node.parent
    return False


def _function_name(node: exp.Func) -> str:
    """Upper-cased name used to check ``node`` against the allowlist."""
    if isinstance(node, exp.Anonymous):
        return (node.name or "").upper()
    return node.sql_name().upper()


class SqlReadTool:
    """Read-only SQL tool with mandatory row-level scoping.

    Construction
    ------------
    The tool is constructed **per request** with the verified identity of the
    caller (``scope_value`` comes from the JWT, never from the request body)::

        tool = SqlReadTool(
            connector=tenant_connector,
            schema=loaded_schema_dict,
            allowed_tables=connector.get_allowed_tables(role="producer"),
            scope_column="producer_id",
            scope_value=42,                       # from JWT
        )

    Pipeline
    --------
    ``run(question)`` orchestrates three steps:

    1. ``generate_sql(question)`` - produce SQL (rule-based in Phase 1,
       LLM-based in Phase 2). The ``SQLGenerator`` protocol makes the swap
       a one-line change.
    2. ``validate_and_rewrite(sql)`` - sqlglot parses the SQL, applies the
       five security checks described in the module docstring, and returns
       the rewritten SQL.
    3. ``execute(sql)`` - the connector runs the rewritten SQL on its
       read-only connection.
    """

    # Default result limit if the schema doesn't override it.
    DEFAULT_LIMIT = 1000

    def __init__(
        self,
        connector: Connector,
        schema: dict[str, Any],
        allowed_tables: list[str],
        scope_column: str | None,
        scope_value: int | str | None,
        role: str = "producer",
        llm_client: Any | None = None,
        generator: SQLGenerator | None = None,
    ) -> None:
        self.connector = connector
        self.schema = schema
        self.allowed_tables = set(allowed_tables)
        # Forbidden tables are tenant-wide: nobody, not even admins, may
        # query them via the agent (they're reserved for the control plane).
        self.forbidden_tables = set(schema.get("forbidden_tables", []))
        self.scope_column = scope_column
        self.scope_value = scope_value
        self.role = role
        # For producer/customer: row-level scoping is enforced.
        # For admin: scoping is skipped (admin sees all rows).
        self.enforce_scope = role != "admin" and scope_column is not None and scope_value is not None
        self.default_limit = schema.get("metadata", {}).get("default_limit", self.DEFAULT_LIMIT)
        self.llm_client = llm_client
        # Phase A1: use LLMSQLGenerator when OpenAI API key is available,
        # fall back to RuleBasedSQLGenerator (DP patterns + generic patterns).
        if generator is not None:
            self.generator: SQLGenerator = generator
        else:
            from app.config import get_settings
            settings = get_settings()
            api_key = settings.openai_api_key
            if api_key and api_key != "sk-replace-me":
                from app.tools.llm_sql_generator import LLMSQLGenerator
                self.generator = LLMSQLGenerator(
                    schema=schema,
                    api_key=api_key,
                    model=settings.llm_model,
                    base_url=settings.llm_base_url or None,
                )
            else:
                self.generator = RuleBasedSQLGenerator(schema=schema)
        # Build a quick lookup: table_name -> scope_column (or None)
        self._table_scope_columns: dict[str, str | None] = {}
        self._table_scope_aliases: dict[str, dict[str, str]] = {}
        self._shared_tables: set[str] = set()
        for t in schema.get("tables", []):
            self._table_scope_columns[t["name"]] = t.get("tenant_scope_column")
            self._table_scope_aliases[t["name"]] = dict(t.get("scope_column_aliases") or {})
            if t.get("shared"):
                self._shared_tables.add(t["name"])

    # ───────────────────────────────────────────────────────────────────────
    # Step 1 - SQL generation
    # ───────────────────────────────────────────────────────────────────────
    async def generate_sql(self, question: str) -> str:
        """Generate SQL for the question via the configured generator.

        Returns the SQL string. Returns ``REFUSE_MARKER`` if the generator
        explicitly refuses the question (e.g. a producer asking a
        cross-producer question). Raises ``SqlGenerationError`` if no rule
        matches AND no LLM fallback is available.
        """
        sql = await self.generator.generate(
            question=question,
            role=self.role,
            scope_column=self.scope_column,
            scope_value=self.scope_value,
        )
        if sql is None:
            raise SqlGenerationError(
                f"No SQL rule matched the question: {question!r}"
            )
        return sql

    # ───────────────────────────────────────────────────────────────────────
    # Step 2 - Validation & rewriting (sqlglot)
    # ───────────────────────────────────────────────────────────────────────
    def validate_and_rewrite(self, sql: str) -> str:
        """Parse ``sql`` with sqlglot and return a safe, rewritten SQL string.

        Pipeline (all checks raise ``SqlSecurityError`` on violation):

        a) Parse. If unparseable, raise ``SqlGenerationError``.
        b) Reject if the statement is anything other than SELECT
           (no INSERT/UPDATE/DELETE/DROP/TRUNCATE/ALTER/...).
        c) Walk the AST: collect every table referenced (top-level, JOINs,
           subqueries, CTEs). Reject if any is in ``forbidden_tables`` or
           not in ``allowed_tables``.
        d) For every producer-scoped table (those with
           ``tenant_scope_column`` in the schema), ensure the WHERE clause
           of every SELECT that directly touches that table includes
           ``{scope_column} = {scope_value}``. If missing or wrong:
              - rewrite the AST to inject/replace the predicate,
              - increment ``rewrites_applied``,
              - if the existing predicate used a *different* scope value
                (the LLM tried to bypass), set ``self._last_security_incident=True``
                and log a ``SECURITY WARNING``.
           For admin role: skip scoping.
        e) Reject any function outside ``_ALLOWED_FUNCTIONS`` (and the
           known dangerous ones explicitly).
        f) If no ``LIMIT`` is present, append ``LIMIT {default_limit}``.

        Returns the rewritten SQL as a string.

        Side effects: sets ``self._last_security_incident`` and
        ``self._last_rewrites_applied`` (consumed by ``run``).
        """
        self._last_security_incident = False
        self._last_rewrites_applied = 0
        self._last_scope_clause: str | None = None

        # ── a) Parse ──
        try:
            ast = sqlglot.parse_one(sql, dialect="sqlite")
        except Exception as exc:
            raise SqlGenerationError(f"unparseable SQL: {exc}") from exc

        # ── b) Statement kind ──
        if not isinstance(ast, exp.Select):
            kind = type(ast).__name__
            raise SqlSecurityError(
                f"Statement kind '{kind}' is not allowed - only SELECT."
            )

        # ── c) Table allowlist (walk ALL tables in the AST) ──
        # Names defined by a WITH clause are query-local: their bodies are
        # SELECTs that get checked and scoped like any other, so a
        # reference to them is not a reference to a real table.
        #
        # A CTE name may not reuse the name of a real table, in any case:
        # SQLite lets a WITH clause sit inside a subquery, and a lookup by
        # name alone would then treat the OUTER real table as the CTE and
        # skip both the allowlist and the row-level scope. Which name a
        # reference points at is resolved by scope (``_is_cte_reference``),
        # and shadowing is refused outright.
        real_tables = {
            n.lower()
            for n in (
                set(self._table_scope_columns)
                | set(self.allowed_tables)
                | set(self.forbidden_tables)
            )
        }
        seen_ctes: set[str] = set()
        for cte in ast.find_all(exp.CTE):
            cname = (cte.alias_or_name or "").lower()
            if cname in real_tables or cname.startswith("sqlite_"):
                raise SqlSecurityError(
                    f"CTE name {cte.alias_or_name!r} reuses a table name."
                )
            if cname in seen_ctes:
                raise SqlSecurityError(
                    f"CTE name {cte.alias_or_name!r} is defined twice."
                )
            seen_ctes.add(cname)
        referenced_tables: list[str] = []
        for table_node in ast.find_all(exp.Table):
            tname = table_node.name
            if _is_cte_reference(table_node):
                continue
            # A table may only sit directly in a FROM or a JOIN. Anything
            # else (LATERAL, table-valued function argument, ...) is a
            # position the scoping pass does not cover: refuse it.
            if not isinstance(table_node.parent, (exp.From, exp.Join)):
                raise SqlSecurityError(
                    f"Table {tname!r} is used in an unsupported position."
                )
            referenced_tables.append(tname)
            if tname in self.forbidden_tables:
                raise SqlSecurityError(
                    f"Forbidden table referenced: {tname!r} "
                    "(control-plane table - never reachable via the agent)."
                )
            if tname not in self.allowed_tables:
                raise SqlSecurityError(
                    f"Table {tname!r} is not in the allowed list for role "
                    f"{self.role!r}."
                )

        # ── d) Row-level scoping ──
        if self.enforce_scope:
            self._apply_row_level_scope(ast)

        # ── e) Dangerous functions ──
        for func in ast.find_all(exp.Func):
            fname = _function_name(func)
            if fname.lower() in _FORBIDDEN_FUNCTIONS:
                raise SqlSecurityError(
                    f"Dangerous function {fname.lower()!r} is not allowed."
                )
            if fname not in _ALLOWED_FUNCTIONS:
                raise SqlSecurityError(
                    f"Function {fname.lower()!r} is not in the allowed list."
                )

        # ── f) LIMIT ──
        if not ast.args.get("limit"):
            ast.set("limit", exp.Limit(expression=exp.Literal.number(self.default_limit)))
            self._last_rewrites_applied += 1

        rewritten = ast.sql(dialect="sqlite", pretty=False)
        return rewritten

    def _scope_column_for_table(self, table: str) -> str | None:
        """Column of ``table`` that holds the caller's scope value, or None.

        Usually the table carries the scope column itself (``producer_id``).
        A table can also map the role's scope column onto one of its own
        columns with ``scope_column_aliases`` in the schema, e.g. the
        ``producers`` table, where the producer id lives in ``id``.
        """
        if self._table_scope_columns.get(table) == self.scope_column:
            return self.scope_column
        return self._table_scope_aliases.get(table, {}).get(self.scope_column)

    def _apply_row_level_scope(self, ast: exp.Select) -> None:
        """Restrict every table instance of every SELECT to the caller's rows.

        For each table read directly by a SELECT (its FROM and each JOIN,
        at every nesting level: subqueries, CTE bodies, UNION branches), a
        predicate ``<alias>.<scope column> = <scope value>`` is ANDed in:

        - into the JOIN's ON clause for a LEFT JOIN (the joined side can
          then only contribute the caller's rows or NULLs, and "products
          without sales" queries keep working);
        - into the WHERE clause otherwise.

        The predicate is added unless the exact same predicate is already a
        top-level AND term. Being present *somewhere* is not enough:
        ``WHERE producer_id = 3 OR 1 = 1`` contains the right predicate and
        still returns every producer's rows. That was the bypass.

        A table the role may read but that cannot be scoped (no scope
        column for this role) is refused, unless the schema marks it
        ``shared: true``. Fail-closed: an unscopable table never means
        "show everything".

        Mutates ``ast`` in place. Updates ``self._last_security_incident``,
        ``self._last_rewrites_applied``, and ``self._last_scope_clause``.
        """
        scope_val = self.scope_value

        for sel in list(ast.find_all(exp.Select)):
            sources = self._direct_sources(sel)
            for table, join in sources:
                name = table.name
                if _is_cte_reference(table):
                    continue  # CTE body is a SELECT of its own, scoped there
                col = self._scope_column_for_table(name)
                if col is None:
                    if name in self._shared_tables:
                        continue
                    raise SqlSecurityError(
                        f"Table {name!r} cannot be restricted to your own "
                        f"data for role {self.role!r}."
                    )
                qualifier = table.alias_or_name
                self._fix_wrong_scope_literals(sel, col)

                predicate = exp.EQ(
                    this=exp.column(col, table=qualifier),
                    expression=self._scope_literal(),
                )
                if join is not None and join.side == "LEFT" and join.args.get("on") is not None:
                    on = join.args["on"]
                    if not self._has_conjunct(on, col, qualifier, single_source=False):
                        join.set("on", exp.and_(on, predicate, copy=False))
                        self._last_rewrites_applied += 1
                else:
                    where = sel.args.get("where")
                    current = where.this if where is not None else None
                    if current is None or not self._has_conjunct(
                        current, col, qualifier, single_source=len(sources) == 1
                    ):
                        cond = predicate if current is None else exp.and_(current, predicate, copy=False)
                        sel.set("where", exp.Where(this=cond))
                        self._last_rewrites_applied += 1
                if self._last_scope_clause is None:
                    self._last_scope_clause = f"WHERE {qualifier}.{col} = {scope_val}"

    def _scope_literal(self) -> exp.Literal:
        if isinstance(self.scope_value, int):
            return exp.Literal.number(self.scope_value)
        return exp.Literal.string(str(self.scope_value))

    def _has_conjunct(
        self, cond: exp.Expression, col: str, qualifier: str, *, single_source: bool
    ) -> bool:
        """True if ``<qualifier>.<col> = <scope value>`` is a top-level AND term.

        An unqualified ``col = value`` counts only when the SELECT reads a
        single table (otherwise it may point at a different table).
        """
        def conjuncts(node: exp.Expression) -> list[exp.Expression]:
            if isinstance(node, exp.Paren):
                return conjuncts(node.this)
            if isinstance(node, exp.And):
                return conjuncts(node.left) + conjuncts(node.right)
            return [node]

        for term in conjuncts(cond):
            if not isinstance(term, exp.EQ):
                continue
            for column, value in ((term.left, term.right), (term.right, term.left)):
                if not isinstance(column, exp.Column) or column.name != col:
                    continue
                if not isinstance(value, exp.Literal) or str(value.this) != str(self.scope_value):
                    continue
                if column.table == qualifier or (not column.table and single_source):
                    return True
        return False

    def _fix_wrong_scope_literals(self, sel: exp.Select, col: str) -> None:
        """Rewrite ``col = <other value>`` in this SELECT's WHERE / ON to the
        caller's value, and flag it as a bypass attempt."""
        conditions = [sel.args.get("where")] + [
            j.args.get("on") for j in (sel.args.get("joins") or [])
        ]
        for cond in conditions:
            if cond is None:
                continue
            for eq in cond.find_all(exp.EQ):
                if eq.find_ancestor(exp.Select) is not sel:
                    continue  # belongs to a nested SELECT, handled there
                for column, value in ((eq.left, eq.right), (eq.right, eq.left)):
                    if (
                        isinstance(column, exp.Column)
                        and column.name == col
                        and isinstance(value, exp.Literal)
                        and str(value.this) != str(self.scope_value)
                    ):
                        logger.warning(
                            "SECURITY WARNING - scope bypass attempt: "
                            "scope_value=%s but SQL contained %s=%s. Rewriting.",
                            self.scope_value, col, value.this,
                        )
                        value.replace(self._scope_literal())
                        self._last_security_incident = True
                        self._last_rewrites_applied += 1

    @staticmethod
    def _direct_sources(sel: exp.Select) -> list[tuple[exp.Table, exp.Join | None]]:
        """Tables read directly by ``sel`` (FROM + JOINs), with their JOIN
        node (None for the FROM table). Tables that only appear inside
        subqueries of ``sel`` are excluded: their own SELECT handles them.
        """
        out: list[tuple[exp.Table, exp.Join | None]] = []
        from_clause = sel.args.get("from_") or sel.args.get("from")
        if from_clause is not None and isinstance(from_clause.this, exp.Table):
            out.append((from_clause.this, None))
        for j in (sel.args.get("joins") or []):
            if isinstance(j.this, exp.Table):
                out.append((j.this, j))
        return out

    # ───────────────────────────────────────────────────────────────────────
    # Step 3 - Execution (Connector)
    # ───────────────────────────────────────────────────────────────────────
    async def execute(self, sql: str) -> QueryResult:
        """Run the rewritten SQL via the connector's read-only connection."""
        return await self.connector.execute_readonly_query(sql)

    # ───────────────────────────────────────────────────────────────────────
    # Orchestrator entry point
    # ───────────────────────────────────────────────────────────────────────
    async def run(self, question: str) -> ToolResult:
        """End-to-end: question -> SQL -> rewrite -> execute -> ToolResult.

        Catches ``SqlSecurityError`` and ``SqlGenerationError`` and converts
        them to a ``ToolResult`` with ``success=False`` so the agent can
        explain the failure to the user without crashing.
        """
        try:
            raw_sql = await self.generate_sql(question)
            if raw_sql == REFUSE_MARKER:
                # Generator explicitly refused the question (cross-producer
                # question from a producer).
                return ToolResult(
                    success=False,
                    error="REFUSE: cross-producer question requires admin role.",
                    question=question,
                    security_incident=False,
                )
            safe_sql = self.validate_and_rewrite(raw_sql)
            result = await self.execute(safe_sql)
            return ToolResult(
                success=True,
                query_result=result,
                question=question,
                sql_used=safe_sql,
                scope_clause=self._last_scope_clause,
                tables_touched=self._extract_tables(safe_sql),
                rewrites_applied=self._last_rewrites_applied,
                security_incident=self._last_security_incident,
            )
        except SqlSecurityError as exc:
            logger.warning(
                "SqlSecurityError for scope_value=%s: %s", self.scope_value, exc
            )
            return ToolResult(
                success=False,
                error=str(exc),
                question=question,
                security_incident=True,
            )
        except SqlGenerationError as exc:
            logger.info("SqlGenerationError: %s", exc)
            return ToolResult(success=False, error=str(exc), question=question)
        except Exception as exc:  # noqa: BLE001 - surface to agent, don't crash
            logger.exception("Unexpected error in SqlReadTool.run")
            return ToolResult(success=False, error=f"unexpected: {exc!r}", question=question)

    # ───────────────────────────────────────────────────────────────────────
    # Helpers
    # ───────────────────────────────────────────────────────────────────────
    def _extract_tables(self, sql: str) -> list[str]:
        """Return the list of tables actually referenced in ``sql``.

        Uses sqlglot to walk the AST (deduplicated, order-preserving).
        """
        try:
            ast = sqlglot.parse_one(sql, dialect="sqlite")
        except Exception:  # noqa: BLE001
            return []
        seen: list[str] = []
        for t in ast.find_all(exp.Table):
            if t.name not in seen:
                seen.append(t.name)
        return seen
