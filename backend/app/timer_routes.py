from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from .schemas import InterruptRequest, TimerRevisionRequest
from .timer_domain import duration_ms, iso, summarize_gap_segments

router = APIRouter(prefix="/api/v1")

# Imported here after the router exists so main.py can include it without an
# import cycle. main imports this module only after its shared helpers exist.
from .main import conflict, csrf_user, run_command  # noqa: E402


async def close_interval(db, interval: dict, now: datetime, session) -> int:
    elapsed = duration_ms(interval["startAt"], now)
    result = await db.intervals.update_one(
        {"_id": interval["_id"], "open": True},
        {"$set": {"endAt": now, "durationMs": elapsed, "open": False}},
        session=session,
    )
    if not result.modified_count:
        raise conflict("O trecho do cronômetro mudou; recarregue o estado")
    return elapsed


async def open_interval(
    db,
    *,
    household_id: str,
    user_id: str,
    execution_id: str | None,
    kind: str,
    now: datetime,
    session,
    other_execution_id: str | None = None,
    reason: str | None = None,
    gap_session_id: str | None = None,
) -> str:
    interval_id = str(uuid.uuid4())
    await db.intervals.insert_one(
        {
            "_id": interval_id,
            "householdId": household_id,
            "userId": user_id,
            "executionId": execution_id,
            "kind": kind,
            "startAt": now,
            "endAt": None,
            "durationMs": None,
            "open": True,
            "otherExecutionId": other_execution_id,
            "reason": reason,
            "gapSessionId": gap_session_id,
            "schemaVersion": 1,
        },
        session=session,
    )
    return interval_id


async def gap_summary(
    db, household_id: str, user_id: str, session_id: str, as_of: datetime, session=None
):
    query = {
        "householdId": household_id,
        "userId": user_id,
        "executionId": None,
        "gapSessionId": session_id,
    }
    segments = await db.intervals.find(query, session=session).sort("startAt", 1).to_list(None)
    return summarize_gap_segments(segments, session_id, as_of)


@router.post("/executions/{execution_id}/interrupt")
async def interrupt_execution(
    execution_id: str,
    payload: InterruptRequest,
    request: Request,
    ctx: Annotated[dict, Depends(csrf_user)],
    key: Annotated[str, Header(alias="Idempotency-Key")],
):
    db = request.app.state.db
    household_id, user_id = ctx["householdId"], ctx["user"]["_id"]
    task = None
    if payload.taskId:
        task = await db.tasks.find_one(
            {"_id": payload.taskId, "householdId": household_id, "active": True}
        )
        if not task:
            raise HTTPException(
                404, detail={"code": "task_not_found", "message": "Tarefa não encontrada"}
            )

    target_id = str(uuid.uuid4())
    work_id = str(uuid.uuid4())
    title = task["title"] if task else payload.customTitle
    icon = task["icon"] if task else "✨"
    frequency = task.get("frequency") if task else None
    reason = payload.reason or title
    body = {"action": "interrupt", "executionId": execution_id, **payload.model_dump()}

    async def operation(session, now):
        state_query = {"householdId": household_id, "userId": user_id}
        state = await db.timer_state.find_one(state_query, session=session)
        if (
            not state
            or state.get("revision", 0) != payload.expectedRevision
            or state.get("foregroundId") != execution_id
        ):
            raise conflict("O cronômetro mudou em outro dispositivo; recarregue")
        current = await db.executions.find_one(
            {
                "_id": execution_id,
                "householdId": household_id,
                "userId": user_id,
                "foreground": True,
                "status": {"$in": ["running", "paused"]},
            },
            session=session,
        )
        if not current:
            raise conflict("A tarefa não está em primeiro plano")
        opened = await db.intervals.find_one(
            {
                "householdId": household_id,
                "userId": user_id,
                "executionId": execution_id,
                "open": True,
            },
            session=session,
        )
        expected_kind = "work" if current["status"] == "running" else "pause"
        if not opened or opened.get("kind") != expected_kind:
            raise conflict("Trecho aberto incompatível; recarregue o estado")
        elapsed = await close_interval(db, opened, now, session)
        active_ms = current.get("activeMs", 0) + (elapsed if expected_kind == "work" else 0)
        await db.executions.update_one(
            {"_id": execution_id, "householdId": household_id, "userId": user_id},
            {
                "$set": {
                    "status": "suspended",
                    "foreground": False,
                    "openSince": None,
                    "activeMs": active_ms,
                },
                "$inc": {"revision": 1},
            },
            session=session,
        )
        await open_interval(
            db,
            household_id=household_id,
            user_id=user_id,
            execution_id=execution_id,
            kind="interruption",
            now=now,
            session=session,
            other_execution_id=target_id,
            reason=reason,
        )
        await db.executions.insert_one(
            {
                "_id": target_id,
                "householdId": household_id,
                "userId": user_id,
                "taskId": task["_id"] if task else None,
                "legacyId": task.get("legacyId") if task else None,
                "title": title,
                "icon": icon,
                "frequency": frequency,
                "parentId": execution_id,
                "status": "running",
                "foreground": True,
                "startedAt": now,
                "activeMs": 0,
                "openSince": now,
                "stairs": None,
                "effort": None,
                "revision": 0,
                "schemaVersion": 1,
            },
            session=session,
        )
        await db.intervals.insert_one(
            {
                "_id": work_id,
                "householdId": household_id,
                "userId": user_id,
                "executionId": target_id,
                "kind": "work",
                "startAt": now,
                "endAt": None,
                "durationMs": None,
                "open": True,
                "schemaVersion": 1,
            },
            session=session,
        )
        revision = payload.expectedRevision + 1
        changed = await db.timer_state.update_one(
            {**state_query, "revision": payload.expectedRevision},
            {
                "$set": {
                    "foregroundId": target_id,
                    "gapId": None,
                    "gapSessionId": None,
                    "revision": revision,
                    "updatedAt": now,
                }
            },
            session=session,
        )
        if not changed.modified_count:
            raise conflict("O cronômetro mudou em outro dispositivo; recarregue")
        return {
            "revision": revision,
            "suspendedExecutionId": execution_id,
            "execution": {
                "id": target_id,
                "title": title,
                "icon": icon,
                "status": "running",
                "startedAt": iso(now),
                "activeMs": 0,
                "openSince": iso(now),
                "parentId": execution_id,
            },
            "serverNow": iso(now),
        }

    return await run_command(request, ctx, key, body, operation)


async def resume_suspended_in_transaction(
    db, *, household_id: str, user_id: str, state: dict, execution: dict, payload, session, now
):
    target_id = execution["_id"]
    foreground_id = state.get("foregroundId")
    if foreground_id == target_id:
        raise conflict("A tarefa já está em primeiro plano")
    if foreground_id and not payload.suspendForeground:
        raise conflict("Confirme a troca para suspender a tarefa atual")

    if foreground_id:
        current = await db.executions.find_one(
            {
                "_id": foreground_id,
                "householdId": household_id,
                "userId": user_id,
                "foreground": True,
                "status": {"$in": ["running", "paused"]},
            },
            session=session,
        )
        if not current:
            raise conflict("A tarefa atual mudou; recarregue o estado")
        current_interval = await db.intervals.find_one(
            {
                "householdId": household_id,
                "userId": user_id,
                "executionId": foreground_id,
                "open": True,
            },
            session=session,
        )
        expected_kind = "work" if current["status"] == "running" else "pause"
        if not current_interval or current_interval.get("kind") != expected_kind:
            raise conflict("Trecho aberto incompatível; recarregue o estado")
        elapsed = await close_interval(db, current_interval, now, session)
        active_ms = current.get("activeMs", 0) + (elapsed if expected_kind == "work" else 0)
        await db.executions.update_one(
            {"_id": foreground_id, "householdId": household_id, "userId": user_id},
            {
                "$set": {
                    "status": "suspended",
                    "foreground": False,
                    "openSince": None,
                    "activeMs": active_ms,
                },
                "$inc": {"revision": 1},
            },
            session=session,
        )
        await open_interval(
            db,
            household_id=household_id,
            user_id=user_id,
            execution_id=foreground_id,
            kind="interruption",
            now=now,
            session=session,
            other_execution_id=target_id,
            reason=payload.reason or execution["title"],
        )
    elif state.get("gapId"):
        gap = await db.intervals.find_one(
            {
                "_id": state["gapId"],
                "householdId": household_id,
                "userId": user_id,
                "executionId": None,
                "open": True,
            },
            session=session,
        )
        if gap:
            await close_interval(db, gap, now, session)

    interruption = await db.intervals.find_one(
        {
            "householdId": household_id,
            "userId": user_id,
            "executionId": target_id,
            "kind": "interruption",
            "open": True,
        },
        session=session,
    )
    if not interruption:
        raise conflict("Interrupção aberta da tarefa suspensa não encontrada")
    away_ms = await close_interval(db, interruption, now, session)
    await db.intervals.update_one(
        {"_id": interruption["_id"]},
        {"$set": {"resumedAt": now, "awayMs": away_ms}},
        session=session,
    )
    await open_interval(
        db,
        household_id=household_id,
        user_id=user_id,
        execution_id=target_id,
        kind="work",
        now=now,
        session=session,
    )
    await db.executions.update_one(
        {"_id": target_id, "householdId": household_id, "userId": user_id},
        {
            "$set": {"status": "running", "foreground": True, "openSince": now},
            "$inc": {"revision": 1},
        },
        session=session,
    )
    revision = state["revision"] + 1
    changed = await db.timer_state.update_one(
        {"householdId": household_id, "userId": user_id, "revision": state["revision"]},
        {
            "$set": {
                "foregroundId": target_id,
                "gapId": None,
                "gapSessionId": None,
                "revision": revision,
                "updatedAt": now,
            }
        },
        session=session,
    )
    if not changed.modified_count:
        raise conflict("O cronômetro mudou em outro dispositivo; recarregue")
    return {
        "revision": revision,
        "executionId": target_id,
        "status": "running",
        "activeMs": execution.get("activeMs", 0),
        "awayMs": away_ms,
        "serverNow": iso(now),
    }


async def gap_action(action: str, gap_id: str, payload, request, ctx, key):
    db = request.app.state.db
    household_id, user_id = ctx["householdId"], ctx["user"]["_id"]
    body = {"action": action, "gapId": gap_id, **payload.model_dump()}

    async def operation(session, now):
        state_query = {"householdId": household_id, "userId": user_id}
        state = await db.timer_state.find_one(state_query, session=session)
        if (
            not state
            or state.get("revision", 0) != payload.expectedRevision
            or state.get("gapId") != gap_id
            or state.get("foregroundId")
        ):
            raise conflict("O intervalo mudou em outro dispositivo; recarregue")
        opened = await db.intervals.find_one(
            {
                "_id": gap_id,
                "householdId": household_id,
                "userId": user_id,
                "executionId": None,
                "open": True,
            },
            session=session,
        )
        required_kind = "gap" if action == "pause" else "gap_pause"
        if not opened or opened.get("kind") != required_kind:
            raise conflict("O intervalo não está no estado esperado")
        gap_session_id = state.get("gapSessionId") or gap_id
        if opened.get("gapSessionId") != gap_session_id:
            await db.intervals.update_one(
                {"_id": gap_id, "open": True},
                {"$set": {"gapSessionId": gap_session_id}},
                session=session,
            )
        elapsed = await close_interval(db, opened, now, session)
        new_kind = "gap_pause" if action == "pause" else "gap"
        new_id = await open_interval(
            db,
            household_id=household_id,
            user_id=user_id,
            execution_id=None,
            kind=new_kind,
            now=now,
            session=session,
            gap_session_id=gap_session_id,
        )
        revision = state["revision"] + 1
        changed = await db.timer_state.update_one(
            {**state_query, "revision": payload.expectedRevision, "gapId": gap_id},
            {
                "$set": {
                    "gapId": new_id,
                    "gapSessionId": gap_session_id,
                    "revision": revision,
                    "updatedAt": now,
                }
            },
            session=session,
        )
        if not changed.modified_count:
            raise conflict("O intervalo mudou em outro dispositivo; recarregue")
        return {
            "revision": revision,
            "gapId": new_id,
            "status": new_kind,
            "closedDurationMs": elapsed,
            "gapSessionId": gap_session_id,
            "summary": await gap_summary(
                db, household_id, user_id, gap_session_id, now, session=session
            ),
            "serverNow": iso(now),
        }

    return await run_command(request, ctx, key, body, operation)


@router.post("/gaps/{gap_id}/pause")
async def pause_gap(
    gap_id: str,
    payload: TimerRevisionRequest,
    request: Request,
    ctx: Annotated[dict, Depends(csrf_user)],
    key: Annotated[str, Header(alias="Idempotency-Key")],
):
    return await gap_action("pause", gap_id, payload, request, ctx, key)


@router.post("/gaps/{gap_id}/resume")
async def resume_gap(
    gap_id: str,
    payload: TimerRevisionRequest,
    request: Request,
    ctx: Annotated[dict, Depends(csrf_user)],
    key: Annotated[str, Header(alias="Idempotency-Key")],
):
    return await gap_action("resume", gap_id, payload, request, ctx, key)
