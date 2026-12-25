"""Optional authentication module using stdlib scrypt + HMAC-signed session cookies.

Designed with a narrow CredentialVerifier interface so multi-user auth or OIDC/SSO
can replace single-user verification without changing FastAPI routes.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import secrets
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass

from fastapi import HTTPException, Request, Response, status

from config import Settings

SCRYPT_PREFIX = "scrypt"
DEFAULT_SCRYPT_N = 16384
DEFAULT_SCRYPT_R = 8
DEFAULT_SCRYPT_P = 1
DEFAULT_DKLEN = 32


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + padding).encode("ascii"))


def hash_password(
    password: str,
    *,
    n: int = DEFAULT_SCRYPT_N,
    r: int = DEFAULT_SCRYPT_R,
    p: int = DEFAULT_SCRYPT_P,
) -> str:
    """Hash a password with stdlib scrypt in portable encoded format."""
    if not password:
        raise ValueError("Password must not be empty")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=64 * 1024 * 1024,
        dklen=DEFAULT_DKLEN,
    )
    return f"{SCRYPT_PREFIX}${n}${r}${p}${_b64url_encode(salt)}${_b64url_encode(dk)}"


def verify_password_hash(password: str, encoded_hash: str) -> bool:
    """Verify a password against a scrypt hash using constant-time comparison."""
    try:
        parts = encoded_hash.split("$")
        if len(parts) != 6 or parts[0] != SCRYPT_PREFIX:
            return False
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = _b64url_decode(parts[4])
        expected_dk = _b64url_decode(parts[5])
        actual_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=128 * 1024 * 1024,
            dklen=len(expected_dk),
        )
        return hmac.compare_digest(actual_dk, expected_dk)
    except Exception:
        return False


@dataclass(frozen=True)
class AuthUser:
    username: str
    method: str  # "session" | "bearer"


class CredentialVerifier:
    """Single-user verifier backed by env vars (swap out for multi-user/OIDC later)."""

    def __init__(self, settings: Settings) -> None:
        self._username = settings.auth_username
        self._password_hash = settings.auth_password_hash
        self._password_plain = settings.auth_password

    def verify(self, username: str, password: str) -> AuthUser | None:
        username_ok = hmac.compare_digest(
            username.encode("utf-8"),
            self._username.encode("utf-8"),
        )
        if self._password_hash:
            password_ok = verify_password_hash(password, self._password_hash)
        elif self._password_plain:
            password_ok = hmac.compare_digest(
                password.encode("utf-8"),
                self._password_plain.encode("utf-8"),
            )
        else:
            password_ok = False

        if username_ok and password_ok:
            return AuthUser(username=self._username, method="session")
        return None


class LoginRateLimiter:
    """Thread-safe in-memory sliding-window limiter for failed login attempts per IP."""

    def __init__(self, max_failures: int = 10, window_seconds: int = 300) -> None:
        self._max_failures = max_failures
        self._window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, dq: deque[float], now: float) -> None:
        cutoff = now - self._window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def check(self, key: str) -> int:
        """Return 0 if allowed, or Retry-After seconds if rate-limited."""
        now = time.monotonic()
        with self._lock:
            dq = self._failures.get(key)
            if not dq:
                return 0
            self._prune(dq, now)
            if len(dq) >= self._max_failures:
                retry_after = int(self._window_seconds - (now - dq[0])) + 1
                return max(1, retry_after)
            if not dq:
                self._failures.pop(key, None)
            return 0

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            dq = self._failures.setdefault(key, deque())
            self._prune(dq, now)
            dq.append(now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class SessionManager:
    """Stateless HMAC-SHA256 signed session tokens stored in HttpOnly cookies."""

    def __init__(self, settings: Settings) -> None:
        self._enabled = settings.auth_enabled
        self._secret = settings.auth_secret_key.encode("utf-8")
        self._ttl_seconds = settings.auth_session_ttl_minutes * 60
        self._cookie_name = settings.auth_cookie_name
        self._cookie_secure = settings.auth_cookie_secure
        self._api_token = settings.auth_api_token
        self._verifier = CredentialVerifier(settings)
        self.rate_limiter = LoginRateLimiter(max_failures=10, window_seconds=300)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def cookie_name(self) -> str:
        return self._cookie_name

    def _sign(self, payload_b64: str) -> str:
        mac = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return _b64url_encode(mac)

    def create_token(self, username: str) -> str:
        now = int(time.time())
        payload = {
            "u": username,
            "iat": now,
            "exp": now + self._ttl_seconds,
            "n": secrets.token_urlsafe(8),
        }
        payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig_b64 = self._sign(payload_b64)
        return f"{payload_b64}.{sig_b64}"

    def verify_session_token(self, token: str) -> AuthUser | None:
        if not token or not self._secret:
            return None
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig_b64 = parts
        expected_sig = self._sign(payload_b64)
        if not hmac.compare_digest(sig_b64, expected_sig):
            return None
        try:
            payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            username = str(payload["u"])
            exp = int(payload["exp"])
        except Exception:
            return None
        if exp <= int(time.time()):
            return None
        return AuthUser(username=username, method="session")

    def verify_bearer(self, auth_header: str | None) -> AuthUser | None:
        if not auth_header or not self._api_token:
            return None
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        if hmac.compare_digest(token.strip().encode("utf-8"), self._api_token.encode("utf-8")):
            return AuthUser(username="api-token", method="bearer")
        return None

    def authenticate_request(self, request: Request) -> AuthUser | None:
        if not self._enabled:
            return None
        bearer_user = self.verify_bearer(request.headers.get("authorization"))
        if bearer_user is not None:
            return bearer_user
        cookie_token = request.cookies.get(self._cookie_name, "")
        return self.verify_session_token(cookie_token)

    def verify_credentials(self, username: str, password: str) -> AuthUser | None:
        if not self._enabled:
            return None
        return self._verifier.verify(username, password)

    def set_session_cookie(self, response: Response, username: str) -> None:
        token = self.create_token(username)
        response.set_cookie(
            key=self._cookie_name,
            value=token,
            max_age=self._ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=self._cookie_secure,
            path="/",
        )

    def clear_session_cookie(self, response: Response) -> None:
        response.delete_cookie(
            key=self._cookie_name,
            httponly=True,
            samesite="lax",
            secure=self._cookie_secure,
            path="/",
        )


def verify_same_origin_if_present(request: Request) -> None:
    """Reject cross-site browser requests that include a mismatched Origin header."""
    origin = request.headers.get("origin")
    if not origin:
        return
    host = request.headers.get("host", "")
    # Extract scheme://host(:port) comparison safely by comparing netloc
    from urllib.parse import urlparse

    parsed = urlparse(origin)
    if parsed.netloc and host and parsed.netloc.lower() != host.lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cross-origin request rejected",
        )


def require_auth(request: Request) -> AuthUser | None:
    """Centralized FastAPI dependency protecting /api/* routes when auth is enabled."""
    session_mgr: SessionManager = request.app.state.session_manager
    if not session_mgr.enabled:
        return None
    user = session_mgr.authenticate_request(request)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return user


def _cli() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--hash":
        pw = getpass.getpass("Enter password to hash: ")
        pw2 = getpass.getpass("Confirm password: ")
        if pw != pw2:
            print("Error: passwords do not match.", file=sys.stderr)
            return 1
        if not pw:
            print("Error: password cannot be empty.", file=sys.stderr)
            return 1
        print(hash_password(pw))
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--secret":
        print(secrets.token_urlsafe(32))
        return 0
    print("Usage: python auth.py --hash | --secret")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
