from datetime import UTC, datetime

import pytest

from backend.app.import_export import (
    LegacyImportError,
    build_export_payload,
    confirmed_import_plan,
    preview_legacy_import,
    validate_legacy_payload,
)

HOUSE = "house-a"
USER = "user-a"
TASK_MAP = {"0-0": {"taskId": "task-stable-1", "frequency": "daily"}}


def sample_payload():
    return {
        "version": 1,
        "exportedAt": "2026-12-28T12:00:00Z",
        "timezone": "America/Sao_Paulo",
        "theme": "claro",
        "state": {
            "done": {"0-0": "2026-12-28"},
            "sessions": [
                {
                    "id": "legacy-session-1",
                    "taskId": "0-0",
                    "title": "Tarefa de teste",
                    "icon": "✅",
                    "created": 1_798_000_000_000,
                    "completedAt": 1_798_000_060_000,
                    "status": "completed",
                    "segments": [{"start": 1_798_000_000_000, "end": 1_798_000_060_000}],
                    "interruptions": [],
                    "stairs": 2,
                    "effort": "2",
                    "parentId": None,
                }
            ],
            "history": [{"sessionId": "legacy-session-1", "at": 1_798_000_060_000, "ms": 60_000}],
            "activeId": None,
            "timer": None,
            "gap": None,
            "lastGap": None,
        },
    }


def test_preview_is_deterministic_ignores_exported_at_and_requires_confirmation():
    first = preview_legacy_import(
        sample_payload(),
        source_id="browser-source-1",
        household_id=HOUSE,
        user_id=USER,
        task_map=TASK_MAP,
    )
    other = sample_payload()
    other["exportedAt"] = "2026-12-29T12:00:00Z"
    second = preview_legacy_import(
        other,
        source_id="browser-source-1",
        household_id=HOUSE,
        user_id=USER,
        task_map=TASK_MAP,
    )
    assert first["sourceDigest"] == second["sourceDigest"]
    assert first["counts"]["executions"] == 1
    assert first["counts"]["segments"] == 1
    assert first["conflicts"][0]["reason"] == "already_covered_by_execution"
    with pytest.raises(LegacyImportError, match="confirmada"):
        confirmed_import_plan(first, confirmed=False)
    assert confirmed_import_plan(first, confirmed=True) == first["plan"]
    assert all(row["householdId"] == HOUSE and row["userId"] == USER for row in first["plan"])


def test_reimport_is_noop_but_changed_record_with_stable_id_is_planned_as_update():
    payload = sample_payload()
    preview = preview_legacy_import(
        payload,
        source_id="browser-source-1",
        household_id=HOUSE,
        user_id=USER,
        task_map=TASK_MAP,
    )
    persisted = {row["sourceKey"]: row["recordDigest"] for row in preview["records"]}
    rerun = preview_legacy_import(
        payload,
        source_id="browser-source-1",
        household_id=HOUSE,
        user_id=USER,
        task_map=TASK_MAP,
        existing_source_keys=persisted,
    )
    assert rerun["plan"] == []
    payload["state"]["sessions"][0]["stairs"] = 3
    changed = preview_legacy_import(
        payload,
        source_id="browser-source-1",
        household_id=HOUSE,
        user_id=USER,
        task_map=TASK_MAP,
        existing_source_keys=persisted,
    )
    assert any(row["kind"] == "execution" for row in changed["plan"])


def test_open_legacy_session_is_flagged_not_implicitly_activated():
    payload = sample_payload()
    row = payload["state"]["sessions"][0]
    row.update(status="running", runningSince=1_798_000_000_000)
    preview = preview_legacy_import(
        payload,
        source_id="browser-source-1",
        household_id=HOUSE,
        user_id=USER,
        task_map=TASK_MAP,
    )
    assert preview["openSessionsRequireReview"] == ["legacy-session-1"]
    with pytest.raises(LegacyImportError, match="cronômetros abertos"):
        confirmed_import_plan(preview, confirmed=True)


def test_export_is_scoped_and_round_trips_browser_v1_shape():
    started = datetime(2026, 12, 28, 12, tzinfo=UTC)
    session = {
        "_id": "stable-id",
        "householdId": HOUSE,
        "userId": USER,
        "legacyId": "0-0",
        "title": "Tarefa",
        "icon": "✅",
        "startedAt": started,
        "completedAt": started,
        "status": "completed",
        "stairs": 1,
        "effort": 1,
    }
    interval = {
        "_id": "seg-1",
        "householdId": HOUSE,
        "userId": USER,
        "executionId": "stable-id",
        "kind": "work",
        "startAt": started,
        "endAt": started,
    }
    result = build_export_payload(
        household_id=HOUSE,
        user_id=USER,
        timezone="America/Sao_Paulo",
        done={"0-0": "2026-12-28"},
        sessions=[session],
        history=[],
        intervals=[interval],
        exported_at=started,
    )
    validated = validate_legacy_payload(result)
    assert validated["state"]["sessions"][0]["taskId"] == "0-0"
    assert validated["state"]["sessions"][0]["segments"][0]["start"] == int(
        started.timestamp() * 1000
    )
    foreign = {**session, "householdId": "another-house"}
    with pytest.raises(LegacyImportError, match="fora do escopo"):
        build_export_payload(
            household_id=HOUSE,
            user_id=USER,
            timezone="America/Sao_Paulo",
            done={},
            sessions=[foreign],
            history=[],
        )
