from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.routers import reconciliation_router as api
from app.services.posted_balances import (
    compare,
    LedgerUnavailable,
    market_rules,
    read_accounts,
)


def test_operator():
    for roles in ("admin", [], ["customer"], None):
        with pytest.raises(HTTPException):
            api.operator({"roles": roles, "sub": "actor"})
    assert api.operator({"roles": ["admin"], "sub": "actor"}) == "actor"
    with pytest.raises(HTTPException):
        api.operator({"roles": ["admin"]})


@pytest.mark.parametrize(
    "policy",
    [
        "{}",
        '{"STN":{"ledger":0,"digits":2}}',
        '{"STN":{"ledger":4,"digits":3}}',
        '{"STN":{"ledger":4,"digits":2},"NGN":{"ledger":4,"digits":2}}',
    ],
)
def test_unsupported_policy(monkeypatch, policy):
    monkeypatch.setenv("RECONCILIATION_LEDGERS", policy)
    with pytest.raises(LedgerUnavailable):
        market_rules()
    monkeypatch.delenv("TIGERBEETLE_ADDRESSES", raising=False)
    with pytest.raises(LedgerUnavailable):
        read_accounts([1])


async def test_durable_comparison(test_db, monkeypatch):
    db = test_db
    migration = (
        Path(__file__).resolve().parents[2]
        / "database/migrations/001_create_event_store.sql"
    ).read_text()
    for name in ("reconciliation_runs", "discrepancies"):
        start = migration.index("CREATE TABLE IF NOT EXISTS " + name + " (")
        await db.execute(text(migration[start : migration.index(";", start)]))
    # Schema-local relation avoids modifying application account rows.
    await db.execute(
        text(
            "CREATE TABLE local_accounts (id uuid primary key, currency text,balance numeric,tigerbeetle_account_id text)"
        )
    )
    account = uuid4()
    await db.execute(
        text("INSERT INTO local_accounts VALUES (:id,'STN',12.34,'91')"),
        {"id": account},
    )
    await db.execute(text("ALTER TABLE accounts RENAME TO original_accounts"))
    await db.execute(text("ALTER TABLE local_accounts RENAME TO accounts"))
    await db.commit()
    monkeypatch.setenv("RECONCILIATION_LEDGERS", '{"STN":{"ledger":7,"digits":2}}')
    lookup = lambda ids: [
        SimpleNamespace(id=91, code=1, ledger=7, credits_posted=1500, debits_posted=265)
    ]
    with pytest.raises(LedgerUnavailable):
        await compare(db, [account], "actor", lambda ids: [])
    with pytest.raises(ValueError):
        await compare(db, [account, account], "actor", lookup)
    with pytest.raises(ValueError):
        await compare(db, [uuid4()], "actor", lookup)
    rid = await compare(db, [account], "actor", lookup)
    result = await api.by_id(db, rid)
    assert result.accounts_checked == 1 and result.discrepancies_found == 1
    assert result.discrepancies_remaining == 1
    diffs = await api.get_discrepancies(rid, False, "high", "actor", db)
    assert diffs[0].details["difference"] == "-0.01"
    assert (await api.statistics("actor", db))["unresolved_discrepancies"] == 1
    assert (await api.list_reconciliations(50, 0, "actor", db))["count"] == 1
    assert (await db.scalar(text("SELECT balance::text FROM accounts"))) == "12.34"
    await db.rollback()
    assert await db.scalar(text("SELECT count(*) FROM reconciliation_runs")) == 0

    rid = await compare(db, [account], "actor", lookup)
    await db.commit()
    assert (await api.by_id(db, rid)).discrepancies_found == 1
    with pytest.raises(HTTPException) as exc:
        await api.run_reconciliation(
            api.ReconciliationRequest(auto_resolve=True), "actor", db
        )
    assert exc.value.status_code == 422


async def test_ach_cross_unit_and_duplicate_rejection(monkeypatch):
    from app.services.reconciliation_service import ReconciliationService

    service = ReconciliationService()

    async def journal(*args):
        return {"run_id": "test"}

    monkeypatch.setattr(service, "_record_run", journal)
    inputs = [
        {"trace_number": "T1", "amount_cents": v}
        for v in (99, 100, 100, 101, "NaN", 0, 1.5)
    ]
    inputs.extend(
        [
            {"trace_number": "T1", "amount_cents": 100, "currency": "EUR"},
            {"trace_number": "T1", "amount": 2, "amount_cents": 100},
        ]
    )
    out = await service.reconcile_ach_returns(
        inputs, {"a": {"trace_number": "T1", "amount": "1.00"}}
    )
    assert out["matched_count"] == 1
    assert out["matched"][0]["source"]["amount_cents"] == 100
    assert out["residue_count"] == 8
