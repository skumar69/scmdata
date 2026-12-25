# SCM PostgreSQL Data Viewer

A fast, read-only local web application built with **FastAPI** and **pure HTML / CSS / vanilla JavaScript** (zero frontend build step, zero external CDN dependencies) to browse, search, filter, sort, inspect, and export the Supply Chain Management dataset loaded by `scm_data/script/ingest.py`.

## Project Structure

```text
scm_data/app/
├── main.py           # FastAPI app, lifespan DB pool, routes, static serving
├── config.py         # Env loading (process env > app/.env) & validation
├── db.py             # SQLAlchemy 2.0 read-only engine pool & static schema allowlist
├── auth.py           # Optional scrypt + HMAC session cookie & Bearer token auth
├── queries.py          # Safe parameterized query builders & streaming CSV export
├── ingest_first_run.py # Idempotent first-run CSV download & PostgreSQL loader
├── static/
│   ├── index.html    # Login view + data explorer UI shell
│   ├── styles.css    # High-density light & dark themes (pure CSS)
│   └── app.js        # Vanilla JS client (state, fetch, AbortController, URL sync)
├── requirements.txt  # Minimal runtime dependencies
├── .env.example      # Optional app & auth configuration template
├── indexes.sql       # Optional, non-destructive PostgreSQL index recommendations
└── README.md
```

## Setup

Use the existing virtual environment at `scm_data/.venv`:

```bash
cd scm_data/app
../.venv/bin/pip install -r requirements.txt
```

Database connection settings are read from `scm_data/app/.env` (with shell environment variables taking precedence). Copy `.env.example` to `.env` and fill in your PostgreSQL connection details if you haven't already.

Ensure PostgreSQL is running and populated (via `postgres/docker-compose.yml` and `scm_data/script/ingest.py`).

## First-Run Data Ingestion

To download and ingest the DataCo Supply Chain CSV automatically **only when the tables are missing or empty**:

```bash
cd scm_data/app
../.venv/bin/python ingest_first_run.py --check-only   # inspect without writing
../.venv/bin/python ingest_first_run.py                # ingest only on first run
../.venv/bin/python ingest_first_run.py --force        # re-download & reload all tables
```

Alternatively, set `AUTO_INGEST_ON_STARTUP=true` in `scm_data/app/.env` so FastAPI invokes `ingest_first_run.ensure_data_loaded()` automatically during startup (it is a fast no-op once populated, and keeps the web app's main pool strictly read-only).

## Running (Auth Disabled — Default)

```bash
cd scm_data/app
../.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000` in your browser. Interactive OpenAPI docs are available at `http://127.0.0.1:8000/api/docs`.

## Running with Docker

Build from `scm_data/app/` (never bakes `.env` or `.cache/` into the image):

```bash
cd scm_data/app
docker build -t scm-data-viewer .
```

Run using your local `.env` against PostgreSQL on the host (Linux):

```bash
docker run --rm --name scm-data-viewer \
  --env-file .env \
  --add-host=host.docker.internal:host-gateway \
  -e POSTGRES_HOST=host.docker.internal \
  -p 127.0.0.1:8000:8000 \
  scm-data-viewer
```

If PostgreSQL runs on the host loopback only (`127.0.0.1:5432`), use `--network host` instead:

```bash
docker run --rm --name scm-data-viewer \
  --network host \
  --env-file .env \
  scm-data-viewer
```

## Enabling Optional Authentication

Authentication uses Python stdlib `hashlib.scrypt` + HMAC-SHA256 signed `HttpOnly`, `SameSite=Lax` cookies (plus an optional Bearer token for programmatic access) and fails closed if enabled without required variables.

1. Generate a password hash and session secret:

   ```bash
   cd scm_data/app
   ../.venv/bin/python auth.py --hash
   ../.venv/bin/python auth.py --secret
   ```

2. Set environment variables (either exported in your shell or placed in `scm_data/app/.env`):

   ```env
   AUTH_ENABLED=true
   AUTH_USERNAME=admin
   AUTH_PASSWORD_HASH=scrypt$16384$8$1$<salt>$<digest>
   AUTH_SECRET_KEY=<generated-secret>
   AUTH_SESSION_TTL_MINUTES=480
   AUTH_COOKIE_SECURE=false
   # Optional Bearer token for API scripts:
   # AUTH_API_TOKEN=<random-token>
   ```

3. Start the server as usual:

   ```bash
   cd scm_data/app
   ../.venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000
   ```

> **Note:** When using `AUTH_PASSWORD` (plain-text fallback) without `AUTH_PASSWORD_HASH`, the app logs a startup warning. Always prefer `AUTH_PASSWORD_HASH`.

## API Overview

| Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/health` | Public | DB connectivity, short PG version, `auth_enabled` |
| `GET` | `/api/auth/status` | Public | Current `{ auth_enabled, authenticated, username }` |
| `POST` | `/api/auth/login` | Public | Verify credentials, rate-limited (10 fails / 5 min -> `429`), sets `HttpOnly` cookie |
| `POST` | `/api/auth/logout` | Public | Clears session cookie |
| `GET` | `/api/overview` | Protected | Table counts, KPIs, and breakdowns (cached 30s) |
| `GET` | `/api/tables` | Protected | Table metadata, columns, FKs, estimated (`reltuples`) or `?exact=true` counts |
| `GET` | `/api/tables/{table}/facets` | Protected | Distinct values & counts for categorical filters (cached 60s) |
| `GET` | `/api/tables/{table}/rows` | Protected | Server-side search (`q`), repeatable `filter=col:op:val`, sort, pagination, cursor (`after_id`), `include_joins`, `include_total` |
| `GET` | `/api/tables/{table}/rows/{pk}` | Protected | Single record + linked parent/child records |
| `GET` | `/api/tables/{table}/export.csv` | Protected | Streaming CSV export respecting active query/filters/sort with formula-injection neutralization |

### Filter Syntax

Pass repeatable `filter=<column>:<op>:<value>` query parameters:

- **Text:** `eq`, `neq`, `contains`, `is_null`, `not_null`
- **Numeric:** `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `between` (`low,high`), `is_null`, `not_null`
- **Timestamp:** `gte`, `lte`, `between` (`YYYY-MM-DD,YYYY-MM-DD`), `is_null`, `not_null`
- **Boolean:** `eq` (`true`/`false`), `is_null`, `not_null`

Example:

```bash
curl "http://127.0.0.1:8000/api/tables/orders/rows?filter=market:eq:Europe&filter=late_delivery_risk:eq:true&sort_by=order_date&sort_dir=desc&page_size=25"
```

## Keyboard Shortcuts

- `/` — Focus global search input
- `[` / `]` — Previous / Next page (when not typing)
- `Esc` — Close detail drawer, column popover, or mobile sidebar

## Optional Indexes

See [indexes.sql](indexes.sql) for optional, non-destructive B-tree and `pg_trgm` GIN index recommendations. None of them are executed automatically by the app.
