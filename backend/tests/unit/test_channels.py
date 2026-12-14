"""Channel contract tests. No messages or payments leave this process."""
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from app.services import channel_backend as cb
from app.routers import sms_router, ussd_router
from app.services.ussd_service import USSDService
from app.services.sms_banking_service import SMSBankingService, SMSMessage

pytestmark = pytest.mark.asyncio
PHONE = "2399811111"


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("CHANNEL_MARKET", "NG")
    monkeypatch.setenv("CHANNEL_ALLOWED_WRITES", "change_pin,block,transfer,airtime,bill,deposit,withdraw,repay")
    monkeypatch.setenv("CHANNEL_BANK_URL", "https://bank.invalid/operate")
    monkeypatch.setenv("CHANNEL_BANK_TOKEN", "b"*40)
    monkeypatch.setenv("CHANNEL_RELAY_TOKEN", "a"*40)
    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    monkeypatch.setenv("CHANNEL_DIAL_PREFIX", "234")
    calls = []

    async def post(self, url, json, headers):
        assert url == "https://bank.invalid/operate"
        assert headers["Idempotency-Key"] == json["event"] + ":" + json["operation"]
        params = json["params"]
        op = json["operation"]
        calls.append(op)
        response = dict(json, user_id="u", status="posted", reference="receipt",
                        balance="7890.12", remaining="100", repayment="520",
                        savings_balance="205", due_date="2030-01-01")
        if op == "identify":
            response.update(status="active", phone=PHONE, id="u")
        elif op == "verify":
            response.update(verified=params["pin"] == "2468")
        elif op in {"statement", "loan", "balance", "savings"}:
            response.update(status="confirmed", active_loan="500", interest_rate="2", eligible_amount="9000",
                            rows=[dict(type="credit", amount="100", date="Jan 1")])
        elif op == "change_pin":
            response.update(status="changed")
        elif op == "send_sms":
            response.update(status="accepted")
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    marker = cb.event.set("fixture")
    binding = cb.session.set("verified")
    yield calls
    cb.event.reset(marker)
    cb.session.reset(binding)


@pytest.mark.parametrize("steps, expected", [
    (["1"], "7,890.12"), (["5"], "100"), (["6"], "500"),
    (["7"], "7,890.12"), (["0"], "Thank you"),
    (["2","08012345678","100","1"], "receipt"),
    (["3","1","100","1"], "receipt"),
    (["8","2468","6754","6754"], "successfully"),
    (["7","1","100"], "205"), (["7","2","100"], "100"),
    (["6","2","1"], "100"),
    (["6","2","2"], "Enter repayment amount"),
    (["6","2","2","501"], "positive amount"),
    (["6","2","2","125"], "100"),
    (["4","1","7"], "listed provider"),
    (["4","1","1","123456","200","1"], "receipt"),
    (["2","2399811122","NaN"], "Invalid amount"),
    (["2","2399811122","7890"], "Insufficient"),
    (["3","2","2399811122","50","1"], "receipt"),
    (["2","2399811122","100","2"], "Menu"),
    (["6","0"], "Menu"), (["7","0"], "Menu"),
    (["4","0"], "Menu"), (["8","9999"], "Wrong PIN"),
    (["8","2468","6754","1111"], "match"),
    (["7","2","10000"], "Insufficient"),
    (["7","1","10000"], "Insufficient"),
])
async def test_menu(provider, steps, expected):
    service = USSDService()
    for index, step in enumerate(["","2468",*steps]):
        cb.event.set(str(index))
        reply = await service.handle_request("test", PHONE, step)
    assert expected in reply.message
    if steps == ["6","2","2"]:
        assert "repay" not in provider
    if reply.end_session:
        assert not service.sessions


async def test_session_binding_and_expiry(provider):
    service = USSDService()
    await service.handle_request("test", PHONE, "")
    assert (await service.handle_request("test", PHONE+"1", "2468")).end_session
    assert "verify" not in provider
    for _ in range(3):
        reply = await service.handle_request("test", PHONE, "1234")
    assert reply.end_session and not service.sessions
    assert (await service.handle_request("test", PHONE, "1")).end_session


@pytest.mark.parametrize("body, expected", [
    ("BAL 2468","7,890.12"), ("BAL 1234","Invalid PIN"),
    ("SEND 08012345678 100 2468","receipt"), ("AIRTIME 100 2468","receipt"),
    ("PIN 2468 6754 6754","success"), ("BLOCK","BLOCKED"),
    ("STMT 2468","100"), ("SEND 08012345678 9999 2468","Insufficient"),
])
async def test_sms(provider, body, expected):
    msg = SMSMessage("test", PHONE, "bank", body)
    reply = await SMSBankingService().handle_incoming_sms(msg)
    assert expected in reply.content


@pytest.mark.parametrize("bad", [
    dict(status="queued"), dict(reference=""), dict(params={}),
    dict(currency="USD"), dict(session="other"), dict(user_id="other"),
    dict(operation="balance"), dict(event="unrelated")
])
async def test_no_false_posting(provider, monkeypatch, bad):
    async def post(self, url, json, headers):
        data = dict(json, status="posted", user_id="u", reference="ok")
        data.update(bad)
        return httpx.Response(200, json=data)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(ValueError):
        await USSDService()._process_transfer("u", PHONE, Decimal("1.00"))


async def test_missing_configuration(provider, monkeypatch):
    monkeypatch.delenv("CHANNEL_BANK_TOKEN")
    service = USSDService()
    result = await service.handle_request("test", PHONE, "")
    assert result.end_session and not provider and not service.sessions
    assert not await SMSBankingService().send_otp(PHONE, "567890")
    for amount in ["NaN","-1","0","1.009","Infinity"]:
        with pytest.raises(ValueError):
            await service._process_transfer("u", PHONE, Decimal(amount))


async def test_relay_and_replay(provider, monkeypatch):
    app = FastAPI()
    app.include_router(ussd_router.router)
    app.include_router(sms_router.router)
    cache = AsyncMock()
    cache.__aenter__.return_value = cache
    cache.set.side_effect = [True,False,ConnectionError(),True]
    monkeypatch.setattr(cb.Redis, "from_url", lambda *a, **k: cache)
    headers = {"Authorization":"Bearer "+"a"*40, "X-Channel-Event":"stable-event-0001"}
    payload = {"sessionId":"x", "phoneNumber":PHONE, "text":""}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        async def send(h):
            return await client.request("POST", "/ussd/callback", data=payload, headers=h)
        assert (await send({})).status_code == 401
        assert (await send({"Authorization":headers["Authorization"]})).status_code == 400
        assert (await send(headers)).text.startswith("CON ")
        assert (await send(headers)).status_code == 409
        assert (await send(headers)).status_code == 503
        response = await client.request("POST","/sms/callback/twilio",headers=headers,
            data={"From":PHONE,"To":"bank","Body":"BAL 2468","MessageSid":"uuid"})
        assert "7,890.12" in response.text


async def test_market_and_write_controls(provider, monkeypatch):
    monkeypatch.delenv("CHANNEL_ALLOWED_WRITES")
    service = USSDService()
    with pytest.raises(ValueError, match="disabled"):
        await service._process_transfer("u", PHONE, Decimal("1"))
    with pytest.raises(ValueError, match="disabled"):
        await service._update_pin("u", "5678")
    monkeypatch.setenv("CHANNEL_MARKET", "ST")
    with pytest.raises(ValueError, match="unavailable"):
        await service._get_balance("u")
    assert not provider
