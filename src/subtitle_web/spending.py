"""Estimated spending summaries derived from persisted per-request usage events.

All amounts are local estimates computed from token usage reported by the
OpenAI API and the CLI pricing table. They are not OpenAI billing data.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from .db import Database


def _local_midnight(day: dt.date) -> float:
    return dt.datetime.combine(day, dt.time()).astimezone().timestamp()


def spending_summary(db: Database, *, days: int = 30, months: int = 12) -> dict[str, Any]:
    today = dt.date.today()
    month_start = today.replace(day=1)
    since_day = today - dt.timedelta(days=days - 1)
    first_month = month_start
    for _ in range(months - 1):
        first_month = (first_month - dt.timedelta(days=1)).replace(day=1)

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT date(ts, 'unixepoch', 'localtime') AS day, kind, "
            "COALESCE(SUM(input_tokens), 0) AS i, COALESCE(SUM(output_tokens), 0) AS o, "
            "COALESCE(SUM(cost_usd), 0) AS c, COALESCE(SUM(estimated_cost_usd), 0) AS e, "
            "SUM(cost_usd IS NULL) AS unpriced, COUNT(*) AS n "
            "FROM usage_events WHERE ts >= ? GROUP BY day, kind",
            (_local_midnight(first_month),),
        ).fetchall()

    daily: dict[str, dict[str, Any]] = {}
    monthly: dict[str, dict[str, Any]] = {}

    def bucket(store: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
        return store.setdefault(
            key,
            {
                "cost_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "requests": 0,
                "uncertain_requests": 0,
                "uncertain_estimate_usd": 0.0,
                "cost_unknown": False,
            },
        )

    for row in rows:
        day = row["day"]
        targets = [bucket(monthly, day[:7])]
        if day >= since_day.isoformat():
            targets.append(bucket(daily, day))
        for target in targets:
            target["requests"] += row["n"]
            if row["kind"] in ("response", "response_no_usage"):
                target["cost_usd"] += row["c"]
                target["input_tokens"] += row["i"]
                target["output_tokens"] += row["o"]
                if row["unpriced"]:
                    target["cost_unknown"] = True
            elif row["kind"] == "uncertain":
                target["uncertain_requests"] += row["n"]
                target["uncertain_estimate_usd"] += row["e"]

    empty = {
        "cost_usd": 0.0,
        "input_tokens": 0,
        "output_tokens": 0,
        "requests": 0,
        "uncertain_requests": 0,
        "uncertain_estimate_usd": 0.0,
        "cost_unknown": False,
    }
    day_list = []
    for offset in range(days):
        day = (since_day + dt.timedelta(days=offset)).isoformat()
        day_list.append({"day": day, **daily.get(day, empty)})
    month_list = []
    cursor = first_month
    for _ in range(months):
        key = cursor.isoformat()[:7]
        month_list.append({"month": key, **monthly.get(key, empty)})
        cursor = (cursor + dt.timedelta(days=32)).replace(day=1)

    return {
        "today": {"day": today.isoformat(), **daily.get(today.isoformat(), empty)},
        "this_month": {
            "month": month_start.isoformat()[:7],
            **monthly.get(month_start.isoformat()[:7], empty),
        },
        "daily": day_list,
        "monthly": month_list,
        "disclaimer": (
            "Estimates computed from token usage reported by OpenAI and the CLI pricing table. "
            "They are not OpenAI billing data, and the local spending ceiling is not a provider "
            "billing cap."
        ),
    }
