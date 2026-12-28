from pymongo import AsyncMongoClient
from pymongo.write_concern import WriteConcern

from .config import Settings


def create_client(settings: Settings) -> AsyncMongoClient:
    return AsyncMongoClient(
        settings.mongodb_uri.get_secret_value(),
        tz_aware=True,
        serverSelectionTimeoutMS=8_000,
        connectTimeoutMS=8_000,
        socketTimeoutMS=15_000,
        maxPoolSize=20,
        retryWrites=True,
    )


def database(client: AsyncMongoClient, settings: Settings):
    return client.get_database(settings.mongodb_db, write_concern=WriteConcern("majority"))


async def ensure_indexes(db) -> None:
    await db.users.create_index("loginNormalized", unique=True, name="uq_user_login")
    await db.memberships.create_index(
        [("householdId", 1), ("userId", 1)], unique=True, name="uq_membership"
    )
    await db.auth_sessions.create_index("tokenHash", unique=True, name="uq_session_token_hash")
    await db.auth_sessions.create_index("expiresAt", expireAfterSeconds=0, name="ttl_auth_sessions")
    await db.tasks.create_index(
        [("householdId", 1), ("legacyId", 1)],
        unique=True,
        partialFilterExpression={"legacyId": {"$type": "string"}},
        name="uq_task_legacy",
    )
    await db.tasks.create_index(
        [("householdId", 1), ("active", 1), ("groupOrder", 1), ("position", 1), ("_id", 1)],
        name="tasks_ordered",
    )
    await db.checklist.create_index(
        [("householdId", 1), ("frequency", 1), ("periodStart", 1), ("taskId", 1)],
        unique=True,
        name="uq_checklist_period_task",
    )
    await db.timer_state.create_index(
        [("householdId", 1), ("userId", 1)], unique=True, name="uq_timer_state"
    )
    await db.executions.create_index(
        [("householdId", 1), ("userId", 1)],
        unique=True,
        partialFilterExpression={"foreground": True},
        name="uq_foreground_execution",
    )
    await db.executions.create_index(
        [("householdId", 1), ("userId", 1), ("status", 1), ("completedAt", -1), ("_id", -1)],
        name="execution_history",
    )
    await db.intervals.create_index(
        [("householdId", 1), ("userId", 1), ("executionId", 1), ("startAt", 1)],
        name="execution_intervals",
    )
    await db.intervals.create_index(
        [("householdId", 1), ("userId", 1), ("executionId", 1)],
        unique=True,
        partialFilterExpression={"open": True, "executionId": {"$type": "string"}},
        name="uq_open_execution_interval",
    )
    await db.commands.create_index(
        [("householdId", 1), ("userId", 1), ("key", 1)], unique=True, name="uq_idempotency"
    )
    await db.commands.create_index("expiresAt", expireAfterSeconds=0, name="ttl_commands")
