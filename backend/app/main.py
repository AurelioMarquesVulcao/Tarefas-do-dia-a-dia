from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pwdlib import PasswordHash
from pymongo.errors import DuplicateKeyError

from .config import Settings, get_settings
from .db import create_client, database, ensure_indexes
from .import_routes import create_import_router, ensure_import_indexes
from .schemas import (
    ChangePasswordRequest,
    ChecklistRequest,
    EffortRequest,
    LoginRequest,
    StartRequest,
    TimerRevisionRequest,
)

ROOT = Path(__file__).resolve().parents[2]
COOKIE = "rotina_session"
password_hash = PasswordHash.recommended()
login_failures: dict[str, list[float]] = {}
auto_login_requests: dict[str, list[float]] = {}


def utcnow() -> datetime:
    value = datetime.now(UTC)
    return value.replace(microsecond=(value.microsecond // 1000) * 1000)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csrf_for(token: str, settings: Settings) -> str:
    return hmac.new(
        settings.session_secret.get_secret_value().encode(), token.encode(), hashlib.sha256
    ).hexdigest()


def check_origin(request: Request, settings: Settings) -> None:
    origin = request.headers.get("origin", "").rstrip("/")
    if origin not in settings.allowed_origins:
        raise HTTPException(
            403, detail={"code": "origin_rejected", "message": "Origem não autorizada"}
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    client = create_client(settings)
    db = database(client, settings)
    try:
        await db.command("ping")
        await ensure_indexes(db)
        await ensure_import_indexes(db)
        app.state.settings, app.state.client, app.state.db = settings, client, db
        yield
    finally:
        await client.close()


settings = get_settings()
app = FastAPI(
    title="Rotina da Casa", version="0.1.0", docs_url=None, redoc_url=None, lifespan=lifespan
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.allowed_origins),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["Content-Type", "X-CSRF-Token", "Idempotency-Key"],
)


@app.middleware("http")
async def private_api_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
    return response


async def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    if not token or len(token) < 48:
        raise HTTPException(401, detail={"code": "login_required", "message": "Entre na sua conta"})
    db = request.app.state.db
    session = await db.auth_sessions.find_one(
        {"tokenHash": digest(token), "expiresAt": {"$gt": utcnow()}}
    )
    if not session:
        raise HTTPException(401, detail={"code": "session_expired", "message": "Sessão expirada"})
    member = await db.memberships.find_one(
        {"householdId": session["householdId"], "userId": session["userId"], "active": True}
    )
    user = await db.users.find_one({"_id": session["userId"], "active": True})
    if not member or not user:
        raise HTTPException(
            401, detail={"code": "membership_inactive", "message": "Acesso inativo"}
        )
    return {
        "user": user,
        "householdId": session["householdId"],
        "role": member["role"],
        "token": token,
    }


async def csrf_user(request: Request, ctx: dict = Depends(current_user)) -> dict:
    check_origin(request, request.app.state.settings)
    expected = csrf_for(ctx["token"], request.app.state.settings)
    if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), expected):
        raise HTTPException(
            403, detail={"code": "csrf_invalid", "message": "Token de segurança inválido"}
        )
    return ctx


def public_task(task: dict, done: bool = False, mark: dict | None = None) -> dict:
    return {
        "id": task["_id"],
        "legacyId": task.get("legacyId"),
        "title": task["title"],
        "icon": task["icon"],
        "frequency": task["frequency"],
        "groupOrder": task["groupOrder"],
        "groupTitle": task["groupTitle"],
        "groupIcon": task["groupIcon"],
        "position": task["position"],
        "done": done,
        "checklistRevision": (mark or {}).get("revision", 0),
    }


def conflict(message: str) -> HTTPException:
    return HTTPException(409, detail={"code": "state_conflict", "message": message})


async def run_command(request: Request, ctx: dict, key: str, payload: dict, operation):
    if not key or len(key) > 128:
        raise HTTPException(
            422,
            detail={"code": "idempotency_required", "message": "Chave de repetição obrigatória"},
        )
    db, user_id, household_id = request.app.state.db, ctx["user"]["_id"], ctx["householdId"]
    body_hash = digest(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )
    query = {"householdId": household_id, "userId": user_id, "key": key}
    existing = await db.commands.find_one(query)
    if existing:
        if existing["bodyHash"] != body_hash:
            raise conflict("A chave já foi usada para outra ação")
        return existing["result"]
    now = utcnow()
    try:
        async with request.app.state.client.start_session() as mongo_session:

            async def callback(session):
                prior = await db.commands.find_one(query, session=session)
                if prior:
                    if prior["bodyHash"] != body_hash:
                        raise conflict("A chave já foi usada para outra ação")
                    return prior["result"]
                result = await operation(session, now)
                await db.commands.insert_one(
                    {
                        **query,
                        "_id": str(uuid.uuid4()),
                        "bodyHash": body_hash,
                        "result": result,
                        "createdAt": now,
                        "expiresAt": now + timedelta(days=30),
                    },
                    session=session,
                )
                return result

            return await mongo_session.with_transaction(callback)
    except DuplicateKeyError:
        prior = await db.commands.find_one(query)
        if prior and prior["bodyHash"] == body_hash:
            return prior["result"]
        raise conflict("A chave já foi usada; atualize o estado") from None


@app.get("/health/live")
async def live():
    return {"status": "alive"}


@app.get("/health/ready")
async def ready(request: Request):
    try:
        await request.app.state.db.command("ping")
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unready"})
    return {"status": "ready"}


@app.post("/api/v1/auth/login")
async def login(payload: LoginRequest, request: Request, response: Response):
    if request.app.state.settings.tailnet_auto_login:
        raise HTTPException(
            404,
            detail={
                "code": "password_login_disabled",
                "message": "O acesso por senha está desativado",
            },
        )
    check_origin(request, request.app.state.settings)
    ip = request.client.host if request.client else "unknown"
    now_s = datetime.now(UTC).timestamp()
    login_failures[ip] = [stamp for stamp in login_failures.get(ip, []) if now_s - stamp < 300]
    if len(login_failures[ip]) >= 8:
        raise HTTPException(
            429,
            detail={
                "code": "login_limited",
                "message": "Muitas tentativas; aguarde alguns minutos",
            },
        )
    db = request.app.state.db
    user = await db.users.find_one(
        {"loginNormalized": payload.login.strip().casefold(), "active": True}
    )
    if not user or not password_hash.verify(payload.password, user.get("passwordHash", "")):
        login_failures[ip].append(now_s)
        raise HTTPException(
            401, detail={"code": "invalid_credentials", "message": "Usuário ou senha incorretos"}
        )
    login_failures.pop(ip, None)
    member = await db.memberships.find_one({"userId": user["_id"], "active": True})
    if not member:
        raise HTTPException(
            403, detail={"code": "membership_missing", "message": "Conta sem casa ativa"}
        )
    raw_token = secrets.token_urlsafe(48)
    now = utcnow()
    await db.auth_sessions.insert_one(
        {
            "_id": str(uuid.uuid4()),
            "tokenHash": digest(raw_token),
            "userId": user["_id"],
            "householdId": member["householdId"],
            "createdAt": now,
            "expiresAt": now + timedelta(days=request.app.state.settings.session_days),
        }
    )
    response.set_cookie(
        COOKIE,
        raw_token,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=request.app.state.settings.session_days * 86400,
        path="/",
    )
    return {
        "user": {"id": user["_id"], "name": user["displayName"]},
        "csrfToken": csrf_for(raw_token, request.app.state.settings),
    }


@app.post("/api/v1/auth/logout")
async def logout(request: Request, response: Response, ctx: dict = Depends(csrf_user)):
    now = utcnow()
    await request.app.state.db.auth_sessions.update_one(
        {"tokenHash": digest(ctx["token"])}, {"$set": {"revokedAt": now, "expiresAt": now}}
    )
    response.delete_cookie(
        COOKIE,
        path="/",
        secure=request.url.scheme == "https",
        httponly=True,
        samesite="lax",
    )
    return {"ok": True}


@app.post("/api/v1/auth/auto-login")
async def tailnet_auto_login(request: Request, response: Response):
    """Create an owner session when access is already inside the private tailnet."""
    settings = request.app.state.settings
    if not settings.tailnet_auto_login:
        raise HTTPException(404, detail={"code": "not_found", "message": "Rota não encontrada"})
    check_origin(request, settings)
    ip = request.client.host if request.client else "unknown"
    now_s = datetime.now(UTC).timestamp()
    auto_login_requests[ip] = [
        stamp for stamp in auto_login_requests.get(ip, []) if now_s - stamp < 300
    ]
    if len(auto_login_requests[ip]) >= 60:
        raise HTTPException(
            429,
            detail={
                "code": "auto_login_limited",
                "message": "Muitas conexões; aguarde alguns minutos",
            },
        )
    auto_login_requests[ip].append(now_s)
    db = request.app.state.db
    user = await db.users.find_one({"loginNormalized": "aurelio", "active": True})
    if not user:
        raise HTTPException(
            503,
            detail={"code": "owner_not_configured", "message": "Conta proprietária indisponível"},
        )
    member = await db.memberships.find_one({"userId": user["_id"], "active": True, "role": "owner"})
    if not member:
        raise HTTPException(
            503,
            detail={"code": "owner_not_configured", "message": "Casa proprietária indisponível"},
        )
    raw_token = secrets.token_urlsafe(48)
    now = utcnow()
    await db.auth_sessions.insert_one(
        {
            "_id": str(uuid.uuid4()),
            "tokenHash": digest(raw_token),
            "userId": user["_id"],
            "householdId": member["householdId"],
            "createdAt": now,
            "expiresAt": now + timedelta(days=settings.session_days),
            "authMethod": "tailnet_auto_login",
        }
    )
    response.set_cookie(
        COOKIE,
        raw_token,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        max_age=settings.session_days * 86400,
        path="/",
    )
    return {
        "user": {"id": user["_id"], "name": user["displayName"]},
        "csrfToken": csrf_for(raw_token, settings),
    }


@app.get("/api/v1/me")
async def me(request: Request, ctx: dict = Depends(current_user)):
    return {
        "user": {"id": ctx["user"]["_id"], "name": ctx["user"]["displayName"]},
        "householdId": ctx["householdId"],
        "role": ctx["role"],
        "timezone": ctx["user"].get("timezone", request.app.state.settings.app_timezone),
        "csrfToken": csrf_for(ctx["token"], request.app.state.settings),
        "serverNow": utcnow().isoformat().replace("+00:00", "Z"),
    }


@app.post("/api/v1/auth/change-password")
async def change_password(
    payload: ChangePasswordRequest, request: Request, ctx: dict = Depends(csrf_user)
):
    if not password_hash.verify(payload.currentPassword, ctx["user"].get("passwordHash", "")):
        raise HTTPException(
            401, detail={"code": "invalid_credentials", "message": "Senha atual incorreta"}
        )
    await request.app.state.db.users.update_one(
        {"_id": ctx["user"]["_id"], "active": True},
        {
            "$set": {
                "passwordHash": password_hash.hash(payload.newPassword),
                "passwordChangedAt": utcnow(),
            }
        },
    )
    await request.app.state.db.auth_sessions.update_many(
        {"userId": ctx["user"]["_id"], "tokenHash": {"$ne": digest(ctx["token"])}},
        {"$set": {"revokedAt": utcnow(), "expiresAt": utcnow()}},
    )
    return {"ok": True}


@app.get("/api/v1/tasks")
async def tasks(request: Request, frequency: str | None = None, ctx: dict = Depends(current_user)):
    if frequency not in (None, "daily", "weekly"):
        raise HTTPException(
            422, detail={"code": "invalid_frequency", "message": "Frequência inválida"}
        )
    query = {"householdId": ctx["householdId"], "active": True}
    if frequency:
        query["frequency"] = frequency
    rows = (
        await request.app.state.db.tasks.find(query)
        .sort([("groupOrder", 1), ("position", 1), ("_id", 1)])
        .to_list(None)
    )
    return {"items": [public_task(item) for item in rows]}


@app.get("/api/v1/today")
async def today(request: Request, ctx: dict = Depends(current_user)):
    db = request.app.state.db
    timezone_name = ctx["user"].get("timezone", request.app.state.settings.app_timezone)
    local_today = utcnow().astimezone(ZoneInfo(timezone_name)).date()
    monday = local_today - timedelta(days=local_today.weekday())
    daily_rows = (
        await db.tasks.find(
            {"householdId": ctx["householdId"], "active": True, "frequency": "daily"}
        )
        .sort([("groupOrder", 1), ("position", 1)])
        .to_list(None)
    )
    weekly_rows = (
        await db.tasks.find(
            {"householdId": ctx["householdId"], "active": True, "frequency": "weekly"}
        )
        .sort([("groupOrder", 1), ("position", 1)])
        .to_list(None)
    )
    marks = await db.checklist.find(
        {
            "householdId": ctx["householdId"],
            "periodStart": {"$in": [local_today.isoformat(), monday.isoformat()]},
            "done": True,
        }
    ).to_list(None)
    mark_by_task = {item["taskId"]: item for item in marks}
    done = {item["taskId"] for item in marks if item.get("done")}
    daily = [
        public_task(item, item["_id"] in done, mark_by_task.get(item["_id"])) for item in daily_rows
    ]
    weekly = [
        public_task(item, item["_id"] in done, mark_by_task.get(item["_id"]))
        for item in weekly_rows
    ]
    state = await db.timer_state.find_one(
        {"householdId": ctx["householdId"], "userId": ctx["user"]["_id"]}
    )
    current = None
    if state and state.get("foregroundId"):
        row = await db.executions.find_one(
            {
                "_id": state["foregroundId"],
                "householdId": ctx["householdId"],
                "userId": ctx["user"]["_id"],
            }
        )
        if row:
            current = {
                "id": row["_id"],
                "title": row["title"],
                "icon": row["icon"],
                "status": row["status"],
                "startedAt": row["startedAt"].isoformat().replace("+00:00", "Z"),
                "activeMs": row.get("activeMs", 0),
                "openSince": row.get("openSince").isoformat().replace("+00:00", "Z")
                if row.get("openSince")
                else None,
            }
    return {
        "date": local_today.isoformat(),
        "weekStart": monday.isoformat(),
        "daily": daily,
        "weekly": weekly,
        "dailyDone": sum(task["done"] for task in daily),
        "dailyTotal": len(daily),
        "nextPending": [task for task in daily if not task["done"]][:4],
        "foreground": current,
        "revision": state.get("revision", 0) if state else 0,
        "serverNow": utcnow().isoformat().replace("+00:00", "Z"),
    }


@app.get("/api/v1/timer")
async def timer(request: Request, ctx: dict = Depends(current_user)):
    db = request.app.state.db
    state = await db.timer_state.find_one(
        {"householdId": ctx["householdId"], "userId": ctx["user"]["_id"]}
    )
    items = (
        await db.executions.find(
            {"householdId": ctx["householdId"], "userId": ctx["user"]["_id"], "status": "suspended"}
        )
        .sort("startedAt", 1)
        .to_list(None)
    )
    recent = (
        await db.executions.find({"householdId": ctx["householdId"], "userId": ctx["user"]["_id"]})
        .sort([("completedAt", -1), ("startedAt", -1)])
        .limit(100)
        .to_list(None)
    )
    recent_ids = [item["_id"] for item in recent]
    segments = (
        await db.intervals.find(
            {
                "householdId": ctx["householdId"],
                "userId": ctx["user"]["_id"],
                "executionId": {"$in": recent_ids},
            }
        )
        .sort("startAt", 1)
        .to_list(None)
        if recent_ids
        else []
    )
    segments_by_execution: dict[str, list[dict]] = {}
    for item in segments:
        segments_by_execution.setdefault(item["executionId"], []).append(item)
    for item in recent:
        item["segments"] = segments_by_execution.get(item["_id"], [])
    gap = None
    gap_totals = None
    if state and state.get("gapId"):
        gap = await db.intervals.find_one(
            {
                "_id": state["gapId"],
                "householdId": ctx["householdId"],
                "userId": ctx["user"]["_id"],
                "open": True,
            }
        )
        if gap:
            from .timer_routes import gap_summary

            gap_totals = await gap_summary(
                db,
                ctx["householdId"],
                ctx["user"]["_id"],
                state.get("gapSessionId") or state["gapId"],
                utcnow(),
            )
            gap["summary"] = gap_totals
    return {
        "state": state or {"revision": 0, "foregroundId": None, "gapId": None},
        "suspended": items,
        "history": recent,
        "gap": gap,
        "gapSummary": gap_totals,
        "serverNow": utcnow().isoformat().replace("+00:00", "Z"),
    }


@app.put("/api/v1/checklist/{task_id}")
async def set_checklist(
    task_id: str,
    payload: ChecklistRequest,
    request: Request,
    ctx: dict = Depends(csrf_user),
    key: str = Header(..., alias="Idempotency-Key"),
):
    task = await request.app.state.db.tasks.find_one(
        {"_id": task_id, "householdId": ctx["householdId"], "active": True}
    )
    if not task:
        raise HTTPException(
            404, detail={"code": "task_not_found", "message": "Tarefa não encontrada"}
        )
    expected_period = payload.periodStart
    if task["frequency"] == "daily":
        if (
            expected_period.isoformat()
            != datetime.now(
                ZoneInfo(ctx["user"].get("timezone", request.app.state.settings.app_timezone))
            )
            .date()
            .isoformat()
        ):
            raise HTTPException(
                422, detail={"code": "invalid_period", "message": "Período diário inválido"}
            )
    elif expected_period.weekday() != 0:
        raise HTTPException(
            422,
            detail={"code": "invalid_period", "message": "A semana deve começar na segunda-feira"},
        )
    # Checklist projection is atomic; executions are deliberately left untouched.
    db = request.app.state.db
    query = {
        "householdId": ctx["householdId"],
        "taskId": task_id,
        "frequency": task["frequency"],
        "periodStart": expected_period.isoformat(),
    }
    body = {"taskId": task_id, **payload.model_dump(mode="json")}

    async def operation(session, now):
        old = await db.checklist.find_one(query, session=session)
        revision = old.get("revision", 0) if old else 0
        if revision != payload.expectedRevision:
            raise conflict("O checklist mudou em outro dispositivo; recarregue")
        values = {
            "done": payload.done,
            "updatedAt": now,
            "updatedBy": ctx["user"]["_id"],
            "revision": revision + 1,
            "schemaVersion": 1,
        }
        if old:
            result = await db.checklist.update_one(
                {**query, "revision": revision}, {"$set": values}, session=session
            )
            if not result.modified_count:
                raise conflict("O checklist mudou em outro dispositivo; recarregue")
        else:
            await db.checklist.insert_one(
                {"_id": str(uuid.uuid4()), **query, **values, "createdAt": now}, session=session
            )
        return {
            "done": payload.done,
            "revision": revision + 1,
            "serverNow": now.isoformat().replace("+00:00", "Z"),
        }

    return await run_command(request, ctx, key, body, operation)


@app.post("/api/v1/executions")
async def start_execution(
    payload: StartRequest,
    request: Request,
    ctx: dict = Depends(csrf_user),
    key: str = Header(..., alias="Idempotency-Key"),
):
    db, household_id, user_id = request.app.state.db, ctx["householdId"], ctx["user"]["_id"]
    task = None
    if payload.taskId:
        task = await db.tasks.find_one(
            {"_id": payload.taskId, "householdId": household_id, "active": True}
        )
        if not task:
            raise HTTPException(
                404, detail={"code": "task_not_found", "message": "Tarefa não encontrada"}
            )
    execution_id, work_id = str(uuid.uuid4()), str(uuid.uuid4())
    body = payload.model_dump()

    async def operation(session, now):
        state_query = {"householdId": household_id, "userId": user_id}
        state = await db.timer_state.find_one(state_query, session=session)
        if not state:
            state = {
                "_id": str(uuid.uuid4()),
                **state_query,
                "revision": 0,
                "foregroundId": None,
                "gapId": None,
            }
            await db.timer_state.insert_one(state, session=session)
        if state.get("revision", 0) != payload.expectedRevision:
            raise conflict("O cronômetro mudou em outro dispositivo; recarregue")
        if state.get("foregroundId"):
            raise conflict("Já existe uma tarefa em primeiro plano")
        if state.get("gapId"):
            gap = await db.intervals.find_one(
                {
                    "_id": state["gapId"],
                    "householdId": household_id,
                    "userId": user_id,
                    "open": True,
                },
                session=session,
            )
            gap_ms = max(0, int((now - gap["startAt"]).total_seconds() * 1000)) if gap else 0
            await db.intervals.update_one(
                {"_id": state["gapId"], "open": True},
                {"$set": {"endAt": now, "durationMs": gap_ms, "open": False}},
                session=session,
            )
        title = task["title"] if task else payload.customTitle
        icon = task["icon"] if task else "✨"
        frequency = task.get("frequency") if task else None
        await db.executions.insert_one(
            {
                "_id": execution_id,
                "householdId": household_id,
                "userId": user_id,
                "taskId": task["_id"] if task else None,
                "legacyId": task.get("legacyId") if task else None,
                "title": title,
                "icon": icon,
                "frequency": frequency,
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
                "executionId": execution_id,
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
        await db.timer_state.update_one(
            state_query,
            {
                "$set": {
                    "foregroundId": execution_id,
                    "gapId": None,
                    "gapSessionId": None,
                    "revision": revision,
                    "updatedAt": now,
                }
            },
            session=session,
        )
        result = {
            "revision": revision,
            "execution": {
                "id": execution_id,
                "title": title,
                "icon": icon,
                "status": "running",
                "startedAt": now.isoformat().replace("+00:00", "Z"),
                "activeMs": 0,
                "openSince": now.isoformat().replace("+00:00", "Z"),
            },
            "serverNow": now.isoformat().replace("+00:00", "Z"),
        }
        return result

    result = await run_command(request, ctx, key, body, operation)
    return result


async def timer_action(
    action: str,
    execution_id: str,
    payload: TimerRevisionRequest,
    request: Request,
    ctx: dict,
    key: str,
):
    db, household_id, user_id = request.app.state.db, ctx["householdId"], ctx["user"]["_id"]
    body = {
        "action": action,
        "executionId": execution_id,
        "expectedRevision": payload.expectedRevision,
    }
    if payload.suspendForeground:
        body["suspendForeground"] = True
    if payload.reason:
        body["reason"] = payload.reason

    async def operation(session, now):
        state_query = {"householdId": household_id, "userId": user_id}
        state = await db.timer_state.find_one(state_query, session=session)
        if not state or state.get("revision", 0) != payload.expectedRevision:
            raise conflict("O cronômetro mudou em outro dispositivo; recarregue")
        execution = await db.executions.find_one(
            {"_id": execution_id, "householdId": household_id, "userId": user_id}, session=session
        )
        if not execution:
            raise HTTPException(
                404, detail={"code": "execution_not_found", "message": "Execução não encontrada"}
            )
        if (
            action == "resume"
            and execution["status"] == "running"
            and state.get("foregroundId") == execution_id
        ):
            return {
                "revision": state["revision"],
                "executionId": execution_id,
                "status": "running",
                "serverNow": now.isoformat().replace("+00:00", "Z"),
            }
        if action == "resume" and execution["status"] == "suspended":
            from .timer_routes import resume_suspended_in_transaction

            return await resume_suspended_in_transaction(
                db,
                household_id=household_id,
                user_id=user_id,
                state=state,
                execution=execution,
                payload=payload,
                session=session,
                now=now,
            )
        if state.get("foregroundId") != execution_id or execution["status"] not in (
            "running",
            "paused",
        ):
            raise conflict("A tarefa não está em primeiro plano")
        opened = await db.intervals.find_one(
            {"executionId": execution_id, "open": True}, session=session
        )
        if not opened:
            raise conflict("Trecho do cronômetro ausente; recarregue o estado")
        active_ms = execution.get("activeMs", 0)
        if action in ("pause", "complete", "cancel"):
            elapsed_ms = max(0, int((now - opened["startAt"]).total_seconds() * 1000))
            if opened["kind"] == "work":
                active_ms += elapsed_ms
            await db.intervals.update_one(
                {"_id": opened["_id"], "open": True},
                {"$set": {"endAt": now, "durationMs": elapsed_ms, "open": False}},
                session=session,
            )
        revision = state["revision"] + 1
        if action == "pause":
            pause_id = str(uuid.uuid4())
            await db.intervals.insert_one(
                {
                    "_id": pause_id,
                    "householdId": household_id,
                    "userId": user_id,
                    "executionId": execution_id,
                    "kind": "pause",
                    "startAt": now,
                    "endAt": None,
                    "durationMs": None,
                    "open": True,
                    "schemaVersion": 1,
                },
                session=session,
            )
            await db.executions.update_one(
                {"_id": execution_id},
                {
                    "$set": {"status": "paused", "openSince": None, "activeMs": active_ms},
                    "$inc": {"revision": 1},
                },
                session=session,
            )
            status = "paused"
        elif action == "resume":
            work_id = str(uuid.uuid4())
            elapsed_ms = max(0, int((now - opened["startAt"]).total_seconds() * 1000))
            await db.intervals.update_one(
                {"_id": opened["_id"], "open": True},
                {"$set": {"endAt": now, "durationMs": elapsed_ms, "open": False}},
                session=session,
            )
            await db.intervals.insert_one(
                {
                    "_id": work_id,
                    "householdId": household_id,
                    "userId": user_id,
                    "executionId": execution_id,
                    "kind": "work",
                    "startAt": now,
                    "endAt": None,
                    "durationMs": None,
                    "open": True,
                    "schemaVersion": 1,
                },
                session=session,
            )
            await db.executions.update_one(
                {"_id": execution_id},
                {"$set": {"status": "running", "openSince": now}, "$inc": {"revision": 1}},
                session=session,
            )
            status = "running"
        else:
            status = "completed" if action == "complete" else "cancelled"
            await db.executions.update_one(
                {"_id": execution_id},
                {
                    "$set": {
                        "status": status,
                        "foreground": False,
                        "openSince": None,
                        "activeMs": active_ms,
                        "completedAt": now if action == "complete" else None,
                        "cancelledAt": now if action == "cancel" else None,
                    },
                    "$inc": {"revision": 1},
                },
                session=session,
            )
            suspended_count = await db.executions.count_documents(
                {
                    "householdId": household_id,
                    "userId": user_id,
                    "status": "suspended",
                },
                session=session,
            )
            gap_id = None
            if not suspended_count:
                gap_id = str(uuid.uuid4())
                gap_session_id = gap_id
                await db.intervals.insert_one(
                    {
                        "_id": gap_id,
                        "householdId": household_id,
                        "userId": user_id,
                        "executionId": None,
                        "kind": "gap",
                        "startAt": now,
                        "endAt": None,
                        "durationMs": None,
                        "open": True,
                        "gapSessionId": gap_session_id,
                        "schemaVersion": 1,
                    },
                    session=session,
                )
            await db.timer_state.update_one(
                state_query,
                {
                    "$set": {
                        "foregroundId": None,
                        "gapId": gap_id,
                        "gapSessionId": gap_id,
                        "revision": revision,
                        "updatedAt": now,
                    }
                },
                session=session,
            )
            if action == "complete" and execution.get("taskId"):
                tz = ZoneInfo(ctx["user"].get("timezone", request.app.state.settings.app_timezone))
                completed_day = now.astimezone(tz).date()
                period = (
                    completed_day
                    if execution.get("frequency") == "daily"
                    else completed_day - timedelta(days=completed_day.weekday())
                )
                task = await db.tasks.find_one(
                    {"_id": execution["taskId"], "householdId": household_id}, session=session
                )
                if task:
                    mark_query = {
                        "householdId": household_id,
                        "taskId": task["_id"],
                        "frequency": task["frequency"],
                        "periodStart": period.isoformat(),
                    }
                    mark = await db.checklist.find_one(mark_query, session=session)
                    if mark:
                        await db.checklist.update_one(
                            mark_query,
                            {
                                "$set": {"done": True, "updatedAt": now, "updatedBy": user_id},
                                "$inc": {"revision": 1},
                            },
                            session=session,
                        )
                    else:
                        await db.checklist.insert_one(
                            {
                                "_id": str(uuid.uuid4()),
                                **mark_query,
                                "done": True,
                                "updatedAt": now,
                                "updatedBy": user_id,
                                "createdAt": now,
                                "revision": 1,
                                "schemaVersion": 1,
                            },
                            session=session,
                        )
            return {
                "revision": revision,
                "executionId": execution_id,
                "status": status,
                "activeMs": active_ms,
                "gapId": gap_id,
                "serverNow": now.isoformat().replace("+00:00", "Z"),
            }
        await db.timer_state.update_one(
            state_query, {"$set": {"revision": revision, "updatedAt": now}}, session=session
        )
        return {
            "revision": revision,
            "executionId": execution_id,
            "status": status,
            "activeMs": active_ms,
            "serverNow": now.isoformat().replace("+00:00", "Z"),
        }

    return await run_command(request, ctx, key, body, operation)


@app.post("/api/v1/executions/{execution_id}/pause")
async def pause_execution(
    execution_id: str,
    payload: TimerRevisionRequest,
    request: Request,
    ctx: dict = Depends(csrf_user),
    key: str = Header(..., alias="Idempotency-Key"),
):
    return await timer_action("pause", execution_id, payload, request, ctx, key)


@app.post("/api/v1/executions/{execution_id}/resume")
async def resume_execution(
    execution_id: str,
    payload: TimerRevisionRequest,
    request: Request,
    ctx: dict = Depends(csrf_user),
    key: str = Header(..., alias="Idempotency-Key"),
):
    return await timer_action("resume", execution_id, payload, request, ctx, key)


@app.post("/api/v1/executions/{execution_id}/complete")
async def complete_execution(
    execution_id: str,
    payload: TimerRevisionRequest,
    request: Request,
    ctx: dict = Depends(csrf_user),
    key: str = Header(..., alias="Idempotency-Key"),
):
    return await timer_action("complete", execution_id, payload, request, ctx, key)


@app.post("/api/v1/executions/{execution_id}/cancel")
async def cancel_execution(
    execution_id: str,
    payload: TimerRevisionRequest,
    request: Request,
    ctx: dict = Depends(csrf_user),
    key: str = Header(..., alias="Idempotency-Key"),
):
    return await timer_action("cancel", execution_id, payload, request, ctx, key)


@app.patch("/api/v1/executions/{execution_id}")
async def update_execution(
    execution_id: str,
    payload: EffortRequest,
    request: Request,
    ctx: dict = Depends(csrf_user),
    key: str = Header(..., alias="Idempotency-Key"),
):
    db = request.app.state.db
    body = {"action": "metadata", "executionId": execution_id, **payload.model_dump()}

    async def operation(session, now):
        result = await db.executions.update_one(
            {
                "_id": execution_id,
                "householdId": ctx["householdId"],
                "userId": ctx["user"]["_id"],
                "revision": payload.expectedRevision,
            },
            {
                "$set": {"stairs": payload.stairs, "effort": payload.effort, "updatedAt": now},
                "$inc": {"revision": 1},
            },
            session=session,
        )
        if not result.modified_count:
            raise conflict("Execução não encontrada ou alterada; recarregue")
        return {
            "executionId": execution_id,
            "revision": payload.expectedRevision + 1,
            "serverNow": now.isoformat().replace("+00:00", "Z"),
        }

    return await run_command(request, ctx, key, body, operation)


@app.exception_handler(Exception)
async def internal_error(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "internal_error",
                "message": "Não foi possível concluir a solicitação",
            }
        },
    )


from .analytics import create_analytics_router  # noqa: E402
from .timer_routes import router as timer_router  # noqa: E402

app.include_router(timer_router)
app.include_router(create_analytics_router(current_user), prefix="/api/v1")
app.include_router(create_import_router(current_user, csrf_user), prefix="/api/v1")
app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="frontend")
