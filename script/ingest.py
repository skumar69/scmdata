"""Load DataCoSupplyChainDataset.csv into normalized PostgreSQL tables.

Tables created / reloaded atomically inside a single transaction:
  - customers   (20,652 unique customer_id)
  - products    (118 unique product_id, with category & department attributes)
  - orders      (65,752 unique order_id -> customers.customer_id)
  - order_items (180,519 unique order_item_id -> orders.order_id, products.product_id)

Omitted source columns:
  - Customer Email / Customer Password (masked as 'XXXXXXXXX' in all rows)
  - Product Description (empty in all rows)
  - Duplicate ID columns already represented via foreign keys
    (Order Customer Id, Product Category Id, Order Item Cardprod Id)
"""

from __future__ import annotations

import os
from io import StringIO
from pathlib import Path

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

BASE_DIR = Path(__file__).resolve().parent
CSV_PATH = BASE_DIR / "DataCoSupplyChainDataset.csv"
DEFAULT_ENV_PATH = BASE_DIR.parent / "postgres" / ".env"

DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS customers (
        customer_id INTEGER PRIMARY KEY,
        first_name  TEXT NOT NULL,
        last_name   TEXT,
        segment     TEXT NOT NULL,
        street      TEXT NOT NULL,
        city        TEXT NOT NULL,
        state       TEXT NOT NULL,
        country     TEXT NOT NULL,
        zipcode     INTEGER,
        latitude    DOUBLE PRECISION NOT NULL,
        longitude   DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS products (
        product_id      INTEGER PRIMARY KEY,
        product_name    TEXT NOT NULL,
        product_price   DOUBLE PRECISION NOT NULL,
        product_image   TEXT,
        product_status  INTEGER NOT NULL,
        category_id     INTEGER NOT NULL,
        category_name   TEXT NOT NULL,
        department_id   INTEGER NOT NULL,
        department_name TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id                    INTEGER PRIMARY KEY,
        customer_id                 INTEGER NOT NULL REFERENCES customers(customer_id),
        payment_type                TEXT NOT NULL,
        order_date                  TIMESTAMP NOT NULL,
        shipping_date               TIMESTAMP NOT NULL,
        shipping_mode               TEXT NOT NULL,
        days_for_shipping_real      INTEGER NOT NULL,
        days_for_shipment_scheduled INTEGER NOT NULL,
        delivery_status             TEXT NOT NULL,
        late_delivery_risk          BOOLEAN NOT NULL,
        order_status                TEXT NOT NULL,
        market                      TEXT NOT NULL,
        order_region                TEXT NOT NULL,
        order_country               TEXT NOT NULL,
        order_state                 TEXT NOT NULL,
        order_city                  TEXT NOT NULL,
        order_zipcode               INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_items (
        order_item_id          INTEGER PRIMARY KEY,
        order_id               INTEGER NOT NULL REFERENCES orders(order_id),
        product_id             INTEGER NOT NULL REFERENCES products(product_id),
        quantity               INTEGER NOT NULL,
        product_price          DOUBLE PRECISION NOT NULL,
        sales                  DOUBLE PRECISION NOT NULL,
        discount               DOUBLE PRECISION NOT NULL,
        discount_rate          DOUBLE PRECISION NOT NULL,
        item_total             DOUBLE PRECISION NOT NULL,
        profit_ratio           DOUBLE PRECISION NOT NULL,
        benefit_per_order      DOUBLE PRECISION NOT NULL,
        sales_per_customer     DOUBLE PRECISION NOT NULL,
        order_profit_per_order DOUBLE PRECISION NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orders_customer_id ON orders(customer_id)",
    "CREATE INDEX IF NOT EXISTS idx_orders_order_date ON orders(order_date)",
    "CREATE INDEX IF NOT EXISTS idx_order_items_order_id ON order_items(order_id)",
    "CREATE INDEX IF NOT EXISTS idx_order_items_product_id ON order_items(product_id)",
]


def load_env_file(env_path: Path) -> None:
    """Populate os.environ from a .env file without overriding existing vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def build_db_url() -> URL:
    load_env_file(DEFAULT_ENV_PATH)
    return URL.create(
        drivername="postgresql+psycopg2",
        username=os.getenv("POSTGRES_USER", "postgres"),
        password=os.getenv("POSTGRES_PASSWORD", "postgres"),
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "appdb"),
    )


def copy_dataframe(df: pd.DataFrame, table_name: str, conn) -> None:
    """Fast PostgreSQL COPY loader preserving NULLs for NaN/NA/NaT/None."""
    buf = StringIO()
    df.to_csv(buf, index=False, header=False, na_rep="")
    buf.seek(0)

    columns = ", ".join(f'"{col}"' for col in df.columns)
    sql = f'COPY "{table_name}" ({columns}) FROM STDIN WITH (FORMAT csv)'
    with conn.connection.cursor() as cur:
        cur.copy_expert(sql=sql, file=buf)


def build_frames(csv_path: Path) -> dict[str, pd.DataFrame]:
    print(f"Reading {csv_path} ...")
    df = pd.read_csv(csv_path, encoding="latin-1")

    # Trim stray leading/trailing whitespace in string columns (e.g. Product Name/Image).
    for col in df.select_dtypes(include=["str"]).columns:
        df[col] = df[col].str.strip()

    customers = (
        df[
            [
                "Customer Id",
                "Customer Fname",
                "Customer Lname",
                "Customer Segment",
                "Customer Street",
                "Customer City",
                "Customer State",
                "Customer Country",
                "Customer Zipcode",
                "Latitude",
                "Longitude",
            ]
        ]
        .rename(
            columns={
                "Customer Id": "customer_id",
                "Customer Fname": "first_name",
                "Customer Lname": "last_name",
                "Customer Segment": "segment",
                "Customer Street": "street",
                "Customer City": "city",
                "Customer State": "state",
                "Customer Country": "country",
                "Customer Zipcode": "zipcode",
                "Latitude": "latitude",
                "Longitude": "longitude",
            }
        )
        .drop_duplicates(subset=["customer_id"])
        .copy()
    )
    customers["zipcode"] = customers["zipcode"].astype("Int64")

    products = (
        df[
            [
                "Product Card Id",
                "Product Name",
                "Product Price",
                "Product Image",
                "Product Status",
                "Category Id",
                "Category Name",
                "Department Id",
                "Department Name",
            ]
        ]
        .rename(
            columns={
                "Product Card Id": "product_id",
                "Product Name": "product_name",
                "Product Price": "product_price",
                "Product Image": "product_image",
                "Product Status": "product_status",
                "Category Id": "category_id",
                "Category Name": "category_name",
                "Department Id": "department_id",
                "Department Name": "department_name",
            }
        )
        .drop_duplicates(subset=["product_id"])
        .copy()
    )

    orders = (
        df[
            [
                "Order Id",
                "Order Customer Id",
                "Type",
                "order date (DateOrders)",
                "shipping date (DateOrders)",
                "Shipping Mode",
                "Days for shipping (real)",
                "Days for shipment (scheduled)",
                "Delivery Status",
                "Late_delivery_risk",
                "Order Status",
                "Market",
                "Order Region",
                "Order Country",
                "Order State",
                "Order City",
                "Order Zipcode",
            ]
        ]
        .rename(
            columns={
                "Order Id": "order_id",
                "Order Customer Id": "customer_id",
                "Type": "payment_type",
                "order date (DateOrders)": "order_date",
                "shipping date (DateOrders)": "shipping_date",
                "Shipping Mode": "shipping_mode",
                "Days for shipping (real)": "days_for_shipping_real",
                "Days for shipment (scheduled)": "days_for_shipment_scheduled",
                "Delivery Status": "delivery_status",
                "Late_delivery_risk": "late_delivery_risk",
                "Order Status": "order_status",
                "Market": "market",
                "Order Region": "order_region",
                "Order Country": "order_country",
                "Order State": "order_state",
                "Order City": "order_city",
                "Order Zipcode": "order_zipcode",
            }
        )
        .drop_duplicates(subset=["order_id"])
        .copy()
    )
    orders["order_date"] = pd.to_datetime(orders["order_date"], format="%m/%d/%Y %H:%M")
    orders["shipping_date"] = pd.to_datetime(orders["shipping_date"], format="%m/%d/%Y %H:%M")
    orders["late_delivery_risk"] = orders["late_delivery_risk"].astype(int).astype(bool)
    orders["order_zipcode"] = orders["order_zipcode"].astype("Int64")

    order_items = (
        df[
            [
                "Order Item Id",
                "Order Id",
                "Order Item Cardprod Id",
                "Order Item Quantity",
                "Order Item Product Price",
                "Sales",
                "Order Item Discount",
                "Order Item Discount Rate",
                "Order Item Total",
                "Order Item Profit Ratio",
                "Benefit per order",
                "Sales per customer",
                "Order Profit Per Order",
            ]
        ]
        .rename(
            columns={
                "Order Item Id": "order_item_id",
                "Order Id": "order_id",
                "Order Item Cardprod Id": "product_id",
                "Order Item Quantity": "quantity",
                "Order Item Product Price": "product_price",
                "Sales": "sales",
                "Order Item Discount": "discount",
                "Order Item Discount Rate": "discount_rate",
                "Order Item Total": "item_total",
                "Order Item Profit Ratio": "profit_ratio",
                "Benefit per order": "benefit_per_order",
                "Sales per customer": "sales_per_customer",
                "Order Profit Per Order": "order_profit_per_order",
            }
        )
        .copy()
    )

    return {
        "customers": customers,
        "products": products,
        "orders": orders,
        "order_items": order_items,
    }


def main() -> None:
    if not CSV_PATH.is_file():
        raise FileNotFoundError(f"Dataset not found: {CSV_PATH}")

    frames = build_frames(CSV_PATH)
    engine = create_engine(build_db_url())

    with engine.begin() as conn:
        for ddl in DDL_STATEMENTS:
            conn.execute(text(ddl))

        conn.execute(text("TRUNCATE TABLE order_items, orders, products, customers CASCADE"))

        for table_name in ("customers", "products", "orders", "order_items"):
            frame = frames[table_name]
            copy_dataframe(frame, table_name, conn)
            count = conn.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
            print(f"Loaded {count:,} rows into {table_name}")

    print("Ingestion complete.")


if __name__ == "__main__":
    main()
