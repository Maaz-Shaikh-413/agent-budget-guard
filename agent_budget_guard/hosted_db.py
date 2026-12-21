"""SQLite storage and versioned migrations for hosted accounts."""

import sqlite3
from pathlib import Path
from typing import Optional


MIGRATIONS = (
    """CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
    )""",
    """CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        csrf_token_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
    """CREATE TABLE usage (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        event_id TEXT NOT NULL,
        model TEXT NOT NULL,
        input_tokens INTEGER NOT NULL CHECK (input_tokens >= 0),
        output_tokens INTEGER NOT NULL CHECK (output_tokens >= 0),
        cached_input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0),
        event_timestamp TEXT,
        UNIQUE (user_id, source, event_id)
    )""",
    """CREATE TABLE login_attempts (
        attempt_key TEXT PRIMARY KEY,
        window_started_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        blocked_until TEXT
    )""",
    "CREATE INDEX usage_user_timestamp_idx ON usage(user_id, event_timestamp)",
    "CREATE INDEX sessions_user_idx ON sessions(user_id)",
    "CREATE TABLE hosted_budgets (user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, monthly_tokens INTEGER NOT NULL CHECK (monthly_tokens > 0), updated_at TEXT NOT NULL)",
    "CREATE TABLE api_tokens (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT)",
    "CREATE INDEX api_tokens_user_idx ON api_tokens(user_id)",
)


def connect(database: Path) -> sqlite3.Connection:
    database.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(database), timeout=10, isolation_level="DEFERRED")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def migrate(database: Path) -> None:
    """Apply pending migrations without touching the local personal ledger."""
    with connect(database) as conn:
        existing_tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        if "usage" in existing_tables and "schema_migrations" not in existing_tables:
            raise RuntimeError("Refusing to migrate an existing unowned usage ledger as hosted data")
        conn.execute("PRAGMA journal_mode = WAL")
        # Lock before inspecting versions so concurrent startup workers cannot
        # apply the same migration. Explicit BEGIN also makes DDL and its
        # version row one atomic unit on SQLite.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
        )""")
        applied = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
        current = applied[-1] if applied else 0
        if applied != list(range(1, current + 1)) or current > len(MIGRATIONS):
            raise RuntimeError("Hosted database migration history is inconsistent")
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for version, statement in enumerate(MIGRATIONS, start=1):
            if version <= current:
                continue
            conn.execute(statement)
            conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)", (version, now))
