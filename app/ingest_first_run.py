"""Idempotent first-run ingestion script for the SCM PostgreSQL Data Viewer.

Downloads DataCoSupplyChainDataset.csv from a URL (or reads a local CSV) and loads
the normalized PostgreSQL tables (customers, products, orders, order_items) ONLY
when the database has not yet been populated (unless --force is specified).

Uses the application-level environment (process env > scm_data/app/.env) via config.py.

Usage:
    ../.venv/bin/python ingest_first_run.py
    ../.venv/bin/python ingest_first_run.py --check-only
    ../.venv/bin/python ingest_first_run.py --force
    ../.venv/bin/python ingest_first_run.py --url https://example.com/data.csv
    ../.venv/bin/python ingest_first_run.py --csv-path ./DataCoSupplyChainDataset.csv
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from io import StringIO
from pathlib import Path

import pandas as pd
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL

from config import Settings, load_settings

logger = logging.getLogger("scm_viewer.ingest")

DEFAULT_DATASET_URL = (
    "https://raw.githubusercontent.com/"
    "ashishpatel26/DataCo-SMART-SUPPLY-CHAIN-FOR-BIG-DATA-ANALYSIS/"
    "main/DataCoSupplyChainDataset.csv"
)
APP_DIR = Path(__file__).resolve().parent
DEFAULT_CACHE_PATH = APP_DIR / ".cache" / "DataCoSupplyChainDataset.csv"
REQUIRED_TABLES: tuple[str, ...] = ("customers", "products", "orders", "order_items")

# Stable 64-bit integer key for pg_advisory_xact_lock to prevent concurrent first-run loads.
INGEST_ADVISORY_LOCK_ID = 7_319_452_027

DDL_STATEMENTS: tuple[str, ...] = (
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
)


def create_write_engine(settings: Settings) -> Engine:
    """Create a temporary read-write engine for schema creation and COPY ingestion."""
    url = URL.create(
        drivername="postgresql+psycopg2",
        username=settings.postgres_user,
        password=settings.postgres_password,
        host=settings.postgres_host,
        port=settings.postgres_port,
        database=settings.postgres_db,
    )
    return create_engine(url, connect_args={"connect_timeout": 10}, future=True)


def get_table_presence(conn) -> dict[str, bool]:
    """Return {table_name: has_at_least_one_row} without doing full table scans."""
    status: dict[str, bool] = {}
    for table in REQUIRED_TABLES:
        exists = bool(
            conn.execute(
                text("SELECT to_regclass(:tname) IS NOT NULL"),
                {"tname": table},
            ).scalar_one()
        )
        if not exists:
            status[table] = False
            continue
        has_row = bool(conn.execute(text(f'SELECT EXISTS (SELECT 1 FROM "{table}" LIMIT 1)')).scalar_one())
        status[table] = has_row
    return status


def is_database_populated(conn) -> bool:
    presence = get_table_presence(conn)
    return all(presence.values())


def _validate_download_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Invalid dataset URL (must be http/https): {url}")
    return url.strip()


def download_csv(url: str, dest_path: Path, *, timeout_seconds: int = 120) -> Path:
    """Stream CSV download atomically to dest_path via a .part file."""
    clean_url = _validate_download_url(url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")

    logger.info("Downloading dataset from %s ...", clean_url)
    req = urllib.request.Request(
        clean_url,
        headers={"User-Agent": "scm-data-viewer-ingest/1.0"},
    )
    total_bytes = 0
    chunk_size = 256 * 1024
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp, open(part_path, "wb") as out:
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status} while downloading dataset")
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                out.write(chunk)
                total_bytes += len(chunk)
        if total_bytes == 0:
            raise RuntimeError("Downloaded dataset file is empty.")
        os.replace(part_path, dest_path)
    except Exception:
        part_path.unlink(missing_ok=True)
        raise

    logger.info("Downloaded %.2f MB to %s", total_bytes / (1024 * 1024), dest_path)
    return dest_path


def build_frames(csv_path: Path) -> dict[str, pd.DataFrame]:
    """Read raw DataCo CSV and split into the 4 normalized DataFrames."""
    logger.info("Parsing %s ...", csv_path)
    df = pd.read_csv(csv_path, encoding="latin-1")

    for col in df.columns:
        if pd.api.types.is_string_dtype(df[col]):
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


def copy_dataframe(df: pd.DataFrame, table_name: str, conn) -> None:
    """Fast PostgreSQL COPY loader preserving NULLs for NaN/NA/NaT/None."""
    buf = StringIO()
    df.to_csv(buf, index=False, header=False, na_rep="")
    buf.seek(0)

    columns = ", ".join(f'"{col}"' for col in df.columns)
    sql = f'COPY "{table_name}" ({columns}) FROM STDIN WITH (FORMAT csv)'
    with conn.connection.cursor() as cur:
        cur.copy_expert(sql=sql, file=buf)


def ensure_data_loaded(
    settings: Settings,
    *,
    dataset_url: str | None = None,
    csv_path: Path | None = None,
    cache_path: Path | None = DEFAULT_CACHE_PATH,
    force: bool = False,
    use_cache: bool = True,
) -> dict[str, int] | None:
    """Ingest SCM data on first run only (or always if force=True).

    Returns {table_name: row_count} if ingestion ran, or None if skipped.
    """
    resolved_url = dataset_url or os.getenv("DATASET_URL", DEFAULT_DATASET_URL)
    engine = create_write_engine(settings)
    try:
        # Fast pre-check before downloading anything.
        if not force:
            with engine.connect() as conn:
                if is_database_populated(conn):
                    logger.info("First-run check: database already populated; skipping ingestion.")
                    return None

        # Obtain CSV outside the DB transaction so we don't hold locks during network I/O.
        temp_file: Path | None = None
        if csv_path is not None:
            if not csv_path.is_file():
                raise FileNotFoundError(f"CSV file not found: {csv_path}")
            source_csv = csv_path
        elif use_cache and cache_path is not None:
            if cache_path.is_file() and not force:
                logger.info("Using cached dataset at %s", cache_path)
                source_csv = cache_path
            else:
                source_csv = download_csv(resolved_url, cache_path)
        else:
            fd, tmp_name = tempfile.mkstemp(prefix="scm_dataco_", suffix=".csv")
            os.close(fd)
            temp_file = Path(tmp_name)
            source_csv = download_csv(resolved_url, temp_file)

        try:
            frames = build_frames(source_csv)
            counts: dict[str, int] = {}

            with engine.begin() as conn:
                conn.execute(
                    text("SELECT pg_advisory_xact_lock(:lock_id)"),
                    {"lock_id": INGEST_ADVISORY_LOCK_ID},
                )
                # Re-check inside lock in case another worker finished while we downloaded.
                if not force and is_database_populated(conn):
                    logger.info("Another process populated the database; skipping ingestion.")
                    return None

                for ddl in DDL_STATEMENTS:
                    conn.execute(text(ddl))

                conn.execute(text("TRUNCATE TABLE order_items, orders, products, customers CASCADE"))

                for table_name in REQUIRED_TABLES:
                    copy_dataframe(frames[table_name], table_name, conn)
                    cnt = int(conn.execute(text(f'SELECT COUNT(*) FROM "{table_name}"')).scalar_one())
                    counts[table_name] = cnt
                    logger.info("Loaded %s rows into %s", f"{cnt:,}", table_name)

                for table_name in REQUIRED_TABLES:
                    conn.execute(text(f'ANALYZE "{table_name}"'))

            logger.info("First-run ingestion complete.")
            return counts
        finally:
            if temp_file is not None:
                temp_file.unlink(missing_ok=True)
    finally:
        engine.dispose()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    parser = argparse.ArgumentParser(
        description="Idempotent first-run SCM dataset ingestion into PostgreSQL."
    )
    parser.add_argument(
        "--url",
        default=None,
        help="CSV download URL (defaults to DATASET_URL env var or the DataCo GitHub raw URL).",
    )
    parser.add_argument(
        "--csv-path",
        type=Path,
        default=None,
        help="Load from a local CSV file instead of downloading.",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Download to a temporary file and delete it after ingestion.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download and reload all tables even if already populated.",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Only check whether tables are populated; do not download or write data.",
    )
    args = parser.parse_args()

    settings = load_settings()

    if args.check_only:
        engine = create_write_engine(settings)
        try:
            with engine.connect() as conn:
                presence = get_table_presence(conn)
            populated = all(presence.values())
            for name, ok in presence.items():
                print(f"{name}: {'populated' if ok else 'missing/empty'}")
            print(f"status: {'ready (no ingest needed)' if populated else 'needs first-run ingest'}")
            return 0
        finally:
            engine.dispose()

    try:
        result = ensure_data_loaded(
            settings,
            dataset_url=args.url,
            csv_path=args.csv_path,
            force=args.force,
            use_cache=not args.no_cache,
        )
    except urllib.error.URLError as exc:
        logger.error("Failed to download dataset: %s", exc.reason)
        return 1
    except Exception as exc:
        logger.error("Ingestion failed: %s", exc)
        return 1

    if result is None:
        print("Skipped: database already contains SCM data (use --force to reload).")
    else:
        summary = ", ".join(f"{k}={v:,}" for k, v in result.items())
        print(f"Ingestion complete: {summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
