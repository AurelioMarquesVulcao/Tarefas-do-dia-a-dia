from datetime import UTC, datetime, timedelta

from backend.app.timer_domain import summarize_gap_segments


def test_gap_summary_tracks_active_paused_and_running_segments():
    start = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    as_of = start + timedelta(seconds=10)
    segments = [
        {
            "_id": "gap-1",
            "kind": "gap",
            "startAt": start,
            "endAt": start + timedelta(seconds=5),
            "durationMs": 5_000,
            "open": False,
        },
        {
            "_id": "pause-1",
            "kind": "gap_pause",
            "startAt": start + timedelta(seconds=5),
            "endAt": start + timedelta(seconds=8),
            "durationMs": 3_000,
            "open": False,
        },
        {
            "_id": "gap-2",
            "kind": "gap",
            "startAt": start + timedelta(seconds=8),
            "endAt": None,
            "durationMs": None,
            "open": True,
        },
    ]

    summary = summarize_gap_segments(segments, "gap-session", as_of)

    assert summary["id"] == "gap-session"
    assert summary["activeMs"] == 7_000
    assert summary["pausedMs"] == 3_000
    assert summary["elapsedMs"] == 10_000
    assert len(summary["segments"]) == 3
    assert summary["segments"][-1]["durationMs"] == 2_000
