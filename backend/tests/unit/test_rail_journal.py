import asyncio
from decimal import Decimal as D
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from uuid import uuid4
import asyncpg
from tigerbeetle import CreateTransferStatus
from app.infrastructure.tigerbeetle_client import TigerBeetleClient
from app.services.rail_journal import RailJournal
from app.services.bill_payment_service_tigerbeetle import BillPaymentServiceTigerBeetle, BillCategory
from app.services.ach_processing_service_tigerbeetle import ACHProcessingServiceTigerBeetle, ACHSECCode, ACHDirection
from app.services.fx_service_tigerbeetle import FXServiceTigerBeetle


class TestRailJournal(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        url = os.environ["NEOBANK_TEST_DATABASE_URL"].replace("postgresql+asyncpg:", "postgresql:")
        schema = "rail_" + uuid4().hex
        db = await asyncpg.connect(url)
        self.addAsyncCleanup(db.close)
        await db.execute(f"CREATE SCHEMA {schema}")
        self.addAsyncCleanup(db.execute,f"DROP SCHEMA {schema} CASCADE")
        await db.execute(f"SET search_path TO {schema}")
        ddl = (Path(__file__).resolve().parents[2]/"database/migrations/005_rail_intents.sql").read_text()
        await db.execute(ddl)
        await db.execute(ddl)
        self.pool = await asyncpg.create_pool(url,min_size=1,max_size=4,server_settings={"search_path":schema})
        self.addAsyncCleanup(self.pool.close)
        self.tb = object.__new__(TigerBeetleClient)
        self.client = self.tb._client = Mock()
        self.client.create_transfers.side_effect = lambda ts: [
            SimpleNamespace(status=CreateTransferStatus.CREATED) for _ in ts]
        env = patch.dict("os.environ", ACH_FEE_ACCOUNT_ID="603", BILL_PAY_FEE_ACCOUNT_ID="703",
                         FX_USD_CLEARING_ID="803", FX_EUR_CLEARING_ID="804",
                         FX_USD_FEE_ID="805", FX_USD_SPREAD_ID="806")
        env.start()
        self.addCleanup(env.stop)

    def service(self, cls, scope="market-a", **kwargs):
        service = cls(journal=RailJournal(self.pool,scope), **kwargs)
        service.tb = self.tb
        return service

    async def bill(self, amount="10", key="retry-bill", scope="market-a"):
        return await self.service(BillPaymentServiceTigerBeetle,scope).pay_bill(
            701,"vendor",702,D(amount),BillCategory.UTILITY,"ref",idempotency_key=key)

    async def test_competing_restarts(self):
        attempts = await asyncio.gather(*(self.bill() for _ in range(12)))
        receipt = await self.bill()
        self.assertTrue(receipt["success"])
        self.assertTrue(all(r==receipt or r["status"]=="review_required" for r in attempts))
        self.assertEqual((await self.bill("11"))["status"],"key_conflict")
        self.client.create_transfers.assert_called_once()
        self.assertNotEqual(receipt["payment_id"],(await self.bill(scope="market-b"))["payment_id"])
        self.assertEqual(self.client.create_transfers.call_count,2)

    async def test_lost_reply(self):
        self.client.create_transfers.side_effect = TimeoutError()
        first = await self.bill()
        self.assertEqual(first["status"],"review_required")
        self.assertEqual(first,await self.bill())
        base = int(first["transfer_base"])
        legs = self.client.create_transfers.call_args.args[0]
        journal = RailJournal(self.pool,"market-a")
        self.client.lookup_transfers.return_value = legs[:1]
        self.assertFalse((await journal.reconcile(base,self.tb))["success"])
        self.client.lookup_transfers.return_value = legs[::-1]
        legs[0].amount += 1
        self.assertFalse((await journal.reconcile(base,self.tb))["success"])
        legs[0].amount -= 1
        self.assertFalse((await RailJournal(self.pool,"other").reconcile(base,self.tb))["success"])
        receipt = await journal.reconcile(base,self.tb)
        self.assertEqual(receipt["status"],"ledger_reconciled")
        self.assertEqual(receipt,await self.bill())
        self.client.create_transfers.assert_called_once()

    async def test_replays(self):
        rate = Mock(return_value=D("0.92"))
        async def invoke():
            ach = self.service(ACHProcessingServiceTigerBeetle)
            bill = self.service(BillPaymentServiceTigerBeetle)
            fx = self.service(FXServiceTigerBeetle,rate_source=rate)
            return [
                await ach.initiate_ach_transfer(601,602,D("1"),ACHDirection.DEBIT,ACHSECCode.PPD,"test",idempotency_key="transfer"),
                await ach.process_ach_batch([dict(amount="3",direction="credit",sec_code="ccd",from_account_id=601,to_account_id=602)],{},idempotency_key="ach-batch"),
                await bill.process_multi_biller_batch(701,[dict(amount="9",category="utility",biller_account_id=702)],idempotency_key="bill-batch"),
                await fx.execute_fx_transfer(801,802,D("100"),"USD","EUR","a","b","c",idempotency_key="fx-order")]
        results = await invoke()
        self.assertTrue(all(x["success"] for x in results))
        rate.return_value = D("0.85")
        self.assertEqual(results,await invoke())
        rate.assert_called_once()
        self.assertEqual(self.client.create_transfers.call_count,4)

    async def test_reject(self):
        self.assertEqual((await self.bill(key=None))["status"],"invalid_key")
        self.assertEqual((await self.bill("-1"))["status"],"rejected")
        self.assertEqual((await self.bill("-1"))["status"],"rejected")
        self.assertEqual((await self.bill())["status"],"key_conflict")
        self.client.create_transfers.assert_not_called()
