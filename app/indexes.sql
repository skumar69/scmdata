-- =============================================================================
-- Optional, non-destructive index recommendations for SCM Data Viewer
-- -----------------------------------------------------------------------------
-- These statements are NOT auto-executed by the FastAPI application.
-- Review and apply manually against PostgreSQL only if you want faster
-- filtering, sorting, or substring search on larger datasets.
--
-- Existing indexes created by scm_data/script/ingest.py:
--   - idx_orders_customer_id      ON orders(customer_id)
--   - idx_orders_order_date       ON orders(order_date)
--   - idx_order_items_order_id    ON order_items(order_id)
--   - idx_order_items_product_id  ON order_items(product_id)
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1. B-tree indexes for frequently filtered / faceted / sorted columns
-- -----------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_orders_order_status
    ON orders (order_status);

CREATE INDEX IF NOT EXISTS idx_orders_delivery_status
    ON orders (delivery_status);

CREATE INDEX IF NOT EXISTS idx_orders_market
    ON orders (market);

CREATE INDEX IF NOT EXISTS idx_orders_shipping_mode
    ON orders (shipping_mode);

CREATE INDEX IF NOT EXISTS idx_orders_late_delivery_risk
    ON orders (late_delivery_risk);

CREATE INDEX IF NOT EXISTS idx_orders_order_region
    ON orders (order_region);

-- Composite index for common "filter by status/market, sort by order_date DESC"
CREATE INDEX IF NOT EXISTS idx_orders_market_date_desc
    ON orders (market, order_date DESC, order_id DESC);

CREATE INDEX IF NOT EXISTS idx_orders_status_date_desc
    ON orders (order_status, order_date DESC, order_id DESC);

CREATE INDEX IF NOT EXISTS idx_customers_segment
    ON customers (segment);

CREATE INDEX IF NOT EXISTS idx_customers_country
    ON customers (country);

CREATE INDEX IF NOT EXISTS idx_products_category_name
    ON products (category_name);

CREATE INDEX IF NOT EXISTS idx_products_department_name
    ON products (department_name);

-- -----------------------------------------------------------------------------
-- 2. Optional pg_trgm GIN indexes for fast substring ILIKE '%term%' searches
-- -----------------------------------------------------------------------------
-- Requires the pg_trgm extension (bundled with standard PostgreSQL contrib).
-- Uncomment and run manually if global text search latency becomes noticeable.

-- CREATE EXTENSION IF NOT EXISTS pg_trgm;
--
-- CREATE INDEX IF NOT EXISTS idx_customers_first_name_trgm
--     ON customers USING gin (first_name gin_trgm_ops);
--
-- CREATE INDEX IF NOT EXISTS idx_customers_last_name_trgm
--     ON customers USING gin (last_name gin_trgm_ops);
--
-- CREATE INDEX IF NOT EXISTS idx_customers_city_trgm
--     ON customers USING gin (city gin_trgm_ops);
--
-- CREATE INDEX IF NOT EXISTS idx_customers_full_name_trgm
--     ON customers USING gin ((COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')) gin_trgm_ops);
--
-- CREATE INDEX IF NOT EXISTS idx_products_product_name_trgm
--     ON products USING gin (product_name gin_trgm_ops);
--
-- CREATE INDEX IF NOT EXISTS idx_orders_order_city_trgm
--     ON orders USING gin (order_city gin_trgm_ops);
--
-- CREATE INDEX IF NOT EXISTS idx_orders_order_country_trgm
--     ON orders USING gin (order_country gin_trgm_ops);
