"""Authenticated HTTP layer for importing and exporting browser v1 data."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from .import_export import (
    LegacyImportError,
    build_export_payload,
    confirmed_import_plan,
    preview_legacy_import,
)

IMPORT_NS = uuid.UUID("36f0fc49-5904-4d21-9a18-cb99cd90c67a")
PREVIEW_TTL = timedelta(days=1)
MAX_STAGED_RECORDS = 10_000


class PreviewRequest(BaseModel):
    sourceId: str = Field(min_length=1, max_length=128)
    payload: dict[str, Any]


class ConfirmRequest(BaseModel):
    confirmed: bool


async def ensure_import_indexes(db) -> None:
    """Indexes for batch staging and owner/source lookups; safe to call repeatedly."""
    await db.imports.create_index("expiresAt", expireAfterSeconds=0, name="ttl_import_batches")
    await db.import_staging.create_index(
        "expiresAt", expireAfterSeconds=0, name="ttl_import_staging"
    )
    await db.import_staging.create_index(
        [("householdId", 1), ("userId", 1), ("batchId", 1), ("position", 1)],
        name="import_staging_ordered",
    )
    await db.legacy_records.create_index(
        [("householdId", 1), ("userId", 1), ("sourceId", 1)],
        name="legacy_records_source",
    )
    await db.legacy_records.create_index(
        [("householdId", 1), ("userId", 1), ("sourceKey", 1)],
        unique=True,
        name="uq_legacy_record_source",
    )
    await db.legacy_history.create_index(
        [("householdId", 1), ("userId", 1), ("at", 1)], name="legacy_history_owner_date"
    )


def _stable_id(scope: str, source_key: str) -> str:
    return str(uuid.uuid5(IMPORT_NS, f"{scope}:{source_key}"))


def _date_from_ms(value: Any) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(int(value) / 1000, UTC)


def _as_effort(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed in (1, 2, 3) else None


def _batch_summary(preview: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": preview["version"],
        "sourceId": preview["sourceId"],
        "sourceDigest": preview["sourceDigest"],
        "timezone": preview["timezone"],
        "theme": preview["theme"],
        "counts": preview["counts"],
        "unresolvedLegacyIds": preview["unresolvedLegacyIds"],
        "openSessionsRequireReview": preview["openSessionsRequireReview"],
        "conflicts": preview["conflicts"],
    }


def _public_task_map(rows: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    return {
        row["legacyId"]: {"taskId": row["_id"], "frequency": row["frequency"]}
        for row in rows
        if isinstance(row.get("legacyId"), str)
    }


def _execution_document(
    record: dict[str, Any],
    *,
    household_id: str,
    user_id: str,
    task_by_id: dict[str, dict[str, Any]],
    old_session_ids: dict[str, str],
) -> dict[str, Any]:
    payload = record["payload"]
    old_status = payload.get("status")
    if old_status in {"cancelled", "canceled"}:
        status = "cancelled"
    elif old_status == "completed":
        status = "completed"
    else:
        raise LegacyImportError(
            "Só execuções concluídas ou canceladas podem ser importadas; "
            "sessões abertas precisam ser revisadas."
        )
    task_id = payload.get("taskId")
    task = task_by_id.get(task_id) if task_id else None
    started_at = _date_from_ms(payload.get("created"))
    if started_at is None:
        raise LegacyImportError("Uma execução antiga está sem data de início.")
    old_id = payload.get("id")
    parent_id = old_session_ids.get(str(payload["parentId"])) if payload.get("parentId") else None
    effort = _as_effort(payload.get("effort"))
    stairs = payload.get("stairs")
    if isinstance(stairs, bool) or not isinstance(stairs, int) or stairs < 0:
        stairs = None
    return {
        "_id": _stable_id(f"{household_id}:{user_id}", record["sourceKey"]),
        "householdId": household_id,
        "userId": user_id,
        "taskId": task_id if task else None,
        "legacyId": task.get("legacyId") if task else None,
        "title": str(payload.get("title") or "Atividade antiga")[:200],
        "icon": str(payload.get("icon") or "✨")[:16],
        "frequency": task.get("frequency") if task else None,
        "parentId": parent_id,
        "status": status,
        "foreground": False,
        "startedAt": started_at,
        "completedAt": _date_from_ms(payload.get("completedAt")),
        "cancelledAt": _date_from_ms(payload.get("completedAt")) if status == "cancelled" else None,
        "openSince": None,
        "activeMs": max(0, int(payload.get("carry") or 0)),
        "stairs": stairs,
        "effort": effort,
        "revision": 0,
        "schemaVersion": 1,
        "legacySourceId": record["sourceId"],
        "legacySourceKey": record["sourceKey"],
        "legacySourceDigest": record["sourceDigest"],
        "legacySessionId": str(old_id) if old_id is not None else None,
    }


def _interval_document(
    record: dict[str, Any], *, household_id: str, user_id: str, execution_id: str | None
) -> dict[str, Any]:
    payload = record["payload"]
    kind = record["kind"]
    if kind == "segment":
        start = _date_from_ms(payload.get("startMs"))
        end = _date_from_ms(payload.get("endMs"))
        interval_kind = "work"
    else:
        start = _date_from_ms(payload.get("atMs"))
        end = _date_from_ms(payload.get("resumedAtMs"))
        interval_kind = "interruption"
    if start is None or (end and end < start):
        raise LegacyImportError("Um trecho antigo tem horários inválidos.")
    return {
        "_id": _stable_id(f"{household_id}:{user_id}", record["sourceKey"]),
        "householdId": household_id,
        "userId": user_id,
        "executionId": execution_id,
        "kind": interval_kind,
        "startAt": start,
        "endAt": end,
        "durationMs": int((end - start).total_seconds() * 1000) if end else None,
        "open": False,
        "reason": str(payload.get("reason") or "")[:500] or None,
        "otherExecutionId": None,
        "legacyUnknownEnd": end is None,
        "legacySourceId": record["sourceId"],
        "legacySourceKey": record["sourceKey"],
        "schemaVersion": 1,
    }


async def _materialize_record(
    db,
    record: dict[str, Any],
    *,
    household_id: str,
    user_id: str,
    task_by_id: dict[str, dict[str, Any]],
    old_session_ids: dict[str, str],
    now: datetime,
    session,
) -> str | None:
    payload = record["payload"]
    target_id: str | None = None
    if record["kind"] == "checklist":
        task_id = payload.get("taskId")
        task = task_by_id.get(task_id) if task_id else None
        period = payload.get("periodStart")
        if not task or not isinstance(period, str) or payload.get("done") is not True:
            raise LegacyImportError(
                "Uma marca antiga não pode ser associada com segurança a uma tarefa ativa da casa."
            )
        target_id = task_id
        await db.checklist.update_one(
            {
                "householdId": household_id,
                "taskId": task_id,
                "frequency": task["frequency"],
                "periodStart": period,
            },
            {
                "$set": {
                    "done": True,
                    "updatedAt": now,
                    "updatedBy": user_id,
                    "importedSourceKey": record["sourceKey"],
                    "schemaVersion": 1,
                },
                "$setOnInsert": {
                    "_id": _stable_id(f"{household_id}:{user_id}", record["sourceKey"])
                },
                "$inc": {"revision": 1},
            },
            upsert=True,
            session=session,
        )
    elif record["kind"] == "execution":
        target_id = _stable_id(f"{household_id}:{user_id}", record["sourceKey"])
        document = _execution_document(
            record,
            household_id=household_id,
            user_id=user_id,
            task_by_id=task_by_id,
            old_session_ids=old_session_ids,
        )
        await db.executions.replace_one({"_id": target_id}, document, upsert=True, session=session)
    elif record["kind"] in {"segment", "interruption"}:
        execution_source_key = payload.get("executionSourceKey")
        if not execution_source_key:
            raise LegacyImportError("Trecho antigo sem referência à execução de origem.")
        execution_id = _stable_id(f"{household_id}:{user_id}", str(execution_source_key))
        exists = await db.executions.find_one(
            {"_id": execution_id, "householdId": household_id, "userId": user_id},
            {"_id": 1},
            session=session,
        )
        if not exists:
            raise LegacyImportError(
                "Uma execução referenciada não está disponível para importação."
            )
        target_id = execution_id
        interval = _interval_document(
            record,
            household_id=household_id,
            user_id=user_id,
            execution_id=execution_id,
        )
        await db.intervals.replace_one(
            {"_id": interval["_id"]}, interval, upsert=True, session=session
        )
    elif record["kind"] == "history":
        target_id = _stable_id(f"{household_id}:{user_id}", record["sourceKey"])
        at = _date_from_ms(payload.get("at"))
        duration = payload.get("ms")
        if (
            at is None
            or isinstance(duration, bool)
            or not isinstance(duration, int)
            or duration < 0
        ):
            raise LegacyImportError("Um agregado histórico antigo tem dados inválidos.")
        await db.legacy_history.replace_one(
            {"_id": target_id},
            {
                "_id": target_id,
                "householdId": household_id,
                "userId": user_id,
                "sessionId": payload.get("sessionId"),
                "at": at,
                "ms": duration,
                "sourceId": record["sourceId"],
                "sourceKey": record["sourceKey"],
                "schemaVersion": 1,
            },
            upsert=True,
            session=session,
        )
    else:
        raise LegacyImportError("Tipo de registro legado não suportado.")
    checkpoint_id = _stable_id(f"checkpoint:{household_id}:{user_id}", record["sourceKey"])
    await db.legacy_records.replace_one(
        {"_id": checkpoint_id},
        {
            "_id": checkpoint_id,
            "householdId": household_id,
            "userId": user_id,
            "sourceId": record["sourceId"],
            "sourceKey": record["sourceKey"],
            "recordDigest": record["recordDigest"],
            "sourceDigest": record["sourceDigest"],
            "kind": record["kind"],
            "targetId": target_id,
            "importedAt": now,
            "schemaVersion": 1,
        },
        upsert=True,
        session=session,
    )
    return target_id


def create_import_router(
    current_user_dependency: Callable, csrf_user_dependency: Callable
) -> APIRouter:
    router = APIRouter()

    @router.post("/imports/preview")
    async def preview_import(
        payload: PreviewRequest,
        request: Request,
        ctx: dict = Depends(csrf_user_dependency),  # noqa: B008
    ):
        db = request.app.state.db
        household_id, user_id = ctx["householdId"], ctx["user"]["_id"]
        tasks = await db.tasks.find(
            {"householdId": household_id, "active": True},
            {"_id": 1, "legacyId": 1, "frequency": 1},
        ).to_list(None)
        task_map = _public_task_map(tasks)
        prior = await db.legacy_records.find(
            {"householdId": household_id, "userId": user_id, "sourceId": payload.sourceId},
            {"sourceKey": 1, "recordDigest": 1},
        ).to_list(None)
        existing = {row["sourceKey"]: row["recordDigest"] for row in prior}
        try:
            preview = preview_legacy_import(
                payload.payload,
                source_id=payload.sourceId,
                household_id=household_id,
                user_id=user_id,
                task_map=task_map,
                existing_source_keys=existing,
            )
        except LegacyImportError as exc:
            raise HTTPException(
                422, detail={"code": "invalid_legacy_import", "message": str(exc)}
            ) from None
        plan = preview["plan"]
        if len(plan) > MAX_STAGED_RECORDS:
            raise HTTPException(
                413,
                detail={
                    "code": "import_too_large",
                    "message": (
                        f"A prévia excede o limite de {MAX_STAGED_RECORDS} "
                        "registros por importação."
                    ),
                },
            )
        batch_id = str(uuid.uuid4())
        now = datetime.now(UTC)
        batch = {
            "_id": batch_id,
            "householdId": household_id,
            "userId": user_id,
            "sourceId": preview["sourceId"],
            "sourceDigest": preview["sourceDigest"],
            "status": "staging",
            "summary": _batch_summary(preview),
            "recordCount": len(plan),
            "createdAt": now,
            "expiresAt": now + PREVIEW_TTL,
            "schemaVersion": 1,
        }
        await db.imports.insert_one(batch)
        try:
            if plan:
                await db.import_staging.insert_many(
                    [
                        {
                            "_id": f"{batch_id}:{index}",
                            "householdId": household_id,
                            "userId": user_id,
                            "batchId": batch_id,
                            "position": index,
                            "record": record,
                            "expiresAt": now + PREVIEW_TTL,
                        }
                        for index, record in enumerate(plan)
                    ],
                    ordered=True,
                )
            await db.imports.update_one(
                {"_id": batch_id, "householdId": household_id, "userId": user_id},
                {"$set": {"status": "preview", "readyAt": datetime.now(UTC)}},
            )
        except Exception:
            await db.import_staging.delete_many(
                {"batchId": batch_id, "householdId": household_id, "userId": user_id}
            )
            await db.imports.delete_one(
                {"_id": batch_id, "householdId": household_id, "userId": user_id}
            )
            raise
        return {"batchId": batch_id, **_batch_summary(preview)}

    @router.post("/imports/{batch_id}/confirm")
    async def confirm_import(
        batch_id: str,
        payload: ConfirmRequest,
        request: Request,
        ctx: dict = Depends(csrf_user_dependency),  # noqa: B008
    ):
        db = request.app.state.db
        household_id, user_id = ctx["householdId"], ctx["user"]["_id"]
        batch = await db.imports.find_one(
            {"_id": batch_id, "householdId": household_id, "userId": user_id}
        )
        if not batch:
            raise HTTPException(
                404, detail={"code": "import_not_found", "message": "Prévia não encontrada"}
            )
        if batch.get("status") == "confirmed":
            return batch.get("result", {"batchId": batch_id, "status": "confirmed"})
        if batch.get("status") != "preview" or batch.get("expiresAt") <= datetime.now(UTC):
            raise HTTPException(
                409,
                detail={
                    "code": "import_expired",
                    "message": "Prévia inválida ou expirada; gere outra.",
                },
            )
        if not payload.confirmed:
            raise HTTPException(
                422,
                detail={
                    "code": "confirmation_required",
                    "message": "Confirme a prévia antes de importar.",
                },
            )
        summary = batch["summary"]
        if summary.get("openSessionsRequireReview"):
            raise HTTPException(
                409,
                detail={
                    "code": "open_legacy_session",
                    "message": (
                        "A prévia tem cronômetros antigos abertos; revise-os "
                        "antes de ativar a importação."
                    ),
                },
            )
        staged = (
            await db.import_staging.find(
                {"batchId": batch_id, "householdId": household_id, "userId": user_id}
            )
            .sort("position", 1)
            .to_list(MAX_STAGED_RECORDS)
        )
        if len(staged) != batch.get("recordCount"):
            raise HTTPException(
                409,
                detail={
                    "code": "import_stage_incomplete",
                    "message": "A prévia está incompleta; gere outra.",
                },
            )
        plan = [row["record"] for row in staged]
        try:
            checked = confirmed_import_plan(
                {"plan": plan, "openSessionsRequireReview": []}, confirmed=True
            )
        except LegacyImportError as exc:
            raise HTTPException(
                422, detail={"code": "invalid_import_plan", "message": str(exc)}
            ) from None
        tasks = await db.tasks.find(
            {"householdId": household_id, "active": True},
            {"_id": 1, "legacyId": 1, "frequency": 1},
        ).to_list(None)
        task_by_id = {row["_id"]: row for row in tasks}
        old_session_ids = {
            str(row["record"]["payload"].get("id")): _stable_id(
                f"{household_id}:{user_id}", row["record"]["sourceKey"]
            )
            for row in staged
            if row["record"].get("kind") == "execution"
            and row["record"].get("payload", {}).get("id") is not None
        }
        ordered = sorted(
            checked,
            key=lambda item: {
                "execution": 0,
                "segment": 1,
                "interruption": 2,
                "checklist": 3,
                "history": 4,
            }.get(item["kind"], 99),
        )
        result = {"batchId": batch_id, "status": "confirmed", "recordCount": len(ordered)}
        command_now = datetime.now(UTC)
        try:
            async with request.app.state.client.start_session() as session:

                async def apply_batch(mongo_session):
                    current = await db.imports.find_one(
                        {"_id": batch_id, "householdId": household_id, "userId": user_id},
                        session=mongo_session,
                    )
                    if not current:
                        raise HTTPException(
                            404,
                            detail={"code": "import_not_found", "message": "Prévia não encontrada"},
                        )
                    if current.get("status") == "confirmed":
                        return current.get("result", result)
                    if current.get("status") != "preview":
                        raise HTTPException(
                            409,
                            detail={"code": "import_expired", "message": "Prévia não está pronta."},
                        )
                    imported_count = 0
                    for record in ordered:
                        checkpoint_id = _stable_id(
                            f"checkpoint:{household_id}:{user_id}", record["sourceKey"]
                        )
                        old = await db.legacy_records.find_one(
                            {"_id": checkpoint_id}, session=mongo_session
                        )
                        if old and old.get("recordDigest") == record.get("recordDigest"):
                            continue
                        await _materialize_record(
                            db,
                            record,
                            household_id=household_id,
                            user_id=user_id,
                            task_by_id=task_by_id,
                            old_session_ids=old_session_ids,
                            now=command_now,
                            session=mongo_session,
                        )
                        imported_count += 1
                    final_result = {**result, "importedCount": imported_count}
                    await db.imports.update_one(
                        {
                            "_id": batch_id,
                            "householdId": household_id,
                            "userId": user_id,
                            "status": "preview",
                        },
                        {
                            "$set": {
                                "status": "confirmed",
                                "confirmedAt": command_now,
                                "result": final_result,
                            }
                        },
                        session=mongo_session,
                    )
                    return final_result

                final = await session.with_transaction(apply_batch)
        except LegacyImportError as exc:
            raise HTTPException(
                422, detail={"code": "invalid_import_plan", "message": str(exc)}
            ) from None
        except DuplicateKeyError:
            # A retry raced with the transaction that confirmed this batch.
            final = await db.imports.find_one(
                {"_id": batch_id, "householdId": household_id, "userId": user_id},
                {"result": 1, "status": 1},
            )
            if not final or final.get("status") != "confirmed":
                raise HTTPException(
                    409,
                    detail={
                        "code": "import_conflict",
                        "message": "Importação em conflito; gere uma nova prévia.",
                    },
                ) from None
            final = final.get("result", result)
        await db.import_staging.delete_many(
            {"batchId": batch_id, "householdId": household_id, "userId": user_id}
        )
        return final

    @router.get("/export")
    async def export_data(
        request: Request,
        ctx: dict = Depends(current_user_dependency),  # noqa: B008
    ):
        db = request.app.state.db
        household_id, user_id = ctx["householdId"], ctx["user"]["_id"]
        task_rows = await db.tasks.find(
            {"householdId": household_id}, {"_id": 1, "legacyId": 1}
        ).to_list(None)
        task_by_id = {row["_id"]: row for row in task_rows}
        marks = await db.checklist.find({"householdId": household_id, "done": True}).to_list(None)
        done = {
            str(task_by_id[mark["taskId"]]["legacyId"]): mark["periodStart"]
            for mark in marks
            if mark.get("taskId") in task_by_id and task_by_id[mark["taskId"]].get("legacyId")
        }
        sessions = (
            await db.executions.find({"householdId": household_id, "userId": user_id})
            .sort("startedAt", 1)
            .to_list(None)
        )
        ids = [row["_id"] for row in sessions]
        intervals = (
            await db.intervals.find(
                {"householdId": household_id, "userId": user_id, "executionId": {"$in": ids}}
            )
            .sort("startAt", 1)
            .to_list(None)
            if ids
            else []
        )
        gaps = await db.intervals.find(
            {"householdId": household_id, "userId": user_id, "executionId": None}
        ).to_list(None)
        history = (
            await db.legacy_history.find({"householdId": household_id, "userId": user_id})
            .sort("at", 1)
            .to_list(None)
        )
        try:
            return build_export_payload(
                household_id=household_id,
                user_id=user_id,
                timezone=ctx["user"].get("timezone", request.app.state.settings.app_timezone),
                done=done,
                sessions=sessions,
                history=history,
                intervals=[*intervals, *gaps],
            )
        except LegacyImportError as exc:
            raise HTTPException(
                500, detail={"code": "export_failed", "message": str(exc)}
            ) from None

    return router
