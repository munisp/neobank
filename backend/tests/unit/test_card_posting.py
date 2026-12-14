from decimal import Decimal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch
from types import SimpleNamespace

from tigerbeetle import CreateTransferStatus, TransferFlags
from app.infrastructure.tigerbeetle_client import TigerBeetleClient
from app.services.card_service_tigerbeetle import CardServiceTigerBeetle


class TestCardPosting(IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = CardServiceTigerBeetle()
        self.service.tb = object.__new__(TigerBeetleClient)
        self.send = self.service.tb._client = Mock()
        self.send.create_transfers.return_value = [SimpleNamespace(status=CreateTransferStatus.CREATED)]
        env = patch.dict("os.environ", CARD_CLEARING_ACCOUNT_ID="201")
        env.start()
        self.addCleanup(env.stop)

    async def authorize(self, amount="12.34", foreign=False):
        return await self.service.authorize_transaction("card", 101, Decimal(amount),
                                                        "store", "retail", foreign)

    async def test_capture(self):
        for final, expected in [(None, (1 << 128) - 1), (Decimal("3.10"), 310)]:
            hold = (await self.authorize())["auth_id"]
            reserve = self.send.create_transfers.call_args.args[0][0]
            self.assertEqual((reserve.credit_account_id, reserve.amount), (201, 1234))
            result = await self.service.settle_transaction(hold, final)
            self.assertTrue(result["success"])
            post = self.send.create_transfers.call_args.args[0][0]
            self.assertEqual((post.pending_id, post.flags, post.amount),
                             (hold, TransferFlags.POST_PENDING_TRANSFER, expected))
            self.assertFalse((await self.service.settle_transaction(hold))["success"])
        self.assertEqual(self.send.create_transfers.call_count, 4)

    async def test_no_false_settlement(self):
        hold = (await self.authorize())["auth_id"]
        for amount in ("0", "-2", "12.35", "0.001", "NaN"):
            self.assertFalse((await self.service.settle_transaction(hold, Decimal(amount)))["success"])
        self.assertEqual(self.send.create_transfers.call_count, 1)
        self.send.create_transfers.side_effect = TimeoutError()
        self.assertFalse((await self.service.settle_transaction(hold))["success"])
        self.assertEqual(self.service.authorizations[hold]["status"], "review_required")
        self.assertFalse((await self.service.settle_transaction(hold))["success"])
        self.assertEqual(self.send.create_transfers.call_count, 2)

    async def test_no_invalid_holds(self):
        self.assertFalse((await self.authorize("1.001"))["success"])
        self.assertFalse((await self.authorize(foreign=True))["success"])
        with patch.dict("os.environ", CARD_CLEARING_ACCOUNT_ID=""):
            self.assertFalse((await self.authorize())["success"])
        self.send.create_transfers.assert_not_called()

    async def test_incomplete_hold(self):
        self.send.create_transfers.return_value = []
        result = await self.authorize()
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "review_required")
        self.assertFalse(self.service.authorizations)

    async def test_fx_quote_cent_consistency(self):
        from app.services.fx_service_tigerbeetle import FXServiceTigerBeetle
        quote = await FXServiceTigerBeetle().get_fx_quote("USD", "EUR", Decimal("12.34"))
        self.assertEqual(quote["fee"], 15.06)
        self.assertEqual(quote["spread"], 0.17)
