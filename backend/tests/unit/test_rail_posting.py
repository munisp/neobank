from decimal import Decimal as D
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch, AsyncMock
from types import SimpleNamespace
from tigerbeetle import CreateTransferStatus, TransferFlags
from app.infrastructure.tigerbeetle_client import TigerBeetleClient
from app.services.ach_processing_service_tigerbeetle import ACHProcessingServiceTigerBeetle, ACHDirection, ACHSECCode
from app.services.bill_payment_service_tigerbeetle import BillPaymentServiceTigerBeetle, BillCategory
from app.services.fx_service_tigerbeetle import FXServiceTigerBeetle


class TestRailPosting(IsolatedAsyncioTestCase):
    def setUp(self):
        self.tb = object.__new__(TigerBeetleClient)
        self.client = self.tb._client = Mock()
        self.client.create_transfers.side_effect = lambda ts: [
            SimpleNamespace(status=CreateTransferStatus.CREATED) for _ in ts]
        self.ach = ACHProcessingServiceTigerBeetle()
        self.bill = BillPaymentServiceTigerBeetle()
        self.fx = FXServiceTigerBeetle(lambda a,b: D("0.92"))
        self.ach.journal = self.bill.journal = self.fx.journal = AsyncMock()
        self.ach.journal.claim.return_value = None
        self.ach.tb = self.bill.tb = self.fx.tb = self.tb
        env = patch.dict("os.environ", ACH_FEE_ACCOUNT_ID="603", BILL_PAY_FEE_ACCOUNT_ID="703",
                         FX_USD_CLEARING_ID="803", FX_EUR_CLEARING_ID="804",
                         FX_USD_FEE_ID="805", FX_USD_SPREAD_ID="806")
        env.start()
        self.addCleanup(env.stop)

    def batch(self):
        ts = self.client.create_transfers.call_args.args[0]
        self.assertTrue(all(t.flags & TransferFlags.LINKED for t in ts[:-1]))
        self.assertFalse(ts[-1].flags & TransferFlags.LINKED)
        return ts

    async def test_ach_and_return(self):
        for code in ACHSECCode:
            for direction in ACHDirection:
                result = await self.ach.initiate_ach_transfer(601,602,D("10"),direction,code,"entry",idempotency_key="unit-key")
                self.assertTrue(result["success"])
                hold, fee = self.batch()
                self.assertEqual((hold.amount, fee.amount, fee.credit_account_id), (1000,25,603))
                self.assertEqual(hold.ledger, fee.ledger)
                self.client.lookup_transfers.return_value = [hold]
                self.assertEqual((await self.ach.return_ach_transfer(hold.id,"R01","test"))["status"], "hold_voided")
                self.assertEqual(self.batch()[0].pending_id,hold.id)
        self.client.lookup_transfers.return_value = []
        self.assertFalse((await self.ach.return_ach_transfer(1,"R01","test"))["success"])

    async def test_batches(self):
        rows = [dict(from_account_id=601,to_account_id=602,amount="4.99",direction="debit",sec_code=code)
                for code in ("ppd","ccd","web")]
        self.assertTrue((await self.ach.process_ach_batch(rows,{},idempotency_key="unit-key"))["success"])
        self.assertEqual(len(self.batch()),6)
        bills = [dict(biller_account_id=702,amount="10",category=c.value) for c in BillCategory]
        self.assertTrue((await self.bill.process_multi_biller_batch(701,bills,idempotency_key="unit-key"))["success"])
        self.assertEqual(len(self.batch()),10)
        for bad in ([], [dict(bills[0], amount="-1")], [dict(bills[0], biller_account_id=703)]):
            self.assertFalse((await self.bill.process_multi_biller_batch(701,bad,idempotency_key="unit-key"))["success"])
        self.assertEqual(self.client.create_transfers.call_count,2)

    async def test_bill(self):
        for category in BillCategory:
            result = await self.bill.pay_bill(701,"vendor",702,D("1.01"),category,"ref",idempotency_key="unit-key")
            self.assertTrue(result["success"])
            principal, fee = self.batch()
            self.assertEqual((principal.amount,fee.credit_account_id,fee.amount),(101,703,100))
        self.client.create_transfers.side_effect = lambda ts: []
        self.assertFalse((await self.bill.pay_bill(701,"vendor",702,D("1"),category,"ref",idempotency_key="unit-key"))["success"])

    async def test_fx(self):
        args = (801,802,D("100"),"USD","EUR","a","b","c")
        self.assertFalse((await FXServiceTigerBeetle(journal=self.fx.journal).execute_fx_transfer(*args,idempotency_key="unit-key"))["success"])
        self.assertTrue((await self.fx.execute_fx_transfer(*args,idempotency_key="unit-key"))["success"])
        self.assertEqual([(t.ledger,t.amount) for t in self.batch()],[(4,10000),(5,9062),(4,1550),(4,138)])
        self.client.create_transfers.side_effect = TimeoutError()
        self.assertFalse((await self.fx.execute_fx_transfer(*args,idempotency_key="unit-key"))["success"])
