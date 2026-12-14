"""Disposable loopback migration and posted-balance acceptance. Run from backend."""
import asyncio
import os
from pathlib import Path
import sys
from uuid import uuid4
import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession

URL = "postgresql://postgres:fixture@127.0.0.1:54949/postgres"
MIGRATION = Path(__file__).resolve().parents[1] / "database/migrations/001_create_event_store.sql"


async def verify(migration_only=False):
    if os.environ.get("ENVIRONMENT") != "testing":
        raise RuntimeError("Disposable fixture required")
    schema = "check_" + uuid4().hex
    conn = await asyncpg.connect(URL)
    await conn.execute(f"CREATE SCHEMA {schema}")
    try:
        await conn.execute(f"SET search_path TO {schema}")
        async with conn.transaction():
            await conn.execute(MIGRATION.read_text())
            assert await conn.fetchval("SELECT get_next_version('fixture')") == 1
            assert await conn.fetchval("SELECT cleanup_expired_idempotency_keys()") == 0
            assert await conn.fetchval("SELECT count(*) FROM information_schema.tables WHERE table_schema=$1",schema) == 8
        print("Full 001 event-store migration passed",flush=True)
        if migration_only:
            return
        if os.getenv("TIGERBEETLE_ADDRESSES") != "127.0.0.1:3902" or os.getenv("TIGERBEETLE_CLUSTER_ID") != "0":
            raise RuntimeError("Dedicated loopback test ledger required")
        from app.infrastructure.tigerbeetle_client import tigerbeetle_client as ledger
        from app.services.posted_balances import compare, LedgerUnavailable
        engine = create_async_engine(URL.replace("postgresql:", "postgresql+asyncpg:"), connect_args={"server_settings":{"search_path":schema}})
        try:
            assert ledger.create_account(101,7,2)
            assert ledger.create_account(102,7,1)
            assert ledger.create_transfer(301,101,102,1234,7,1) is None
            assert ledger.create_transfer(301,101,102,1234,7,1) is not None
            assert ledger.lookup_account(102).credits_posted == 1234
            # Independent accounts keep the original reconciliation fixture unchanged.
            assert ledger.create_account(201, 7, 2)
            assert ledger.create_account(202, 7, 1)
            for hold, capture, expected in [(401, 0, 500), (403, 125, 625), (405, None, 625)]:
                assert ledger.create_pending_transfer(hold, 201, 202, 500, 7, 1) is None
                assert ledger.lookup_account(201).debits_pending == 500
                assert ledger.lookup_account(202).credits_pending == 500
                if capture is None:
                    assert ledger.void_pending_transfer(hold + 1, hold) is None
                else:
                    assert ledger.post_pending_transfer(hold + 1, hold, capture) is None
                assert ledger.post_pending_transfer(hold + 10, hold) is not None
                debit, credit = ledger.lookup_account(201), ledger.lookup_account(202)
                assert debit.debits_pending == credit.credits_pending == 0
                assert debit.debits_posted == credit.credits_posted == expected
            print("Full and partial capture, void and repeat resolution passed", flush=True)
            from decimal import Decimal
            from app.services.card_service_tigerbeetle import CardServiceTigerBeetle, CARD_LEDGER
            assert ledger.create_account(501, CARD_LEDGER, 1)
            assert ledger.create_account(502, CARD_LEDGER, 2)
            os.environ["CARD_CLEARING_ACCOUNT_ID"] = "502"
            from app.services.card_journal import CardJournal
            await conn.execute(MIGRATION.with_name("004_card_intents.sql").read_text())
            pool = await asyncpg.create_pool(URL, min_size=1, max_size=3, server_settings={"search_path": schema})
            cards = CardServiceTigerBeetle(CardJournal(pool, "test"))
            hold = await cards.authorize_transaction("fixture", 501, Decimal("5.00"), "store", "retail", idempotency_key="sample-01")
            assert hold["success"] and ledger.lookup_account(501).debits_pending == 500
            cards = CardServiceTigerBeetle(CardJournal(pool, "test"))
            attempts = await asyncio.gather(*(cards.settle_transaction(hold["auth_id"], Decimal("3.25")) for _ in range(2)))
            assert sum(x["success"] for x in attempts) == 1
            capture = next(x for x in attempts if x["success"])
            assert capture["success"] and ledger.lookup_account(501).debits_pending == 0
            assert not (await cards.settle_transaction(hold["auth_id"]))["success"]
            assert ledger.lookup_account(501).debits_posted == ledger.lookup_account(502).credits_posted == 325
            assert not (await cards.process_chargeback(hold["auth_id"], "test", Decimal("3.26")))["success"]
            assert (await cards.process_chargeback(hold["auth_id"], "test"))["success"]
            assert not (await cards.process_chargeback(hold["auth_id"], "test"))["success"]
            assert ledger.lookup_account(501).credits_posted == 325
            from app.services.rail_journal import RailJournal
            await conn.execute(MIGRATION.with_name("005_rail_intents.sql").read_text())
            journal = RailJournal(pool,"test")
            print("Persistent card hold, competing captures and bounded reversal passed", flush=True)
            from app.services.ach_processing_service_tigerbeetle import ACHProcessingServiceTigerBeetle, ACHDirection, ACHSECCode
            from app.services.bill_payment_service_tigerbeetle import BillPaymentServiceTigerBeetle, BillCategory
            from app.services.fx_service_tigerbeetle import FXServiceTigerBeetle
            for rail, accounts in [(2,[601,602,603]),(3,[701,702,703]),(4,[801,803,805,806]),(5,[802,804])]:
                for aid in accounts:
                    assert ledger.create_account(aid, rail, 1)
            os.environ.update(ACH_FEE_ACCOUNT_ID="603", BILL_PAY_FEE_ACCOUNT_ID="703",
                              FX_USD_CLEARING_ID="803", FX_EUR_CLEARING_ID="804",
                              FX_USD_FEE_ID="805", FX_USD_SPREAD_ID="806")
            ach = ACHProcessingServiceTigerBeetle(journal=journal)
            entry = await ach.initiate_ach_transfer(601,602,Decimal("10"),ACHDirection.DEBIT,ACHSECCode.PPD,"fixture",idempotency_key="ach-entry")
            assert entry["success"] and ledger.lookup_account(601).debits_pending == 1000
            assert (await ach.return_ach_transfer(entry["ach_id"],"R01","fixture"))["success"]
            assert ledger.lookup_account(601).debits_pending == 0
            assert ledger.lookup_account(603).credits_posted == 25
            bill = BillPaymentServiceTigerBeetle(journal=journal)
            bill_args = (701,"vendor",702,Decimal("10"),BillCategory.UTILITY,"fixture")
            receipt = await bill.pay_bill(*bill_args,idempotency_key="bill-once")
            assert receipt["success"]
            restarted = BillPaymentServiceTigerBeetle(journal=RailJournal(pool,"test"))
            assert receipt == await restarted.pay_bill(*bill_args,idempotency_key="bill-once")
            conflict = await bill.pay_bill(701,"vendor",702,Decimal("11"),BillCategory.UTILITY,"fixture",idempotency_key="bill-once")
            assert conflict["status"] == "key_conflict"
            assert ledger.lookup_account(702).credits_posted == 1000
            assert ledger.lookup_account(703).credits_posted == 100
            assert not (await bill.pay_bill(701,"vendor",799,Decimal("10"),BillCategory.UTILITY,"fixture",idempotency_key="bad-bill"))["success"]
            assert ledger.lookup_account(703).credits_posted == 100
            fx = FXServiceTigerBeetle(lambda a,b: Decimal("0.92"),journal=journal)
            assert (await fx.execute_fx_transfer(801,802,Decimal("100"),"USD","EUR","a","b","c",idempotency_key="fx-trade"))["success"]
            assert ledger.lookup_account(801).debits_posted == 11550
            assert ledger.lookup_account(802).credits_posted == 9062
            assert ledger.lookup_account(806).credits_posted == 138
            await pool.close()
            print("Durable bill replay and conflict passed",flush=True)
            print("ACH void, linked bill rollback and FX posting passed", flush=True)
            await conn.execute("CREATE TABLE accounts(id uuid primary key, currency text,balance numeric,tigerbeetle_account_id text)")
            account = uuid4()
            await conn.execute("INSERT INTO accounts VALUES ($1,'STN',12.34,'102')",account)
            os.environ["RECONCILIATION_LEDGERS"] = '{"STN":{"ledger":7,"digits":2}}'
            async with AsyncSession(engine) as db:
                await compare(db,[account],"fixture")
                await db.commit()
                assert await conn.fetchval("SELECT discrepancies_found FROM reconciliation_runs") == 0
                await conn.execute("UPDATE accounts SET balance=12.35")
                await compare(db,[account],"fixture")
                await db.commit()
                assert await conn.fetchval("SELECT count(*) FROM discrepancies WHERE status='MANUAL_REVIEW' AND difference=0.01") == 1
                assert await conn.fetchval("SELECT balance=12.35 FROM accounts")
                await conn.execute("UPDATE accounts SET tigerbeetle_account_id='103'")
                try:
                    await compare(db,[account],"fixture")
                except LedgerUnavailable:
                    await db.rollback()
                else:
                    raise AssertionError("Missing ledger account was accepted")
                assert await conn.fetchval("SELECT count(*) FROM reconciliation_runs") == 2
            print("Live STN transfer, replay, reconciliation, discrepancy and missing-account checks passed")
        finally:
            await engine.dispose()
            ledger.client.close()
    finally:
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


if __name__ == "__main__":
    asyncio.run(verify(sys.argv[1:] == ["--migration-only"]))
