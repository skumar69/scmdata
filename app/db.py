"""SQLAlchemy 2.0 read-only database layer and strict schema allowlist."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL

from config import Settings

ColumnType = Literal["integer", "double precision", "text", "timestamp", "boolean"]


@dataclass(frozen=True)
class ColumnSpec:
    name: str
    label: str
    data_type: ColumnType
    nullable: bool = False
    searchable: bool = False
    sortable: bool = True
    facet: bool = False
    format_hint: str = "text"
    fk_table: str | None = None
    fk_column: str | None = None
    default_visible: bool = True

    @property
    def operators(self) -> tuple[str, ...]:
        if self.data_type == "text":
            return ("eq", "neq", "contains", "is_null", "not_null")
        if self.data_type in ("integer", "double precision"):
            return ("eq", "neq", "gt", "gte", "lt", "lte", "between", "is_null", "not_null")
        if self.data_type == "timestamp":
            return ("gte", "lte", "between", "is_null", "not_null")
        if self.data_type == "boolean":
            return ("eq", "is_null", "not_null")
        return ("eq",)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "data_type": self.data_type,
            "nullable": self.nullable,
            "searchable": self.searchable,
            "sortable": self.sortable,
            "facet": self.facet,
            "format_hint": self.format_hint,
            "fk_table": self.fk_table,
            "fk_column": self.fk_column,
            "operators": list(self.operators),
            "default_visible": self.default_visible,
            "is_joined": False,
        }


@dataclass(frozen=True)
class JoinedColumnSpec:
    alias: str
    sql_expr: str
    label: str
    data_type: ColumnType = "text"
    format_hint: str = "text"
    fk_table: str | None = None
    fk_column: str | None = None

    def to_dict(self) -> dict:
        return {
            "name": self.alias,
            "label": self.label,
            "data_type": self.data_type,
            "nullable": True,
            "searchable": False,
            "sortable": False,
            "facet": False,
            "format_hint": self.format_hint,
            "fk_table": self.fk_table,
            "fk_column": self.fk_column,
            "operators": [],
            "default_visible": True,
            "is_joined": True,
        }


@dataclass(frozen=True)
class ForeignKeySpec:
    column: str
    ref_table: str
    ref_column: str

    def to_dict(self) -> dict:
        return {
            "column": self.column,
            "ref_table": self.ref_table,
            "ref_column": self.ref_column,
        }


@dataclass(frozen=True)
class TableSpec:
    name: str
    label: str
    description: str
    pk: str
    default_sort: str
    default_sort_dir: Literal["asc", "desc"]
    columns: tuple[ColumnSpec, ...]
    foreign_keys: tuple[ForeignKeySpec, ...] = ()
    join_sql: str = ""
    joined_columns: tuple[JoinedColumnSpec, ...] = ()
    full_name_expr: str | None = None
    _col_map: dict[str, ColumnSpec] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_col_map", {c.name: c for c in self.columns})

    def get_column(self, name: str) -> ColumnSpec | None:
        return self._col_map.get(name)

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    @property
    def searchable_text_columns(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns if c.searchable and c.data_type == "text")

    @property
    def searchable_int_columns(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns if c.searchable and c.data_type == "integer")

    @property
    def facet_columns(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns if c.facet)

    @property
    def supports_joins(self) -> bool:
        return bool(self.join_sql and self.joined_columns)

    def to_dict(self, estimated_rows: int = 0) -> dict:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "pk": self.pk,
            "default_sort": self.default_sort,
            "default_sort_dir": self.default_sort_dir,
            "estimated_rows": estimated_rows,
            "supports_joins": self.supports_joins,
            "foreign_keys": [fk.to_dict() for fk in self.foreign_keys],
            "columns": [c.to_dict() for c in self.columns],
            "facet_columns": list(self.facet_columns),
        }


# Static metadata registry / allowlist matching scm_data/script/ingest.py
TABLES: dict[str, TableSpec] = {
    "customers": TableSpec(
        name="customers",
        label="Customers",
        description="Customer demographics, segment, and billing location.",
        pk="customer_id",
        default_sort="customer_id",
        default_sort_dir="asc",
        full_name_expr="COALESCE(t.\"first_name\", '') || ' ' || COALESCE(t.\"last_name\", '')",
        columns=(
            ColumnSpec("customer_id", "Customer ID", "integer", searchable=True, format_hint="id"),
            ColumnSpec("first_name", "First Name", "text", searchable=True),
            ColumnSpec("last_name", "Last Name", "text", nullable=True, searchable=True),
            ColumnSpec("segment", "Segment", "text", searchable=True, facet=True, format_hint="badge"),
            ColumnSpec("street", "Street", "text", searchable=True, default_visible=False),
            ColumnSpec("city", "City", "text", searchable=True),
            ColumnSpec("state", "State", "text", searchable=True),
            ColumnSpec("country", "Country", "text", searchable=True, facet=True),
            ColumnSpec("zipcode", "Zipcode", "integer", nullable=True, searchable=True, format_hint="int"),
            ColumnSpec("latitude", "Latitude", "double precision", format_hint="coord", default_visible=False),
            ColumnSpec("longitude", "Longitude", "double precision", format_hint="coord", default_visible=False),
        ),
    ),
    "products": TableSpec(
        name="products",
        label="Products",
        description="Product catalog with category and department hierarchy.",
        pk="product_id",
        default_sort="product_id",
        default_sort_dir="asc",
        columns=(
            ColumnSpec("product_id", "Product ID", "integer", searchable=True, format_hint="id"),
            ColumnSpec("product_name", "Product Name", "text", searchable=True),
            ColumnSpec("product_price", "Price", "double precision", format_hint="currency"),
            ColumnSpec("category_name", "Category", "text", searchable=True, facet=True),
            ColumnSpec("department_name", "Department", "text", searchable=True, facet=True),
            ColumnSpec("product_status", "Status", "integer", facet=True, format_hint="int"),
            ColumnSpec("category_id", "Category ID", "integer", format_hint="int", default_visible=False),
            ColumnSpec("department_id", "Department ID", "integer", format_hint="int", default_visible=False),
            ColumnSpec("product_image", "Image URL", "text", nullable=True, format_hint="image_url", default_visible=False),
        ),
    ),
    "orders": TableSpec(
        name="orders",
        label="Orders",
        description="Order header records, shipping timelines, delivery status, and destination.",
        pk="order_id",
        default_sort="order_date",
        default_sort_dir="desc",
        foreign_keys=(ForeignKeySpec("customer_id", "customers", "customer_id"),),
        join_sql='LEFT JOIN "customers" c ON c."customer_id" = t."customer_id"',
        joined_columns=(
            JoinedColumnSpec(
                alias="customer_name",
                sql_expr="NULLIF(BTRIM(COALESCE(c.\"first_name\", '') || ' ' || COALESCE(c.\"last_name\", '')), '')",
                label="Customer Name",
                format_hint="text",
                fk_table="customers",
                fk_column="customer_id",
            ),
            JoinedColumnSpec(
                alias="customer_segment",
                sql_expr='c."segment"',
                label="Customer Segment",
                format_hint="badge",
            ),
        ),
        columns=(
            ColumnSpec("order_id", "Order ID", "integer", searchable=True, format_hint="id"),
            ColumnSpec(
                "customer_id",
                "Customer ID",
                "integer",
                searchable=True,
                format_hint="id",
                fk_table="customers",
                fk_column="customer_id",
            ),
            ColumnSpec("order_date", "Order Date", "timestamp", format_hint="timestamp"),
            ColumnSpec("shipping_date", "Shipping Date", "timestamp", format_hint="timestamp", default_visible=False),
            ColumnSpec("order_status", "Order Status", "text", searchable=True, facet=True, format_hint="order_status"),
            ColumnSpec("delivery_status", "Delivery Status", "text", searchable=True, facet=True, format_hint="delivery_status"),
            ColumnSpec("late_delivery_risk", "Late Risk", "boolean", facet=True, format_hint="boolean"),
            ColumnSpec("payment_type", "Payment", "text", searchable=True, facet=True, format_hint="badge"),
            ColumnSpec("shipping_mode", "Shipping Mode", "text", searchable=True, facet=True),
            ColumnSpec("days_for_shipping_real", "Real Ship Days", "integer", format_hint="int"),
            ColumnSpec("days_for_shipment_scheduled", "Sched. Ship Days", "integer", format_hint="int", default_visible=False),
            ColumnSpec("market", "Market", "text", searchable=True, facet=True),
            ColumnSpec("order_region", "Region", "text", searchable=True, facet=True),
            ColumnSpec("order_country", "Country", "text", searchable=True),
            ColumnSpec("order_state", "State", "text", searchable=True, default_visible=False),
            ColumnSpec("order_city", "City", "text", searchable=True, default_visible=False),
            ColumnSpec("order_zipcode", "Zipcode", "integer", nullable=True, searchable=True, format_hint="int", default_visible=False),
        ),
    ),
    "order_items": TableSpec(
        name="order_items",
        label="Order Items",
        description="Line-item quantities, pricing, discounts, revenue, and profitability.",
        pk="order_item_id",
        default_sort="order_item_id",
        default_sort_dir="desc",
        foreign_keys=(
            ForeignKeySpec("order_id", "orders", "order_id"),
            ForeignKeySpec("product_id", "products", "product_id"),
        ),
        join_sql=(
            'LEFT JOIN "products" p ON p."product_id" = t."product_id" '
            'LEFT JOIN "orders" o ON o."order_id" = t."order_id" '
            'LEFT JOIN "customers" c ON c."customer_id" = o."customer_id"'
        ),
        joined_columns=(
            JoinedColumnSpec(
                alias="product_name",
                sql_expr='p."product_name"',
                label="Product Name",
                format_hint="text",
                fk_table="products",
                fk_column="product_id",
            ),
            JoinedColumnSpec(
                alias="category_name",
                sql_expr='p."category_name"',
                label="Category",
                format_hint="text",
            ),
            JoinedColumnSpec(
                alias="order_date",
                sql_expr='o."order_date"',
                label="Order Date",
                data_type="timestamp",
                format_hint="timestamp",
            ),
            JoinedColumnSpec(
                alias="order_status",
                sql_expr='o."order_status"',
                label="Order Status",
                format_hint="order_status",
            ),
            JoinedColumnSpec(
                alias="customer_name",
                sql_expr="NULLIF(BTRIM(COALESCE(c.\"first_name\", '') || ' ' || COALESCE(c.\"last_name\", '')), '')",
                label="Customer",
                format_hint="text",
            ),
        ),
        columns=(
            ColumnSpec("order_item_id", "Item ID", "integer", searchable=True, format_hint="id"),
            ColumnSpec(
                "order_id",
                "Order ID",
                "integer",
                searchable=True,
                format_hint="id",
                fk_table="orders",
                fk_column="order_id",
            ),
            ColumnSpec(
                "product_id",
                "Product ID",
                "integer",
                searchable=True,
                format_hint="id",
                fk_table="products",
                fk_column="product_id",
            ),
            ColumnSpec("quantity", "Qty", "integer", format_hint="int"),
            ColumnSpec("product_price", "Unit Price", "double precision", format_hint="currency"),
            ColumnSpec("sales", "Sales", "double precision", format_hint="currency"),
            ColumnSpec("discount", "Discount", "double precision", format_hint="currency"),
            ColumnSpec("discount_rate", "Disc. Rate", "double precision", format_hint="percent"),
            ColumnSpec("item_total", "Item Total", "double precision", format_hint="currency"),
            ColumnSpec("profit_ratio", "Profit Ratio", "double precision", format_hint="percent"),
            ColumnSpec("benefit_per_order", "Benefit", "double precision", format_hint="currency"),
            ColumnSpec("sales_per_customer", "Sales/Cust.", "double precision", format_hint="currency", default_visible=False),
            ColumnSpec("order_profit_per_order", "Order Profit", "double precision", format_hint="currency", default_visible=False),
        ),
    ),
}

TABLE_ORDER: tuple[str, ...] = ("customers", "products", "orders", "order_items")


def get_table_spec(table_name: str) -> TableSpec | None:
    return TABLES.get(table_name)


def create_db_engine(settings: Settings) -> Engine:
    """Create a pooled SQLAlchemy engine configured for safe read-only queries."""
    url = URL.create(
        drivername="postgresql+psycopg2",
        username=settings.postgres_user,
        password=settings.postgres_password,
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
    )
    pg_options = (
        f"-c statement_timeout={settings.statement_timeout_ms} "
        "-c default_transaction_read_only=on"
    )
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=1800,
        connect_args={
            "connect_timeout": 5,
            "options": pg_options,
        },
        future=True,
    )
