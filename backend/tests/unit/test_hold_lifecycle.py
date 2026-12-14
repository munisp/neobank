"""Ledger adapter tests with real SDK structs and isolated transport."""
from decimal import Decimal, localcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
from tigerbeetle import CreateTransferStatus, TransferFlags, Account
from app.infrastructure.tigerbeetle_client import TigerBeetleClient


class TestHoldLifecycle(TestCase):
    def setUp(self):
        self.adapter = object.__new__(TigerBeetleClient)
        self.transport = self.adapter._client = Mock()
        self.ok = SimpleNamespace(status=CreateTransferStatus.CREATED)
        self.transport.create_transfers.return_value = [self.ok]

    def last(self):
        return self.transport.create_transfers.call_args.args[0][0]

    def test_reserve(self):
        self.assertIsNone(self.adapter.create_pending_transfer(1, 2, 3, 450, 7, 1, 60, 25))
        t = self.last()
        self.assertEqual((t.flags, t.timeout, t.amount, t.user_data_64),
                         (TransferFlags.PENDING, 60, 450, 25))

    def test_full_capture(self):
        self.assertIsNone(self.adapter.post_pending_transfer(2, 1))
        t = self.last()
        self.assertEqual((t.flags, t.pending_id, t.amount),
                         (TransferFlags.POST_PENDING_TRANSFER, 1, (1 << 128) - 1))

    def test_partial_and_void(self):
        self.assertIsNone(self.adapter.post_pending_transfer(2, 1, 40))
        self.assertEqual(self.last().amount, 40)
        self.assertIsNone(self.adapter.void_pending_transfer(4, 3))
        t = self.last()
        self.assertEqual((t.flags, t.pending_id, t.amount),
                         (TransferFlags.VOID_PENDING_TRANSFER, 3, 0))

    def test_invalid_capture(self):
        for n in (-1, False, 1.5, 1 << 128, (1 << 128) - 1):
            self.assertIsNotNone(self.adapter.post_pending_transfer(2, 1, n))
        self.transport.create_transfers.assert_not_called()

    def test_invalid_reservation(self):
        for n in (0, -1, True, 1 << 128, 1.5):
            self.assertIsNotNone(self.adapter.create_pending_transfer(1, 2, 3, n, 7, 1))
        self.transport.create_transfers.assert_not_called()

    def test_uncertain_result(self):
        for response in ([], [self.ok, self.ok], [SimpleNamespace(status=CreateTransferStatus.EXISTS)]):
            self.transport.create_transfers.return_value = response
            self.assertIsNotNone(self.adapter.post_pending_transfer(2, 1))
        self.transport.create_transfers.side_effect = TimeoutError()
        self.assertIsNotNone(self.adapter.void_pending_transfer(3, 1))
        self.assertEqual(self.transport.create_transfers.call_count, 4)

    def test_linked(self):
        records = [dict(transfer_id=i, debit_account_id=3, credit_account_id=4,
                        amount=40, ledger=7, code=1) for i in (1, 2)]
        self.transport.create_transfers.return_value = [self.ok, self.ok]
        self.assertIsNone(self.adapter.create_linked_transfers(records))
        batch = self.transport.create_transfers.call_args.args[0]
        self.assertEqual([t.flags for t in batch], [TransferFlags.LINKED, TransferFlags.NONE])
        self.transport.create_transfers.return_value = [self.ok]
        self.assertIsNotNone(self.adapter.create_linked_transfers(records))

    def test_available_excludes_holds(self):
        self.transport.lookup_accounts.return_value = [Account(id=2, credits_posted=400,
            debits_posted=50, debits_pending=100, credits_pending=900)]
        self.assertEqual(self.adapter.get_available_balance(2), Decimal("2.50"))

    def test_exact_cents(self):
        with localcontext() as ctx:
            ctx.prec = 5
            for n in (123456789, -123456789, (1 << 128) - 1):
                self.assertEqual(self.adapter.to_cents(self.adapter.from_cents(n)), n)
        self.assertEqual(self.adapter.to_cents(Decimal("12.3400")), 1234)
        for value in ("1.001", "-0.001", "Infinity", "NaN", "1E+2000"):
            with self.assertRaises(ValueError):
                self.adapter.to_cents(Decimal(value))
