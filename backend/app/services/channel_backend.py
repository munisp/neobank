"""Authenticated relay boundary and channel banking provider contract."""
import hashlib
import hmac
import os
import re
from contextvars import ContextVar
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request
from redis.asyncio import Redis

event = ContextVar("channel_event", default=None)
session = ContextVar("channel_session", default=None)


def config():
    endpoint = os.getenv("CHANNEL_BANK_URL", "")
    key = os.getenv("CHANNEL_BANK_TOKEN", "")
    relay = os.getenv("CHANNEL_RELAY_TOKEN", "")
    redis = os.getenv("REDIS_URL", "")
    url = urlsplit(endpoint)
    if (os.getenv("CHANNEL_MARKET") != "NG" or url.scheme != "https" or not url.hostname or url.username is not None
            or url.query or url.fragment or min(len(key), len(relay)) < 32
            or key == relay or not redis):
        raise ValueError("channel configuration unavailable")
    return endpoint, key, relay, redis


async def verified_callback(request: Request):
    """Only a provider-verifying ingress may supply these headers."""
    try:
        _, _, relay, redis = config()
    except ValueError:
        raise HTTPException(503, "Channel unavailable") from None
    auth = request.headers.getlist("authorization")
    ids = request.headers.getlist("x-channel-event")
    if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), ("Bearer " + relay).encode()):
        raise HTTPException(401, "Unauthorized relay")
    if len(ids) != 1 or not re.fullmatch(r"[a-zA-Z0-9_.:-]{12,160}", ids[0]):
        raise HTTPException(400, "Stable event ID required")
    digest = hashlib.sha256((request.url.path + "|" + ids[0]).encode()).hexdigest()
    try:
        async with Redis.from_url(redis, socket_connect_timeout=2, socket_timeout=2) as client:
            claimed = await client.set("channel:v1:" + digest, "1", ex=86400, nx=True)
    except Exception:
        raise HTTPException(503, "Channel unavailable") from None
    if not claimed:
        raise HTTPException(409, "Event already received")
    marker = event.set(digest)
    binding = session.set(None)
    try:
        yield
    finally:
        session.reset(binding)
        event.reset(marker)


def normalize(phone):
    value = phone.strip().replace(" ", "").replace("-", "").removeprefix("+")
    prefix = os.getenv("CHANNEL_DIAL_PREFIX", "")
    if value.startswith("0") and re.fullmatch("[1-9][0-9]{0,2}", prefix):
        value = prefix + value[1:]
    if not re.fullmatch("[1-9][0-9]{6,14}", value):
        raise ValueError("International phone required")
    return value


def money(value):
    if not isinstance(value, str) or not re.fullmatch(r"(0|[1-9][0-9]{0,17})(\.[0-9]{1,2})?", value):
        raise ValueError("Invalid money")
    return Decimal(value)


class ChannelBackend:
    async def _call(self, operation, **params):
        endpoint, token, _, _ = config()
        if not event.get() or not session.get():
            raise ValueError("Missing verified callback")
        payload = dict(operation=operation, session=session.get(), event=event.get(),
                       currency="NGN", params=params)
        async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as client:
            response = await client.post(endpoint, json=payload, headers={
                "Authorization": "Bearer " + token,
                "Idempotency-Key": event.get() + ":" + operation,
            })
        if response.status_code != 200:
            raise ValueError("Provider unavailable")
        result = response.json()
        if any(result.get(k) != payload[k] for k in ("operation", "session", "event", "currency")):
            raise ValueError("Unmatched response")
        if "user_id" in params and result.get("user_id") != params["user_id"]:
            raise ValueError("Unmatched user")
        return result

    async def _get_user_by_phone(self, phone):
        result = await self._call("identify", phone=phone)
        if result.get("status") == "unknown":
            return None
        if (result.get("status") != "active" or result.get("phone") != phone
                or not isinstance(result.get("id"), str) or not result["id"].strip()):
            raise ValueError("Account unavailable")
        return result

    async def _verify_pin(self, user_id, pin):
        if not re.fullmatch("[0-9]{4}", pin):
            return False
        result = await self._call("verify", user_id=user_id, pin=pin)
        return result.get("verified") is True

    async def _get_balance(self, user_id):
        result = await self._call("balance", user_id=user_id)
        if result.get("status") != "confirmed":
            raise ValueError("Balance unavailable")
        return money(result["balance"])

    async def _get_recent_transactions(self, user_id, limit=5):
        result = await self._call("statement", user_id=user_id, limit=limit)
        if result.get("status") != "confirmed":
            raise ValueError("Statement unavailable")
        return [dict(row, amount=money(row["amount"])) for row in result["rows"][:limit]]

    async def _write(self, operation, user_id, amount=None, **params):
        if operation not in os.getenv("CHANNEL_ALLOWED_WRITES", "").split(","):
            raise ValueError("Channel operation disabled")
        if amount is not None:
            if not amount.is_finite() or amount <= 0:
                raise ValueError("Invalid amount")
            params["amount"] = str(money(str(amount)))
        result = await self._call(operation, user_id=user_id, **params)
        if (result.get("status") != "posted" or not isinstance(result.get("reference"), str)
                or not result["reference"].strip() or result.get("params") != dict(params, user_id=user_id)):
            raise ValueError("Posting unconfirmed")
        for field in ("balance", "repayment", "remaining", "savings_balance"):
            if field in result:
                result[field] = money(result[field])
        return dict(result, success=True)

    async def _update_pin(self, user_id, new_pin):
        if "change_pin" not in os.getenv("CHANNEL_ALLOWED_WRITES", "").split(","):
            raise ValueError("PIN changes disabled")
        if not re.fullmatch("[0-9]{4}", new_pin):
            raise ValueError("Invalid PIN")
        result = await self._call("change_pin", user_id=user_id, new_pin=new_pin)
        if result.get("status") != "changed":
            raise ValueError("PIN change unconfirmed")

    async def _process_transfer(self, user_id, recipient, amount):
        return await self._write("transfer", user_id, amount, recipient=normalize(recipient))

    async def _process_airtime(self, user_id, recipient, amount):
        return await self._write("airtime", user_id, amount, recipient=normalize(recipient))

    _process_airtime_purchase = _process_airtime

    async def _process_bill_payment(self, user_id, category, provider, account, amount):
        return await self._write("bill", user_id, amount, category=category, provider=provider, account=account)

    async def _get_loan_info(self, user_id):
        result = await self._call("loan", user_id=user_id)
        if result.get("status") != "confirmed":
            raise ValueError("Loan unavailable")
        return dict(result, active_loan=money(result["active_loan"]),
                    eligible_amount=money(result["eligible_amount"]))

    async def _process_loan_request(self, user_id, amount):
        return await self._write("borrow", user_id, amount)

    async def _process_loan_repayment(self, user_id, amount):
        return await self._write("repay", user_id, amount)

    async def _get_savings_info(self, user_id):
        result = await self._call("savings", user_id=user_id)
        if result.get("status") != "confirmed":
            raise ValueError("Savings unavailable")
        return dict(result, balance=money(result["balance"]))

    async def _process_savings_deposit(self, user_id, amount):
        return await self._write("deposit", user_id, amount)

    async def _process_savings_withdrawal(self, user_id, amount):
        return await self._write("withdraw", user_id, amount)

    _normalize_phone = staticmethod(normalize)
