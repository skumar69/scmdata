"""Parameterized SQLAlchemy query builders for browsing, filtering, sorting, and CSV export."""

from __future__ import annotations

import csv
import io
import math
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Iterator

from sqlalchemy import Engine, text

from db import TABLE_ORDER, TABLES, ColumnSpec, TableSpec

INT32_MIN = -2_147_483_648
INT32_MAX = 2_147_483_647
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


class QueryValidationError(ValueError):
    """Raised when user-supplied filter, sort, or pagination parameters are invalid."""


class _TTLCache:
    def __init__(self) -> None:
        self._store: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at <= now:
                self._store.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            return
        with self._lock:
            self._store[key] = (time.monotonic() + ttl_seconds, value)


_cache = _TTLCache()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _parse_int_value(raw: str, col_name: str) -> int:
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise QueryValidationError(f"Filter value for '{col_name}' must be an integer.") from exc
    if val < -9_223_372_036_854_775_808 or val > 9_223_372_036_854_775_807:
        raise QueryValidationError(f"Integer value for '{col_name}' is out of range.")
    return val


def _parse_float_value(raw: str, col_name: str) -> float:
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise QueryValidationError(f"Filter value for '{col_name}' must be a number.") from exc
    if not math.isfinite(val):
        raise QueryValidationError(f"Numeric value for '{col_name}' must be finite.")
    return val


def _parse_bool_value(raw: str, col_name: str) -> bool:
    val = raw.strip().lower()
    if val in ("true", "1", "yes"):
        return True
    if val in ("false", "0", "no"):
        return False
    raise QueryValidationError(f"Filter value for '{col_name}' must be true or false.")


def _parse_timestamp_value(raw: str, col_name: str, *, end_of_day: bool = False) -> datetime:
    s = raw.strip()
    if not s:
        raise QueryValidationError(f"Timestamp filter value for '{col_name}' cannot be empty.")
    try:
        # Handle date-only strings explicitly so end-of-day filtering is inclusive.
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            d = date.fromisoformat(s)
            if end_of_day:
                return datetime(d.year, d.month, d.day, 23, 59, 59, 999999)
            return datetime(d.year, d.month, d.day, 0, 0, 0)
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError as exc:
        raise QueryValidationError(
            f"Timestamp value for '{col_name}' must be ISO format (YYYY-MM-DD or YYYY-MM-DDTHH:MM)."
        ) from exc


def _coerce_value(col: ColumnSpec, raw: str, *, end_of_day: bool = False) -> Any:
    if col.data_type == "integer":
        return _parse_int_value(raw, col.name)
    if col.data_type == "double precision":
        return _parse_float_value(raw, col.name)
    if col.data_type == "boolean":
        return _parse_bool_value(raw, col.name)
    if col.data_type == "timestamp":
        return _parse_timestamp_value(raw, col.name, end_of_day=end_of_day)
    return raw


def _build_where_clause(
    table: TableSpec,
    q: str | None,
    raw_filters: list[str] | None,
) -> tuple[str, dict[str, Any], bool]:
    """Build parameterized WHERE clause from global search and repeatable column filters."""
    clauses: list[str] = []
    params: dict[str, Any] = {}
    idx = 0

    def next_param(prefix: str = "p") -> str:
        nonlocal idx
        idx += 1
        return f"{prefix}_{idx}"

    # Global search
    q_clean = (q or "").strip()
    if q_clean:
        search_parts: list[str] = []
        text_cols = table.searchable_text_columns
        if text_cols:
            p_like = next_param("q")
            params[p_like] = f"%{_escape_like(q_clean)}%"
            for col_name in text_cols:
                search_parts.append(f't."{col_name}" ILIKE :{p_like} ESCAPE \'\\\'')
            if table.full_name_expr and " " in q_clean:
                search_parts.append(f"({table.full_name_expr}) ILIKE :{p_like} ESCAPE '\\'")

        # Exact integer match for ID/zipcode columns when q parses as int32
        int_cols = table.searchable_int_columns
        if int_cols:
            try:
                q_int = int(q_clean)
            except ValueError:
                q_int = None
            if q_int is not None and INT32_MIN <= q_int <= INT32_MAX:
                p_int = next_param("qi")
                params[p_int] = q_int
                for col_name in int_cols:
                    search_parts.append(f't."{col_name}" = :{p_int}')

        if search_parts:
            clauses.append("(" + " OR ".join(search_parts) + ")")

    # Column filters: <column>:<op>:<value>
    for raw in raw_filters or []:
        if not raw or not raw.strip():
            continue
        parts = raw.split(":", 2)
        if len(parts) < 2:
            raise QueryValidationError(
                f"Invalid filter syntax '{raw}'. Expected column:operator:value."
            )
        col_name = parts[0].strip()
        op = parts[1].strip().lower()
        val_raw = parts[2] if len(parts) == 3 else ""

        col = table.get_column(col_name)
        if col is None:
            raise QueryValidationError(f"Unknown filter column '{col_name}'.")
        if op not in col.operators:
            allowed = ", ".join(col.operators)
            raise QueryValidationError(
                f"Operator '{op}' is not valid for column '{col_name}'. Allowed: {allowed}."
            )

        quoted_col = f't."{col.name}"'
        if op == "is_null":
            clauses.append(f"{quoted_col} IS NULL")
        elif op == "not_null":
            clauses.append(f"{quoted_col} IS NOT NULL")
        elif op == "contains":
            if val_raw == "":
                raise QueryValidationError(f"Filter value for '{col_name}:contains' cannot be empty.")
            p = next_param("f")
            params[p] = f"%{_escape_like(val_raw)}%"
            clauses.append(f"{quoted_col} ILIKE :{p} ESCAPE '\\'")
        elif op == "eq":
            p = next_param("f")
            params[p] = _coerce_value(col, val_raw)
            clauses.append(f"{quoted_col} = :{p}")
        elif op == "neq":
            p = next_param("f")
            params[p] = _coerce_value(col, val_raw)
            clauses.append(f"{quoted_col} <> :{p}")
        elif op == "gt":
            p = next_param("f")
            params[p] = _coerce_value(col, val_raw)
            clauses.append(f"{quoted_col} > :{p}")
        elif op == "gte":
            p = next_param("f")
            params[p] = _coerce_value(col, val_raw, end_of_day=False)
            clauses.append(f"{quoted_col} >= :{p}")
        elif op == "lt":
            p = next_param("f")
            params[p] = _coerce_value(col, val_raw)
            clauses.append(f"{quoted_col} < :{p}")
        elif op == "lte":
            p = next_param("f")
            params[p] = _coerce_value(col, val_raw, end_of_day=True)
            clauses.append(f"{quoted_col} <= :{p}")
        elif op == "between":
            bounds = val_raw.split(",", 1)
            if len(bounds) != 2:
                raise QueryValidationError(
                    f"Filter '{col_name}:between' expects two comma-separated values (low,high)."
                )
            low_raw, high_raw = bounds[0].strip(), bounds[1].strip()
            if not low_raw and not high_raw:
                raise QueryValidationError(f"Filter '{col_name}:between' requires at least one bound.")
            if low_raw:
                p_low = next_param("fl")
                params[p_low] = _coerce_value(col, low_raw, end_of_day=False)
                clauses.append(f"{quoted_col} >= :{p_low}")
            if high_raw:
                p_high = next_param("fh")
                params[p_high] = _coerce_value(col, high_raw, end_of_day=True)
                clauses.append(f"{quoted_col} <= :{p_high}")

    is_filtered = bool(clauses)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params, is_filtered


def _serialize_value(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.isoformat(sep=" ", timespec="minutes")
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return None
        return round(val, 6)
    return val


def _serialize_row(row_mapping: dict[str, Any]) -> dict[str, Any]:
    return {k: _serialize_value(v) for k, v in row_mapping.items()}


def get_estimated_row_counts(engine: Engine) -> dict[str, int]:
    """Fetch fast approximate row counts from pg_class.reltuples."""
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT c.relname, GREATEST(c.reltuples::bigint, 0) AS est_rows
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema()
                  AND c.relname = ANY(:names)
                """
            ),
            {"names": list(TABLE_ORDER)},
        ).all()
    counts = {name: 0 for name in TABLE_ORDER}
    for relname, est_rows in rows:
        counts[relname] = int(est_rows or 0)
    return counts


def get_exact_row_counts(engine: Engine) -> dict[str, int]:
    counts: dict[str, int] = {}
    with engine.connect() as conn:
        for name in TABLE_ORDER:
            counts[name] = int(conn.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar_one())
    return counts


def get_tables_metadata(engine: Engine, *, exact_counts: bool = False) -> list[dict[str, Any]]:
    counts = get_exact_row_counts(engine) if exact_counts else get_estimated_row_counts(engine)
    result = []
    for name in TABLE_ORDER:
        spec = TABLES[name]
        data = spec.to_dict(estimated_rows=counts.get(name, 0))
        data["count_is_estimate"] = not exact_counts
        result.append(data)
    return result


def get_overview(engine: Engine, *, cache_ttl_seconds: int = 30) -> dict[str, Any]:
    cache_key = "overview:v1"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached

    with engine.connect() as conn:
        table_counts = {
            name: int(conn.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar_one())
            for name in TABLE_ORDER
        }
        order_stats = conn.execute(
            text(
                """
                SELECT
                    COUNT(*) AS order_count,
                    SUM(CASE WHEN late_delivery_risk THEN 1 ELSE 0 END) AS late_count,
                    MIN(order_date) AS min_order_date,
                    MAX(order_date) AS max_order_date,
                    AVG(days_for_shipping_real)::double precision AS avg_real_ship_days,
                    AVG(days_for_shipment_scheduled)::double precision AS avg_sched_ship_days
                FROM orders
                """
            )
        ).mappings().one()

        item_stats = conn.execute(
            text(
                """
                SELECT
                    COALESCE(SUM(sales), 0)::double precision AS total_sales,
                    COALESCE(SUM(item_total), 0)::double precision AS total_net_sales,
                    COALESCE(SUM(benefit_per_order), 0)::double precision AS total_profit,
                    COALESCE(SUM(quantity), 0)::bigint AS total_units,
                    COALESCE(AVG(discount_rate), 0)::double precision AS avg_discount_rate
                FROM order_items
                """
            )
        ).mappings().one()

        by_market = [
            {"label": r["market"], "count": int(r["cnt"])}
            for r in conn.execute(
                text(
                    """
                    SELECT market, COUNT(*) AS cnt
                    FROM orders
                    GROUP BY market
                    ORDER BY cnt DESC
                    """
                )
            ).mappings()
        ]

        by_order_status = [
            {"label": r["order_status"], "count": int(r["cnt"])}
            for r in conn.execute(
                text(
                    """
                    SELECT order_status, COUNT(*) AS cnt
                    FROM orders
                    GROUP BY order_status
                    ORDER BY cnt DESC
                    """
                )
            ).mappings()
        ]

        by_delivery_status = [
            {"label": r["delivery_status"], "count": int(r["cnt"])}
            for r in conn.execute(
                text(
                    """
                    SELECT delivery_status, COUNT(*) AS cnt
                    FROM orders
                    GROUP BY delivery_status
                    ORDER BY cnt DESC
                    """
                )
            ).mappings()
        ]

        top_categories = [
            {
                "label": r["category_name"],
                "sales": round(float(r["total_sales"]), 2),
                "units": int(r["total_units"]),
            }
            for r in conn.execute(
                text(
                    """
                    SELECT
                        p.category_name,
                        COALESCE(SUM(oi.sales), 0)::double precision AS total_sales,
                        COALESCE(SUM(oi.quantity), 0)::bigint AS total_units
                    FROM order_items oi
                    JOIN products p ON p.product_id = oi.product_id
                    GROUP BY p.category_name
                    ORDER BY total_sales DESC
                    LIMIT 10
                    """
                )
            ).mappings()
        ]

    order_count = int(order_stats["order_count"] or 0)
    late_count = int(order_stats["late_count"] or 0)
    late_rate = (late_count / order_count) if order_count > 0 else 0.0

    payload = {
        "counts": table_counts,
        "kpis": {
            "total_sales": round(float(item_stats["total_sales"]), 2),
            "total_net_sales": round(float(item_stats["total_net_sales"]), 2),
            "total_profit": round(float(item_stats["total_profit"]), 2),
            "total_units": int(item_stats["total_units"]),
            "avg_discount_rate": round(float(item_stats["avg_discount_rate"]), 4),
            "late_delivery_count": late_count,
            "late_delivery_rate": round(late_rate, 4),
            "avg_real_ship_days": round(float(order_stats["avg_real_ship_days"] or 0), 2),
            "avg_sched_ship_days": round(float(order_stats["avg_sched_ship_days"] or 0), 2),
            "min_order_date": _serialize_value(order_stats["min_order_date"]),
            "max_order_date": _serialize_value(order_stats["max_order_date"]),
        },
        "breakdowns": {
            "markets": by_market,
            "order_statuses": by_order_status,
            "delivery_statuses": by_delivery_status,
            "top_categories": top_categories,
        },
    }
    _cache.set(cache_key, payload, cache_ttl_seconds)
    return payload


def get_table_facets(
    engine: Engine,
    table: TableSpec,
    *,
    cache_ttl_seconds: int = 60,
    limit: int = 100,
) -> dict[str, list[dict[str, Any]]]:
    cache_key = f"facets:{table.name}"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached

    facets: dict[str, list[dict[str, Any]]] = {}
    with engine.connect() as conn:
        for col_name in table.facet_columns:
            rows = conn.execute(
                text(
                    f'SELECT "{col_name}" AS val, COUNT(*) AS cnt '
                    f'FROM "{table.name}" '
                    f'WHERE "{col_name}" IS NOT NULL '
                    f'GROUP BY "{col_name}" '
                    f'ORDER BY cnt DESC, val ASC '
                    f'LIMIT :lim'
                ),
                {"lim": limit},
            ).mappings()
            facets[col_name] = [{"value": _serialize_value(r["val"]), "count": int(r["cnt"])} for r in rows]

    _cache.set(cache_key, facets, cache_ttl_seconds)
    return facets


def query_table_rows(
    engine: Engine,
    table: TableSpec,
    *,
    page: int = 1,
    page_size: int = 50,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    q: str | None = None,
    filters: list[str] | None = None,
    include_total: bool = True,
    include_joins: bool = False,
    after_id: int | None = None,
) -> dict[str, Any]:
    start = time.perf_counter()

    if page < 1:
        raise QueryValidationError("page must be >= 1.")
    if page_size < 1 or page_size > 200:
        raise QueryValidationError("page_size must be between 1 and 200.")

    resolved_sort = sort_by or table.default_sort
    sort_col = table.get_column(resolved_sort)
    if sort_col is None or not sort_col.sortable:
        raise QueryValidationError(f"Column '{resolved_sort}' is not sortable.")

    resolved_dir = (sort_dir or table.default_sort_dir).lower()
    if resolved_dir not in ("asc", "desc"):
        raise QueryValidationError("sort_dir must be 'asc' or 'desc'.")
    sql_dir = "ASC" if resolved_dir == "asc" else "DESC"

    use_cursor = after_id is not None
    if use_cursor and resolved_sort != table.pk:
        raise QueryValidationError(
            f"Cursor pagination (after_id) requires sort_by='{table.pk}'."
        )

    where_sql, params, is_filtered = _build_where_clause(table, q, filters)

    # Build ORDER BY with deterministic PK tie-breaker
    if resolved_sort == table.pk:
        order_sql = f'ORDER BY t."{table.pk}" {sql_dir}'
    else:
        order_sql = f'ORDER BY t."{resolved_sort}" {sql_dir} NULLS LAST, t."{table.pk}" {sql_dir}'

    # Build SELECT & FROM with optional FK enrichment
    select_parts = [f't."{c.name}"' for c in table.columns]
    columns_meta = [c.to_dict() for c in table.columns]
    from_sql = f'FROM "{table.name}" t'

    effective_joins = bool(include_joins and table.supports_joins)
    if effective_joins:
        from_sql = f'FROM "{table.name}" t {table.join_sql}'
        for jc in table.joined_columns:
            select_parts.append(f'{jc.sql_expr} AS "{jc.alias}"')
            columns_meta.append(jc.to_dict())

    select_sql = ", ".join(select_parts)

    # Cursor condition (applied only to data query so total count stays accurate when requested)
    data_where_sql = where_sql
    data_params = dict(params)
    if use_cursor:
        cmp_op = ">" if sql_dir == "ASC" else "<"
        cursor_clause = f't."{table.pk}" {cmp_op} :after_id'
        data_params["after_id"] = after_id
        data_where_sql = f"{where_sql} AND {cursor_clause}" if where_sql else f"WHERE {cursor_clause}"
        data_params["lim"] = page_size + 1
        limit_sql = "LIMIT :lim"
    else:
        data_params["lim"] = page_size + 1
        data_params["off"] = (page - 1) * page_size
        limit_sql = "LIMIT :lim OFFSET :off"

    with engine.connect() as conn:
        raw_rows = conn.execute(
            text(f"SELECT {select_sql} {from_sql} {data_where_sql} {order_sql} {limit_sql}"),
            data_params,
        ).mappings().all()

        has_more = len(raw_rows) > page_size
        page_rows = raw_rows[:page_size]

        total: int | None = None
        total_is_estimate = False
        if include_total or is_filtered:
            total = int(
                conn.execute(
                    text(f'SELECT COUNT(*) FROM "{table.name}" t {where_sql}'),
                    params,
                ).scalar_one()
            )
            total_is_estimate = False
        else:
            est = get_estimated_row_counts(engine).get(table.name, 0)
            total = est
            total_is_estimate = True

    serialized = [_serialize_row(dict(r)) for r in page_rows]

    next_cursor: int | None = None
    if resolved_sort == table.pk and has_more and serialized:
        next_cursor = serialized[-1].get(table.pk)

    elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
    return {
        "table": table.name,
        "rows": serialized,
        "page": None if use_cursor else page,
        "page_size": page_size,
        "sort_by": resolved_sort,
        "sort_dir": resolved_dir,
        "total": total,
        "total_is_estimate": total_is_estimate,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "include_joins": effective_joins,
        "is_filtered": is_filtered,
        "elapsed_ms": elapsed_ms,
        "columns": columns_meta,
    }


def get_row_detail(
    engine: Engine,
    table: TableSpec,
    pk_value: int,
    *,
    related_limit: int = 25,
) -> dict[str, Any] | None:
    """Fetch a single record by primary key along with linked parent/child records."""
    with engine.connect() as conn:
        record_row = conn.execute(
            text(f'SELECT * FROM "{table.name}" WHERE "{table.pk}" = :pk'),
            {"pk": pk_value},
        ).mappings().first()

        if record_row is None:
            return None

        record = _serialize_row(dict(record_row))
        related: dict[str, Any] = {}

        if table.name == "customers":
            summary = conn.execute(
                text(
                    """
                    SELECT
                        COUNT(DISTINCT o.order_id) AS order_count,
                        SUM(CASE WHEN o.late_delivery_risk THEN 1 ELSE 0 END) AS late_orders,
                        COALESCE(SUM(oi.sales), 0)::double precision AS total_sales,
                        COALESCE(SUM(oi.benefit_per_order), 0)::double precision AS total_profit,
                        MIN(o.order_date) AS first_order_date,
                        MAX(o.order_date) AS last_order_date
                    FROM orders o
                    LEFT JOIN order_items oi ON oi.order_id = o.order_id
                    WHERE o.customer_id = :cid
                    """
                ),
                {"cid": pk_value},
            ).mappings().one()
            recent_orders = [
                _serialize_row(dict(r))
                for r in conn.execute(
                    text(
                        """
                        SELECT
                            o.order_id, o.order_date, o.order_status, o.delivery_status,
                            o.late_delivery_risk, o.shipping_mode, o.market, o.order_country,
                            COALESCE(SUM(oi.item_total), 0)::double precision AS order_total,
                            COUNT(oi.order_item_id) AS item_count
                        FROM orders o
                        LEFT JOIN order_items oi ON oi.order_id = o.order_id
                        WHERE o.customer_id = :cid
                        GROUP BY o.order_id
                        ORDER BY o.order_date DESC, o.order_id DESC
                        LIMIT :lim
                        """
                    ),
                    {"cid": pk_value, "lim": related_limit},
                ).mappings()
            ]
            # Avoid double-counting late_orders from the join with order_items
            late_orders_exact = int(
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM orders WHERE customer_id = :cid AND late_delivery_risk"
                    ),
                    {"cid": pk_value},
                ).scalar_one()
            )
            related = {
                "summary": {
                    "order_count": int(summary["order_count"] or 0),
                    "late_orders": late_orders_exact,
                    "total_sales": round(float(summary["total_sales"] or 0), 2),
                    "total_profit": round(float(summary["total_profit"] or 0), 2),
                    "first_order_date": _serialize_value(summary["first_order_date"]),
                    "last_order_date": _serialize_value(summary["last_order_date"]),
                },
                "recent_orders": recent_orders,
            }

        elif table.name == "products":
            summary = conn.execute(
                text(
                    """
                    SELECT
                        COUNT(*) AS order_item_count,
                        COALESCE(SUM(quantity), 0)::bigint AS units_sold,
                        COALESCE(SUM(sales), 0)::double precision AS total_sales,
                        COALESCE(SUM(benefit_per_order), 0)::double precision AS total_profit,
                        COALESCE(AVG(discount_rate), 0)::double precision AS avg_discount_rate
                    FROM order_items
                    WHERE product_id = :pid
                    """
                ),
                {"pid": pk_value},
            ).mappings().one()
            recent_items = [
                _serialize_row(dict(r))
                for r in conn.execute(
                    text(
                        """
                        SELECT
                            oi.order_item_id, oi.order_id, oi.quantity, oi.sales,
                            oi.discount_rate, oi.item_total, oi.benefit_per_order,
                            o.order_date, o.order_status,
                            NULLIF(BTRIM(COALESCE(c.first_name, '') || ' ' || COALESCE(c.last_name, '')), '') AS customer_name
                        FROM order_items oi
                        JOIN orders o ON o.order_id = oi.order_id
                        JOIN customers c ON c.customer_id = o.customer_id
                        WHERE oi.product_id = :pid
                        ORDER BY o.order_date DESC, oi.order_item_id DESC
                        LIMIT :lim
                        """
                    ),
                    {"pid": pk_value, "lim": related_limit},
                ).mappings()
            ]
            related = {
                "summary": {
                    "order_item_count": int(summary["order_item_count"] or 0),
                    "units_sold": int(summary["units_sold"] or 0),
                    "total_sales": round(float(summary["total_sales"] or 0), 2),
                    "total_profit": round(float(summary["total_profit"] or 0), 2),
                    "avg_discount_rate": round(float(summary["avg_discount_rate"] or 0), 4),
                },
                "recent_order_items": recent_items,
            }

        elif table.name == "orders":
            cust = conn.execute(
                text("SELECT * FROM customers WHERE customer_id = :cid"),
                {"cid": record["customer_id"]},
            ).mappings().first()
            items = [
                _serialize_row(dict(r))
                for r in conn.execute(
                    text(
                        """
                        SELECT
                            oi.*,
                            p.product_name,
                            p.category_name,
                            p.department_name
                        FROM order_items oi
                        JOIN products p ON p.product_id = oi.product_id
                        WHERE oi.order_id = :oid
                        ORDER BY oi.order_item_id ASC
                        """
                    ),
                    {"oid": pk_value},
                ).mappings()
            ]
            related = {
                "customer": _serialize_row(dict(cust)) if cust else None,
                "order_items": items,
                "summary": {
                    "item_count": len(items),
                    "total_units": sum(int(i.get("quantity") or 0) for i in items),
                    "total_sales": round(sum(float(i.get("sales") or 0) for i in items), 2),
                    "total_net": round(sum(float(i.get("item_total") or 0) for i in items), 2),
                    "total_profit": round(sum(float(i.get("benefit_per_order") or 0) for i in items), 2),
                },
            }

        elif table.name == "order_items":
            order = conn.execute(
                text("SELECT * FROM orders WHERE order_id = :oid"),
                {"oid": record["order_id"]},
            ).mappings().first()
            product = conn.execute(
                text("SELECT * FROM products WHERE product_id = :pid"),
                {"pid": record["product_id"]},
            ).mappings().first()
            customer = None
            if order is not None:
                customer = conn.execute(
                    text("SELECT * FROM customers WHERE customer_id = :cid"),
                    {"cid": order["customer_id"]},
                ).mappings().first()
            related = {
                "order": _serialize_row(dict(order)) if order else None,
                "product": _serialize_row(dict(product)) if product else None,
                "customer": _serialize_row(dict(customer)) if customer else None,
            }

    return {
        "table": table.name,
        "pk": table.pk,
        "record": record,
        "related": related,
    }


def _sanitize_csv_cell(value: Any, *, sanitize_text: bool) -> Any:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if sanitize_text and isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def stream_table_csv(
    engine: Engine,
    table: TableSpec,
    *,
    q: str | None = None,
    filters: list[str] | None = None,
    sort_by: str | None = None,
    sort_dir: str | None = None,
    include_joins: bool = False,
    sanitize_formulas: bool = True,
    export_timeout_ms: int = 60000,
    chunk_size: int = 2000,
) -> Iterator[bytes]:
    """Stream matching table rows as UTF-8 CSV with low memory usage."""
    resolved_sort = sort_by or table.default_sort
    sort_col = table.get_column(resolved_sort)
    if sort_col is None or not sort_col.sortable:
        raise QueryValidationError(f"Column '{resolved_sort}' is not sortable.")

    resolved_dir = (sort_dir or table.default_sort_dir).lower()
    if resolved_dir not in ("asc", "desc"):
        raise QueryValidationError("sort_dir must be 'asc' or 'desc'.")
    sql_dir = "ASC" if resolved_dir == "asc" else "DESC"

    where_sql, params, _ = _build_where_clause(table, q, filters)

    if resolved_sort == table.pk:
        order_sql = f'ORDER BY t."{table.pk}" {sql_dir}'
    else:
        order_sql = f'ORDER BY t."{resolved_sort}" {sql_dir} NULLS LAST, t."{table.pk}" {sql_dir}'

    select_parts = [f't."{c.name}"' for c in table.columns]
    header = [c.name for c in table.columns]
    text_mask = [c.data_type == "text" for c in table.columns]
    from_sql = f'FROM "{table.name}" t'

    if include_joins and table.supports_joins:
        from_sql = f'FROM "{table.name}" t {table.join_sql}'
        for jc in table.joined_columns:
            select_parts.append(f'{jc.sql_expr} AS "{jc.alias}"')
            header.append(jc.alias)
            text_mask.append(jc.data_type == "text")

    select_sql = ", ".join(select_parts)
    stmt = text(f"SELECT {select_sql} {from_sql} {where_sql} {order_sql}")

    def _generate() -> Iterator[bytes]:
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(header)
        yield buf.getvalue().encode("utf-8")
        buf.seek(0)
        buf.truncate(0)

        with engine.connect() as conn:
            conn.execute(
                text("SELECT set_config('statement_timeout', :timeout_ms, true)"),
                {"timeout_ms": str(int(export_timeout_ms))},
            )
            stream_conn = conn.execution_options(stream_results=True, max_row_buffer=chunk_size)
            result = stream_conn.execute(stmt, params)
            try:
                while True:
                    batch = result.fetchmany(chunk_size)
                    if not batch:
                        break
                    for row in batch:
                        writer.writerow(
                            [
                                _sanitize_csv_cell(
                                    val,
                                    sanitize_text=(sanitize_formulas and is_text),
                                )
                                for val, is_text in zip(row, text_mask)
                            ]
                        )
                    yield buf.getvalue().encode("utf-8")
                    buf.seek(0)
                    buf.truncate(0)
            finally:
                result.close()

    # Validate query compilation / syntax eagerly before StreamingResponse starts if desired.
    return _generate()
