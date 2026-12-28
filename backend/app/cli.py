from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime
from getpass import getpass
from pathlib import Path

from pwdlib import PasswordHash

from .config import get_settings
from .db import create_client, database, ensure_indexes


async def with_db(callback):
    settings = get_settings()
    client = create_client(settings)
    try:
        db = database(client, settings)
        await db.command("ping")
        return await callback(db, settings)
    finally:
        await client.close()


async def doctor():
    async def run(db, settings):
        hello = await db.client.admin.command("hello")
        transactions = bool(hello.get("setName") or hello.get("msg") == "isdbgrid")
        print(f"Atlas: conectado; banco selecionado: {settings.mongodb_db}")
        print(f"Transações: {'suportadas' if transactions else 'não confirmadas'}")
        return 0 if transactions else 2

    return await with_db(run)


async def migrate(apply: bool):
    async def run(db, settings):
        if not apply:
            print(f"Plano: validar índices em {settings.mongodb_db}; nenhum dado será apagado.")
            return 0
        await ensure_indexes(db)
        print("Índices criados/validados.")
        return 0

    return await with_db(run)


async def bootstrap_owner():
    login = input("Login do proprietário: ").strip()
    display_name = input("Nome para exibição: ").strip()
    password = getpass("Senha (mínimo 12 caracteres): ")
    confirm = getpass("Repita a senha: ")
    if not login or not display_name or len(password) < 12 or password != confirm:
        raise SystemExit("Dados inválidos ou senhas diferentes.")
    normalized = login.casefold()
    hashed = PasswordHash.recommended().hash(password)

    async def run(db, settings):
        if await db.users.find_one({}) or await db.households.find_one({}):
            raise SystemExit("Já existe usuário/casa; bootstrap recusado sem alteração.")
        household_id, user_id = str(uuid.uuid4()), str(uuid.uuid4())
        now = datetime.now(UTC)
        await db.households.insert_one(
            {
                "_id": household_id,
                "name": "Casa",
                "timezone": settings.app_timezone,
                "createdAt": now,
                "schemaVersion": 1,
            }
        )
        await db.users.insert_one(
            {
                "_id": user_id,
                "loginNormalized": normalized,
                "displayName": display_name,
                "passwordHash": hashed,
                "active": True,
                "createdAt": now,
                "schemaVersion": 1,
            }
        )
        await db.memberships.insert_one(
            {
                "_id": str(uuid.uuid4()),
                "householdId": household_id,
                "userId": user_id,
                "role": "owner",
                "active": True,
                "createdAt": now,
                "schemaVersion": 1,
            }
        )
        await db.timer_state.insert_one(
            {
                "_id": str(uuid.uuid4()),
                "householdId": household_id,
                "userId": user_id,
                "revision": 0,
                "foregroundId": None,
                "gapId": None,
                "schemaVersion": 1,
            }
        )
        print("Proprietário e casa inicial criados.")
        return 0

    return await with_db(run)


async def seed(file: Path):
    rows = json.loads(file.read_text(encoding="utf-8"))
    if len(rows) != 49 or len({row["legacyId"] for row in rows}) != len(rows):
        raise SystemExit("Catálogo inválido; esperado 49 legacyId únicos.")

    async def run(db, settings):
        household = await db.households.find_one({})
        if not household:
            raise SystemExit("Execute bootstrap-owner antes do seed.")
        for row in rows:
            await db.tasks.update_one(
                {"householdId": household["_id"], "legacyId": row["legacyId"]},
                {
                    "$setOnInsert": {
                        "_id": str(uuid.uuid4()),
                        "householdId": household["_id"],
                        **row,
                        "active": True,
                        "revision": 0,
                        "schemaVersion": 1,
                    }
                },
                upsert=True,
            )
        total = await db.tasks.count_documents({"householdId": household["_id"], "active": True})
        print(f"Tarefas ativas: {total} (esperado 49).")
        return 0 if total == 49 else 2

    return await with_db(run)


def main():
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="command", required=True)
    subs.add_parser("doctor")
    mig = subs.add_parser("migrate")
    group = mig.add_mutually_exclusive_group(required=True)
    group.add_argument("--plan", action="store_true")
    group.add_argument("--apply", action="store_true")
    subs.add_parser("bootstrap-owner")
    seed_parser = subs.add_parser("seed")
    seed_parser.add_argument("--file", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "doctor":
        return asyncio.run(doctor())
    if args.command == "migrate":
        return asyncio.run(migrate(args.apply))
    if args.command == "bootstrap-owner":
        return asyncio.run(bootstrap_owner())
    return asyncio.run(seed(args.file))


if __name__ == "__main__":
    sys.exit(main())
