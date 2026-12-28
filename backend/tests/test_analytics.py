from datetime import datetime

import pytest

from backend.app.analytics import aggregate_analytics, overlap_ms, period_bounds


def dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def test_sao_paulo_day_uses_local_midnight_and_half_open_boundaries():
    start, end, kind, label = period_bounds(
        day="2026-12-28", month=None, timezone="America/Sao_Paulo"
    )
    assert (start, end) == (dt("2026-12-28T03:00:00Z"), dt("2026-12-29T03:00:00Z"))
    assert (kind, label) == ("day", "2026-12-28")
    assert overlap_ms(end, end, start, end, end) == 0


def test_month_period_crosses_year_at_local_boundaries():
    start, end, kind, label = period_bounds(day=None, month="2026-12", timezone="America/Sao_Paulo")
    assert start == dt("2026-12-01T03:00:00Z")
    assert end == dt("2027-01-01T03:00:00Z")
    assert (kind, label) == ("month", "2026-12")


def test_analytics_splits_work_and_keeps_pause_away_and_gap_separate():
    start, end, kind, label = period_bounds(
        day="2026-12-28", month=None, timezone="America/Sao_Paulo"
    )
    as_of = dt("2026-12-29T03:30:00Z")
    executions = [
        {
            "_id": "a",
            "taskId": "task-1",
            "title": "Limpar",
            "icon": "🧽",
            "status": "completed",
            "startedAt": dt("2026-12-29T02:50:00Z"),
            "completedAt": dt("2026-12-29T02:59:00Z"),
            "activeMs": 300_000,
            "stairs": 2,
            "effort": 3,
        },
        {
            "_id": "b",
            "taskId": None,
            "title": "Jantar",
            "icon": "✨",
            "status": "completed",
            "startedAt": dt("2026-12-29T02:59:00Z"),
            "completedAt": dt("2026-12-29T02:59:30Z"),
            "activeMs": 30_000,
            "stairs": None,
            "effort": None,
        },
        {
            "_id": "cancelled",
            "taskId": "task-2",
            "title": "Cancelada",
            "status": "cancelled",
            "startedAt": dt("2026-12-29T02:55:00Z"),
            "completedAt": None,
            "activeMs": 300_000,
            "stairs": 50,
            "effort": 1,
        },
    ]
    intervals = [
        {
            "executionId": "a",
            "kind": "work",
            "startAt": dt("2026-12-29T02:50:00Z"),
            "endAt": dt("2026-12-29T02:55:00Z"),
        },
        {
            "executionId": "a",
            "kind": "pause",
            "startAt": dt("2026-12-29T02:55:00Z"),
            "endAt": dt("2026-12-29T02:57:00Z"),
        },
        {
            "executionId": "a",
            "kind": "interruption",
            "reason": "Jantar",
            "startAt": dt("2026-12-29T02:57:00Z"),
            "endAt": dt("2026-12-29T02:59:00Z"),
        },
        {
            "executionId": None,
            "kind": "gap",
            "startAt": dt("2026-12-29T03:20:00Z"),
            "endAt": None,
            "open": True,
        },
        {
            "executionId": "cancelled",
            "kind": "work",
            "startAt": dt("2026-12-29T02:55:00Z"),
            "endAt": dt("2026-12-29T03:00:00Z"),
        },
    ]
    result = aggregate_analytics(
        executions=executions,
        intervals=intervals,
        window_start=start,
        window_end=end,
        as_of=as_of,
        timezone="America/Sao_Paulo",
        period_kind=kind,
        period_label=label,
    )
    assert result["activeMsTotal"] == 330_000
    assert result["dailySeries"] == [
        {
            "date": "2026-12-28",
            "activeMs": 330_000,
            "byActivity": [
                {"taskId": "task-1", "title": "Limpar", "activeMs": 300_000},
                {"taskId": None, "title": "Jantar", "activeMs": 30_000},
            ],
        }
    ]
    assert result["separateTimeMs"] == {"pause": 120_000, "away": 120_000, "gap": 0}
    assert result["interruptionsByReason"] == [
        {"reason": "Jantar", "count": 1, "durationMs": 120_000}
    ]
    assert result["completionCount"] == 2
    assert result["stairs"] == {"total": 2, "knownCompletions": 1, "unknownCompletions": 1}
    assert result["effort"] == {
        "average": 3.0,
        "sampleCount": 1,
        "distribution": {"1": 0, "2": 0, "3": 1},
    }
    first = result["recentCompletions"][0]
    assert first["title"] == "Jantar" and first["activeMs"] == 30_000
    earlier = result["recentCompletions"][1]
    assert earlier["title"] == "Limpar"
    assert (earlier["activeMs"], earlier["pauseMs"], earlier["awayMs"]) == (
        300_000,
        120_000,
        120_000,
    )
    assert [segment["kind"] for segment in earlier["segments"]] == [
        "work",
        "pause",
        "interruption",
    ]


def test_analytics_requires_exactly_one_period():
    with pytest.raises(ValueError):
        period_bounds(day=None, month=None, timezone="America/Sao_Paulo")
    with pytest.raises(ValueError):
        period_bounds(day="2026-12-28", month="2026-12", timezone="America/Sao_Paulo")
