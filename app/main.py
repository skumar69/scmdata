"""FastAPI application for browsing, filtering, inspecting, and exporting SCM PostgreSQL data."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from auth import AuthUser, SessionManager, require_auth, verify_same_origin_if_present
from config import load_settings
from db import create_db_engine, get_table_spec
from queries import (
    QueryValidationError,
    get_overview,
    get_row_detail,
    get_table_facets,
    get_tables_metadata,
    query_table_rows,
    stream_table_csv,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("scm_viewer")

APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=1024)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _is_query_timeout(exc: OperationalError) -> bool:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "pgcode", None) == "57014"


def _require_table(table_name: str):
    spec = get_table_spec(table_name)
    if spec is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown table '{table_name}'.",
        )
    return spec


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()

    if settings.auto_ingest_on_startup:
        from ingest_first_run import ensure_data_loaded

        ensure_data_loaded(settings, dataset_url=settings.dataset_url)

    engine = create_db_engine(settings)
    session_manager = SessionManager(settings)

    app.state.settings = settings
    app.state.engine = engine
    app.state.session_manager = session_manager

    logger.info(
        "SCM Data Viewer initialized (host=%s port=%d db=%s auth_enabled=%s)",
        settings.app_host,
        settings.app_port,
        settings.postgres_db,
        settings.auth_enabled,
    )
    try:
        yield
    finally:
        engine.dispose()
        logger.info("Database engine pool disposed.")


app = FastAPI(
    title="SCM PostgreSQL Data Viewer",
    version="1.0.0",
    docs_url="/api/docs",
    redoc_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    # Strict CSP with zero external scripts/CSS/fonts; allow http/https images only for product_image previews
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data: https: http:; connect-src 'self'; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
        )
    return response


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": str(exc.detail), "status": exc.status_code},
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(_request: Request, _exc: RequestValidationError):
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"error": "Invalid request parameters or body.", "status": 400},
    )


@app.exception_handler(QueryValidationError)
async def query_validation_handler(_request: Request, exc: QueryValidationError):
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={"error": str(exc), "status": 400},
    )


@app.exception_handler(OperationalError)
async def db_operational_error_handler(_request: Request, exc: OperationalError):
    if _is_query_timeout(exc):
        logger.warning("Database query timed out.")
        return JSONResponse(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            content={"error": "Query timed out. Narrow your search or filters and retry.", "status": 504},
        )
    logger.error("Database operational error occurred.")
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"error": "Database is temporarily unavailable.", "status": 503},
    )


@app.exception_handler(SQLAlchemyError)
async def sqlalchemy_error_handler(_request: Request, _exc: SQLAlchemyError):
    logger.error("Unexpected database error occurred.")
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"error": "Internal database error.", "status": 500},
    )


# ---------------------------------------------------------------------------
# Public endpoints: health & auth
# ---------------------------------------------------------------------------


@app.get("/api/health")
def health(request: Request):
    settings = request.app.state.settings
    engine = request.app.state.engine
    try:
        with engine.connect() as conn:
            pg_version_full = str(conn.execute(text("SHOW server_version")).scalar_one())
            pg_version_short = pg_version_full.split(" ")[0]
        return {
            "status": "ok",
            "database": "connected",
            "postgres_version": pg_version_short,
            "auth_enabled": settings.auth_enabled,
        }
    except SQLAlchemyError:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "error",
                "database": "disconnected",
                "postgres_version": None,
                "auth_enabled": settings.auth_enabled,
            },
        )


@app.get("/api/auth/status")
def auth_status(request: Request):
    session_mgr: SessionManager = request.app.state.session_manager
    if not session_mgr.enabled:
        return {"auth_enabled": False, "authenticated": True, "username": None}
    user = session_mgr.authenticate_request(request)
    return {
        "auth_enabled": True,
        "authenticated": user is not None,
        "username": user.username if user else None,
    }


@app.post("/api/auth/login")
def auth_login(request: Request, response: Response, body: LoginRequest):
    verify_same_origin_if_present(request)
    content_type = request.headers.get("content-type", "")
    if "application/json" not in content_type.lower():
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type must be application/json",
        )

    session_mgr: SessionManager = request.app.state.session_manager
    if not session_mgr.enabled:
        return {"auth_enabled": False, "authenticated": True, "username": None}

    client_ip = _client_ip(request)
    retry_after = session_mgr.rate_limiter.check(client_ip)
    if retry_after > 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Please wait before trying again.",
            headers={"Retry-After": str(retry_after)},
        )

    user = session_mgr.verify_credentials(body.username, body.password)
    if user is None:
        session_mgr.rate_limiter.record_failure(client_ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password.",
        )

    session_mgr.rate_limiter.reset(client_ip)
    session_mgr.set_session_cookie(response, user.username)
    return {"auth_enabled": True, "authenticated": True, "username": user.username}


@app.post("/api/auth/logout")
def auth_logout(request: Request, response: Response):
    verify_same_origin_if_present(request)
    session_mgr: SessionManager = request.app.state.session_manager
    session_mgr.clear_session_cookie(response)
    return {"auth_enabled": session_mgr.enabled, "authenticated": False, "username": None}


# ---------------------------------------------------------------------------
# Protected data endpoints
# ---------------------------------------------------------------------------


@app.get("/api/overview")
def overview(
    request: Request,
    _user: Annotated[AuthUser | None, Depends(require_auth)],
):
    settings = request.app.state.settings
    return get_overview(
        request.app.state.engine,
        cache_ttl_seconds=settings.overview_cache_ttl_seconds,
    )


@app.get("/api/tables")
def list_tables(
    request: Request,
    _user: Annotated[AuthUser | None, Depends(require_auth)],
    exact: bool = Query(default=False, description="Compute exact COUNT(*) instead of pg_class estimate"),
):
    return {
        "tables": get_tables_metadata(request.app.state.engine, exact_counts=exact),
    }


@app.get("/api/tables/{table_name}/facets")
def table_facets(
    table_name: str,
    request: Request,
    _user: Annotated[AuthUser | None, Depends(require_auth)],
):
    table = _require_table(table_name)
    settings = request.app.state.settings
    return {
        "table": table.name,
        "facets": get_table_facets(
            request.app.state.engine,
            table,
            cache_ttl_seconds=settings.facet_cache_ttl_seconds,
        ),
    }


@app.get("/api/tables/{table_name}/rows")
def table_rows(
    table_name: str,
    request: Request,
    _user: Annotated[AuthUser | None, Depends(require_auth)],
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    sort_by: str | None = Query(default=None),
    sort_dir: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=200),
    filter: Annotated[list[str] | None, Query()] = None,
    include_total: bool = Query(default=True),
    include_joins: bool = Query(default=False),
    after_id: int | None = Query(default=None),
):
    table = _require_table(table_name)
    return query_table_rows(
        request.app.state.engine,
        table,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_dir=sort_dir,
        q=q,
        filters=filter,
        include_total=include_total,
        include_joins=include_joins,
        after_id=after_id,
    )


@app.get("/api/tables/{table_name}/rows/{pk}")
def table_row_detail(
    table_name: str,
    pk: int,
    request: Request,
    _user: Annotated[AuthUser | None, Depends(require_auth)],
    related_limit: int = Query(default=25, ge=1, le=100),
):
    table = _require_table(table_name)
    detail = get_row_detail(request.app.state.engine, table, pk, related_limit=related_limit)
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Record {table.pk}={pk} not found in '{table.name}'.",
        )
    return detail


@app.get("/api/tables/{table_name}/export.csv")
def export_table_csv(
    table_name: str,
    request: Request,
    _user: Annotated[AuthUser | None, Depends(require_auth)],
    q: str | None = Query(default=None, max_length=200),
    filter: Annotated[list[str] | None, Query()] = None,
    sort_by: str | None = Query(default=None),
    sort_dir: str | None = Query(default=None),
    include_joins: bool = Query(default=False),
    sanitize: bool | None = Query(default=None),
):
    table = _require_table(table_name)
    settings = request.app.state.settings
    sanitize_formulas = settings.csv_sanitize_formulas if sanitize is None else sanitize

    stream = stream_table_csv(
        request.app.state.engine,
        table,
        q=q,
        filters=filter,
        sort_by=sort_by,
        sort_dir=sort_dir,
        include_joins=include_joins,
        sanitize_formulas=sanitize_formulas,
        export_timeout_ms=settings.export_statement_timeout_ms,
    )
    filename = f"{table.name}_export.csv"
    return StreamingResponse(
        stream,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


# ---------------------------------------------------------------------------
# Frontend static serving (public shell so login UI renders cleanly)
# ---------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_index():
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache"},
    )
