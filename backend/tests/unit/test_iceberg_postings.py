"""Exercise real local Iceberg metadata, Parquet writes and historical reads."""
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from pyiceberg.catalog.sql import SqlCatalog
from app.services.lakehouse_service import LakehouseService


class TestIcebergPostings(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name)
        cat = SqlCatalog("local", uri=f"sqlite:///{path}/catalog.db", warehouse=path.as_uri())
        self.addCleanup(cat.engine.dispose)
        with patch("app.services.lakehouse_service.load_catalog", return_value=cat):
            self.s = LakehouseService()
        self.name = "transactions_fact"
        self.a = dict(id="t1", account_id="a", amount="12.34", currency="STN", type="credit",
                      timestamp=datetime(2026,1,1))
        self.b = dict(self.a, id="t2", account_id="b", amount="0.01", timestamp=datetime(2026,1,2))

    async def test_catalog(self):
        checks = await self.s.initialize_all_tables()
        self.assertEqual(len(checks),19)
        self.assertTrue(all(checks.values()), [k for k,v in checks.items() if not v])
        self.assertEqual(len(self.s.catalog.list_tables("neobank")),19)

    async def test_snapshot_and_filters(self):
        await self.s.create_namespace()
        self.assertTrue(await self.s.create_transactions_table())
        self.assertTrue(await self.s.ingest_transaction_data([self.a]))
        snap = (await self.s.get_table_snapshots(self.name))[0]["snapshot_id"]
        self.assertTrue(await self.s.ingest_transaction_data([self.b]))
        self.assertEqual(len(await self.s.query_data(self.name)),2)
        old = await self.s.query_data(self.name,snapshot_id=snap)
        self.assertEqual([x["transaction_id"] for x in old],["t1"])
        rows = await self.s.query_data(self.name, {"account_id":"b","currency":"STN"})
        self.assertEqual([x["amount"] for x in rows],[Decimal("0.01")])
        self.assertEqual(await self.s.query_data(self.name, {"account_id":"absent"}),[])
        self.assertFalse(await self.s.ingest_transaction_data([dict(self.a,amount="0.001")]))
        self.assertEqual(len(await self.s.get_table_snapshots(self.name)),2)

    async def test_totals(self):
        await self.s.create_namespace()
        await self.s.create_transactions_table()
        self.assertTrue(await self.s.ingest_transaction_data([self.a,self.b]))
        for method, expected in (("sum",Decimal("12.35")),("min",Decimal("0.01")),
                                 ("max",Decimal("12.34")),("count",2)):
            for groups in (None,["currency"]):
                actual = await self.s.aggregate_metrics(self.name,"amount",method,groups)
                self.assertEqual(actual[0]["amount"],expected)
        result = await self.s.aggregate_metrics(self.name,"amount",start_date=self.b["timestamp"],
                                                end_date=self.b["timestamp"])
        self.assertEqual(result,[{"amount":Decimal("0.01")}])

    async def test_domain_events(self):
        await self.s.initialize_all_tables()
        for method, table in {
            "fraud_event":"fraud_events", "investment_trade":"investments_fact",
            "loan":"loans_fact", "kyc_event":"kyc_events", "insurance_policy":"insurance_policies",
            "savings_vault":"savings_vaults", "bill_payment":"bill_payments", "bnpl_order":"bnpl_orders",
            "reward_event":"rewards_events", "telecom_purchase":"telecom_purchases",
            "escrow_transaction":"escrow_transactions", "user_dimension":"user_dimension",
            "feature_store":"feature_store","ml_label":"ml_labels","audit_event":"audit_events",
        }.items():
            with self.subTest(table=table):
                send = getattr(self.s,"ingest_"+method)
                data = dict(id="record",user_id="member",buyer_id="buyer",seller_id="seller",
                            type="example",symbol="ABC",source="fixture",merchant="shop",event_type="payment",
                            event_action="created",label_type="payment",network="carrier",provider="provider",
                            phone_number="000",name="sample",title="sample",resource_type="payment",
                            resource_id="ref",account_number="123",exchange="exchange",
                            transaction_id="payment",currency="STN",amount="4.00",timestamp=self.a["timestamp"])
                self.assertTrue(await send(data))
                rows = await self.s.query_data(table)
                self.assertEqual(len(rows),1)
                self.assertIn("record",rows[0].values())
