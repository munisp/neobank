"""Compare posted customer liabilities without moving money or rewriting balances."""

import asyncio
import os
import json
from decimal import Decimal
from uuid import uuid4
from sqlalchemy import text


class LedgerUnavailable(Exception):
    pass


def read_accounts(ids):
    if not os.environ.get("TIGERBEETLE_ADDRESSES") or os.environ.get(
        "TIGERBEETLE_DISABLED", ""
    ).lower() in ("1", "yes", "true"):
        raise LedgerUnavailable("Configure an explicit ledger endpoint")
    from app.infrastructure.tigerbeetle_client import TigerBeetleClient

    return TigerBeetleClient().client.lookup_accounts(ids)


def market_rules():
    # Local account columns support a maximum of two decimal places.
    try:
        data = json.loads(os.getenv("RECONCILIATION_LEDGERS", "{}"))
    except ValueError as error:
        raise LedgerUnavailable("Malformed ledger configuration") from error
    if not isinstance(data, dict) or not data:
        raise LedgerUnavailable("Configure ledger and scale per currency")
    for currency, spec in data.items():
        if (
            len(currency) != 3
            or not currency.isascii()
            or not currency.isalpha()
            or not currency.isupper()
            or not isinstance(spec, dict)
            or type(spec.get("ledger")) is not int
            or not 0 < spec["ledger"] < 2**32
            or type(spec.get("digits")) is not int
            or not 0 <= spec["digits"] <= 2
        ):
            raise LedgerUnavailable("Invalid deployment policy")
    if len({s["ledger"] for s in data.values()}) != len(data):
        raise LedgerUnavailable("Currencies must use distinct ledgers")
    return data


async def compare(db, account_ids, operator, lookup=read_accounts):
    if not operator:
        raise LedgerUnavailable("Operator identity required")
    policy = market_rules()
    if account_ids is not None and (
        not account_ids or len(set(account_ids)) != len(account_ids)
    ):
        raise ValueError("Specify distinct accounts")
    query = "SELECT id, currency, balance, tigerbeetle_account_id FROM accounts"
    args = {}
    if account_ids is not None:
        query += " WHERE id = ANY(CAST(:ids AS uuid[]))"
        args["ids"] = account_ids
    # Read once, then verify the snapshot again before committing observations.
    query += " ORDER BY id LIMIT 1001"
    records = (await db.execute(text(query), args)).all()
    if (
        not records
        or len(records) > 1000
        or (account_ids is not None and len(records) != len(account_ids))
    ):
        raise ValueError("Select between 1 and 1000 existing accounts")
    ids = []
    for row in records:
        raw = row.tigerbeetle_account_id
        if (
            not raw
            or not raw.isascii()
            or not raw.isdigit()
            or not 0 < int(raw) < 2**128 - 1
            or row.currency not in policy
        ):
            raise LedgerUnavailable("Account mapping missing")
        ids.append(int(raw))
    if len(ids) != len(set(ids)):
        raise LedgerUnavailable("Duplicate ledger mapping")
    observed = await asyncio.wait_for(asyncio.to_thread(lookup, ids), timeout=10)
    by_id = {a.id: a for a in observed}
    if len(observed) != len(ids) or set(by_id) != set(ids):
        raise LedgerUnavailable("Incomplete ledger snapshot")
    if (await db.execute(text(query + " FOR SHARE"), args)).all() != records:
        raise LedgerUnavailable("Snapshot changed during reconciliation")
    run_id = uuid4()
    discrepancies = []
    for ident, row in zip(ids, records):
        remote = by_id[ident]
        rule = policy[row.currency]
        if remote.ledger != rule["ledger"] or remote.code != 1:
            raise LedgerUnavailable("Currency ledger mismatch")
        posted = Decimal(remote.credits_posted - remote.debits_posted).scaleb(
            -rule["digits"]
        )
        if row.balance != posted:
            discrepancies.append(
                dict(
                    run=run_id,
                    account=str(row.id),
                    pg=row.balance,
                    tb=posted,
                    delta=row.balance - posted,
                )
            )
    await db.execute(
        text("""
        INSERT INTO reconciliation_runs(id,run_date,status,completed_at,accounts_checked,
          discrepancies_found,manual_review_required,results)
        VALUES (:run,CURRENT_DATE,'COMPLETED',clock_timestamp(),:n,:count,:count,CAST(:details AS jsonb))
    """),
        dict(
            run=run_id,
            n=len(ids),
            count=len(discrepancies),
            details=json.dumps(
                {
                    "scope": "posted_customer_liabilities",
                    "operator": str(operator),
                    "ledgers": policy,
                }
            ),
        ),
    )
    if discrepancies:
        await db.execute(
            text("""
          INSERT INTO discrepancies(reconciliation_run_id,account_id,pg_balance,tb_balance,difference,status)
          VALUES (:run,:account,:pg,:tb,:delta,'MANUAL_REVIEW')
        """),
            discrepancies,
        )
    return run_id
