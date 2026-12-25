# Build Prompt: Local SCM PostgreSQL Data Viewer (FastAPI + Pure HTML)

Build a fast, read-only local web application inside `scm_data/app/` to efficiently browse, search, filter, sort, inspect, and export the Supply Chain Management (SCM) data loaded into PostgreSQL by `scm_data/script/ingest.py`.

Use **FastAPI** as the backend and **pure HTML, vanilla CSS, and vanilla JavaScript** (no frontend frameworks, no build step, no external CDN dependencies) served by the same FastAPI process. Include **optional, toggleable authentication** controlled via environment variables.

---

## 1. Existing Environment & Data Schema

Refer directly to `scm_data/script/ingest.py` and `postgres/docker-compose.yml` for the source of truth.

### Database Connection
- PostgreSQL 17 (`postgres:17-alpine`) exposed on `127.0.0.1:${POSTGRES_PORT:-5432}`
- Existing `.env` file lives at `postgres/.env` (i.e., `Path(__file__).resolve().parents[2] / "postgres" / ".env"` from inside `scm_data/app/`).
  - *Note:* `scm_data/script/ingest.py` currently references `BASE_DIR.parent / "postgres" / ".env"`, which does not resolve to the root `postgres/.env` after being placed in `script/`. The app should load the root `postgres/.env` (and optionally `scm_data/app/.env` without overriding existing environment variables).
- Supported connection variables (never hardcode or print secrets):
  - `POSTGRES_USER` (default: `postgres`)
  - `POSTGRES_PASSWORD` (default: `postgres`)
  - `POSTGRES_HOST` (default: `127.0.0.1`)
  - `POSTGRES_PORT` (default: `5432`)
  - `POSTGRES_DB` (default: `appdb`)

### Normalized Tables & Approximate Row Counts
Do **not** modify, truncate, or drop these tables.

1. **`customers`** (~20,652 rows) — PK: `customer_id`
   - `customer_id` (`INTEGER PRIMARY KEY`)
   - `first_name` (`TEXT NOT NULL`), `last_name` (`TEXT`)
   - `segment` (`TEXT NOT NULL`)
   - `street` (`TEXT NOT NULL`), `city` (`TEXT NOT NULL`), `state` (`TEXT NOT NULL`), `country` (`TEXT NOT NULL`), `zipcode` (`INTEGER`)
   - `latitude` (`DOUBLE PRECISION NOT NULL`), `longitude` (`DOUBLE PRECISION NOT NULL`)

2. **`products`** (~118 rows) — PK: `product_id`
   - `product_id` (`INTEGER PRIMARY KEY`)
   - `product_name` (`TEXT NOT NULL`), `product_price` (`DOUBLE PRECISION NOT NULL`), `product_image` (`TEXT`), `product_status` (`INTEGER NOT NULL`)
   - `category_id` (`INTEGER NOT NULL`), `category_name` (`TEXT NOT NULL`)
   - `department_id` (`INTEGER NOT NULL`), `department_name` (`TEXT NOT NULL`)

3. **`orders`** (~65,752 rows) — PK: `order_id`, FK: `customer_id -> customers(customer_id)`
   - `order_id` (`INTEGER PRIMARY KEY`), `customer_id` (`INTEGER NOT NULL`)
   - `payment_type` (`TEXT NOT NULL`), `order_date` (`TIMESTAMP NOT NULL`), `shipping_date` (`TIMESTAMP NOT NULL`)
   - `shipping_mode` (`TEXT NOT NULL`), `days_for_shipping_real` (`INTEGER NOT NULL`), `days_for_shipment_scheduled` (`INTEGER NOT NULL`)
   - `delivery_status` (`TEXT NOT NULL`), `late_delivery_risk` (`BOOLEAN NOT NULL`), `order_status` (`TEXT NOT NULL`)
   - `market` (`TEXT NOT NULL`), `order_region` (`TEXT NOT NULL`), `order_country` (`TEXT NOT NULL`), `order_state` (`TEXT NOT NULL`), `order_city` (`TEXT NOT NULL`), `order_zipcode` (`INTEGER`)

4. **`order_items`** (~180,519 rows) — PK: `order_item_id`, FKs: `order_id -> orders(order_id)`, `product_id -> products(product_id)`
   - `order_item_id` (`INTEGER PRIMARY KEY`), `order_id` (`INTEGER NOT NULL`), `product_id` (`INTEGER NOT NULL`)
   - `quantity` (`INTEGER NOT NULL`), `product_price` (`DOUBLE PRECISION NOT NULL`), `sales` (`DOUBLE PRECISION NOT NULL`)
   - `discount` (`DOUBLE PRECISION NOT NULL`), `discount_rate` (`DOUBLE PRECISION NOT NULL`), `item_total` (`DOUBLE PRECISION NOT NULL`)
   - `profit_ratio` (`DOUBLE PRECISION NOT NULL`), `benefit_per_order` (`DOUBLE PRECISION NOT NULL`)
   - `sales_per_customer` (`DOUBLE PRECISION NOT NULL`), `order_profit_per_order` (`DOUBLE PRECISION NOT NULL`)

### Existing Indexes
- `idx_orders_customer_id` on `orders(customer_id)`
- `idx_orders_order_date` on `orders(order_date)`
- `idx_order_items_order_id` on `order_items(order_id)`
- `idx_order_items_product_id` on `order_items(product_id)`

---

## 2. Target Project Structure

Keep everything self-contained under `scm_data/app/`:

```text
scm_data/app/
├── main.py              # FastAPI app, lifespan pool setup, routes, static serving
├── config.py            # Environment loading & validated settings
├── db.py                # SQLAlchemy 2.0 engine/pool, read-only session helpers, schema allowlist
├── auth.py              # Optional auth module (session cookies + optional Bearer token)
├── queries.py           # Safe parameterized query builders (pagination, filter, sort, joins, export)
├── static/
│   ├── index.html       # Pure HTML shell (login view + data explorer UI)
│   ├── styles.css       # Clean, dense, responsive styling (light & dark themes)
│   └── app.js           # Vanilla JS client (state, fetch, rendering, shortcuts, URL sync)
├── requirements.txt     # Minimal app dependencies (additions beyond ingest requirements)
├── .env.example         # Documented optional app & auth env vars (no real secrets)
├── indexes.sql          # Optional, non-destructive index recommendations (not auto-executed)
└── README.md            # Setup, run instructions, auth toggling, and API overview
```

Use the existing virtual environment at `scm_data/.venv` (Python 3.12). Keep dependencies minimal:
- `fastapi`
- `uvicorn[standard]`
- `SQLAlchemy>=2.0`
- `psycopg2-binary>=2.9`
- (Optional: use Python stdlib `hashlib.scrypt` + `hmac` for password hashing and signed session cookies so no extra crypto dependencies are required, or `pwdlib[argon2]` / `itsdangerous` if preferred.)

---

## 3. Backend Requirements (FastAPI)

### Architecture & Safety
- Serve both the API (`/api/*`) and the frontend (`/` and `/static/*`) from the **same FastAPI process**, bound to `127.0.0.1:8000` by default.
- Use SQLAlchemy 2.0 with connection pooling (`pool_pre_ping=True`, sensible `pool_size` / `max_overflow`), and execute read-only queries with a PostgreSQL safety `statement_timeout` (e.g., 10s).
- **Strict SQL safety:** Define a static metadata registry/allowlist of the 4 tables, their columns, data types, primary keys, foreign keys, searchable text columns, and sortable columns. Never interpolate user-supplied table names, column names, operators, or sort directions into SQL without allowlist verification. Use bind parameters for all filter values.
- Never return raw stack traces, SQL strings, or secrets in error responses. Return clean JSON errors with appropriate HTTP status codes (`400`, `401`, `403`, `404`, `429`, `504`).

### API Endpoints
- `GET /api/health` *(public)*
  - Returns DB connectivity status, PostgreSQL version (short), and `auth_enabled` boolean. Never expose credentials.
- `GET /api/overview` *(protected when auth enabled)*
  - Lightweight KPI summary: row counts per table, total order sales & profit (`order_items`), order count and late delivery rate (`orders`), min/max `order_date`, and breakdown counts by `market` or `order_status`.
- `GET /api/tables` *(protected)*
  - Returns table definitions (display label, primary key, foreign keys, column names/types/nullability, default sort, estimated row count from `pg_class.reltuples`, and optional exact count flag).
- `GET /api/tables/{table_name}/facets` *(protected)*
  - Returns distinct values and counts for low-cardinality categorical columns to populate UI filter dropdowns (e.g., `segment`, `country`, `category_name`, `department_name`, `payment_type`, `shipping_mode`, `delivery_status`, `late_delivery_risk`, `order_status`, `market`, `order_region`). Cache in memory briefly (e.g., 60s) since data is batch-loaded.
- `GET /api/tables/{table_name}/rows` *(protected)*
  - High-efficiency server-side querying for tables up to 180k+ rows:
    - **Pagination:** Support both standard page mode (`page`, `page_size` default `50`, max `200`) and optional **keyset/cursor mode** (`after_id`, `page_size`) when sorting by the primary key so deep scrolling stays fast.
    - **Fast count:** Accept `include_total=true|false` (default `true` for first page / small tables, or return `pg_class.reltuples` estimate for unfiltered large tables and exact count only when requested or filtered).
    - **Sorting:** `sort_by` (allowlisted column) and `sort_dir` (`asc` | `desc`). Always add the primary key as a deterministic tie-breaker.
    - **Global search:** `q` parameter performing case-insensitive `ILIKE` matching across allowlisted text columns (and exact integer match if `q` parses as an integer and matches ID/zipcode columns).
    - **Column filters:** Repeatable `filter=<column>:<op>:<value>` query parameter supporting type-appropriate operators:
      - Text: `eq`, `neq`, `contains`, `is_null`, `not_null`
      - Numeric: `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `between`, `is_null`, `not_null`
      - Timestamp (`order_date`, `shipping_date`): `gte`, `lte`, `between`
      - Boolean (`late_delivery_risk`): `eq` (`true` / `false`)
    - **Optional FK enrichment:** `include_joins=true|false` to include human-readable labels via `LEFT JOIN` (e.g., customer full name on `orders`; product name & category and order status/date on `order_items`) without losing original FK IDs.
    - Return `{ table, rows, page, page_size, total, total_is_estimate, next_cursor, elapsed_ms, columns }`.
- `GET /api/tables/{table_name}/rows/{pk}` *(protected)*
  - Fetch a single record by primary key along with related records:
    - `customers`: customer details + recent `orders` (paginated/capped) + lifetime order count/spend.
    - `products`: product details + aggregate units sold/revenue + recent `order_items`.
    - `orders`: order details + linked `customer` + all `order_items` joined with product names.
    - `order_items`: item details + linked `order` + linked `product` + linked `customer`.
- `GET /api/tables/{table_name}/export.csv` *(protected)*
  - Streams matching rows (respecting current `q`, `filter`, `sort_by`, `sort_dir`) via FastAPI `StreamingResponse` using chunked cursor fetching (`yield_per` / `fetchmany`) so even all 180,519 `order_items` rows stream with low memory usage.
  - Neutralize CSV formula injection (prefix cells starting with `=`, `+`, `-`, `@` with `'` when exporting text fields) or make it configurable.

---

## 4. Optional Authentication

Authentication must be **disabled by default** for quick local browsing and cleanly enabled via environment variables.

### Environment Variables
- `AUTH_ENABLED=false` (default `false`; set `true` to require auth)
- `AUTH_USERNAME` (required when `AUTH_ENABLED=true`)
- `AUTH_PASSWORD_HASH` (preferred: `scrypt` / `argon2` hash; provide a tiny CLI command or helper snippet in README to generate it)
- `AUTH_PASSWORD` (optional plain-text dev fallback only if `AUTH_PASSWORD_HASH` is unset; log a clear startup warning)
- `AUTH_SECRET_KEY` (required when `AUTH_ENABLED=true`; used to HMAC-sign session cookies)
- `AUTH_SESSION_TTL_MINUTES=480` (default 8 hours)
- `AUTH_COOKIE_SECURE=false` (set `true` behind HTTPS)
- `AUTH_API_TOKEN` (optional Bearer token for programmatic API access when `AUTH_ENABLED=true`)

### Behavior
- **Fail closed:** If `AUTH_ENABLED=true` and `AUTH_SECRET_KEY`, `AUTH_USERNAME`, or both password variables are missing, raise a clear startup error and refuse to start.
- **Endpoints:**
  - `GET /api/auth/status` *(public)* → `{ auth_enabled, authenticated, username }`
  - `POST /api/auth/login` *(public)* → accepts `{ username, password }`, verifies with constant-time comparison (`hmac.compare_digest`), sets signed `HttpOnly`, `SameSite=Lax` session cookie.
  - `POST /api/auth/logout` *(public)* → clears the session cookie.
- **Route protection:** Centralize auth in a single FastAPI dependency (`require_auth`). When `AUTH_ENABLED=false`, it is a no-op. When `AUTH_ENABLED=true`, every `/api/*` endpoint except `/api/health` and `/api/auth/*` requires a valid session cookie or matching `Authorization: Bearer <token>` header. Keep the static HTML shell public so the browser renders the login screen cleanly.
- **Hardening:** Add lightweight in-memory rate limiting per client IP on `/api/auth/login` (e.g., 10 failed attempts / 5 min → `429`), and verify JSON `Content-Type` / same-origin headers on login/logout.
- Structure `auth.py` cleanly so plugging in multi-user auth or OIDC/SSO later only requires replacing the credential verifier.

---

## 5. Frontend Requirements (Pure HTML / CSS / JS)

Deliver a clean, responsive, high-density data viewer inside `scm_data/app/static/` with **zero external CDN assets and zero build tooling**.

### Layout & Features
- **Navigation:** Sidebar or top bar with `Overview`, `customers`, `products`, `orders`, and `order_items` showing formatted row counts and an auth/theme footer.
- **Overview Tab:** KPI cards (customers, products, orders, order items, total sales, total profit, late delivery %), order date range, and simple pure-CSS/SVG bar charts for top categories/regions or order status breakdown.
- **Table Explorer Toolbar:**
  - Debounced global search input (`300ms`).
  - Dynamic filter bar: add/remove column filters with facet-populated `<select>` dropdowns for categorical columns, boolean selector for `late_delivery_risk`, min/max numeric inputs, and date range inputs for `order_date` / `shipping_date`.
  - Column visibility toggle popover (persisted in `localStorage`).
  - Page size selector (`25`, `50`, `100`, `200`).
  - Toggle for **Include joined labels** (FK enrichment) and **Exact row count**.
  - **Export CSV** button using the active filters/sort.
- **Data Grid:**
  - Sticky header row, horizontal scrolling for wide tables (`orders`, `order_items`), subtle zebra striping, compact row height.
  - Clickable column headers to toggle `ASC` / `DESC` sorting with visual indicators.
  - Smart cell formatting: currency/2-decimal alignment for monetary fields, percentages for `discount_rate` / `profit_ratio`, formatted timestamps for dates, colored pill badges for `late_delivery_risk`, `delivery_status`, and `order_status`, right-aligned numeric columns, truncation with tooltip for long text.
  - Clickable foreign-key IDs (`customer_id`, `order_id`, `product_id`) that open the related record directly.
  - **XSS safety:** Render all database values via `textContent` / safe DOM APIs — never insert raw DB strings with `innerHTML`.
- **Pagination & Performance Feedback:**
  - First / Prev / Next / Last buttons, page jump input, and optional "Next chunk (cursor)" mode on large tables.
  - Show displayed range, total (marking approximate counts with `~`), active filter count, and backend query time (`elapsed_ms`).
  - Cancel stale in-flight requests with `AbortController` when users rapidly type, sort, or switch tables.
- **Record Detail Drawer / Modal:**
  - Clicking a row opens a clean detail panel displaying all fields plus linked parent/child records (e.g., an order's line items and customer; a customer's recent orders; a product's sales stats and recent items).
  - For `products`, show the `product_image` URL safely as a link (or lazy-loaded preview with graceful fallback if offline/broken).
- **Usability & Polish:**
  - Sync active table, search, filters, sort, page, and page size with URL query parameters so views are bookmarkable and survive refresh.
  - Keyboard shortcuts: `/` focuses search, `Esc` closes detail drawer/modals, `[` / `]` changes pages (when not typing in an input).
  - Light/dark theme toggle persisted in `localStorage`.
  - Clean login screen shown automatically when `auth_enabled=true` and `authenticated=false` (completely absent when auth is disabled), plus a Logout button with current username when signed in.

---

## 6. Performance & Index Recommendations

Write `scm_data/app/indexes.sql` containing **optional, commented/documented `CREATE INDEX IF NOT EXISTS`** statements (do **not** auto-execute them from the app) that would accelerate common viewer operations, such as:
- B-tree indexes on frequently filtered/sorted columns: `orders(order_status)`, `orders(delivery_status)`, `orders(market)`, `orders(shipping_mode)`, `orders(late_delivery_risk)`, `customers(segment)`, `customers(country)`, `products(category_name)`, `products(department_name)`.
- Optional `pg_trgm` GIN indexes for fast substring `ILIKE '%...%'` search on `customers(first_name, last_name, city)`, `products(product_name)`, and `orders(order_city, order_country)`.

---

## 7. Deliverables & Verification Checklist

Once implemented, provide clear run instructions using `scm_data/.venv`:
- Starting with auth disabled (default): `uvicorn main:app --host 127.0.0.1 --port 8000` (run from `scm_data/app/` or via module path).
- Generating a password hash and starting with `AUTH_ENABLED=true`.

Verify all of the following before finishing:
1. `GET /api/health` connects to PostgreSQL without errors.
2. All 4 tables load in the UI with accurate row counts and fast pagination (including deep pages on `order_items`).
3. Global search, multi-column filters (categorical, numeric range, date range, boolean), sorting, FK label joins, and column visibility toggle all work cleanly.
4. Clicking a row opens the detail drawer and navigating FK links works across `customers`, `orders`, `products`, and `order_items`.
5. Streaming CSV export works for a filtered result set and downloads valid CSV.
6. With `AUTH_ENABLED=false`, the app loads directly without a login screen.
7. With `AUTH_ENABLED=true`, unauthenticated requests to `/api/tables*` and `/api/overview` return `401`, missing auth config fails startup cleanly, invalid credentials are rejected, valid login sets an `HttpOnly` cookie and unlocks the UI, optional Bearer token works, and logout clears access.
