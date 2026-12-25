"""Environment loading and validated configuration for the SCM Data Viewer."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("scm_viewer.config")

APP_DIR = Path(__file__).resolve().parent
APP_ENV_PATH = APP_DIR / ".env"


def _load_env_file(env_path: Path) -> None:
    """Populate os.environ from a .env file without overriding existing vars."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        cleaned = value.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
            cleaned = cleaned[1:-1]
        os.environ.setdefault(key, cleaned)


def _parse_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in ("true", "1", "yes", "on"):
        return True
    if val in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean for {name}: expected true/false")


def _parse_int(name: str, default: int, *, minimum: int = 1, maximum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}") from exc
    if value < minimum or (maximum is not None and value > maximum):
        bound = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ValueError(f"{name} must be {bound}")
    return value


@dataclass(frozen=True)
class Settings:
    # Database
    postgres_user: str
    postgres_password: str
    postgres_host: str
    postgres_port: int
    postgres_db: str
    db_pool_size: int
    db_max_overflow: int
    statement_timeout_ms: int
    export_statement_timeout_ms: int

    # App
    app_host: str
    app_port: int
    facet_cache_ttl_seconds: int
    overview_cache_ttl_seconds: int
    csv_sanitize_formulas: bool
    auto_ingest_on_startup: bool
    dataset_url: str

    # Auth
    auth_enabled: bool
    auth_username: str
    auth_password_hash: str
    auth_password: str
    auth_secret_key: str
    auth_session_ttl_minutes: int
    auth_cookie_secure: bool
    auth_cookie_name: str
    auth_api_token: str

    def validate(self) -> None:
        """Fail closed when auth is enabled with incomplete configuration."""
        if not self.auth_enabled:
            return
        missing: list[str] = []
        if not self.auth_username:
            missing.append("AUTH_USERNAME")
        if not self.auth_secret_key:
            missing.append("AUTH_SECRET_KEY")
        if not self.auth_password_hash and not self.auth_password:
            missing.append("AUTH_PASSWORD_HASH (or AUTH_PASSWORD for local dev)")
        if missing:
            raise ValueError(
                "AUTH_ENABLED=true requires the following environment variable(s): "
                + ", ".join(missing)
            )
        if len(self.auth_secret_key) < 16:
            logger.warning(
                "AUTH_SECRET_KEY is shorter than 16 characters; "
                "use a random 32+ byte secret for stronger session security."
            )
        if not self.auth_password_hash and self.auth_password:
            logger.warning(
                "AUTH_PASSWORD is set in plain text without AUTH_PASSWORD_HASH. "
                "Generate a scrypt hash with `python auth.py --hash` for production/shared use."
            )


def load_settings() -> Settings:
    """Load application-level .env (process env > app/.env) and return validated settings."""
    _load_env_file(APP_ENV_PATH)

    settings = Settings(
        postgres_user=os.getenv("POSTGRES_USER", "postgres"),
        postgres_password=os.getenv("POSTGRES_PASSWORD", "postgres"),
        postgres_host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        postgres_port=_parse_int("POSTGRES_PORT", 5432, minimum=1, maximum=65535),
        postgres_db=os.getenv("POSTGRES_DB", "appdb"),
        db_pool_size=_parse_int("DB_POOL_SIZE", 5, minimum=1, maximum=50),
        db_max_overflow=_parse_int("DB_MAX_OVERFLOW", 10, minimum=0, maximum=50),
        statement_timeout_ms=_parse_int("DB_STATEMENT_TIMEOUT_MS", 10000, minimum=500, maximum=120000),
        export_statement_timeout_ms=_parse_int(
            "DB_EXPORT_TIMEOUT_MS", 60000, minimum=1000, maximum=300000
        ),
        app_host=os.getenv("APP_HOST", "127.0.0.1"),
        app_port=_parse_int("APP_PORT", 8000, minimum=1, maximum=65535),
        facet_cache_ttl_seconds=_parse_int("FACET_CACHE_TTL_SECONDS", 60, minimum=0, maximum=3600),
        overview_cache_ttl_seconds=_parse_int(
            "OVERVIEW_CACHE_TTL_SECONDS", 30, minimum=0, maximum=3600
        ),
        csv_sanitize_formulas=_parse_bool("CSV_SANITIZE_FORMULAS", True),
        auto_ingest_on_startup=_parse_bool("AUTO_INGEST_ON_STARTUP", False),
        dataset_url=os.getenv(
            "DATASET_URL",
            "https://raw.githubusercontent.com/ashishpatel26/DataCo-SMART-SUPPLY-CHAIN-FOR-BIG-DATA-ANALYSIS/main/DataCoSupplyChainDataset.csv",
        ).strip(),
        auth_enabled=_parse_bool("AUTH_ENABLED", False),
        auth_username=os.getenv("AUTH_USERNAME", "").strip(),
        auth_password_hash=os.getenv("AUTH_PASSWORD_HASH", "").strip(),
        auth_password=os.getenv("AUTH_PASSWORD", ""),
        auth_secret_key=os.getenv("AUTH_SECRET_KEY", ""),
        auth_session_ttl_minutes=_parse_int("AUTH_SESSION_TTL_MINUTES", 480, minimum=1, maximum=43200),
        auth_cookie_secure=_parse_bool("AUTH_COOKIE_SECURE", False),
        auth_cookie_name="scm_session",
        auth_api_token=os.getenv("AUTH_API_TOKEN", "").strip(),
    )
    settings.validate()
    return settings
