"""Authentication primitives for the separate hosted application mode."""

from datetime import datetime, timedelta, timezone
import hashlib
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, VerificationError
from fastapi import Request

from agent_budget_guard.hosted_db import connect


SESSION_COOKIE = "abg_session"
CSRF_COOKIE = "abg_csrf"
CSRF_HEADER = "x-csrf-token"
SESSION_HOURS = 12
RATE_WINDOW_MINUTES = 15
RATE_LIMIT = 5
IP_RATE_LIMIT = 50
_passwords = PasswordHasher()
_dummy_hash_value: Optional[str] = None
_EMAIL = re.compile(r"^[^\s@]{1,64}@[^\s@.]+(?:\.[^\s@.]+)+$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def normalize_email(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    email = value.strip().casefold()
    return email if len(email) <= 254 and _EMAIL.fullmatch(email) else None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_valid(request: Request, session_csrf: Optional[str] = None, require_https: bool = True) -> bool:
    cookie = request.cookies.get(CSRF_COOKIE)
    header = request.headers.get(CSRF_HEADER)
    origin = request.headers.get("origin")
    host = request.headers.get("host", "").lower()
    try:
        parsed = urlsplit(origin or "")
        origin_valid = bool(parsed.netloc and parsed.netloc.lower() == host
                            and not parsed.path and not parsed.query and not parsed.fragment
                            and not parsed.username and not parsed.password
                            and parsed.scheme == request.url.scheme
                            and (not require_https or parsed.scheme == "https"))
    except ValueError:
        origin_valid = False
    return bool(origin_valid and cookie and header and secrets.compare_digest(cookie, header)
                and (session_csrf is None or secrets.compare_digest(token_hash(cookie), session_csrf)))


def current_user(request: Request, database: Path) -> Optional[sqlite3.Row]:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    with connect(database) as conn:
        return conn.execute(
            "SELECT u.id, u.email, s.csrf_token_hash, s.expires_at FROM sessions s "
            "JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash = ? AND u.is_active = 1",
            (token_hash(token),),
        ).fetchone()


def authenticated_user(request: Request, database: Path) -> Optional[sqlite3.Row]:
    """Return only a non-expired active user and discard expired sessions."""
    user = current_user(request, database)
    if user and session_is_expired(user):
        token = request.cookies.get(SESSION_COOKIE)
        if token:
            with connect(database) as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
        return None
    return user


def rate_limited(database: Path, email: str, client: str) -> bool:
    """Atomically reserve an attempt in account and IP throttles."""
    keys = _rate_keys(email, client)
    now = utcnow()
    now_s = now.isoformat(timespec="seconds")
    with connect(database) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for key_index, key in enumerate(keys):
            row = conn.execute("SELECT * FROM login_attempts WHERE attempt_key = ?", (key,)).fetchone()
            if row and row["blocked_until"] and row["blocked_until"] > now_s:
                return True
            if row is None or now - datetime.fromisoformat(row["window_started_at"]) >= timedelta(minutes=RATE_WINDOW_MINUTES):
                started, attempts = now_s, 0
            else:
                started, attempts = row["window_started_at"], row["attempts"]
            threshold = RATE_LIMIT if key_index == 0 else IP_RATE_LIMIT
            if attempts >= threshold:
                blocked_until = (now + timedelta(minutes=RATE_WINDOW_MINUTES)).isoformat(timespec="seconds")
                conn.execute(
                    "INSERT INTO login_attempts(attempt_key, window_started_at, attempts, blocked_until) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(attempt_key) DO UPDATE SET window_started_at=excluded.window_started_at, "
                    "attempts=excluded.attempts, blocked_until=excluded.blocked_until",
                    (key, started, attempts, blocked_until),
                )
                return True
            conn.execute(
                "INSERT INTO login_attempts(attempt_key, window_started_at, attempts, blocked_until) VALUES (?, ?, ?, NULL) "
                "ON CONFLICT(attempt_key) DO UPDATE SET window_started_at=excluded.window_started_at, "
                "attempts=excluded.attempts, blocked_until=NULL",
                (key, started, attempts + 1),
            )
        return False


def clear_account_rate_limit(database: Path, email: str, client: str) -> None:
    """Clear the account-specific counter after a successful login."""
    account_key = _rate_keys(email, client)[0]
    with connect(database) as conn:
        conn.execute("DELETE FROM login_attempts WHERE attempt_key = ?", (account_key,))


def _rate_keys(email: str, client: str) -> tuple[str, str]:
    return tuple(hashlib.sha256(value.encode("utf-8")).hexdigest() for value in (f"account\0{email}", f"ip\0{client}"))


def verify_password(password: str, encoded: Optional[str]) -> bool:
    """Always perform Argon2 work for syntactically valid login attempts."""
    global _dummy_hash_value
    if _dummy_hash_value is None:
        _dummy_hash_value = _passwords.hash("not-a-real-user-password")
    try:
        _passwords.verify(encoded or _dummy_hash_value, password)
        return encoded is not None
    except (VerifyMismatchError, VerificationError, ValueError):
        return False


def create_session(database: Path, user_id: int) -> tuple[str, str, str]:
    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    created = utcnow()
    expires = created + timedelta(hours=SESSION_HOURS)
    with connect(database) as conn:
        conn.execute(
            "INSERT INTO sessions(token_hash, user_id, csrf_token_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (token_hash(token), user_id, token_hash(csrf), created.isoformat(timespec="seconds"), expires.isoformat(timespec="seconds")),
        )
    return token, csrf, expires.isoformat(timespec="seconds")


def session_is_expired(session: sqlite3.Row) -> bool:
    return datetime.fromisoformat(session["expires_at"]) <= utcnow()
