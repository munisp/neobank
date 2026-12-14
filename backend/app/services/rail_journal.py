"""Durable single-dispatch intents. Unknown outcomes never cause automatic re-posting."""
from contextlib import asynccontextmanager
from contextvars import ContextVar
from decimal import Decimal
from functools import wraps
from hashlib import sha256
from inspect import signature
import copy
import json
import os
import re
import uuid

import asyncpg


def digest(value):
    return sha256(value.encode()).hexdigest()


def encode(value):
    if isinstance(value, Decimal) and value.is_finite():
        return {"decimal": str(value)}
    raise ValueError("Invalid payment input")


class RailJournal:
    def __init__(self, pool=None, scope=None):
        self.pool = pool
        self.scope = scope or os.getenv("RAIL_SCOPE")

    @asynccontextmanager
    async def connection(self):
        if not self.scope or not self.scope.strip():
            raise RuntimeError("Trusted rail scope required")
        if self.pool is not None:
            async with self.pool.acquire() as db:
                yield db
        else:
            db = await asyncpg.connect(os.environ["RAIL_DATABASE_URL"], timeout=5, command_timeout=5)
            try:
                yield db
            finally:
                await db.close()

    async def claim(self, op, token, fingerprint, base):
        async with self.connection() as db:
            inserted = await db.fetchval("""INSERT INTO rail_intents
                (scope,operation,key_hash,request_hash,transfer_base) VALUES ($1,$2,$3,$4,$5)
                ON CONFLICT (scope,operation,key_hash) DO NOTHING RETURNING true""",
                self.scope, op, token, fingerprint, str(base))
            if inserted:
                return None
            row = await db.fetchrow("""SELECT request_hash,transfer_base,state,result::text AS result
                FROM rail_intents WHERE scope=$1 AND operation=$2 AND key_hash=$3""", self.scope, op, token)
            if not row or row["request_hash"] != fingerprint:
                return {"success": False, "status": "key_conflict"}
            if row["result"] is not None:
                return json.loads(row["result"])
            return review(int(row["transfer_base"]))

    async def change(self, base, old, new, data):
        async with self.connection() as db:
            result = await db.execute("""UPDATE rail_intents SET state=$4,updated_at=now(),
                legs=CASE WHEN $4='dispatching' THEN $5::jsonb ELSE legs END,
                result=CASE WHEN $4 IN ('confirmed','rejected') THEN $5::jsonb ELSE NULL END
                WHERE scope=$1 AND transfer_base=$2 AND state=$3""", self.scope,str(base),old,new,
                json.dumps(data,allow_nan=False))
            if result != "UPDATE 1":
                raise RuntimeError("Unexpected payment state")

    async def reconcile(self, base, ledger):
        async with self.connection() as db:
            raw = await db.fetchval("""SELECT legs::text FROM rail_intents
                WHERE scope=$1 AND transfer_base=$2 AND state='dispatching'""", self.scope,str(base))
        if not raw:
            return review(base)
        legs = json.loads(raw)
        actual = ledger.lookup_transfers([leg["id"] for leg in legs])
        if not legs or len(actual) != len(legs) or sorted(map(describe,actual),key=lambda v:v["id"]) != legs:
            return review(base)
        result = {"success":True, "status":"ledger_reconciled", "transfer_base":str(base),
                  "tigerbeetle_transfer_ids":[leg["id"] for leg in legs]}
        await self.change(base,"dispatching","confirmed",result)
        return result


def describe(transfer):
    return {name:int(getattr(transfer,name)) for name in (
        "id","debit_account_id","credit_account_id","ledger","code","amount","flags",
        "timeout","pending_id","user_data_64","user_data_32","user_data_128")}


def review(base):
    return {"success":False,"status":"review_required","transfer_base":str(base)}


current = ContextVar("rail_operation")


async def submit(ledger, transfers):
    attempt = current.get()
    base = attempt["base"]
    if not transfers or [t.id for t in transfers] != list(range(base,base+len(transfers))):
        raise ValueError("Invalid ledger sequence")
    attempt["sent"] = True
    await attempt["journal"].change(base,"claimed","dispatching",list(map(describe,transfers)))
    return ledger.create_transfers_batch(transfers)


def protected(fn):
    sig = signature(fn)

    @wraps(fn)
    async def run(self, *args, idempotency_key=None, **kwargs):
        if not isinstance(idempotency_key,str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}",idempotency_key):
            return {"success":False,"status":"invalid_key"}
        try:
            args,kwargs = copy.deepcopy((args,kwargs))
            bound = sig.bind(self,*args,**kwargs)
            bound.apply_defaults()
            params = dict(bound.arguments)
            del params["self"]
            fingerprint = digest(json.dumps(params,sort_keys=True,default=encode,allow_nan=False))
        except (ValueError,TypeError):
            return {"success":False,"status":"invalid_input"}
        journal = self.journal
        base = uuid.uuid4().int
        prior = await journal.claim(fn.__name__,digest(idempotency_key),fingerprint,base)
        if prior is not None:
            return prior
        attempt = dict(base=base,journal=journal,sent=False)
        token = current.set(attempt)
        try:
            try:
                result = await fn(self,*args,**kwargs)
            except (ValueError,TypeError,KeyError,ArithmeticError):
                result = {"success":False}
            if not attempt["sent"]:
                result = {"success":False,"status":"rejected","error":"Invalid request or rail configuration"}
                await journal.change(base,"claimed","rejected",result)
            elif result.get("success") is True:
                await journal.change(base,"dispatching","confirmed",result)
            else:
                return review(base)
            return result
        finally:
            current.reset(token)
    return run
