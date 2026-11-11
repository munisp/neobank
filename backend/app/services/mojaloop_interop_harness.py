"""Mojaloop Interop Harness — simulated hub for validating the DFSP adapter
without a live Mojaloop deployment.

Provides:
- FakeTigerBeetleLedger: in-memory ledger with pending/post/void semantics,
  used to assert ledger-correctness at every step of a payment.
- MojaloopHubSimulator: plays the hub + counterparty DFSP roles — party
  lookup, quote response, transfer fulfil/abort, settlement netting.
- run_interop_check(): drives a full P2P payment through the real
  MojaloopDFSPService and asserts the ledger state matches expectations.

For live-hub validation use scripts/mojaloop_smoke_test.py.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple


class FakeTigerBeetleLedger:
    """In-memory TigerBeetle with the singleton client's exact semantics."""

    def __init__(self):
        self.accounts: Dict[int, Dict[str, int]] = {}
        self.transfers: Dict[int, Dict[str, Any]] = {}

    # -- accounts ------------------------------------------------------------
    def create_account(self, account_id: int, ledger: int, code: int, **_: Any) -> bool:
        self.accounts.setdefault(account_id, {
            "ledger": ledger, "code": code,
            "debits_posted": 0, "credits_posted": 0, "debits_pending": 0})
        return True

    def is_available(self) -> bool:
        return True

    def to_cents(self, amount: Decimal) -> int:
        return int(amount * 100)

    def generate_transfer_id(self, *components: str) -> int:
        combined = ":".join(str(c) for c in components)
        return int.from_bytes(hashlib.sha256(combined.encode()).digest()[:16], "little")

    def lookup_account(self, account_id: int) -> Optional[Dict[str, int]]:
        return self.accounts.get(account_id)

    def balance(self, account_id: int) -> int:
        a = self.accounts.get(account_id, {})
        return a.get("credits_posted", 0) - a.get("debits_posted", 0)

    # -- transfers -----------------------------------------------------------
    def create_transfer(self, *, transfer_id: int, debit_account_id: int,
                        credit_account_id: int, amount: int, ledger: int,
                        code: int, **_: Any) -> Optional[str]:
        for aid in (debit_account_id, credit_account_id):
            if aid not in self.accounts:
                return f"account {aid} does not exist"
        if amount <= 0:
            return "amount must be positive"
        self.transfers[transfer_id] = {
            "debit": debit_account_id, "credit": credit_account_id,
            "amount": amount, "pending": False}
        self.accounts[debit_account_id]["debits_posted"] += amount
        self.accounts[credit_account_id]["credits_posted"] += amount
        return None

    def create_pending_transfer(self, *, transfer_id: int, debit_account_id: int,
                                credit_account_id: int, amount: int, ledger: int,
                                code: int, timeout_seconds: int = 0,
                                **_: Any) -> Optional[str]:
        if debit_account_id not in self.accounts:
            return f"account {debit_account_id} does not exist"
        self.transfers[transfer_id] = {
            "debit": debit_account_id, "credit": credit_account_id,
            "amount": amount, "pending": True}
        self.accounts[debit_account_id]["debits_pending"] += amount
        return None

    def post_pending_transfer(self, post_id: int, pending_id: int) -> Optional[str]:
        t = self.transfers.get(pending_id)
        if not t or not t["pending"]:
            return "pending transfer not found"
        t["pending"] = False
        self.accounts[t["debit"]]["debits_pending"] -= t["amount"]
        self.accounts[t["debit"]]["debits_posted"] += t["amount"]
        self.accounts[t["credit"]]["credits_posted"] += t["amount"]
        return None

    def void_pending_transfer(self, void_id: int, pending_id: int) -> Optional[str]:
        t = self.transfers.get(pending_id)
        if not t or not t["pending"]:
            return "pending transfer not found"
        t["pending"] = False
        t["voided"] = True
        self.accounts[t["debit"]]["debits_pending"] -= t["amount"]
        return None


class MojaloopHubSimulator:
    """Plays hub + counterparty DFSP. Tracks messages and fulfils/aborts
    transfers with correct ILP semantics."""

    def __init__(self):
        self.known_parties: Dict[str, Dict[str, str]] = {}
        self.messages: List[Dict[str, Any]] = []
        self.abort_next = False  # chaos knob: make the hub abort the next transfer

    def register_party(self, msisdn: str, fsp_id: str, account: str) -> None:
        self.known_parties[msisdn] = {"fspId": fsp_id, "account": account}

    def answer_party_lookup(self, id_type: str, id_value: str) -> Optional[Dict[str, Any]]:
        party = self.known_parties.get(id_value)
        self.messages.append({"type": "partyLookup", "id": id_value,
                              "found": party is not None})
        return party

    def fulfil_or_abort(self) -> str:
        return "abort" if self.abort_next else "fulfil"


async def run_interop_check(dfsp_module: Any, ledger: FakeTigerBeetleLedger,
                            hub: MojaloopHubSimulator) -> Dict[str, Any]:
    """Drive a full P2P payment through the real DFSP service against the
    simulated hub and assert ledger correctness at every step.

    dfsp_module: the imported app.services.mojaloop_dfsp_service module with
    its `tigerbeetle_client` already monkeypatched to `ledger`.
    """
    steps: Dict[str, Any] = {}
    svc = dfsp_module.MojaloopDFSPService()
    cfg = dfsp_module.MojaloopConfig
    to_u128 = dfsp_module.string_to_u128

    # The simulator plays the hub: accept every outbound FSPIOP request and
    # record it, so the flow runs without network/TLS.
    async def _fake_hub_request(method, path, body=None, destination_fsp=None):
        hub.messages.append({"type": "hubRequest", "method": method, "path": path,
                             "destination": destination_fsp})
        return {"accepted": True}
    svc._make_request = _fake_hub_request  # type: ignore[assignment]

    # Step 0: position + settlement accounts must exist
    ok = await svc.setup_mojaloop_accounts()
    steps["account_setup"] = {"ok": ok}
    if not ok:
        return {"passed": False, "failed_step": "account_setup", "steps": steps}

    payer_account = "account:MSISDN:2348010000001"
    payer_tb_id = to_u128(payer_account)
    ledger.create_account(account_id=payer_tb_id, ledger=1, code=1)
    ledger.accounts[payer_tb_id]["credits_posted"] = 1_000_000  # fund ₦10,000.00

    # Step 1: ILP condition/fulfilment round trip
    condition, fulfilment = svc.ilp.generate_condition()
    ilp_ok = svc.ilp.verify_fulfilment(condition, fulfilment)
    bad_ok = svc.ilp.verify_fulfilment(condition, "AAAA") is False
    steps["ilp"] = {"round_trip": ilp_ok, "rejects_bad_fulfilment": bad_ok}

    # Step 2: quote accepted → transfer initiated → funds RESERVED (pending)
    quote = dfsp_module.Quote(
        quote_id="q-1",
        transaction_id="tx-1",
        payer=dfsp_module.Party(party_id_type=dfsp_module.PartyIdType.MSISDN,
                                party_id="2348010000001", fsp_id=cfg.DFSP_ID),
        payee=dfsp_module.Party(party_id_type=dfsp_module.PartyIdType.MSISDN,
                                party_id="2348090000002", fsp_id="otherbank"),
        amount_type=dfsp_module.AmountType.SEND,
        amount=dfsp_module.Money(currency="NGN", amount="250.00"),
        transfer_amount=dfsp_module.Money(currency="NGN", amount="250.00"),
        condition=condition,
        expiration=(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
    )
    transfer = await svc.initiate_transfer(quote, payer_account)
    transfer_ok = transfer is not None
    pending_reserved = ledger.accounts[payer_tb_id]["debits_pending"] == 25_000
    steps["transfer_initiated"] = {"ok": transfer_ok, "funds_reserved": pending_reserved}

    # Step 3: hub fulfils → pending posted (funds leave payer to position)
    if transfer_ok:
        tb_tid = to_u128(f"mojaloop:transfer:{transfer.transfer_id}")
        fulfil_ok = await svc.handle_transfer_fulfilment(transfer.transfer_id, fulfilment)
        position_id = to_u128(f"mojaloop:position:{cfg.DFSP_ID}")
        steps["fulfilment"] = {
            "ok": bool(fulfil_ok),
            "payer_debited": ledger.accounts[payer_tb_id]["debits_posted"] == 25_000,
            "position_credited": ledger.accounts[position_id]["credits_posted"] == 25_000,
        }

    # Step 4: abort path — void releases reserved funds
    quote2 = dfsp_module.Quote(
        quote_id="q-2", transaction_id="tx-2",
        payer=quote.payer, payee=quote.payee,
        amount_type=dfsp_module.AmountType.SEND,
        amount=dfsp_module.Money(currency="NGN", amount="100.00"),
        transfer_amount=dfsp_module.Money(currency="NGN", amount="100.00"),
        condition=condition,
        expiration=(datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat())
    transfer2 = await svc.initiate_transfer(quote2, payer_account)
    abort_ok = False
    if transfer2:
        abort_ok = await svc.handle_transfer_error(
            transfer2.transfer_id, {"errorCode": "5100", "errorDescription": "hub abort"})
    steps["abort_voids_reservation"] = {
        "ok": abort_ok,
        "pending_released": ledger.accounts[payer_tb_id]["debits_pending"] == 0}

    # Step 5: settlement — we owe 250 → position debited, settlement credited
    settle_ok = await svc.process_settlement("settle-1", [
        {"participantId": cfg.DFSP_ID, "amount": "250.00", "currency": "NGN"}])
    settlement_id = to_u128(f"mojaloop:settlement:{cfg.DFSP_ID}")
    steps["settlement"] = {
        "ok": settle_ok,
        "settlement_credited": ledger.accounts[settlement_id]["credits_posted"] == 25_000,
        "position_netted": (ledger.accounts[to_u128(f'mojaloop:position:{cfg.DFSP_ID}')]["credits_posted"]
                            - ledger.accounts[to_u128(f'mojaloop:position:{cfg.DFSP_ID}')]["debits_posted"]) == 0,
    }

    passed = all(all(v for v in step.values()) for step in steps.values())
    return {"passed": passed, "steps": steps,
            "hub_messages": hub.messages}
