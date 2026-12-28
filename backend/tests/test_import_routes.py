from datetime import UTC, datetime

import pytest

from backend.app.import_export import LegacyImportError
from backend.app.import_routes import (
    _batch_summary,
    _date_from_ms,
    _execution_document,
    _interval_document,
    _stable_id,
    create_import_router,
)


def test_stable_import_ids_are_repeatable_and_scope_separated():
    assert _stable_id("home:user", "src:execution:abc") == _stable_id(
        "home:user", "src:execution:abc"
    )
    assert _stable_id("home:user", "src:execution:abc") != _stable_id(
        "other-home:user", "src:execution:abc"
    )


def test_import_execution_and_work_interval_keep_utc_snapshot():
    started_ms = 1_798_000_000_000
    record = {
        "sourceId": "origin-1",
        "sourceDigest": "digest-1",
        "sourceKey": "origin-1:execution:one",
        "payload": {
            "id": "legacy-1",
            "created": started_ms,
            "completedAt": started_ms + 10_000,
            "status": "completed",
            "taskId": "task-stable",
            "title": "Tarefa antiga",
            "icon": "🧹",
            "carry": 1500,
            "stairs": 2,
            "effort": "2",
        },
    }
    execution = _execution_document(
        record,
        household_id="house",
        user_id="user",
        task_by_id={"task-stable": {"_id": "task-stable", "legacyId": "0-0", "frequency": "daily"}},
        old_session_ids={},
    )
    assert execution["status"] == "completed"
    assert execution["activeMs"] == 1500
    assert execution["startedAt"] == datetime.fromtimestamp(started_ms / 1000, UTC)
    interval = _interval_document(
        {
            "kind": "segment",
            "sourceId": "origin-1",
            "sourceKey": "origin-1:segment:one",
            "payload": {"startMs": started_ms, "endMs": started_ms + 10_000},
        },
        household_id="house",
        user_id="user",
        execution_id=execution["_id"],
    )
    assert interval["durationMs"] == 10_000
    assert interval["open"] is False


def test_ambiguous_open_execution_is_rejected_instead_of_activated():
    record = {
        "sourceId": "origin-1",
        "sourceDigest": "digest-1",
        "sourceKey": "origin-1:execution:open",
        "payload": {"created": 1_798_000_000_000, "status": "running"},
    }
    with pytest.raises(LegacyImportError, match="sessões abertas"):
        _execution_document(
            record,
            household_id="house",
            user_id="user",
            task_by_id={},
            old_session_ids={},
        )


def test_preview_response_excludes_raw_records_and_router_has_expected_routes():
    summary = _batch_summary(
        {
            "version": 1,
            "sourceId": "origin-1",
            "sourceDigest": "digest-1",
            "timezone": "America/Sao_Paulo",
            "theme": "claro",
            "counts": {"toImport": 0},
            "unresolvedLegacyIds": {},
            "openSessionsRequireReview": [],
            "conflicts": [],
            "records": [{"payload": {"secret": "not returned"}}],
            "plan": [{"payload": {"private": "not returned"}}],
        }
    )
    assert "records" not in summary and "plan" not in summary
    router = create_import_router(lambda: {}, lambda: {})
    paths = {route.path for route in router.routes}
    assert paths == {"/imports/preview", "/imports/{batch_id}/confirm", "/export"}


def test_milliseconds_to_utc_none():
    assert _date_from_ms(None) is None
