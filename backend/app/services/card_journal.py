"""Commit each intent before calling the ledger. Never hold a DB lock over I/O."""
import json
import os
from contextlib import asynccontextmanager
import asyncpg


class CardJournal:
    def __init__(self, pool=None, scope=None):
        self.pool = pool
        self.scope = scope or os.getenv("CARD_LEDGER_SCOPE")

    @asynccontextmanager
    async def connection(self):
        if not self.scope:
            raise RuntimeError("Dedicated card ledger scope required")
        if self.pool is not None:
            async with self.pool.acquire() as db:
                yield db
        else:
            db = await asyncpg.connect(os.environ["CARD_DATABASE_URL"], timeout=5, command_timeout=5)
            try:
                yield db
            finally:
                await db.close()

    async def read(self, key):
        async with self.connection() as db:
            data = await db.fetchval("SELECT details::text FROM card_intents WHERE scope=$1 AND auth_id=$2",
                                     self.scope, str(key))
            return json.loads(data) if data else None

    async def change(self, key, previous, state, data):
        body = json.dumps(dict(data, status=state), allow_nan=False)
        async with self.connection() as db:
            if previous is None:
                result = await db.execute("""INSERT INTO card_intents(scope,auth_id,state,details)
                    VALUES ($1,$2,$3,$4::jsonb) ON CONFLICT DO NOTHING""",
                    self.scope, str(key), state, body)
                return result == "INSERT 0 1"
            result = await db.execute("""UPDATE card_intents SET state=$3,details=$4::jsonb,updated_at=now()
                WHERE scope=$1 AND auth_id=$2 AND state=$5""", self.scope, str(key), state, body, previous)
            return result == "UPDATE 1"
