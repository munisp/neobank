"""Interop tests: DFSP adapter vs simulated Mojaloop hub, and ledger
consistency (outbox + divergence sweep). Self-contained."""
import asyncio
import sys
from unittest.mock import MagicMock


def _stub_env():
    from importlib.machinery import ModuleSpec

    class Pkg(MagicMock):
        __path__ = []

    def pkg(name):
        m = Pkg(name=name)
        m.__spec__ = ModuleSpec(name, None)
        m.__path__ = []
        return m

    for name in ("structlog", "httpx", "aiohttp", "tigerbeetle", "redis",
                 "redis.asyncio", "redis.sentinel", "redis.cluster",
                 "cryptography", "cryptography.hazmat",
                 "cryptography.hazmat.primitives",
                 "cryptography.hazmat.primitives.asymmetric",
                 "cryptography.hazmat.primitives.asymmetric.padding",
                 "cryptography.hazmat.primitives.asymmetric.rsa",
                 "cryptography.hazmat.primitives.serialization",
                 "cryptography.hazmat.backends"):
        if name not in sys.modules:
            sys.modules[name] = pkg(name)


_stub_env()

from app.services.ledger_consistency_service import LedgerConsistencyService, LedgerOutbox  # noqa: E402


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# --- Mojaloop interop ---------------------------------------------------------

def _import_dfsp_with_fake_tb():
    import app.services.mojaloop_dfsp_service as m
    from app.services.mojaloop_interop_harness import FakeTigerBeetleLedger
    ledger = FakeTigerBeetleLedger()
    m.tigerbeetle_client = ledger  # monkeypatch the module-level client
    # Force the in-memory state fallback: the stubbed redis module reports
    # "available" and returns MagicMock junk otherwise.
    m.redis_client.is_available = lambda: False
    return m, ledger


def test_full_p2p_flow_ledger_correct():
    from app.services.mojaloop_interop_harness import MojaloopHubSimulator, run_interop_check
    m, ledger = _import_dfsp_with_fake_tb()
    hub = MojaloopHubSimulator()
    hub.register_party("2348090000002", "otherbank", "acct-9")
    result = run(run_interop_check(m, ledger, hub))
    assert result["passed"], result
    assert result["steps"]["ilp"]["round_trip"]
    assert result["steps"]["transfer_initiated"]["funds_reserved"]
    assert result["steps"]["fulfilment"]["payer_debited"]
    assert result["steps"]["abort_voids_reservation"]["pending_released"]
    assert result["steps"]["settlement"]["position_netted"]


def test_fulfilment_mismatch_rejected():
    m, ledger = _import_dfsp_with_fake_tb()
    from app.services.mojaloop_interop_harness import MojaloopHubSimulator
    svc = m.MojaloopDFSPService()
    async def fake_req(*a, **k):
        return {"accepted": True}
    svc._make_request = fake_req
    run(svc.setup_mojaloop_accounts())
    condition, _ = svc.ilp.generate_condition()
    payer = "account:MSISDN:2348010000001"
    ledger.create_account(account_id=m.string_to_u128(payer), ledger=1, code=1)
    quote = m.Quote(
        quote_id="q-x", transaction_id="tx-x",
        payer=m.Party(m.PartyIdType.MSISDN, "2348010000001", m.MojaloopConfig.DFSP_ID),
        payee=m.Party(m.PartyIdType.MSISDN, "2348090000002", "otherbank"),
        amount_type=m.AmountType.SEND,
        amount=m.Money(currency="NGN", amount="10.00"),
        transfer_amount=m.Money(currency="NGN", amount="10.00"),
        condition=condition)
    t = run(svc.initiate_transfer(quote, payer))
    assert t is not None
    # wrong fulfilment must not commit the pending transfer
    ok = run(svc.handle_transfer_fulfilment(t.transfer_id, "wrongfulfilment"))
    assert ok is False
    assert ledger.accounts[m.string_to_u128(payer)]["debits_pending"] == 1000


# --- ledger consistency --------------------------------------------------------

def test_outbox_retries_until_success():
    outbox = LedgerOutbox()
    calls = {"n": 0}

    def flaky_poster():
        calls["n"] += 1
        return None if calls["n"] >= 3 else "tb down"

    outbox.enqueue(intent="escrow_funding", payload={"escrow_id": "e1"},
                   poster=flaky_poster)
    r1 = outbox.retry_pending()
    assert r1["succeeded"] == 0 and r1["pending"] == 1
    # backoff: force next_retry_at into the past to retry immediately
    for e in outbox._entries.values():
        e["next_retry_at"] = 0
    outbox.retry_pending()
    for e in outbox._entries.values():
        e["next_retry_at"] = 0
    r3 = outbox.retry_pending()
    assert r3["succeeded"] == 1
    assert outbox.stats()["posted"] == 1


def test_outbox_quarantines_after_max_attempts():
    outbox = LedgerOutbox()
    outbox.enqueue(intent="fee", payload={}, poster=lambda: "permanent failure")
    for _ in range(8):
        for e in outbox._entries.values():
            e["next_retry_at"] = 0
        outbox.retry_pending()
    assert outbox.stats()["quarantined"] == 1
    assert outbox.quarantined()[0]["last_error"] == "permanent failure"


def test_divergence_sweep_flags_mismatch_and_missing():
    svc = LedgerConsistencyService()
    tb = {"a1": 100.0, "a2": 200.0}  # a3 missing in TB
    db = {"a1": 100.0, "a2": 250.0, "a3": 5.0}
    sweep = svc.divergence_sweep(db, tb.get)
    assert sweep["ok"] is False
    assert sweep["divergences"][0]["account_id"] == "a2"
    assert sweep["divergences"][0]["delta"] == -50.0
    assert sweep["missing_in_tb"] == ["a3"]


def test_divergence_sweep_clean():
    svc = LedgerConsistencyService()
    sweep = svc.divergence_sweep({"a1": 10.0}, {"a1": 10.0}.get)
    assert sweep["ok"] is True and sweep["divergences"] == []
