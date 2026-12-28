"""Read-only, household-scoped analytics for Rotina da Casa."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request


def period_bounds(
    *, day: str | None, month: str | None, timezone: str
) -> tuple[datetime, datetime, str, str]:
    """Return UTC half-open boundaries and local period labels."""
    if (day is None) == (month is None):
        raise ValueError("Informe somente day ou month")
    zone = ZoneInfo(timezone)
    if day is not None:
        start_date = date.fromisoformat(day)
        end_date = start_date + timedelta(days=1)
        return (
            datetime.combine(start_date, time.min, zone).astimezone(UTC),
            datetime.combine(end_date, time.min, zone).astimezone(UTC),
            "day",
            start_date.isoformat(),
        )
    year, month_number = (int(part) for part in month.split("-", 1))  # type: ignore[union-attr]
    start_date = date(year, month_number, 1)
    end_date = date(year + (month_number == 12), 1 if month_number == 12 else month_number + 1, 1)
    return (
        datetime.combine(start_date, time.min, zone).astimezone(UTC),
        datetime.combine(end_date, time.min, zone).astimezone(UTC),
        "month",
        f"{year:04d}-{month_number:02d}",
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def overlap_ms(
    start: datetime,
    end: datetime | None,
    window_start: datetime,
    window_end: datetime,
    as_of: datetime,
) -> int:
    start, window_start, window_end, as_of = (
        _aware(value) for value in (start, window_start, window_end, as_of)
    )  # type: ignore[misc]
    end = _aware(end)
    actual_end = min(end or as_of, as_of, window_end)
    actual_start = max(start, window_start)
    return max(0, int((actual_end - actual_start).total_seconds() * 1000))


def _split_work_by_day(
    start: datetime,
    end: datetime | None,
    window_start: datetime,
    window_end: datetime,
    as_of: datetime,
    zone: ZoneInfo,
):
    clipped_start = max(_aware(start), _aware(window_start))
    clipped_end = min(_aware(end) or _aware(as_of), _aware(as_of), _aware(window_end))
    cursor = clipped_start
    while cursor < clipped_end:
        local_date = cursor.astimezone(zone).date()
        next_midnight = datetime.combine(local_date + timedelta(days=1), time.min, zone).astimezone(
            UTC
        )
        piece_end = min(clipped_end, next_midnight)
        yield local_date.isoformat(), int((piece_end - cursor).total_seconds() * 1000)
        cursor = piece_end


def aggregate_analytics(
    *,
    executions: list[dict[str, Any]],
    intervals: list[dict[str, Any]],
    window_start: datetime,
    window_end: datetime,
    as_of: datetime,
    timezone: str,
    period_kind: str,
    period_label: str,
    recent_intervals: list[dict[str, Any]] | None = None,
    known_work_execution_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Aggregate domain records; all active time comes only from work intervals."""
    zone = ZoneInfo(timezone)
    live_executions = {row["_id"]: row for row in executions if row.get("status") != "cancelled"}
    grouped_intervals: dict[str, list[dict[str, Any]]] = defaultdict(list)
    detail_intervals: dict[str, list[dict[str, Any]]] = defaultdict(list)
    activity_totals: dict[str, dict[str, Any]] = {}
    daily: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    interruptions: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "durationMs": 0})
    pause_ms = gap_ms = away_ms = 0
    active_total = 0

    def activity_for(execution: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        task_id = execution.get("taskId")
        title = execution.get("title") or "Atividade sem nome"
        key = task_id or f"free:{title}"
        return key, {"taskId": task_id, "title": title, "icon": execution.get("icon") or "✨"}

    for segment in intervals:
        execution_id = segment.get("executionId")
        if execution_id and execution_id in live_executions:
            grouped_intervals[execution_id].append(segment)
        kind = segment.get("kind")
        start, end = segment.get("startAt"), segment.get("endAt")
        clipped = overlap_ms(start, end, window_start, window_end, as_of)
        if kind == "gap":
            gap_ms += clipped
        elif kind == "pause":
            pause_ms += clipped
        elif kind in {"interruption", "away"}:
            away_ms += clipped
            start_utc = _aware(start)
            if start_utc is not None and _aware(window_start) <= start_utc < _aware(window_end):
                reason = (segment.get("reason") or "Não informado").strip() or "Não informado"
                interruptions[reason]["count"] += 1
                interruptions[reason]["durationMs"] += clipped
        elif kind == "work" and execution_id in live_executions:
            execution = live_executions[execution_id]
            activity_key, metadata = activity_for(execution)
            if activity_key not in activity_totals:
                activity_totals[activity_key] = {**metadata, "activeMs": 0}
            for local_day, duration in _split_work_by_day(
                start, end, window_start, window_end, as_of, zone
            ):
                activity_totals[activity_key]["activeMs"] += duration
                daily[local_day][activity_key] += duration
                active_total += duration

    for segment in recent_intervals if recent_intervals is not None else intervals:
        execution_id = segment.get("executionId")
        if execution_id in live_executions:
            detail_intervals[execution_id].append(segment)

    # Legacy aggregate records have no interval detail. Attribute them to their completion date.
    for execution in live_executions.values():
        if execution.get("status") != "completed" or not execution.get("completedAt"):
            continue
        has_work = execution["_id"] in (known_work_execution_ids or set()) or any(
            item.get("kind") == "work" for item in grouped_intervals.get(execution["_id"], [])
        )
        if has_work:
            continue
        completed_at = _aware(execution["completedAt"])
        if not (_aware(window_start) <= completed_at < _aware(window_end)):
            continue
        duration = max(0, int(execution.get("activeMs") or 0))
        if not duration:
            continue
        activity_key, metadata = activity_for(execution)
        activity_totals.setdefault(activity_key, {**metadata, "activeMs": 0})["activeMs"] += (
            duration
        )
        daily[completed_at.astimezone(zone).date().isoformat()][activity_key] += duration
        active_total += duration

    completions = [
        row
        for row in live_executions.values()
        if row.get("status") == "completed"
        and row.get("completedAt")
        and _aware(window_start) <= _aware(row["completedAt"]) < _aware(window_end)
    ]
    completed_ids = {row["_id"] for row in completions}
    stairs_known = [
        row["stairs"]
        for row in completions
        if isinstance(row.get("stairs"), int) and row["stairs"] >= 0
    ]
    effort_values = [row["effort"] for row in completions if row.get("effort") in (1, 2, 3)]
    effort_counts = {str(level): effort_values.count(level) for level in (1, 2, 3)}

    # Compose a complete local-date series, preserving empty days in the month.
    first_day = _aware(window_start).astimezone(zone).date()
    last_day = (_aware(window_end) - timedelta(microseconds=1)).astimezone(zone).date()
    series = []
    cursor = first_day
    while cursor <= last_day:
        by_key = daily.get(cursor.isoformat(), {})
        by_activity = [
            {
                "taskId": activity_totals[key]["taskId"],
                "title": activity_totals[key]["title"],
                "activeMs": value,
            }
            for key, value in sorted(by_key.items(), key=lambda item: (-item[1], item[0]))
        ]
        series.append(
            {
                "date": cursor.isoformat(),
                "activeMs": sum(by_key.values()),
                "byActivity": by_activity,
            }
        )
        cursor += timedelta(days=1)

    recent = []
    for execution in sorted(
        completions, key=lambda row: (_aware(row["completedAt"]), row["_id"]), reverse=True
    )[:20]:
        segments = detail_intervals.get(execution["_id"], [])
        detail = {
            kind: sum(
                max(
                    0,
                    int(
                        (
                            (_aware(item.get("endAt")) or _aware(as_of)) - _aware(item["startAt"])
                        ).total_seconds()
                        * 1000
                    ),
                )
                for item in segments
                if item.get("kind") == kind
            )
            for kind in ("work", "pause", "interruption", "away")
        }
        has_work_segments = any(item.get("kind") == "work" for item in segments)
        segment_details = []
        for item in sorted(segments, key=lambda value: _aware(value["startAt"])):
            segment_start = _aware(item["startAt"])
            segment_end = _aware(item.get("endAt"))
            segment_details.append(
                {
                    "kind": item.get("kind"),
                    "startAt": segment_start.isoformat().replace("+00:00", "Z"),
                    "endAt": segment_end.isoformat().replace("+00:00", "Z")
                    if segment_end
                    else None,
                    "durationMs": max(
                        0,
                        int(
                            ((segment_end or _aware(as_of)) - segment_start).total_seconds() * 1000
                        ),
                    ),
                    "reason": item.get("reason"),
                    "otherExecutionId": item.get("otherExecutionId"),
                }
            )
        recent.append(
            {
                "id": execution["_id"],
                "taskId": execution.get("taskId"),
                "title": execution.get("title"),
                "icon": execution.get("icon"),
                "startedAt": _aware(execution["startedAt"]).isoformat().replace("+00:00", "Z")
                if execution.get("startedAt")
                else None,
                "completedAt": _aware(execution["completedAt"]).isoformat().replace("+00:00", "Z"),
                "activeMs": detail["work"]
                if has_work_segments
                else int(execution.get("activeMs") or 0),
                "pauseMs": detail["pause"],
                "awayMs": detail["interruption"] + detail["away"],
                "stairs": execution.get("stairs"),
                "effort": execution.get("effort"),
                "segments": segment_details,
            }
        )

    activities = sorted(
        activity_totals.values(), key=lambda item: (-item["activeMs"], item["title"].casefold())
    )
    return {
        "period": {
            "kind": period_kind,
            "value": period_label,
            "timezone": timezone,
            "startAt": _aware(window_start).isoformat().replace("+00:00", "Z"),
            "endAt": _aware(window_end).isoformat().replace("+00:00", "Z"),
        },
        "asOf": _aware(as_of).isoformat().replace("+00:00", "Z"),
        "activeMsTotal": active_total,
        "activeMsByActivity": activities,
        "dailySeries": series,
        "interruptionsByReason": [
            {"reason": reason, **values} for reason, values in sorted(interruptions.items())
        ],
        "separateTimeMs": {"pause": pause_ms, "away": away_ms, "gap": gap_ms},
        "stairs": {
            "total": sum(stairs_known),
            "knownCompletions": len(stairs_known),
            "unknownCompletions": len(completions) - len(stairs_known),
        },
        "effort": {
            "average": round(sum(effort_values) / len(effort_values), 2) if effort_values else None,
            "sampleCount": len(effort_values),
            "distribution": effort_counts,
        },
        "completionCount": len(completed_ids),
        "recentCompletions": recent,
    }


def create_analytics_router(current_user_dependency: Callable[..., Any]) -> APIRouter:
    """Create the authenticated analytics router; parent mounts it at /api/v1."""
    router = APIRouter()

    @router.get("/analytics")
    async def analytics(
        request: Request,
        day: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
        month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
        ctx: dict = Depends(current_user_dependency),  # noqa: B008
    ):
        timezone = ctx["user"].get("timezone", request.app.state.settings.app_timezone)
        try:
            start, end, kind, label = period_bounds(day=day, month=month, timezone=timezone)
        except (ValueError, TypeError) as exc:
            raise HTTPException(
                422,
                detail={"code": "invalid_period", "message": "Informe um único dia ou mês válido"},
            ) from exc
        current = datetime.now(UTC)
        as_of = current.replace(microsecond=(current.microsecond // 1000) * 1000)
        db = request.app.state.db
        h, user_id = ctx["householdId"], ctx["user"]["_id"]
        intervals = (
            await db.intervals.find(
                {
                    "householdId": h,
                    "userId": user_id,
                    "startAt": {"$lt": end},
                    "$or": [{"endAt": {"$gt": start}}, {"open": True}],
                }
            )
            .sort("startAt", 1)
            .to_list(None)
        )
        ids = {item.get("executionId") for item in intervals if item.get("executionId")}
        completion_rows = (
            await db.executions.find(
                {
                    "householdId": h,
                    "userId": user_id,
                    "status": "completed",
                    "completedAt": {"$gte": start, "$lt": end},
                },
                {"_id": 1, "completedAt": 1},
            )
            .sort("completedAt", -1)
            .to_list(None)
        )
        ids.update(item["_id"] for item in completion_rows)
        completion_ids = [item["_id"] for item in completion_rows]
        known_work_execution_ids = set()
        recent_intervals = []
        if completion_ids:
            work_rows = await db.intervals.find(
                {
                    "householdId": h,
                    "userId": user_id,
                    "executionId": {"$in": completion_ids},
                    "kind": "work",
                },
                {"executionId": 1},
            ).to_list(None)
            known_work_execution_ids = {row["executionId"] for row in work_rows}
            recent_ids = [row["_id"] for row in completion_rows[:20]]
            if recent_ids:
                recent_intervals = (
                    await db.intervals.find(
                        {"householdId": h, "userId": user_id, "executionId": {"$in": recent_ids}}
                    )
                    .sort("startAt", 1)
                    .to_list(None)
                )
        executions = (
            await db.executions.find(
                {
                    "_id": {"$in": list(ids)},
                    "householdId": h,
                    "userId": user_id,
                    "status": {"$ne": "cancelled"},
                }
            ).to_list(None)
            if ids
            else []
        )
        return aggregate_analytics(
            executions=executions,
            intervals=intervals,
            window_start=start,
            window_end=end,
            as_of=as_of,
            timezone=timezone,
            period_kind=kind,
            period_label=label,
            recent_intervals=recent_intervals,
            known_work_execution_ids=known_work_execution_ids,
        )

    return router
