"""User-scoped read services for the hosted usage ledger."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Optional

from agent_budget_guard.hosted_db import connect
from agent_budget_guard.usage_bundle import IMPORT_SOURCE, parse_usage_bundle


def load_user_usage_summary(database: Path, user_id: int, today: Optional[date] = None) -> dict:
    """Load aggregate and seven-day usage for exactly one authenticated user."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("A valid authenticated user is required")
    today = today or datetime.now(timezone.utc).date()
    start = today - timedelta(days=6)
    month_start = today.replace(day=1).isoformat()
    with connect(database) as conn:
        totals = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), "
            "COALESCE(SUM(cached_input_tokens), 0), COALESCE(SUM(output_tokens), 0) "
            "FROM usage WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        budget_row = conn.execute("SELECT monthly_tokens FROM hosted_budgets WHERE user_id = ?", (user_id,)).fetchone()
        monthly = conn.execute("SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM usage WHERE user_id = ? AND event_timestamp IS NOT NULL AND date(event_timestamp) >= ? AND date(event_timestamp) <= ?", (user_id, month_start, today.isoformat())).fetchone()[0]
        daily_rows = conn.execute(
            "SELECT date(event_timestamp), COALESCE(SUM(input_tokens), 0), "
            "COALESCE(SUM(cached_input_tokens), 0), COALESCE(SUM(output_tokens), 0), COUNT(*) "
            "FROM usage WHERE user_id = ? AND event_timestamp IS NOT NULL "
            "AND date(event_timestamp) >= ? AND date(event_timestamp) <= ? "
            "GROUP BY date(event_timestamp)",
            (user_id, start.isoformat(), today.isoformat()),
        ).fetchall()
    by_day = {
        row[0]: (int(row[1]), int(row[2]), int(row[3]), int(row[4]))
        for row in daily_rows if row[0]
    }
    daily = [
        {"date": day.isoformat(), "input": by_day.get(day.isoformat(), (0, 0, 0, 0))[0],
         "cached_input": by_day.get(day.isoformat(), (0, 0, 0, 0))[1],
         "output": by_day.get(day.isoformat(), (0, 0, 0, 0))[2],
         "records": by_day.get(day.isoformat(), (0, 0, 0, 0))[3]}
        for day in (start + timedelta(days=offset) for offset in range(7))
    ]
    budget = None
    if budget_row:
        limit = int(budget_row[0])
        used = int(monthly)
        percentage = (used / limit * 100) if limit else 0.0
        budget = {"used": used, "budget": limit, "remaining": max(0, limit - used),
                  "percentage": round(percentage, 1), "warning": percentage >= 80 and percentage < 100,
                  "exceeded": percentage >= 100}
    return {
        "refreshed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": int(totals[0]),
        "tokens": {"input": int(totals[1]), "cached_input": int(totals[2]), "output": int(totals[3])},
        "budget": budget,
        "daily": daily,
        "daily_available": True,
    }


def import_user_usage_bundle(database: Path, user_id: int, raw_bundle: bytes) -> dict:
    """Atomically import a validated bundle as the session's user."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("A valid authenticated user is required")
    records = parse_usage_bundle(raw_bundle)
    imported = 0
    skipped = 0
    with connect(database) as conn:
        conn.execute("BEGIN IMMEDIATE")
        account = conn.execute("SELECT id FROM users WHERE id = ? AND is_active = 1", (user_id,)).fetchone()
        if account is None:
            raise ValueError("A valid authenticated user is required")
        for record in records:
            cursor = conn.execute(
                "INSERT INTO usage(user_id, source, event_id, model, input_tokens, output_tokens, "
                "cached_input_tokens, event_timestamp) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, source, event_id) DO NOTHING",
                (user_id, IMPORT_SOURCE, record["event_id"], record["model"],
                 record["input_tokens"], record["output_tokens"],
                 record["cached_input_tokens"], record["timestamp"]),
            )
            if cursor.rowcount:
                imported += 1
            else:
                skipped += 1
    return {"imported": imported, "skipped": skipped, "rejected": 0}


def set_user_monthly_budget(database: Path, user_id: int, monthly_tokens: int) -> None:
    """Set a positive monthly token budget for one active hosted account."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("A valid authenticated user is required")
    if isinstance(monthly_tokens, bool) or not isinstance(monthly_tokens, int) or not 1 <= monthly_tokens <= 10 ** 15:
        raise ValueError("Monthly token budget must be a positive integer")
    from datetime import datetime, timezone
    with connect(database) as conn:
        account = conn.execute("SELECT id FROM users WHERE id = ? AND is_active = 1", (user_id,)).fetchone()
        if account is None:
            raise ValueError("A valid authenticated user is required")
        conn.execute("INSERT INTO hosted_budgets(user_id, monthly_tokens, updated_at) VALUES (?, ?, ?) "
                     "ON CONFLICT(user_id) DO UPDATE SET monthly_tokens=excluded.monthly_tokens, updated_at=excluded.updated_at",
                     (user_id, monthly_tokens, datetime.now(timezone.utc).isoformat(timespec="seconds")))
