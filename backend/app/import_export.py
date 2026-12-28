"""Pure validation and planning helpers for the browser's legacy v1 state.

This module intentionally performs no database writes. Route/CLI callers must
show the preview and require explicit confirmation before applying its plan.
Every generated row carries household/user scope and a deterministic source key
so a caller can use unique indexes for resumable imports.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_PAYLOAD_BYTES = 25 * 1024 * 1024
MAX_SESSIONS = 100_000
MAX_HISTORY = 250_000
MAX_SEGMENTS_PER_SESSION = 20_000
MAX_INTERRUPTS_PER_SESSION = 10_000


class LegacyImportError(ValueError):
    """A user-facing, non-secret error for invalid legacy export data."""


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise LegacyImportError("O arquivo contém um valor que não é JSON válido.") from exc


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _scope_id(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise LegacyImportError(f"{name} inválido.")
    return value


def _timestamp_ms(value: Any, field: str, *, allow_none: bool = False) -> int | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LegacyImportError(f"O campo {field} precisa ser um timestamp Unix em milissegundos.")
    if not math.isfinite(value) or value < 0 or value > 8_640_000_000_000_000:
        raise LegacyImportError(f"O campo {field} está fora do intervalo permitido.")
    return int(value)


def _object(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise LegacyImportError(f"O campo {field} precisa ser um objeto JSON.")
    return value


def _array(value: Any, field: str, maximum: int) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise LegacyImportError(f"O campo {field} precisa ser uma lista de até {maximum} itens.")
    return value


def validate_legacy_payload(payload: Any) -> dict[str, Any]:
    """Validate the v1 export shape and return a detached JSON-safe object."""
    if not isinstance(payload, Mapping):
        raise LegacyImportError("O arquivo precisa ser um objeto JSON.")
    if payload.get("version") != 1:
        raise LegacyImportError("Versão do arquivo legado não suportada; esperado version=1.")
    state = _object(payload.get("state"), "state")
    timezone = payload.get("timezone", "America/Sao_Paulo")
    if not isinstance(timezone, str) or not 1 <= len(timezone) <= 100:
        raise LegacyImportError("Fuso horário inválido.")
    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise LegacyImportError("Fuso horário desconhecido.") from exc
    done = state.get("done", {})
    _object(done, "state.done")
    sessions = _array(state.get("sessions"), "state.sessions", MAX_SESSIONS)
    history = _array(state.get("history"), "state.history", MAX_HISTORY)
    for pos, raw in enumerate(sessions):
        session = _object(raw, f"state.sessions[{pos}]")
        _timestamp_ms(session.get("created"), f"sessions[{pos}].created")
        _timestamp_ms(session.get("completedAt"), f"sessions[{pos}].completedAt", allow_none=True)
        _timestamp_ms(session.get("runningSince"), f"sessions[{pos}].runningSince", allow_none=True)
        _array(session.get("segments"), f"sessions[{pos}].segments", MAX_SEGMENTS_PER_SESSION)
        _array(
            session.get("interruptions"),
            f"sessions[{pos}].interruptions",
            MAX_INTERRUPTS_PER_SESSION,
        )
        if session.get("stairs") is not None and (
            isinstance(session["stairs"], bool)
            or not isinstance(session["stairs"], int)
            or session["stairs"] < 0
        ):
            raise LegacyImportError(f"sessions[{pos}].stairs precisa ser inteiro não negativo.")
        if session.get("effort") not in (None, "", 1, 2, 3, "1", "2", "3"):
            raise LegacyImportError(f"sessions[{pos}].effort inválido.")
    for pos, raw in enumerate(history):
        row = _object(raw, f"state.history[{pos}]")
        _timestamp_ms(row.get("at"), f"history[{pos}].at")
        duration = row.get("ms")
        if isinstance(duration, bool) or not isinstance(duration, int) or duration < 0:
            raise LegacyImportError(f"history[{pos}].ms precisa ser inteiro não negativo.")
    result = json.loads(_canonical(payload))
    encoded = _canonical(result)
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise LegacyImportError("O arquivo excede o limite de 25 MiB.")
    return result


def _source_key(source_id: str, kind: str, explicit_id: Any, record: Any, occurrence: int) -> str:
    if isinstance(explicit_id, (str, int)) and not isinstance(explicit_id, bool):
        identity = {"id": str(explicit_id)}
    else:
        identity = {"record": record, "occurrence": occurrence}
    return f"{source_id}:{kind}:{_digest(identity)}"


def _task_reference(
    legacy_id: Any, task_map: Mapping[str, Mapping[str, Any]]
) -> tuple[str | None, str | None]:
    if legacy_id is None:
        return None, None
    if not isinstance(legacy_id, str):
        return None, str(legacy_id)
    task = task_map.get(legacy_id)
    return (str(task["taskId"]), None) if task and task.get("taskId") else (None, legacy_id)


def preview_legacy_import(
    payload: Any,
    *,
    source_id: str,
    household_id: str,
    user_id: str,
    task_map: Mapping[str, Mapping[str, Any]],
    existing_source_keys: Mapping[str, str] | set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Return a stable preview and upsertable rows without writing to MongoDB.

    ``task_map`` maps legacy IDs to ``{"taskId": ..., "frequency": ...}``.
    ``existing_source_keys`` should be read under the authenticated user's
    household scope by the route. The returned rows are always scope-stamped.
    """
    source_id = _scope_id(source_id, "sourceId")
    household_id = _scope_id(household_id, "householdId")
    user_id = _scope_id(user_id, "userId")
    data = validate_legacy_payload(payload)
    state = data["state"]
    digest = _digest({"version": 1, "timezone": data.get("timezone"), "state": state})
    records: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    unresolved_tasks: Counter[str] = Counter()
    open_sessions: list[str] = []
    duplicate_counts: Counter[str] = Counter()

    def append_record(kind: str, value: Mapping[str, Any], explicit_id: Any = None) -> str:
        occurrence = duplicate_counts[kind + ":" + _digest(value)]
        duplicate_counts[kind + ":" + _digest(value)] += 1
        key = _source_key(source_id, kind, explicit_id, value, occurrence)
        records.append(
            {
                "householdId": household_id,
                "userId": user_id,
                "sourceId": source_id,
                "sourceDigest": digest,
                "sourceKey": key,
                "recordDigest": _digest({"kind": kind, "payload": dict(value)}),
                "kind": kind,
                "payload": dict(value),
            }
        )
        return key

    done = state.get("done", {})
    for legacy_id, period in sorted(done.items(), key=lambda item: str(item[0])):
        if not isinstance(period, str):
            conflicts.append(
                {"kind": "checklist", "legacyId": str(legacy_id), "reason": "invalid_period"}
            )
            continue
        try:
            parsed_period = date.fromisoformat(period)
        except ValueError:
            conflicts.append(
                {"kind": "checklist", "legacyId": str(legacy_id), "reason": "invalid_period"}
            )
            continue
        task_id, missing = _task_reference(legacy_id, task_map)
        if missing:
            unresolved_tasks[missing] += 1
        elif task_map[legacy_id].get("frequency") == "weekly" and parsed_period.weekday() != 0:
            conflicts.append(
                {"kind": "checklist", "legacyId": str(legacy_id), "reason": "week_not_monday"}
            )
            continue
        mark = {
            "legacyId": str(legacy_id),
            "taskId": task_id,
            "periodStart": str(period),
            "done": True,
        }
        append_record("checklist", mark, f"{legacy_id}:{period}")

    sessions = state.get("sessions", [])
    for pos, raw in enumerate(sessions):
        legacy = dict(raw)
        old_id = legacy.get("id")
        source_key = append_record("execution", legacy, old_id)
        execution_record = records[-1]
        task_id, missing = _task_reference(legacy.get("taskId"), task_map)
        if missing:
            unresolved_tasks[missing] += 1
        if legacy.get("status") in {"running", "paused", "suspended"} or legacy.get("runningSince"):
            open_sessions.append(str(old_id or pos))
        for seg_pos, segment in enumerate(legacy.get("segments", [])):
            if not isinstance(segment, Mapping):
                conflicts.append(
                    {
                        "kind": "segment",
                        "sessionId": str(old_id or pos),
                        "index": seg_pos,
                        "reason": "invalid_segment",
                    }
                )
                continue
            start = _timestamp_ms(segment.get("start"), "segments.start")
            end = _timestamp_ms(segment.get("end"), "segments.end", allow_none=True)
            if end is not None and end < start:
                conflicts.append(
                    {
                        "kind": "segment",
                        "sessionId": str(old_id or pos),
                        "index": seg_pos,
                        "reason": "end_before_start",
                    }
                )
                continue
            append_record(
                "segment",
                {
                    "executionSourceKey": source_key,
                    "taskId": task_id,
                    "startMs": start,
                    "endMs": end,
                },
                f"{old_id or pos}:segment:{seg_pos}",
            )
        for int_pos, interruption in enumerate(legacy.get("interruptions", [])):
            if not isinstance(interruption, Mapping):
                conflicts.append(
                    {
                        "kind": "interruption",
                        "sessionId": str(old_id or pos),
                        "index": int_pos,
                        "reason": "invalid_interruption",
                    }
                )
                continue
            at = _timestamp_ms(interruption.get("at"), "interruptions.at")
            resumed = _timestamp_ms(
                interruption.get("resumedAt"), "interruptions.resumedAt", allow_none=True
            )
            if resumed is not None and resumed < at:
                conflicts.append(
                    {
                        "kind": "interruption",
                        "sessionId": str(old_id or pos),
                        "index": int_pos,
                        "reason": "resume_before_interrupt",
                    }
                )
                continue
            append_record(
                "interruption",
                {
                    "executionSourceKey": source_key,
                    "atMs": at,
                    "resumedAtMs": resumed,
                    "reason": str(interruption.get("reason", ""))[:500],
                },
                f"{old_id or pos}:interruption:{int_pos}",
            )
        legacy["taskId"] = task_id
        legacy["unresolvedLegacyId"] = missing
        # Replace the unnormalized execution payload with a safe mapped snapshot.
        execution_record["payload"] = legacy

    known_session_ids = {str(item.get("id")) for item in sessions if item.get("id") is not None}
    for pos, raw in enumerate(state.get("history", [])):
        row = dict(raw)
        session_id = row.get("sessionId")
        if session_id is not None and str(session_id) in known_session_ids:
            conflicts.append(
                {
                    "kind": "history",
                    "sessionId": str(session_id),
                    "reason": "already_covered_by_execution",
                }
            )
            continue
        append_record("history", row, session_id if session_id is not None else f"position:{pos}")

    existing = (
        dict(existing_source_keys)
        if isinstance(existing_source_keys, Mapping)
        else {key: None for key in existing_source_keys}
    )
    duplicate_keys = Counter(item["sourceKey"] for item in records)
    duplicated = {key for key, count in duplicate_keys.items() if count > 1}
    for source_key in duplicated:
        conflicts.append(
            {
                "kind": "source_record",
                "sourceKey": source_key,
                "reason": "duplicate_source_id",
                "count": duplicate_keys[source_key],
            }
        )
    to_insert = [
        item
        for item in records
        if item["sourceKey"] not in duplicated
        and (
            item["sourceKey"] not in existing or existing[item["sourceKey"]] != item["recordDigest"]
        )
    ]
    already_imported = sum(
        1
        for item in records
        if item["sourceKey"] not in duplicated
        and item["sourceKey"] in existing
        and existing[item["sourceKey"]] == item["recordDigest"]
    )
    return {
        "version": 1,
        "sourceId": source_id,
        "sourceDigest": digest,
        "timezone": data.get("timezone", "America/Sao_Paulo"),
        "theme": data.get("theme") if data.get("theme") in {"claro", "escuro"} else None,
        "counts": {
            "checklist": sum(item["kind"] == "checklist" for item in records),
            "executions": sum(item["kind"] == "execution" for item in records),
            "segments": sum(item["kind"] == "segment" for item in records),
            "interruptions": sum(item["kind"] == "interruption" for item in records),
            "history": sum(item["kind"] == "history" for item in records),
            "alreadyImported": already_imported,
            "toImport": len(to_insert),
        },
        "unresolvedLegacyIds": dict(unresolved_tasks),
        "openSessionsRequireReview": open_sessions,
        "conflicts": conflicts,
        "records": records,
        "plan": to_insert,
    }


def confirmed_import_plan(
    preview: Mapping[str, Any], *, confirmed: bool, allow_open_sessions: bool = False
) -> list[dict[str, Any]]:
    """Return the prepared write batch only after explicit user confirmation."""
    if not confirmed:
        raise LegacyImportError("A importação precisa ser confirmada após a prévia.")
    if preview.get("openSessionsRequireReview") and not allow_open_sessions:
        raise LegacyImportError(
            "A prévia contém cronômetros abertos; revise-os e aprove separadamente."
        )
    plan = preview.get("plan")
    if not isinstance(plan, list):
        raise LegacyImportError("Prévia de importação inválida ou expirada.")
    return [dict(row) for row in plan]


def _epoch_ms(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise LegacyImportError(f"{field} precisa incluir fuso horário.")
        return int(value.timestamp() * 1000)
    return _timestamp_ms(value, field)


def _legacy_session(
    item: Mapping[str, Any], intervals: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    execution_id = str(item.get("_id", item.get("id", "")))
    relevant = [segment for segment in intervals if segment.get("executionId") == execution_id]
    work = [segment for segment in relevant if segment.get("kind") == "work"]
    closed_work = [
        segment for segment in work if segment.get("endAt", segment.get("end")) is not None
    ]
    interruptions = [segment for segment in relevant if segment.get("kind") == "interruption"]
    return {
        "id": execution_id,
        "taskId": item.get("legacyId"),
        "title": item.get("title", ""),
        "icon": item.get("icon", "✨"),
        "created": _epoch_ms(item.get("startedAt", item.get("created")), "startedAt"),
        "segments": [
            {
                "start": _epoch_ms(
                    segment.get("startAt", segment.get("start")), "interval.startAt"
                ),
                "end": _epoch_ms(segment.get("endAt", segment.get("end")), "interval.endAt"),
            }
            for segment in closed_work
        ],
        "runningSince": (
            _epoch_ms(item.get("openSince"), "openSince")
            if item.get("status") == "running"
            else None
        ),
        "carry": 0 if closed_work else int(item.get("activeMs", item.get("carry", 0)) or 0),
        "status": item.get("status", "unknown"),
        "completedAt": _epoch_ms(item.get("completedAt"), "completedAt"),
        "parentId": item.get("parentId"),
        "stairs": item.get("stairs"),
        "effort": item.get("effort"),
        "interruptions": [
            {
                "at": _epoch_ms(segment.get("startAt"), "interruption.startAt"),
                "resumedAt": _epoch_ms(segment.get("endAt"), "interruption.endAt"),
                "reason": segment.get("reason", ""),
            }
            for segment in interruptions
        ],
    }


def build_export_payload(
    *,
    household_id: str,
    user_id: str,
    timezone: str,
    done: Mapping[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    history: Sequence[Mapping[str, Any]],
    intervals: Sequence[Mapping[str, Any]] = (),
    theme: str | None = None,
    exported_at: datetime | None = None,
) -> dict[str, Any]:
    """Build a v1 browser-compatible export after caller scoped the DB reads.

    Raw database documents must contain the exact requested householdId and
    userId. A mismatch raises rather than silently leaking another owner's data.
    """
    household_id = _scope_id(household_id, "householdId")
    user_id = _scope_id(user_id, "userId")

    def scoped(items: Sequence[Mapping[str, Any]], label: str) -> list[Mapping[str, Any]]:
        output = []
        for item in items:
            if item.get("householdId") != household_id or item.get("userId") != user_id:
                raise LegacyImportError(f"Registro fora do escopo autorizado em {label}.")
            output.append(item)
        return output

    scoped_sessions = scoped(sessions, "sessions")
    scoped_history = scoped(history, "history")
    scoped_intervals = scoped(intervals, "intervals")
    gap_rows = [item for item in scoped_intervals if item.get("kind") == "gap"]
    active_gap = next((item for item in gap_rows if item.get("open") is True), None)
    closed_gaps = sorted(
        (item for item in gap_rows if item.get("endAt") is not None),
        key=lambda item: item.get("endAt"),
    )
    last_gap = closed_gaps[-1] if closed_gaps else None

    now = exported_at or datetime.now(UTC)
    if now.tzinfo is None:
        raise LegacyImportError("exportedAt precisa incluir fuso horário.")
    payload = {
        "version": 1,
        "exportedAt": now.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "timezone": timezone,
        "theme": theme if theme in {"claro", "escuro"} else None,
        "state": {
            "done": dict(done),
            "sessions": [_legacy_session(item, scoped_intervals) for item in scoped_sessions],
            "history": [
                {
                    "sessionId": item.get("sessionId"),
                    "at": _epoch_ms(item.get("at"), "history.at"),
                    "ms": int(item.get("ms", 0)),
                }
                for item in scoped_history
            ],
            "activeId": next(
                (
                    str(item.get("_id"))
                    for item in scoped_sessions
                    if item.get("status") in {"running", "paused"}
                ),
                None,
            ),
            "timer": None,
            "gap": (
                {
                    "elapsed": 0,
                    "running": True,
                    "started": _epoch_ms(active_gap.get("startAt"), "gap.startAt"),
                }
                if active_gap
                else None
            ),
            "lastGap": last_gap.get("durationMs") if last_gap else None,
        },
    }
    # Ensure the projection is JSON serializable and round-trip stable.
    return json.loads(_canonical(payload))
