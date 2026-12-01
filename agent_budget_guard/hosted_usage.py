"""User-scoped read services for the hosted usage ledger."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from agent_budget_guard.hosted_db import connect


def load_user_usage_summary(database: Path, user_id: int, today: Optional[date] = None) -> dict:
    """Load aggregate and seven-day usage for exactly one authenticated user."""
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        raise ValueError("A valid authenticated user is required")
    today = today or datetime.now(timezone.utc).date()
    start = today - timedelta(days=6)
    with connect(database) as conn:
        totals = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), "
            "COALESCE(SUM(cached_input_tokens), 0), COALESCE(SUM(output_tokens), 0) "
            "FROM usage WHERE user_id = ?",
            (user_id,),
        ).fetchone()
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
    return {
        "refreshed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "records": int(totals[0]),
        "tokens": {"input": int(totals[1]), "cached_input": int(totals[2]), "output": int(totals[3])},
        "budget": None,
        "daily": daily,
        "daily_available": True,
    }
