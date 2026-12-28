from __future__ import annotations

from datetime import datetime


def duration_ms(start: datetime, end: datetime) -> int:
    return max(0, int((end - start).total_seconds() * 1000))


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def summarize_gap_segments(segments: list[dict], session_id: str, as_of: datetime) -> dict:
    active_ms = 0
    paused_ms = 0
    public_segments = []
    for segment in segments:
        amount = segment.get("durationMs")
        if amount is None and segment.get("open"):
            amount = duration_ms(segment["startAt"], as_of)
        amount = amount or 0
        if segment["kind"] == "gap":
            active_ms += amount
        elif segment["kind"] == "gap_pause":
            paused_ms += amount
        public_segments.append(
            {
                "id": segment["_id"],
                "kind": segment["kind"],
                "startAt": iso(segment["startAt"]),
                "endAt": iso(segment["endAt"]) if segment.get("endAt") else None,
                "durationMs": amount,
                "open": bool(segment.get("open")),
            }
        )
    return {
        "id": session_id,
        "activeMs": active_ms,
        "pausedMs": paused_ms,
        "elapsedMs": active_ms + paused_ms,
        "segments": public_segments,
        "serverNow": iso(as_of),
    }
